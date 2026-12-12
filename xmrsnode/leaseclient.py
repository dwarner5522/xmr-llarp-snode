"""The client's side of access leases (milestone G2): a stratum relay between the miner
and a mining gateway that keeps a current lease while the miner hashes.

  miner (BRSMiner / ARM-xmr-miner)  --stratum-->  LeaseRelay  --stratum-->  gateway

The miner is unchanged: the relay passes its traffic through, and on the same
connection asks the gateway for one lease per period (method "lease"). Each lease is a
fresh random message, blinded before it leaves the client, so the gateway signs it
without seeing it and can't recognise it later. The gateway's key comes from the
ledger (/leases), never from the gateway itself, so a gateway can't hand each client its
own key to tell them apart.

G4 builds the desktop client around this. For tests:

  python3 -m xmrsnode.leaseclient --gateway 127.0.0.1:3340 --gateway-snode <pubkey> \\
      --ledger-rpc http://127.0.0.1:26657 --listen 127.0.0.1:3350 --out ./leases
  brsminer -a randomx -o 127.0.0.1:3350 -u x
"""

import argparse
import asyncio
import itertools
import json
import secrets
import sys
import time
from pathlib import Path

from . import blindrsa
from .ledger import CometRpc, LedgerError

ROUND = 2  # seconds between lease-loop checks


class LedgerView:
    """The gateway's lease key and the lease parameters, from the ledger, cached."""

    def __init__(self, rpc_url, gateway, ttl=30):
        self.rpc = CometRpc(rpc_url, timeout=10)
        self.gateway = gateway
        self.ttl = ttl
        self.cached, self.at = None, 0

    def get(self):
        if self.cached and time.time() - self.at < self.ttl:
            return self.cached
        q = self.rpc.query("/leases") or {}
        entry = next((s for s in q.get("snodes", []) if s["snode"] == self.gateway), None)
        if not entry:
            raise LedgerError("the gateway isn't an active snode on the ledger")
        if not entry.get("lease_key"):
            raise LedgerError("the gateway has no lease key on the ledger")
        self.cached = {"chain_id": q["chain_id"], "lease_seconds": int(q["lease_seconds"]), "n": int(entry["lease_key"], 16)}
        self.at = time.time()
        return self.cached


def lease_info(chain_id, expiry):
    return f"xmr-llarp/v1/{chain_id}/lease/{expiry}".encode()


class LeaseRelay:
    def __init__(self, upstream, gateway, view, out_dir, log=print):
        self.upstream = upstream  # (host, port)
        self.gateway = gateway
        self.view = view  # .get() -> {"chain_id", "lease_seconds", "n"}
        self.out = Path(out_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        self.log = log
        self.ids = itertools.count(1)
        self.leases = 0
        self.busy = False

    async def handle(self, reader, writer):
        if self.busy:  # one miner per relay: one stream of leases
            writer.close()
            return
        self.busy = True
        try:
            up_reader, up_writer = await asyncio.open_connection(*self.upstream, limit=64 * 1024)
        except OSError as e:
            self.log(f"can't reach the gateway: {e}")
            writer.close()
            self.busy = False
            return
        s = {"login_id": None, "session": None, "pending": None, "got_period": None, "retry_at": 0}
        tasks = [asyncio.ensure_future(t) for t in (
            self._miner_to_gateway(s, reader, up_writer),
            self._gateway_to_miner(s, up_reader, writer),
            self._lease_loop(s, up_writer))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            for w in (writer, up_writer):
                w.close()
            self.busy = False
            self.log("miner disconnected")

    async def _miner_to_gateway(self, s, reader, up_writer):
        while line := await reader.readline():
            try:
                msg = json.loads(line)
                if isinstance(msg, dict) and msg.get("method") == "login":
                    s["login_id"] = msg.get("id")
            except ValueError:
                pass
            up_writer.write(line)
            await up_writer.drain()

    async def _gateway_to_miner(self, s, up_reader, writer):
        while line := await up_reader.readline():
            try:
                msg = json.loads(line)
            except ValueError:
                msg = None
            if isinstance(msg, dict):
                if s["pending"] and msg.get("id") == s["pending"][0]:
                    self._lease_reply(s, msg)
                    continue  # the miner never sees lease traffic
                if msg.get("id") == s["login_id"] and isinstance(msg.get("result"), dict):
                    s["session"] = msg["result"].get("id")
            writer.write(line)
            await writer.drain()

    async def _lease_loop(self, s, up_writer):
        while True:
            await asyncio.sleep(ROUND)
            now = time.time()
            if not s["session"] or s["pending"] or now < s["retry_at"]:
                continue
            try:
                v = await asyncio.to_thread(self.view.get)
            except LedgerError as e:
                self.log(f"ledger: {e}")
                s["retry_at"] = now + 10
                continue
            period = v["lease_seconds"] // 2
            if s["got_period"] == int(now // period):
                continue
            expiry = (int(now // period) + 2) * period
            info = lease_info(v["chain_id"], expiry)
            msg = blindrsa.prepare(secrets.token_bytes(32))
            blinded, inv = blindrsa.blind(v["n"], msg, info)
            rid = f"lease-{next(self.ids)}"
            s["pending"] = (rid, msg, inv, expiry, info, v["n"], period)
            up_writer.write(json.dumps({"id": rid, "jsonrpc": "2.0", "method": "lease",
                                        "params": {"id": s["session"], "expiry": expiry, "blinded": blinded.hex()}}).encode() + b"\n")
            await up_writer.drain()

    def _lease_reply(self, s, msg):
        rid, m, inv, expiry, info, n, period = s["pending"]
        s["pending"] = None
        err = msg.get("error")
        if err:
            s["retry_at"] = time.time() + (0 if "expiry" in err else err.get("retry_after", 10))
            self.log(f"no lease yet: {err.get('message')}")
            return
        r = msg.get("result") or {}
        try:
            sig = blindrsa.finalize(n, m, info, bytes.fromhex(r["blind_sig"]), inv)
        except (KeyError, ValueError, blindrsa.BlindRsaError) as e:
            self.log(f"the gateway's signature is bad: {e}")
            s["retry_at"] = time.time() + 10
            return
        lease = {"gateway": self.gateway, "expiry": expiry, "msg": m.hex(), "sig": sig.hex()}
        s["got_period"] = expiry // period - 2
        self.leases += 1
        tmp = self.out / "lease.json.tmp"
        tmp.write_text(json.dumps(lease))
        tmp.replace(self.out / "lease.json")
        with open(self.out / "leases.jsonl", "a") as f:
            f.write(json.dumps({"got": int(time.time()), **lease}) + "\n")
        self.log(f"lease {self.leases}: valid until {time.strftime('%H:%M:%S', time.localtime(expiry))}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="stratum relay that keeps an access lease while the miner hashes")
    ap.add_argument("--gateway", required=True, help="the gateway's stratum host:port")
    ap.add_argument("--gateway-snode", required=True, help="the gateway snode's pubkey (hex)")
    ap.add_argument("--ledger-rpc", required=True, help="a ledger node's CometBFT RPC URL")
    ap.add_argument("--listen", default="127.0.0.1:3350", help="where the miner connects")
    ap.add_argument("--out", default="leases", help="directory for lease.json and leases.jsonl")
    a = ap.parse_args(argv)

    def log(m):
        print(time.strftime("%Y-%m-%d %H:%M:%S ") + m, flush=True)

    gh, gp = a.gateway.rsplit(":", 1)
    relay = LeaseRelay((gh, int(gp)), a.gateway_snode, LedgerView(a.ledger_rpc, a.gateway_snode), a.out, log)
    lh, lp = a.listen.rsplit(":", 1)

    async def run():
        server = await asyncio.start_server(relay.handle, lh, int(lp), limit=64 * 1024)
        log(f"lease relay on {a.listen} -> gateway {a.gateway}")
        async with server:
            await server.serve_forever()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
