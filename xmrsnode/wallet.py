"""The wallet: the official monero-wallet-rpc, run detached like llarpd, listening on
localhost only and talking to the existing Monero node.

It runs in wallet-dir mode, so wallets are created, restored and opened over RPC. Each start
gets a fresh random RPC login, kept with the pid in the 0600 state file, so the GUI and the
CLI can drive a wallet service the other one started.

Two roles use this class:
  wallet   the snode's own wallet (payouts, staking)
  checker  a second, separate service with an empty throwaway wallet, used only by the
           ledger to check other people's reserve proofs and signatures. It can't share
           the snode's service: monero-wallet-rpc has one wallet open at a time.
"""

import os
import secrets
import signal
import subprocess
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .daemon import trusted
from .rpc import MoneroRpc, RpcError
from .settings import CONFIG_DIR, STATE_FILE, read_json, write_json, write_private

SECRETS_DIR = CONFIG_DIR / "secrets"
START_TIMEOUT = 60  # seconds for monero-wallet-rpc to start answering
STOP_TIMEOUT = 30  # it saves the open wallet on the way out
ATOMIC = Decimal(10) ** 12  # piconero per XMR


class WalletError(Exception):
    pass


# ---------------------------------------------------------------- amounts


def to_atomic(xmr):
    """'1.5' -> 1500000000000. Refuses more than 12 decimals instead of rounding."""
    try:
        d = Decimal(str(xmr).strip())
    except InvalidOperation:
        raise WalletError(f"not an amount: {xmr}") from None
    if not d.is_finite() or d <= 0:
        raise WalletError(f"amount must be more than 0: {xmr}")
    atomic = d * ATOMIC
    if atomic != atomic.to_integral_value():
        raise WalletError(f"Monero amounts have at most 12 decimals: {xmr}")
    if atomic >= 1 << 64:  # amounts are 64-bit piconero
        raise WalletError(f"amount too large: {xmr}")
    return int(atomic)


def to_xmr(atomic):
    """1500000000000 -> '1.500000000000'."""
    return f"{Decimal(int(atomic)) / ATOMIC:.12f}"


# ---------------------------------------------------------------- service


class Wallet:
    def __init__(self, settings, role="wallet"):
        if role not in ("wallet", "checker"):
            raise ValueError(role)
        self.s = settings
        self.role = role
        self._rpc = None  # (port, login, MoneroRpc): one kept-alive connection per service run

    # ---- paths and state

    @property
    def config_file(self):
        return CONFIG_DIR / f"{self.role}-rpc.conf"

    @property
    def log_file(self):
        return CONFIG_DIR / f"{self.role}-rpc.log"

    def name(self):
        return self.s["wallet_name"] if self.role == "wallet" else "checker"

    def wallet_dir(self):
        if self.role == "wallet":
            return self.s.wallet_dir()
        return CONFIG_DIR / "checker" / self.s["network"]

    def port(self):
        if self.role == "wallet":
            return self.s["wallet_port"] or self.s.net["wallet_port"]
        return self.s["checker_port"] or self.s.net["checker_port"]

    def keys_file(self):
        return self.wallet_dir() / f"{self.name()}.keys"

    def exists(self):
        return self.keys_file().exists()

    def password_file(self):
        return SECRETS_DIR / f"{self.s['network']}-{self.name()}.password"

    def saved_password(self):
        try:
            return self.password_file().read_text()
        except OSError:
            return None

    def _state(self):
        return read_json(STATE_FILE, {}).get(f"{self.role}_rpc") or {}

    def _set_state(self, value):
        state = read_json(STATE_FILE, {})
        if value is None:
            state.pop(f"{self.role}_rpc", None)
        else:
            state[f"{self.role}_rpc"] = value
        write_json(STATE_FILE, state)

    def endpoint(self):
        """(url, login) of the running service, for llarp-ledgerd."""
        st = self._state()
        if not st or not self.pid():
            raise WalletError(f"the {self.role} service isn't running")
        return f"http://127.0.0.1:{st['port']}", st["login"]

    def rpc(self, timeout=60):
        st = self._state()
        if not st or not self.pid():
            raise WalletError("the wallet service isn't running (start it first)")
        key = (st["port"], st["login"])
        if self._rpc is None or self._rpc[:2] != key:
            self._rpc = (*key, MoneroRpc("127.0.0.1", st["port"], login=st["login"], timeout=timeout))
        rpc = self._rpc[2]
        rpc.timeout = timeout
        if rpc._conn is not None:
            rpc._conn.timeout = timeout
            if rpc._conn.sock is not None:
                rpc._conn.sock.settimeout(timeout)
        return rpc

    def call(self, method, timeout=60, **params):
        try:
            return self.rpc(timeout).call(method, **params)
        except RpcError as e:
            raise WalletError(str(e)) from None

    # ---- binary

    def version(self):
        try:
            out = subprocess.run([self.s["wallet_rpc"], "--version"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise WalletError(f"can't run {self.s['wallet_rpc']}: {e}") from None
        return out.stdout.strip().splitlines()[-1] if out.stdout.strip() else ""

    def problem(self):
        """Why the wallet service can't be started, or None."""
        binary = self.s["wallet_rpc"]
        if not os.access(binary, os.X_OK):
            return f"monero-wallet-rpc not found: {binary} (set it with: config wallet_rpc <path>)"
        if "Monero" not in self.version():
            return f"{binary} doesn't look like monero-wallet-rpc"
        return None

    # ---- config and process

    def write_config(self, port, login):
        """monero-wallet-rpc's config. Regenerated on every start; holds the RPC login."""
        s = self.s
        lines = [
            "# written by xmr-llarp-snode; regenerated on every start",
            f"daemon-address={s.daemon_address()}",
            f"wallet-dir={self.wallet_dir()}",
            "rpc-bind-ip=127.0.0.1",
            f"rpc-bind-port={port}",
            f"rpc-login={login}",
            f"log-file={self.log_file}",
            "log-level=0",
            "max-log-file-size=10000000",
            "max-log-files=3",
            "non-interactive=1",
            "trusted-daemon=1" if trusted(s) else "untrusted-daemon=1",
        ]
        if s.net["flag"]:
            lines.append(f"{s.net['flag'].lstrip('-')}=1")
        if s.net["nettype"] == "fakechain":
            # regtest starts at the newest hard fork from block 1, which the wallet
            # otherwise refuses as a mismatched daemon
            lines.append("allow-mismatched-daemon-version=1")
        if s["daemon_login"]:
            lines.append(f"daemon-login={s['daemon_login']}")
        if s["daemon_ssl"]:
            lines += ["daemon-ssl=enabled", "daemon-ssl-allow-any-cert=1"]
        if s["daemon_proxy"]:
            lines.append(f"proxy={s['daemon_proxy']}")
        write_private(self.config_file, "\n".join(lines) + "\n")
        return self.config_file

    def pid(self):
        pid = self._state().get("pid")
        if not pid:
            return None
        try:
            os.kill(pid, 0)
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return None
        return pid if b"monero-wallet-rpc" in cmdline else None  # the pid was reused

    def start(self, timeout=START_TIMEOUT):
        """Start the wallet service, and open the wallet when its password was saved."""
        if self.pid():
            return self.pid()
        problem = self.problem()
        if problem:
            raise WalletError(problem)
        self.wallet_dir().mkdir(parents=True, exist_ok=True)
        os.chmod(self.wallet_dir(), 0o700)
        port = self.port()
        login = f"snode:{secrets.token_urlsafe(24)}"
        config = self.write_config(port, login)
        proc = subprocess.Popen(
            [self.s["wallet_rpc"], f"--config-file={config}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=open(CONFIG_DIR / f"{self.role}-rpc.stderr", "ab"),
            start_new_session=True,  # keeps running when the GUI closes or SSH drops
        )
        self._set_state({"pid": proc.pid, "port": port, "login": login, "network": self.s["network"]})
        rpc = MoneroRpc("127.0.0.1", port, login=login, timeout=5)
        deadline = time.time() + timeout
        while True:
            try:
                rpc.call("get_version")
                break
            except RpcError:
                if proc.poll() is not None:
                    self._set_state(None)
                    raise WalletError(f"monero-wallet-rpc exited ({proc.returncode}); see {self.log_file}") from None
                if time.time() > deadline:
                    raise WalletError(f"monero-wallet-rpc didn't answer within {timeout}s; see {self.log_file}") from None
                time.sleep(0.5)
        if self.role == "checker":
            # holds no funds and checks only public proofs: no password
            if not self.exists():
                self.call("create_wallet", filename=self.name(), password="", language="English")
            else:
                self.call("open_wallet", filename=self.name(), password="")
            return proc.pid
        password = self.saved_password()
        if password is not None and self.exists():
            self.open(password)
        return proc.pid

    def stop(self, timeout=STOP_TIMEOUT):
        pid = self.pid()
        if not pid:
            self._set_state(None)
            return
        try:
            self.call("stop_wallet", timeout=10)  # saves the open wallet, then exits
        except WalletError:
            os.kill(pid, signal.SIGTERM)
        deadline = time.time() + timeout
        while time.time() < deadline and self.pid():
            time.sleep(0.5)
        if self.pid():
            os.kill(pid, signal.SIGKILL)
        self._set_state(None)

    # ---- wallet files

    def _remember(self, password, remember):
        if remember:
            SECRETS_DIR.mkdir(parents=True, exist_ok=True)
            os.chmod(SECRETS_DIR, 0o700)
            write_private(self.password_file(), password)
        elif remember is False:
            self.password_file().unlink(missing_ok=True)

    def create(self, password, remember=None):
        if self.exists():
            raise WalletError(f"a wallet named {self.name()} already exists on {self.s['network']}")
        self.call("create_wallet", filename=self.name(), password=password, language="English")
        self._remember(password, remember)

    def restore(self, seed, password, restore_height=0, remember=None):
        if self.exists():
            raise WalletError(f"a wallet named {self.name()} already exists on {self.s['network']}")
        words = " ".join(seed.split())
        if len(words.split()) not in (13, 25):
            raise WalletError("a Monero seed has 25 words (or 13 for an old MyMonero seed)")
        res = self.call(
            "restore_deterministic_wallet",
            timeout=600,
            filename=self.name(),
            seed=words,
            password=password,
            restore_height=int(restore_height),
            language="English",
            autosave_current=True,
        )
        self._remember(password, remember)
        return res

    def open(self, password, remember=None):
        if not self.exists():
            raise WalletError(f"no wallet named {self.name()} on {self.s['network']} (create or restore one)")
        self.call("open_wallet", filename=self.name(), password=password)
        self._remember(password, remember)

    def close(self):
        self.call("close_wallet")

    def is_open(self):
        try:
            self.call("get_address", timeout=10, account_index=0)
            return True
        except WalletError:
            return False

    # ---- views

    def address(self):
        """The primary address: the snode's payout address."""
        return self.call("get_address", account_index=0)["address"]

    def new_address(self, label=""):
        """A new subaddress in account 0, so each payer can get its own."""
        return self.call("create_address", account_index=0, label=label)

    def addresses(self):
        return self.call("get_address", account_index=0).get("addresses", [])

    def balance(self):
        b = self.call("get_balance", account_index=0)
        return {
            "balance": b.get("balance", 0),
            "unlocked": b.get("unlocked_balance", 0),
            "blocks_to_unlock": b.get("blocks_to_unlock", 0),
        }

    def height(self):
        return self.call("get_height")["height"]

    def sync(self):
        """Scan for new blocks now instead of waiting for the next auto-refresh."""
        return self.call("refresh", timeout=3600)

    def transfers(self, limit=50):
        res = self.call("get_transfers", **{k: True for k in ("in", "out", "pending", "failed", "pool")})
        txs = [tx for kind in ("pool", "pending", "failed", "in", "out") for tx in res.get(kind, [])]
        txs.sort(key=lambda t: (t.get("height") or 1 << 62, t.get("timestamp", 0)), reverse=True)
        return txs[:limit]

    def seed(self):
        return self.call("query_key", key_type="mnemonic")["key"]

    def validate(self, address):
        res = self.call("validate_address", address=address.strip(), any_net_type=True)
        if not res.get("valid"):
            raise WalletError("not a valid Monero address")
        if res.get("nettype") != self.s.net["address_net"]:
            raise WalletError(f"that is a {res.get('nettype')} address; this wallet is on {self.s['network']}")
        return res

    def prepare_send(self, address, xmr):
        """Build and sign a transfer without broadcasting it, so the fee can be confirmed."""
        self.validate(address)
        amount = to_atomic(xmr)
        res = self.call(
            "transfer",
            timeout=300,
            destinations=[{"amount": amount, "address": address.strip()}],
            priority=0,
            do_not_relay=True,
            get_tx_metadata=True,
        )
        return {
            "address": address.strip(),
            "amount": res["amount"],
            "fee": res["fee"],
            "tx_hash": res["tx_hash"],
            "metadata": res["tx_metadata"],
        }

    def relay(self, prepared):
        return self.call("relay_tx", hex=prepared["metadata"])["tx_hash"]

    def status(self):
        st = {
            "running": self.pid() is not None,
            "pid": self.pid(),
            "problem": None,
            "network": self.s["network"],
            "name": self.name(),
            "exists": self.exists(),
            "open": False,
            "address": None,
            "height": None,
            "balance": None,
        }
        if not st["running"]:
            st["problem"] = self.problem()
            return st
        if self._state().get("network") != self.s["network"]:
            st["problem"] = "the wallet service was started for another network; restart it"
            return st
        try:
            st["address"] = self.address()
            st["open"] = True
            st["height"] = self.height()
            st["balance"] = self.balance()
        except WalletError as e:
            if st["open"]:
                st["problem"] = str(e)
        return st
