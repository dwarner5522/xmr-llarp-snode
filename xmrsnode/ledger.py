"""The snode ledger: CometBFT plus llarp-ledgerd (SNODE_WALLET_PLAN.md), run detached, and
the registration and staking transactions, built by llarp-ledgerd from this snode's key
and wallet.

A ledger node needs three processes, started in this order and stopped in reverse:
  checker        monero-wallet-rpc with an empty wallet, for checking others' proofs
  llarp-ledgerd  the ABCI app; must be listening before CometBFT dials in
  cometbft       consensus

Transactions only need a ledger node's RPC (`ledger_rpc`). That can be this machine's or
another snode's, so a contributor doesn't have to run a ledger node at all.

Adapted from xbt-llarp-snode's ledger.py (copied, not shared).
"""

import base64
import json
import os
import re
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import llarp_core
from .settings import CONFIG_DIR, STATE_FILE, read_json, write_json, write_private
from .wallet import Wallet, WalletError, to_atomic

STOP_TIMEOUT = 15  # seconds
PREPARED_FILE = CONFIG_DIR / "prepared-registration.txt"
# payments this wallet sent to payees, until their proofs are on the ledger (M7)
PAYMENTS_FILE = CONFIG_DIR / "payments.json"
PREPARED_PREFIX = "llarp-register:"
# what cometbft says when llarp-ledgerd's saved state doesn't belong to its blocks
STATE_MISFIT_RE = re.compile(r"AppHash does not match AppHash after replay|app block height \(\d+\) is (higher than core|too far below)")


class LedgerError(Exception):
    pass


# ---------------------------------------------------------------- snode keys

B32Z = "ybndrfg8ejkmcpqxot1uwisza345h769"


def snode_pubkey(text):
    """A snode's ed25519 pubkey as hex, from hex or a .snode address."""
    text = text.strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", text):
        return text
    name = text.removesuffix(".snode")
    if len(name) != 52 or any(c not in B32Z for c in name):
        raise LedgerError(f"not a snode pubkey or .snode address: {text}")
    val, bits, out = 0, 0, bytearray()
    for c in name:
        val = (val << 5) | B32Z.index(c)
        bits += 5
        if bits >= 8:
            bits -= 8
            out.append((val >> bits) & 0xFF)
    pk = bytes(out[:32])
    if llarp_core.snode_address(pk) != name + ".snode":  # non-zero padding bits: not canonical
        raise LedgerError(f"not a valid .snode address: {text}")
    return pk.hex()


# ---------------------------------------------------------------- CometBFT RPC


class CometRpc:
    def __init__(self, url, timeout=10):
        self.url = url.rstrip("/")
        self.timeout = timeout

    def call(self, method, **params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                reply = json.loads(resp.read())
        except (urllib.error.URLError, OSError) as e:
            raise LedgerError(f"can't reach the ledger at {self.url}: {getattr(e, 'reason', e)}") from None
        except ValueError:
            raise LedgerError(f"{self.url}: not a CometBFT RPC") from None
        if reply.get("error"):
            err = reply["error"]
            raise LedgerError(f"{method}: {err.get('message')} {err.get('data', '')}".strip())
        return reply["result"]

    def query(self, path):
        """An llarp-ledgerd query, decoded, or None if it isn't there."""
        res = self.call("abci_query", path=path)["response"]
        if res.get("code", 0) != 0:
            return None
        return json.loads(base64.b64decode(res.get("value") or b"") or b"null")


# ---------------------------------------------------------------- the ledger


class Ledger:
    def __init__(self, settings, wallet):
        self.s = settings
        self.wallet = wallet  # the snode's own wallet: signs and proves stakes
        self.checker = Wallet(settings, role="checker")

    @property
    def home(self):
        return Path(self.s["ledger_home"]).expanduser()

    def rpc(self, timeout=10):
        return CometRpc(self.s["ledger_rpc"], timeout)

    def local(self):
        """Whether this machine has a ledger node set up."""
        return (self.home / "config" / "genesis.json").exists()

    # ---- processes

    def _pid(self, key, name):
        pid = read_json(STATE_FILE, {}).get(key)
        if not pid:
            return None
        try:
            os.kill(pid, 0)
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return None
        return pid if name.encode() in cmdline else None

    def pids(self):
        return {
            "checker": self.checker.pid(),
            "ledgerd": self._pid("ledgerd_pid", "llarp-ledgerd"),
            "cometbft": self._pid("cometbft_pid", "cometbft"),
        }

    def problem(self):
        for key in ("ledgerd", "cometbft"):
            if not os.access(self.s[key], os.X_OK):
                return f"{key} not found: {self.s[key]}"
        if not self.local():
            return f"no ledger node here (create a devnet with: xmr-snodectl ledger init-devnet, or set ledger_rpc to another snode's)"
        return None

    def init_devnet(self, epoch_blocks=20, payees=3, stake="50", operator_pct=25, max_contributors=10, confirmations=10,
                    keyfile=None, min_validators=4):
        """A new ledger with this machine as its genesis validator. With a snode key, the
        snode itself is that validator; other snodes join with `ledger join` (M4)."""
        if self.local():
            raise LedgerError(f"a ledger already exists at {self.home}")
        params = {
            "epoch_blocks": int(epoch_blocks),
            "payees_per_epoch": int(payees),
            "monero_network": self.s.net["address_net"],
            "stake_required": to_atomic(stake),
            "operator_min_bps": int(round(float(operator_pct) * 100)),
            "max_contributors": int(max_contributors),
            "confirmations": int(confirmations),
            "cooldown_epochs": 1,
            "max_expiry_seconds": 14 * 24 * 3600,
            "min_validators": int(min_validators),
            "max_validators": 100,
            "max_missed_bps": 5000,
            # G2: access by mining (the gateway's leases)
            "min_hashrate": int(self.s["min_hashrate"]),
            "lease_seconds": 120,
            "pseudo_share_seconds": int(self.s["pseudo_share_seconds"]),
        }
        out = subprocess.run([self.s["cometbft"], "init", "--home", str(self.home)], capture_output=True, text=True)
        if out.returncode != 0:
            raise LedgerError(f"cometbft init failed: {out.stderr.strip()}")
        genesis_path = self.home / "config" / "genesis.json"
        genesis = json.loads(genesis_path.read_text())
        genesis["chain_id"] = self.s["ledger_chain_id"]
        genesis["app_state"] = {"params": params}
        if keyfile:
            # the snode validates with its own identity key
            pub = self._validator_key(keyfile)
            genesis["validators"] = [{"address": pub["address"], "pub_key": pub["pub_key"], "power": "10", "name": "genesis"}]
        genesis_path.write_text(json.dumps(genesis, indent=2))
        self._configure([])
        return self.home, params

    def join(self, genesis_file, peers, keyfile):
        """A ledger node for an existing ledger: its genesis file and some peers to start
        from. The snode validates with its identity key once it's active and in sync."""
        if self.local():
            raise LedgerError(f"a ledger already exists at {self.home}")
        if not keyfile:
            raise LedgerError("joining needs the snode's key: start the router once so llarpd creates it")
        try:
            genesis = json.loads(Path(genesis_file).read_text())
        except (OSError, ValueError) as e:
            raise LedgerError(f"can't read the genesis file: {e}") from None
        if not genesis.get("chain_id") or "app_state" not in genesis:
            raise LedgerError("that isn't a ledger genesis file")
        check_peers(peers)
        out = subprocess.run([self.s["cometbft"], "init", "--home", str(self.home)], capture_output=True, text=True)
        if out.returncode != 0:
            raise LedgerError(f"cometbft init failed: {out.stderr.strip()}")
        (self.home / "config" / "genesis.json").write_text(json.dumps(genesis, indent=2))
        self._validator_key(keyfile)
        self._configure(peers)
        self.s.set("ledger_chain_id", genesis["chain_id"])
        return self.home, genesis["chain_id"]

    def _validator_key(self, keyfile):
        """priv_validator_key.json from the snode's identity key (llarp-ledgerd)."""
        out_path = self.home / "config" / "priv_validator_key.json"
        out = subprocess.run([self.s["ledgerd"], "validator-key", "-key", str(keyfile), "-out", str(out_path)],
                             capture_output=True, text=True)
        if out.returncode != 0:
            raise LedgerError(out.stderr.strip().removeprefix("llarp-ledgerd: "))
        return json.loads(out_path.read_text())

    def _configure(self, peers=None):
        """Write our settings into config.toml. peers=None keeps the ones it has."""
        rpc = urllib.parse.urlparse(self.s["ledger_rpc"])
        cfg = self.home / "config" / "config.toml"
        text = cfg.read_text()
        if peers is None:
            m = re.search(r'^persistent_peers\s*=\s*"([^"]*)"', text, re.M)
            peers = [p for p in (m.group(1) if m else "").split(",") if p]
        text = set_toml(text, None, "proxy_app", f'"{self.s["ledger_abci"]}"')
        text = set_toml(text, "rpc", "laddr", f'"tcp://{self.s["ledger_rpc_listen"]}:{rpc.port or 26667}"')
        text = set_toml(text, "p2p", "laddr", f'"tcp://{self.s["ledger_p2p_listen"]}:{self.s["ledger_p2p_port"]}"')
        if self.s["ledger_p2p_external"]:
            text = set_toml(text, "p2p", "external_address", f'"{self.s["ledger_p2p_external"]}:{self.s["ledger_p2p_port"]}"')
        text = set_toml(text, "p2p", "persistent_peers", f'"{",".join(peers)}"')
        # several ledger nodes on one machine (testing) share an IP address
        if any(p.split("@")[1].split(":")[0] in ("127.0.0.1", "localhost") for p in peers) or self.s["ledger_p2p_listen"] == "127.0.0.1":
            text = set_toml(text, "p2p", "allow_duplicate_ip", "true")
            text = set_toml(text, "p2p", "addr_book_strict", "false")
        cfg.write_text(text)

    def persistent_peers(self):
        """The peers this node keeps dialing (config.toml's persistent_peers)."""
        cfg = self.home / "config" / "config.toml"
        m = re.search(r'^persistent_peers\s*=\s*"([^"]*)"', cfg.read_text(), re.M) if cfg.exists() else None
        return [p for p in (m.group(1) if m else "").split(",") if p]

    def set_peers(self, peers):
        """Replace the persistent peers; takes effect at the node's next start. The chain data
        stays, so the node goes on syncing from the height it has."""
        if not self.local():
            raise LedgerError("no ledger node here yet: join one first")
        check_peers(peers)
        self._configure(list(dict.fromkeys(peers)))

    def forget_addrbook(self):
        """Move the address book aside: CometBFT keeps peers it gave up on (or marked bad)
        there, and with a fresh one it dials the persistent peers again from scratch."""
        book = self.home / "config" / "addrbook.json"
        if book.exists():
            book.replace(book.with_name("addrbook.json.old"))
            return True
        return False

    def connected_peers(self):
        """The peers the running node is connected to."""
        res = self.rpc().call("net_info")
        return [{"id": p["node_info"]["id"], "moniker": p["node_info"].get("moniker"),
                 "address": p.get("remote_ip"), "outbound": p.get("is_outbound")} for p in res.get("peers", [])]

    def reconfigure(self):
        """Apply changed settings (listen addresses, public address) to an existing node;
        takes effect at its next start."""
        if self.local():
            self._configure(None)

    def node_id(self):
        """This node's peer address, <node id>@<host>:<port>, for others to `ledger join`."""
        out = subprocess.run([self.s["cometbft"], "show-node-id", "--home", str(self.home)], capture_output=True, text=True)
        if out.returncode != 0:
            raise LedgerError(out.stderr.strip() or "no ledger node here")
        host = self.s["ledger_p2p_external"] or self.s["ledger_p2p_listen"]
        return f"{out.stdout.strip()}@{host}:{self.s['ledger_p2p_port']}"

    def genesis_file(self):
        return self.home / "config" / "genesis.json"

    def daemon_url(self):
        scheme = "https" if self.s["daemon_ssl"] else "http"
        return f"{scheme}://{self.s.daemon_address()}"

    def saved_state(self):
        """llarp-ledgerd's saved state. In CometBFT's data folder: the two belong together."""
        return self.home / "data" / "llarp-ledgerd.state"

    def _check_saved_state(self):
        """If cometbft stopped because the saved state doesn't fit its blocks (they were
        restored from a backup, say), set the state aside: the chain is then replayed from
        its start. Without this the ledger would fail the same way at every start."""
        if self.pids()["cometbft"] or not self.saved_state().exists():
            return
        log = self.home / "cometbft.log"
        try:
            with open(log, "rb") as f:
                f.seek(max(0, log.stat().st_size - 262144))
                tail = f.read().decode(errors="replace")
        except OSError:
            return
        start = tail.rfind("ABCI Handshake App Info")  # only what the last start said
        if start < 0 or not STATE_MISFIT_RE.search(tail, start):
            return
        pid = self.pids()["ledgerd"]
        if pid:  # it has that state loaded, and would save it again when stopped normally
            os.kill(pid, signal.SIGKILL)
            deadline = time.time() + 10
            while time.time() < deadline and self.pids()["ledgerd"]:
                time.sleep(0.1)
        self.saved_state().replace(self.saved_state().with_suffix(".state.bad"))
        with open(log, "a") as f:
            f.write("xmr-llarp-snode: set the saved state aside; replaying the chain from its start\n")

    def start(self, keyfile=None):
        problem = self.problem()
        if problem:
            raise LedgerError(problem)
        self._check_saved_state()
        pids = self.pids()
        try:
            self.checker.start()
        except WalletError as e:
            raise LedgerError(f"the proof checker didn't start: {e}") from None
        url, login = self.checker.endpoint()
        state = read_json(STATE_FILE, {})
        if not pids["ledgerd"]:
            env = dict(os.environ, LEDGERD_WALLET_LOGIN=login, LEDGERD_MONEROD_LOGIN=self.s["daemon_login"])
            p = subprocess.Popen(
                [self.s["ledgerd"], "serve", "-addr", self.s["ledger_abci"], "-monerod", self.daemon_url(), "-wallet-rpc", url,
                 "-rpc", self.s["ledger_rpc"], "-whitelist-out", self.s["ledger_whitelist"],
                 "-contacts-out", self.s["ledger_contacts"],
                 "-state", str(self.saved_state())]
                # llarpd keeps its signed contact beside its identity key
                + (["-key", str(keyfile), "-contact", str(Path(keyfile).with_name("self.signed"))]
                   if keyfile and Path(keyfile).exists() else []),
                stdin=subprocess.DEVNULL,
                stdout=open(self.home / "ledgerd.log", "ab"),
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=env,  # logins go in the environment, not on the command line
            )
            state["ledgerd_pid"] = p.pid
            write_json(STATE_FILE, state)
            time.sleep(1)  # let it bind before cometbft dials in
            if p.poll() is not None:
                raise LedgerError(f"llarp-ledgerd exited at start; see {self.home / 'ledgerd.log'}")
        if not pids["cometbft"]:
            p = subprocess.Popen(
                [self.s["cometbft"], "start", "--home", str(self.home)],
                stdin=subprocess.DEVNULL,
                stdout=open(self.home / "cometbft.log", "ab"),
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            state["cometbft_pid"] = p.pid
            write_json(STATE_FILE, state)

    def stop(self, timeout=STOP_TIMEOUT):
        # cometbft first, so it doesn't log a burst of errors about the app going away
        for key in ("cometbft", "ledgerd"):
            pid = self.pids()[key]
            if not pid:
                continue
            os.kill(pid, signal.SIGTERM)
            deadline = time.time() + timeout
            while time.time() < deadline and self.pids()[key]:
                time.sleep(0.3)
            if self.pids()[key]:
                os.kill(pid, signal.SIGKILL)
        self.checker.stop()

    # ---- views

    def status(self, snode_pk=None, address=None):
        """The ledger as this snode sees it: the node, this snode's registration, and the
        stakes this wallet holds in any snode."""
        pids = self.pids()
        st = {
            "local": self.local(),
            "running": all(pids.values()),
            "pids": pids,
            "rpc": self.s["ledger_rpc"],
            "problem": None,
            "node": None,
            "params": None,
            "snode": None,
            "my_stakes": [],
            "payees": None,
        }
        if self.local() and not st["running"]:
            st["problem"] = self.problem() or ("partly running" if any(pids.values()) else None)
        try:
            res = self.rpc().call("status")
            sync = res["sync_info"]
            st["node"] = {
                "chain_id": res["node_info"]["network"],
                "height": int(sync["latest_block_height"]),
                "catching_up": sync["catching_up"],
                "validator": int(res["validator_info"]["voting_power"]) > 0,
            }
            st["params"] = self.rpc().query("/params")
            st["payees"] = self.rpc().query("/payees")
            if snode_pk:
                st["snode"] = self.rpc().query(f"/snode/{snode_pk}")
            if address:
                for sn in self.rpc().query("/snodes") or []:
                    for c in sn["contributions"]:
                        if c["address"] == address:
                            st["my_stakes"].append({"snode": sn["pubkey"], "amount": c["amount"],
                                                    "operator": sn["operator"] == address, "status": sn["status"]})
        except LedgerError as e:
            if st["running"] or not self.local():
                st["problem"] = str(e)
        return st

    def query(self, path):
        res = self.rpc().query(path)
        if res is None:
            raise LedgerError(f"nothing at {path}")
        return res

    # ---- transactions (built and signed by llarp-ledgerd)

    def _run(self, *args, wallet=False, timeout=600):
        env = dict(os.environ)
        cmd = [self.s["ledgerd"], *args, "-rpc", self.s["ledger_rpc"]]
        if wallet:
            try:
                url, login = self.wallet.endpoint()
            except WalletError as e:
                raise LedgerError(f"{e} (the snode's wallet signs and proves stakes)") from None
            if not self.wallet.is_open():
                raise LedgerError("open the wallet first: xmr-snodectl wallet open")
            cmd += ["-wallet-rpc", url]
            env["LEDGERD_WALLET_LOGIN"] = login  # not on the command line
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise LedgerError(f"llarp-ledgerd {args[0]} timed out") from None
        except OSError as e:
            raise LedgerError(f"can't run llarp-ledgerd: {e}") from None
        if out.returncode != 0:
            raise LedgerError(out.stderr.strip().removeprefix("llarp-ledgerd: "))
        return out.stdout.strip()

    def prepare(self, keyfile, operator, amount, fee="0", reserves=(), expiry_days=13):
        """Sign a registration with the snode key: Oxen's `prepare_registration`. Returns
        the one-line llarp-register:... string the operator's wallet submits."""
        args = ["prepare-registration", "-key", str(keyfile), "-operator", operator, "-operator-amount", str(amount),
                "-fee", str(fee), "-expiry", f"{int(float(expiry_days) * 24)}h"]
        for r in reserves:
            args += ["-reserve", r]
        line = self._run(*args)
        if not line.startswith(PREPARED_PREFIX):
            raise LedgerError(f"unexpected output from prepare-registration: {line[:60]}")
        write_private(PREPARED_FILE, line + "\n")
        return line

    def register(self, prepared=None, account=0):
        if prepared is None:
            try:
                prepared = PREPARED_FILE.read_text().strip()
            except OSError:
                raise LedgerError("no prepared registration: run `xmr-snodectl ledger prepare` first, or pass one") from None
        if not prepared.startswith(PREPARED_PREFIX) and not Path(prepared).exists():
            raise LedgerError("a prepared registration starts with llarp-register:")
        return self._run("register", "-prepared", prepared, "-account", str(account), wallet=True)

    def contribute(self, snode, amount, account=0):
        return self._run("contribute", "-snode", snode_pubkey(snode), "-address", self.wallet.address(),
                         "-amount", str(amount), "-account", str(account), wallet=True)

    def withdraw(self, snode):
        return self._run("withdraw", "-snode", snode_pubkey(snode), "-address", self.wallet.address(), wallet=True)

    def deregister(self, keyfile=None, snode=None):
        """With the snode key (this snode), or with the operator's wallet (any snode it runs)."""
        if keyfile:
            return self._run("deregister", "-key", str(keyfile))
        return self._run("deregister", "-snode", snode_pubkey(snode), "-address", self.wallet.address(), wallet=True)

    def stake_spent(self, key_image, txid):
        return self._run("stake-spent", "-key-image", key_image.strip().lower(), "-txid", txid.strip().lower())

    # ---- payouts (M7): pay this epoch's payees, then prove it on the ledger

    def pay(self, amount, snode=None, account=0, dry_run=False):
        """Pay each current payee (or one) `amount` XMR, divided by its split, in one
        Monero transaction per snode. Sent payments are remembered until proven."""
        args = ["pay", "-amount", str(amount), "-account", str(account)]
        if snode:
            args += ["-snode", snode_pubkey(snode)]
        if dry_run:
            args.append("-dry-run")
        out = [json.loads(line) for line in self._run(*args, wallet=True).splitlines() if line.startswith("{")]
        if not dry_run:
            pending = self.pending_payments()
            pending += [{**p, "proved": False} for p in out]
            write_json(PAYMENTS_FILE, pending)
        return out

    def pending_payments(self):
        return [p for p in (read_json(PAYMENTS_FILE, []) or []) if not p.get("proved")]

    def prove(self, snode, epoch, txid):
        return self._run("prove-payment", "-snode", snode_pubkey(snode), "-epoch", str(int(epoch)),
                         "-txid", txid.strip().lower(), wallet=True)

    # waiting for these is normal; anything else is reported and the payment dropped
    # only when the ledger can never accept it
    _WAIT = ("confirmations", "mempool")
    _FINAL = ("already claimed", "isn't open", "too old")

    def prove_pending(self):
        """Prove every remembered payment that's deep enough. Returns (payment, outcome)."""
        results, keep = [], []
        for p in self.pending_payments():
            try:
                outcome = self.prove(p["snode"], p["epoch"], p["txid"])
                p["proved"] = True
            except LedgerError as e:
                outcome = str(e)
                if any(w in outcome for w in self._FINAL):
                    p["proved"] = True  # nothing more to do; don't retry forever
                    outcome = "given up: " + outcome
                elif not any(w in outcome for w in self._WAIT):
                    p["error"] = outcome
            results.append((p, outcome))
            if not p["proved"]:
                keep.append(p)
        write_json(PAYMENTS_FILE, keep)
        return results

    def rewards(self, address):
        return self.query(f"/rewards/{address}")


def check_peers(peers):
    for peer in peers:
        if not re.fullmatch(r"[0-9a-f]{40}@[^:@\s]+:\d+", peer):
            raise LedgerError(f"a peer looks like <node id>@<host>:<port>, not {peer}")


def set_toml(text, section, key, value):
    """Replace `key = ...` in [section] (None: before the first section) of config.toml."""
    lines = text.splitlines()
    current = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1].strip()
            continue
        if current == section and stripped.split("=", 1)[0].strip() == key and "=" in stripped:
            lines[i] = f"{key} = {value}"
            return "\n".join(lines) + "\n"
    raise LedgerError(f"{key} not found in [{section or 'top level'}] of config.toml")
