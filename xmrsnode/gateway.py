"""The mining gateway (milestone G1, SNODE_WALLET_PLAN.md Section 5): clients mine Monero
through this snode, and the hashing pays this epoch's payees directly through P2Pool.

Two processes, run detached like the ledger's:
  p2pool    the patched P2Pool (p2pool/build.sh) on the snode's own monerod, with its
            stratum port on localhost only
  gateway   `python3 -m xmrsnode.gateway serve`: the stratum proxy clients connect to
            (stratum.py), the payout rotation, and status.json

The gateway reads /payees from the ledger, rotates P2Pool's mining wallet among the
payees' contributors by the split, and counts each client's verified pseudo-shares.
From G2 it also signs access leases for clients that keep up with the ledger's
min_hashrate (stratum.LeaseIssuer), with a lease key it publishes on the ledger
(lease_config, signed with the snode's identity key).

P2Pool needs a full monerod it can use without limits (RPC with get_miner_data and
submit_block, plus ZMQ's --zmq-pub feed), so a gateway snode runs its own node.
"""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from .daemon import check, is_local
from .ledger import CometRpc, LedgerError
from .passes import PassDesk, PassError
from .rpc import MoneroRpc
from .blindrsa import BlindRsaError, SigningKey, public_hex
from .settings import Settings, read_json, write_json
from .stratum import LeaseIssuer, PayoutRotation, StratumProxy, send_console_command
from .wallet import Wallet, WalletError

STOP_TIMEOUT = 20
SIDECHAINS = ("main", "mini", "nano")
PACKAGE_ROOT = Path(__file__).resolve().parent.parent


class GatewayError(Exception):
    pass


def split_hostport(text, default_host="127.0.0.1"):
    host, _, port = str(text).rpartition(":")
    return (host or default_host), int(port)


def snode_pubkey_of(keyfile):
    """The pubkey (hex) in an llarpd identity key file: raw or bencoded seed||pubkey."""
    data = Path(keyfile).read_bytes()
    if data.startswith(b"64:"):
        data = data[3:67]
    if len(data) != 64:
        raise GatewayError(f"unrecognised identity key file: {keyfile}")
    return data[32:].hex()


def lease_view(query, me, key_hex, settings):
    """The lease parameters from the ledger's /leases, and whether our key is published."""
    q = query("/leases") or {}
    mine = next((x for x in q.get("snodes", []) if x["snode"] == me), None)
    return {"chain_id": q.get("chain_id"),
            "min_hashrate": int(q.get("min_hashrate") or settings["min_hashrate"]),
            "lease_seconds": int(q.get("lease_seconds") or 120),
            "pseudo_share_seconds": int(q.get("pseudo_share_seconds") or settings["pseudo_share_seconds"]),
            "pass_price": int(q.get("pass_price") or 0),  # 0: a ledger from before passes
            "active": mine is not None,
            "published": bool(mine and key_hex and mine.get("lease_key") == key_hex)}


class Gateway:
    def __init__(self, settings, identity_key=None):
        self.s = settings
        self.identity_key = identity_key  # llarpd's identity.key: signs lease_config

    @property
    def home(self):
        return Path(self.s["gateway_home"]).expanduser()

    @property
    def state_file(self):
        return self.home / "state.json"

    @property
    def status_file(self):
        return self.home / "status.json"

    @property
    def api_dir(self):
        return self.home / "p2pool-api"

    @property
    def lease_key_file(self):
        return self.home / "lease_key.json"

    def lease_key(self, create=False):
        """The gateway's lease-signing key (made once, kept in gateway_home, mode 600)."""
        d = read_json(self.lease_key_file, None)
        if d:
            return SigningKey.from_json(d)
        if not create:
            return None
        key = SigningKey.generate()
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.lease_key_file.with_suffix(".tmp")
        tmp.touch(mode=0o600)
        tmp.write_text(json.dumps(key.to_json()))
        tmp.replace(self.lease_key_file)
        return key

    def publish_lease_key(self):
        """Put the lease key on the ledger if it isn't there. Returns a problem, or None."""
        if not self.identity_key or not Path(self.identity_key).is_file():
            return "no snode identity key yet (start the router once)"
        try:
            key = self.lease_key(create=True)
        except BlindRsaError as e:
            return str(e)
        me = snode_pubkey_of(self.identity_key)
        rpc = CometRpc(self.s["ledger_rpc"], timeout=10)
        try:
            v = lease_view(rpc.query, me, public_hex(key.n), self.s)
        except LedgerError as e:
            return f"can't read the ledger: {e}"
        if v["published"]:
            return None
        if not v["active"]:
            return "this snode isn't active on the ledger, so it can't issue leases yet"
        out = subprocess.run([self.s["ledgerd"], "lease-config", "-key", str(self.identity_key),
                              "-lease-key", public_hex(key.n), "-rpc", self.s["ledger_rpc"]],
                             capture_output=True, text=True, timeout=120)
        if out.returncode:
            return "publishing the lease key failed: " + out.stderr.strip().removeprefix("llarp-ledgerd: ")
        return None

    def ensure_lease_key(self, every=120):
        """While the gateway runs: publish the lease key again if it isn't on the ledger (a
        first try that failed, or the snode re-registered, which clears it). Checks at most
        every `every` seconds. Returns (problem, changed)."""
        state = read_json(self.state_file, {})
        now = time.time()
        if now - state.get("lease_checked", 0) < every:
            return state.get("lease_problem"), False
        problem = self.publish_lease_key()
        state = read_json(self.state_file, {})
        changed = problem != state.get("lease_problem")
        state["lease_problem"], state["lease_checked"] = problem, now
        write_json(self.state_file, state)
        return problem, changed

    def withdraw_lease_key(self):
        """Take the lease key off the ledger, so clients stop choosing this snode as their
        gateway while it isn't running one. Returns a problem, or None."""
        if not self.identity_key or not Path(self.identity_key).is_file():
            return None
        try:
            sn = CometRpc(self.s["ledger_rpc"], timeout=10).query("/snode/" + snode_pubkey_of(self.identity_key))
        except LedgerError as e:
            return f"can't read the ledger: {e}"
        if not sn or not sn.get("lease_key"):
            return None
        out = subprocess.run([self.s["ledgerd"], "lease-config", "-key", str(self.identity_key),
                              "-lease-key", "none", "-rpc", self.s["ledger_rpc"]],
                             capture_output=True, text=True, timeout=120)
        if out.returncode:
            return "withdrawing the lease key failed: " + out.stderr.strip().removeprefix("llarp-ledgerd: ")
        return None

    def _pid(self, key, marker):
        pid = read_json(self.state_file, {}).get(key)
        if not pid:
            return None
        try:
            os.kill(pid, 0)
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return None
        return pid if marker.encode() in cmdline else None

    def pids(self):
        return {"p2pool": self._pid("p2pool_pid", "p2pool"), "gateway": self._pid("gateway_pid", "xmrsnode.gateway")}

    # ---- checks

    def monerod(self):
        """(host, port) of P2Pool's monerod."""
        if self.s["gateway_monerod"]:
            return split_hostport(self.s["gateway_monerod"], self.s["daemon_host"])
        return self.s["daemon_host"], self.s.daemon_port()

    def remote_nodes(self):
        """gateway_remote_nodes: public nodes with RPC and a ZMQ feed (the VPS package), or []."""
        from .remotes import parse

        return [parse(e) for e in self.s["gateway_remote_nodes"] or []]

    def problems(self):
        """Why the gateway can't start, or []."""
        s, out = self.s, []
        if not os.access(s["p2pool"], os.X_OK):
            out.append(f"p2pool not found: {s['p2pool']} (build it with p2pool/build.sh)")
        side = s["gateway_sidechain"]
        if side not in SIDECHAINS and not Path(side).expanduser().is_file():
            out.append(f"gateway_sidechain must be one of {', '.join(SIDECHAINS)} or a sidechain config file")
        if s["gateway_remote_nodes"]:
            # remote nodes: P2Pool fails over between them; at least one must answer now
            # (under another name: importing it as `check` made `check` local to this whole
            # function, so the local-node branch below failed with UnboundLocalError)
            from .remotes import check as check_remote

            nodes = [n for n in self.remote_nodes() if n["zmq"]]
            if not nodes:
                return out + ["none of the remote nodes has a ZMQ feed (P2Pool needs host:rpc_port:zmq_port)"]
            if not any((c := check_remote(n, s["network"]))["ok"] and c["zmq"] for n in nodes):
                out.append("none of the remote nodes with a ZMQ feed is reachable and synced right now")
            return out
        host, port = self.monerod()
        if not is_local(host):
            out.append("P2Pool needs a Monero node on this machine or network (it can't use a remote public node)")
        rpc = MoneroRpc(host, port, login=s["daemon_login"], use_ssl=False, timeout=15)
        info, problems = check(rpc, s["network"], s.net["nettype"])
        out += [f"Monero node: {p}" for p in problems]
        if info and info["restricted"]:
            out.append("the Monero node's RPC is restricted; P2Pool needs the full RPC")
        try:
            socket.create_connection((host, int(s["gateway_zmq_port"])), timeout=3).close()
        except OSError:
            out.append(f"no ZMQ feed at {host}:{s['gateway_zmq_port']} "
                       f"(start monerod with --zmq-pub tcp://0.0.0.0:{s['gateway_zmq_port']})")
        return out

    def payees(self):
        try:
            res = CometRpc(self.s["ledger_rpc"], timeout=10).query("/payees")
        except LedgerError as e:
            raise GatewayError(f"can't read the payees from the ledger: {e}") from None
        return res or {"epoch": None, "payees": []}

    # ---- processes

    def start(self):
        pids = self.pids()
        if all(pids.values()):
            return
        problems = self.problems()
        if problems:
            raise GatewayError("; ".join(problems))
        p = self.payees()
        rotation = PayoutRotation()
        rotation.set_payees(p["epoch"], p["payees"])
        first = rotation.choose()
        if not first:
            raise GatewayError("the ledger has no payees this epoch, so there's no one for the mining to pay")
        self.home.mkdir(parents=True, exist_ok=True)
        state = read_json(self.state_file, {})
        # leases: the gateway runs without them (mining still pays the payees), but says why
        state["lease_problem"] = self.publish_lease_key()
        state["snode"] = snode_pubkey_of(self.identity_key) if self.identity_key and Path(self.identity_key).is_file() else None
        state["identity_key"] = str(self.identity_key) if state["snode"] else None  # signs pass claims
        write_json(self.state_file, state)
        if not pids["p2pool"]:
            (self.api_dir / "local").mkdir(parents=True, exist_ok=True)
            (self.api_dir / "local" / "console").unlink(missing_ok=True)
            proc = subprocess.Popen(self.p2pool_command(first), cwd=self.home, stdin=subprocess.DEVNULL,
                                    stdout=open(self.home / "p2pool.log", "ab"), stderr=subprocess.STDOUT,
                                    start_new_session=True)
            state.update(p2pool_pid=proc.pid, wallet=first, started=int(time.time()))
            write_json(self.state_file, state)
            if not self._wait_console(proc):
                raise GatewayError(f"p2pool didn't start; see {self.home / 'p2pool.log'}")
        if not pids["gateway"]:
            proc = subprocess.Popen([sys.executable, "-m", "xmrsnode.gateway", "serve"], cwd=PACKAGE_ROOT,
                                    stdin=subprocess.DEVNULL, stdout=open(self.home / "gateway.log", "ab"),
                                    stderr=subprocess.STDOUT, start_new_session=True)
            state = read_json(self.state_file, {})
            state["gateway_pid"] = proc.pid
            write_json(self.state_file, state)
            time.sleep(1)
            if proc.poll() is not None:
                raise GatewayError(f"the gateway service exited at start; see {self.home / 'gateway.log'}")

    def p2pool_command(self, wallet):
        s = self.s
        remotes = [n for n in self.remote_nodes() if n["zmq"]]
        if remotes:
            # each --host takes the --rpc-port/--zmq-port after it; P2Pool switches between
            # them when one stops answering (restricted RPC is enough for it)
            cmd = [s["p2pool"]]
            for n in remotes:
                cmd += ["--host", n["host"], "--rpc-port", str(n["rpc"]), "--zmq-port", str(n["zmq"])]
                if n["ssl"]:
                    cmd.append("--rpc-ssl")
        else:
            host, port = self.monerod()
            cmd = [s["p2pool"], "--host", host, "--rpc-port", str(port), "--zmq-port", str(s["gateway_zmq_port"])]
        cmd += ["--wallet", wallet,
               "--stratum", s["gateway_p2pool_stratum"], "--data-dir", str(self.home) + "/",
               "--data-api", str(self.api_dir), "--local-api", "--no-upnp", "--loglevel", "2"]
        if s["daemon_login"] and not remotes:
            cmd += ["--rpc-login", s["daemon_login"]]
        side = s["gateway_sidechain"]
        if side == "mini":
            cmd.append("--mini")
        elif side == "nano":
            cmd.append("--nano")
        elif side != "main":
            cmd += ["--sidechain-config", str(Path(side).expanduser())]
        if s["gateway_p2p"]:
            cmd += ["--p2p", s["gateway_p2p"]]
        if s["gateway_peers"]:
            cmd += ["--addpeers", s["gateway_peers"]]
        if s["gateway_light_mode"]:
            cmd.append("--light-mode")
        return cmd

    def _wait_console(self, proc, timeout=90):
        """P2Pool writes its console port and cookie once it's running."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.poll() is not None:
                return False
            if self.console():
                return True
            time.sleep(0.5)
        return False

    def console(self):
        c = read_json(self.api_dir / "local" / "console", None)
        return c if c and c.get("tcp_port") and c.get("cookie") is not None else None

    def stop(self, timeout=STOP_TIMEOUT):
        for key in ("gateway", "p2pool"):  # the proxy first, so clients see it go cleanly
            pid = self.pids()[key]
            if not pid:
                continue
            os.kill(pid, signal.SIGTERM)
            deadline = time.time() + timeout
            while time.time() < deadline and self.pids()[key]:
                time.sleep(0.3)
            if self.pids()[key]:
                os.kill(pid, signal.SIGKILL)

    def status(self):
        pids = self.pids()
        st = read_json(self.status_file, {}) if pids["gateway"] else {}
        state = read_json(self.state_file, {})
        return {"running": all(pids.values()), "pids": pids, "listen": self.s["gateway_listen"],
                "snode": state.get("snode"), "lease_problem": state.get("lease_problem"),
                "difficulty": pseudo_difficulty(self.s), "min_hashrate": self.s["min_hashrate"],
                "p2pool": read_json(self.api_dir / "local" / "stratum", None) if pids["p2pool"] else None,
                **st}


def pseudo_difficulty(s):
    """A client at min_hashrate finds one pseudo-share about every pseudo_share_seconds."""
    return max(1000, int(s["min_hashrate"]) * int(s["pseudo_share_seconds"]))


# ---------------------------------------------------------------- the gateway service


class GatewayService:
    def __init__(self, settings):
        self.s = settings
        self.g = Gateway(settings)
        state = read_json(self.g.state_file, {})
        self.wallet = state.get("wallet")
        self.rotation = PayoutRotation()
        self.snode = state.get("snode")
        key = self.g.lease_key()
        self.key_hex = public_hex(key.n) if key else None
        self.leases = None  # lease_view(), refreshed with the payees
        self._refresh_leases()
        difficulty = pseudo_difficulty(self.leases or settings)
        host, port = split_hostport(settings["gateway_p2pool_stratum"])
        issuer = LeaseIssuer(key, self.snode, lambda: self.leases, log=self.log) if key and self.snode else None
        self.proxy = StratumProxy(host, port, difficulty, self.rotation, lambda: self.wallet, log=self.log, issuer=issuer,
                                  passes=self._pass_desk(state.get("identity_key")) if issuer else None)
        self.payee_error = None
        self.switches = 0
        self.started = time.time()

    def _pass_desk(self, identity_key):
        """Session passes: payments are checked with the ledger's proof-checking wallet
        service, and claimed on the ledger with the snode's key."""
        if not identity_key:
            return None
        checker = Wallet(self.s, role="checker")
        rpc = CometRpc(self.s["ledger_rpc"], timeout=10)

        def check_proof(txid, address, message, proof):
            try:
                return checker.call("check_tx_proof", txid=txid, address=address, message=message, signature=proof)
            except WalletError as e:
                self.log(f"checking a pass payment: {e}")
                raise PassError("the gateway can't check the payment yet", retry_after=10) from None

        def snodes():
            try:
                return rpc.query("/snodes")
            except LedgerError:
                raise PassError("the gateway can't reach the ledger right now", retry_after=10) from None

        def claim(txid, session):
            try:
                have = rpc.query("/pass/" + txid)
                if have is None:
                    out = subprocess.run([self.s["ledgerd"], "pass-claim", "-key", identity_key, "-txid", txid,
                                          "-session", session, "-rpc", self.s["ledger_rpc"]],
                                         capture_output=True, text=True, timeout=120)
                    have = rpc.query("/pass/" + txid)
            except (LedgerError, OSError, subprocess.TimeoutExpired) as e:
                self.log(f"claiming a pass: {e}")
                raise PassError("the gateway can't reach the ledger right now", retry_after=10) from None
            if have is None:
                self.log(f"claiming a pass: {(out.stderr or out.stdout).strip()}")
                raise PassError("the ledger hasn't recorded the pass yet", retry_after=10)
            if have != {**have, "session": session, "gateway": self.snode}:
                raise PassError("that payment was already used for another session")

        return PassDesk(self.g.home / "passes.json", self.snode, lambda: self.leases, snodes, check_proof, claim, log=self.log)

    async def pass_loop(self):
        while self.proxy.passes:
            await self.proxy.passes.tick()
            await asyncio.sleep(5)

    def log(self, msg):
        print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)

    def _refresh_leases(self):
        if not self.snode:
            return
        try:
            v = lease_view(CometRpc(self.s["ledger_rpc"], timeout=10).query, self.snode, self.key_hex, self.s)
        except LedgerError as e:
            self.log(f"can't read the lease parameters: {e}")
            return
        if self.leases is not None and v["published"] != self.leases.get("published"):
            self.log("lease key " + ("is on the ledger: issuing leases" if v["published"] else "is no longer on the ledger: no leases"))
        self.leases = v

    async def switch_wallet(self, address):
        c = self.g.console()
        if not c:
            raise GatewayError("p2pool's console port isn't known yet")
        await send_console_command(c["tcp_port"], c["cookie"], f"wallet {address}")
        self.wallet = address
        self.switches += 1
        state = read_json(self.g.state_file, {})
        state["wallet"] = address
        write_json(self.g.state_file, state)

    async def rotate_loop(self):
        while True:
            try:
                p = await asyncio.to_thread(self.g.payees)
                if self.rotation.set_payees(p["epoch"], p["payees"]):
                    self.log(f"epoch {p['epoch']}: {len(p['payees'])} payee(s), {len(self.rotation.weights)} address(es)")
                self.payee_error = None
            except GatewayError as e:
                self.payee_error = str(e)
            await asyncio.to_thread(self._refresh_leases)
            self.proxy.refuse = None if self.rotation.weights else (self.payee_error or "no payees on the ledger this epoch")
            want = self.rotation.choose()
            if want and want != self.wallet:
                try:
                    await self.switch_wallet(want)
                except (OSError, GatewayError, asyncio.TimeoutError) as e:
                    self.log(f"couldn't switch p2pool's wallet: {e}")
            await asyncio.sleep(int(self.s["gateway_rotate_seconds"]))

    async def status_loop(self):
        while True:
            write_json(self.g.status_file, {
                "updated": int(time.time()),
                "since": int(self.started),
                "epoch": self.rotation.epoch,
                "wallet": self.wallet,
                "switches": self.switches,
                "payouts": self.rotation.summary(),
                "accepted": self.proxy.accepted_total,
                "refusing": self.proxy.refuse,
                "clients": self.proxy.status(int((self.leases or self.s)["min_hashrate"])),
                "leases": {"issuing": bool(self.proxy.issuer and self.leases and self.leases["published"]),
                           "issued": self.proxy.issuer.issued if self.proxy.issuer else 0,
                           "lease_seconds": (self.leases or {}).get("lease_seconds")},
                "passes": self.proxy.passes.status() if self.proxy.passes else None,
            })
            await asyncio.sleep(5)

    async def run(self):
        host, port = split_hostport(self.s["gateway_listen"])
        server = await asyncio.start_server(self.proxy.handle, host, port, limit=64 * 1024)
        self.log(f"stratum proxy on {host}:{port}, pseudo-share difficulty {self.proxy.difficulty}, "
                 f"p2pool stratum {self.s['gateway_p2pool_stratum']}")
        loop = asyncio.get_running_loop()
        stop = loop.create_future()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: stop.done() or stop.set_result(None))
        tasks = [asyncio.ensure_future(self.rotate_loop()), asyncio.ensure_future(self.status_loop()),
                 asyncio.ensure_future(self.pass_loop())]
        await stop
        server.close()
        for t in tasks:
            t.cancel()
        self.g.status_file.unlink(missing_ok=True)
        self.log("stopped")


def main(argv):
    if argv[1:] != ["serve"]:
        print("usage: python3 -m xmrsnode.gateway serve  (normally started by xmr-snodectl gateway start)", file=sys.stderr)
        return 2
    asyncio.run(GatewayService(Settings()).run())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
