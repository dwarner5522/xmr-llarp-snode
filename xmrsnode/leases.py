"""The snode's lease service (milestone G2), run detached: `llarp-ledgerd leases-serve`.

It checks the access leases clients present at this snode (local API, for the patched
llarpd in G3) and shares lease claims with the other snodes by gossip, so a lease used
at two entry points is refused at the second. Its gossip address is published on the
ledger (lease_config) so the others can reach it.
"""

import json
import os
import re
import signal
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .gateway import snode_pubkey_of
from .ledger import CometRpc, LedgerError
from .settings import read_json, write_json

STOP_TIMEOUT = 10


class LeaseError(Exception):
    pass


class LeaseService:
    def __init__(self, settings, identity_key=None):
        self.s = settings
        self.identity_key = identity_key

    @property
    def home(self):
        return Path(self.s["leases_home"]).expanduser()

    @property
    def state_file(self):
        return self.home / "state.json"

    def pid(self):
        pid = read_json(self.state_file, {}).get("pid")
        if not pid:
            return None
        try:
            os.kill(pid, 0)
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return None
        return pid if b"leases-serve" in cmd else None

    def _key(self):
        if not self.identity_key or not Path(self.identity_key).is_file():
            raise LeaseError("no snode identity key yet (start the router once)")
        return str(self.identity_key)

    def start(self):
        if self.pid():
            return
        key = self._key()
        self.home.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([self.s["ledgerd"], "leases-serve", "-key", key, "-rpc", self.s["ledger_rpc"],
                                 "-listen", self.s["leases_listen"], "-gossip-listen", self.s["leases_gossip_listen"]],
                                stdin=subprocess.DEVNULL, stdout=open(self.home / "leases.log", "ab"),
                                stderr=subprocess.STDOUT, start_new_session=True)
        write_json(self.state_file, {"pid": proc.pid, "started": int(time.time())})
        time.sleep(1)
        if proc.poll() is not None:
            raise LeaseError(f"the lease service exited at start; see {self.home / 'leases.log'}")
        problem = self.publish_gossip()
        st = read_json(self.state_file, {})
        st["problem"] = problem
        write_json(self.state_file, st)

    def publish_gossip(self):
        """Put leases_public on the ledger if it isn't there. Returns a problem, or None."""
        public = self.s["leases_public"]
        if not public:
            return "leases_public isn't set, so other snodes can't send this one lease claims"
        me = snode_pubkey_of(self._key())
        try:
            sn = CometRpc(self.s["ledger_rpc"], timeout=10).query("/snode/" + me)
        except LedgerError as e:
            return f"can't read the ledger: {e}"
        if not sn:
            return "this snode isn't on the ledger yet"
        if sn.get("gossip") == public:
            return None
        out = subprocess.run([self.s["ledgerd"], "lease-config", "-key", self._key(), "-gossip", public,
                              "-rpc", self.s["ledger_rpc"]], capture_output=True, text=True, timeout=120)
        if out.returncode:
            return "publishing the gossip address failed: " + out.stderr.strip().removeprefix("llarp-ledgerd: ")
        return None

    def stop(self, timeout=STOP_TIMEOUT):
        pid = self.pid()
        if not pid:
            return
        os.kill(pid, signal.SIGTERM)
        deadline = time.time() + timeout
        while time.time() < deadline and self.pid():
            time.sleep(0.2)
        if self.pid():
            os.kill(pid, signal.SIGKILL)

    # ---- lease-exempt clients: SNApp servers this operator lets in without a lease

    @property
    def exempt_file(self):
        return self.home / "exempt.txt"  # llarpd's [router] lease-exempt re-reads it

    def exempt(self):
        """{client's identity pubkey (hex): the operator's note}"""
        try:
            lines = self.exempt_file.read_text().splitlines()
        except FileNotFoundError:
            return {}
        out = {}
        for line in lines:
            pubkey, _, note = line.strip().partition(" ")
            pubkey = pubkey.lower()
            if re.fullmatch(r"[0-9a-f]{64}", pubkey):
                out[pubkey] = note.strip()
        return out

    def set_exempt(self, pubkey, on, note=""):
        """Give a client full access through this snode without a lease, or stop that."""
        pubkey = str(pubkey or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", pubkey):
            raise LeaseError("give the server's ID: 64 hex characters, from `xmr-snapp id`")
        clients = self.exempt()
        if on:
            clients[pubkey] = " ".join(str(note or "").split())[:80]
        elif clients.pop(pubkey, None) is None:
            raise LeaseError("that ID isn't on the list")
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.exempt_file.with_suffix(".tmp")
        tmp.write_text("".join(f"{k} {v}".rstrip() + "\n" for k, v in clients.items()))
        tmp.replace(self.exempt_file)
        return clients

    def _http(self, method, path, body=None):
        req = urllib.request.Request(f"http://{self.s['leases_listen']}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())
        except (OSError, urllib.error.URLError, ValueError) as e:
            raise LeaseError(f"the lease service isn't answering: {e}") from None

    def status(self):
        st = {"running": bool(self.pid()), "listen": self.s["leases_listen"], "gossip": self.s["leases_public"] or None,
              "problem": read_json(self.state_file, {}).get("problem")}
        if st["running"]:
            try:
                st.update(self._http("GET", "/status"))
            except LeaseError as e:
                st["problem"] = str(e)
        return st

    def check(self, lease):
        """What this snode decides about a lease (as the router will in G3)."""
        return self._http("POST", "/check", {"lease": lease})
