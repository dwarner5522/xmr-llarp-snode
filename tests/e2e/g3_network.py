#!/usr/bin/env python3
"""G3 end to end: access leases enforced by patched llarpd on a private network.

Everything runs inside a new user + network namespace (unshare -Urn), so no root is
needed and nothing touches the real network:

  6 patched relays (llarpd -r) on a dummy interface, 10.99.0.1-6, each with a lease
      service (llarp-ledgerd leases-serve); relay 2 is a mining gateway, relay 3 hosts a
      plain service, relay 4 is the client's edge
  a stand-in for the ledger's RPC that answers /leases (the real ledger is G2's test)
  the gateway's stratum proxy with its LeaseIssuer, in front of a fake P2Pool
  a patched client (llarpd, tun) with lease-edge = relay 4 and lease-file = lease.json
  the lease relay (xmrsnode.leaseclient) and a simulated miner, through the client's tun
      to the gateway's .snode address
  a stock client (no lease settings), to show what an unpatched client gets

It checks the milestone's "done when": without hashing the client reaches only the
gateway; while hashing it reaches the other snode too, over a 3-hop path; after it stops,
its paths are refused within one lease period.

  python3 tests/e2e/g3_network.py [--llarpd PATH] [--keep]
"""

import argparse
import asyncio
import base64
import http.server
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from xmrsnode import blindrsa, leaseclient, llarp_core  # noqa: E402
from xmrsnode.stratum import LeaseIssuer, PayoutRotation, StratumProxy  # noqa: E402

CHAIN = "g3test"
LEASE_SECONDS = 40  # a lease lasts 40 s, one is issued every 20 s
PSS = 2  # pseudo-share seconds at the minimum rate
MIN_HASHRATE = 100
NRELAYS = 6
GW, SVC, EDGE = 2, 3, 4
RPC_PORT = 26657
EXEMPT = False  # give each relay a lease-exempt list, r<i>/exempt.txt (xmr-llarp-snapp's test)
CONTACTS = False  # relays start as strangers: only the ledger node's contacts introduce them


def ip(i):
    return f"10.99.0.{i}"


def tun_ip(i):
    return f"10.{100 + i}.0.1"


def log(m):
    print(time.strftime("%H:%M:%S ") + m, flush=True)


# ---------------------------------------------------------------- processes


class Procs:
    def __init__(self, work):
        self.work = work
        self.procs = []

    def start(self, name, args, cwd=None):
        out = open(self.work / f"{name}.log", "ab")
        p = subprocess.Popen(args, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=cwd)
        self.procs.append((name, p))
        return p

    def stop(self, p):
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()

    def stop_all(self):
        for _, p in reversed(self.procs):
            self.stop(p)


def sh(*args):
    subprocess.run(args, check=True)


def relay_ini(work, i):
    d = work / f"r{i}"
    return f"""[router]
netid={CHAIN}
data-dir={d}
block-bogons=false
min-connections=6
max-connections=60
ledger-whitelist={work}/whitelist.txt
lease-service=127.0.0.1:{3360 + i}
{f'lease-exempt={d}/exempt.txt' if EXEMPT else ''}
{f'ledger-contacts={work}/contacts.signed' if CONTACTS else ''}
[network]
type=tun
ifname=rtun{i}
ifaddr={tun_ip(i)}/16
[dns]
bind=127.0.0.1:{15350 + i}
[bind]
inbound={ip(i)}:1090
[bootstrap]
{"seed-node=true" if i == 1 or CONTACTS else f"add-node={work}/r1/self.signed"}
[logging]
level=info
"""


def client_ini(work, name, n, extra):
    d = work / name
    return f"""[router]
netid={CHAIN}
data-dir={d}
block-bogons=false
[network]
type=tun
ifname={name}
ifaddr=10.{240 + n}.0.1/16
hops=3
{extra}
[dns]
bind=127.0.0.1:{5390 + n}
[bootstrap]
add-node={work}/r1/self.signed
[logging]
level=info
"""


# ---------------------------------------------------------------- the ledger's /leases


def serve_ledger(view, snodes=(), contacts=None):
    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            path = req.get("params", {}).get("path")
            answers = {"/leases": view, "/snodes": snodes} | ({"/contacts": contacts()} if contacts else {})
            if path in answers:
                resp = {"code": 0, "value": base64.b64encode(json.dumps(answers[path]).encode()).decode()}
            else:
                resp = {"code": 1, "log": f"no {path} here"}
            body = json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": {"response": resp}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", RPC_PORT), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ---------------------------------------------------------------- probes


def resolve(dns_port, name, timeout=120, must=True):
    end = time.time() + timeout
    while time.time() < end:
        out = subprocess.run(["dig", "+short", "+time=2", "+tries=1", "-p", str(dns_port), "@127.0.0.1", name, "A"],
                             capture_output=True, text=True).stdout.split()
        if out and re.fullmatch(r"[\d.]+", out[-1]):
            return out[-1]
        time.sleep(2)
    if must:
        raise RuntimeError(f"can't resolve {name}")
    return None


async def probe(host, port, send, expect, timeout=8):
    """Open a TCP connection, send a line, and wait for a reply containing expect."""
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    try:
        w.write(send)
        await w.drain()
        line = await asyncio.wait_for(r.readline(), timeout)
        return expect in line
    except (OSError, asyncio.TimeoutError):
        return False
    finally:
        w.close()


def login_line():
    return json.dumps({"id": 1, "method": "login", "params": {"login": "x", "pass": "x"}}).encode() + b"\n"


async def gw_ok(host):
    return await probe(host, 3340, login_line(), b'"status": "OK"')


async def svc_ok(host):
    return await probe(host, 8080, b"hello\n", b"svc-3")


async def until(fn, timeout, every=2):
    end = time.time() + timeout
    while time.time() < end:
        if await fn():
            return True
        await asyncio.sleep(every)
    return False


async def never(fn, seconds, every=3):
    end = time.time() + seconds
    while time.time() < end:
        if await fn():
            return False
        await asyncio.sleep(every)
    return True


def count(work, name, pattern):
    try:
        return len(re.findall(pattern, (work / f"{name}.log").read_text(errors="replace")))
    except OSError:
        return 0


# ---------------------------------------------------------------- the run


async def start_network(llarpd, ledgerd, work, procs, upstream=None, difficulty=1000,
                        min_hashrate=MIN_HASHRATE, lease_seconds=LEASE_SECONDS, pss=PSS, passes=None):
    """The private network: relays with lease services, the ledger stand-in, the gateway's
    stratum proxy (on relay GW's tun address, port 3340) and a plain service (relay SVC,
    port 8080). upstream: the proxy's pool (host, port); a FakeP2Pool if None. passes:
    makes the gateway's pass desk, from (gateway pubkey, view, snodes). Returns
    what callers need (also used by xmr-llarp-client's G4 test)."""

    # the network
    sh("ip", "link", "set", "lo", "up")
    sh("ip", "link", "add", "d0", "type", "dummy")
    sh("ip", "link", "set", "d0", "up")
    for i in range(1, NRELAYS + 1):
        sh("ip", "addr", "add", f"{ip(i)}/24", "dev", "d0")

    # relays: a first start makes their keys, so the whitelist can list them
    for i in range(1, NRELAYS + 1):
        (work / f"r{i}").mkdir()
        (work / f"r{i}" / "llarpd.ini").write_text(relay_ini(work, i))
    (work / "whitelist.txt").write_text("")
    for i in range(1, NRELAYS + 1):  # relay 1 first: the others bootstrap from its contact
        p = procs.start(f"keys{i}", [llarpd, "-r", str(work / f"r{i}" / "llarpd.ini")])
        end = time.time() + 30
        while time.time() < end and not (work / f"r{i}" / "self.signed").exists() and p.poll() is None:
            await asyncio.sleep(0.3)
        procs.stop(p)
        if not (work / f"r{i}" / "self.signed").exists():
            raise RuntimeError(f"relay {i} didn't start; see {work}/keys{i}.log")
    pk = {i: llarp_core.key_pubkey(work / f"r{i}" / "identity.key").hex() for i in range(1, NRELAYS + 1)}
    snode = {i: llarp_core.snode_address(bytes.fromhex(pk[i])) for i in pk}
    (work / "whitelist.txt").write_text(
        "".join(f"active {pk[i]}\n" for i in pk) + f"gateway {pk[GW]}\n")
    log(f"gateway r{GW} {snode[GW]}, service r{SVC} {snode[SVC]}, edge r{EDGE} {snode[EDGE]}")

    # the ledger's view, and each relay's lease service
    key = blindrsa.SigningKey(*(int(json.loads((ROOT / "tests/data/pbrsa_vectors.json").read_text())["vectors"][0][k], 16) for k in "pq"))
    view = {"chain_id": CHAIN, "min_hashrate": min_hashrate, "lease_seconds": lease_seconds, "pseudo_share_seconds": pss,
            "snodes": [{"snode": pk[i], "lease_key": blindrsa.public_hex(key.n) if i == GW else "", "gossip": f"{ip(i)}:3346"} for i in pk]}
    snodes = [{"pubkey": pk[i], "status": "active", "split": [{"address": f"wallet-{i}", "ppm": 1_000_000}]} for i in pk]
    if passes:
        view["pass_price"] = 10**10

    def contacts():
        return [{"snode": pk[i], "updated": int(time.time() * 1000),
                 "contact": base64.b64encode((work / f"r{i}" / "self.signed").read_bytes()).decode()} for i in pk]

    serve_ledger(view, snodes, contacts if CONTACTS else None)
    for i in pk:
        procs.start(f"leases{i}", [ledgerd, "leases-serve", "-key", str(work / f"r{i}" / "identity.key"),
                                   "-listen", f"127.0.0.1:{3360 + i}", "-gossip-listen", f"{ip(i)}:3346",
                                   "-rpc", f"http://127.0.0.1:{RPC_PORT}"])
    for i in pk:
        procs.start(f"r{i}", [llarpd, "-r", str(work / f"r{i}" / "llarpd.ini")])

    if CONTACTS:  # as llarp-ledgerd writes them, while the relays are running
        await asyncio.sleep(5)
        (work / "contacts.tmp").write_bytes(b"l" + b"".join(base64.b64decode(c["contact"]) for c in contacts()) + b"e")
        (work / "contacts.tmp").replace(work / "contacts.signed")

        def known(i):
            """The relays that relay i got a contact for, from the ledger or from the relay
            itself, when that one read the file first and connected."""
            text = re.sub(r"\x1b\[[0-9;]*m", "", (work / f"r{i}.log").read_text(errors="replace"))
            return set(re.findall(r"(?:Learned how to reach |session with router \[)([a-z0-9]{52})\.snode", text))

        end = time.time() + 60
        while time.time() < end and min(len(known(i)) for i in pk) < NRELAYS - 1:
            await asyncio.sleep(1)
        log(f"relays known to each relay: {[len(known(i)) for i in pk]}, "
            f"straight from the ledger: {[count(work, f'r{i}', 'Learned how to reach') for i in pk]}")
        if min(len(known(i)) for i in pk) < NRELAYS - 1:
            raise RuntimeError("the relays didn't learn each other's contacts")

    # the gateway's stratum proxy (on its tun address) and the service on relay 3
    from test_gateway import A, FakeP2Pool, RotationTests

    pool = None
    if upstream is None:
        fake = FakeP2Pool()
        pool = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
        upstream = ("127.0.0.1", pool.sockets[0].getsockname()[1])
    rot = PayoutRotation()
    rot.set_payees(1, RotationTests.payees)
    gview = {k: view[k] for k in ("chain_id", "min_hashrate", "lease_seconds", "pseudo_share_seconds")} | {
        "published": True, "pass_price": view.get("pass_price", 0)}
    issuer = LeaseIssuer(key, pk[GW], lambda: gview, log=lambda m: log(f"gateway: {m}"))
    proxy = StratumProxy(upstream[0], upstream[1], difficulty, rot, lambda: A, log=lambda m: None, issuer=issuer,
                         passes=passes(pk[GW], gview, snodes) if passes else None)

    async def svc(r, w):
        while await r.readline():
            w.write(b"svc-3\n")
            await w.drain()
        w.close()

    async def listen(handler, host, port):
        end = time.time() + 30
        while True:
            try:
                return await asyncio.start_server(handler, host, port)
            except OSError:
                if time.time() > end:
                    raise RuntimeError(f"can't listen on {host}:{port}: the relay's tun didn't come up")
                await asyncio.sleep(1)

    servers = [await listen(proxy.handle, tun_ip(GW), 3340), await listen(svc, tun_ip(SVC), 8080)]
    log("relays, lease services, gateway and service are up; letting the relays mesh")
    await asyncio.sleep(25)

    return {"pk": pk, "snode": snode, "key": key, "view": view, "issuer": issuer,
            "servers": servers + ([pool] if pool else [])}


async def run(a, work, procs, results):
    llarpd, ledgerd = a.llarpd, str(ROOT / "ledgerd" / "bin" / "llarp-ledgerd")
    net = await start_network(llarpd, ledgerd, work, procs)
    pk, snode, key, servers = net["pk"], net["snode"], net["key"], net["servers"]

    # the patched client (no lease yet) and a stock client
    lease_dir = work / "lease"
    lease_dir.mkdir()
    for name, n, extra in (("cl0", 0, f"lease-edge={snode[EDGE]}\nlease-file={lease_dir}/lease.json"),
                           ("st0", 1, f"strict-connect={snode[EDGE]}\nstrict-connect={snode[GW]}")):
        (work / name).mkdir()
        (work / name / "llarpd.ini").write_text(client_ini(work, name, n, extra))
        procs.start(name, [llarpd, str(work / name / "llarpd.ini")])
    # (llarpd answers a .snode name once it has a path there, so a name it can't reach
    # doesn't resolve)
    gw_ip = resolve(5390, snode[GW])
    log(f"client: gateway {gw_ip}")

    # 1. without hashing: the gateway only
    t = time.time()
    results["no_lease_gateway_reachable"] = await until(lambda: gw_ok(gw_ip), 120)
    results["no_lease_gateway_after_s"] = round(time.time() - t)
    log(f"1. no lease: gateway reachable: {results['no_lease_gateway_reachable']} ({results['no_lease_gateway_after_s']} s)")
    svc_ip = await asyncio.to_thread(resolve, 5390, snode[SVC], 60, False)
    results["no_lease_service_unreachable_60s"] = svc_ip is None or await never(lambda: svc_ok(svc_ip), 30)
    log(f"1. no lease: service unreachable for 60 s: {results['no_lease_service_unreachable_60s']}")

    # 2. while hashing: everything
    relay = leaseclient.LeaseRelay((gw_ip, 3340), pk[GW], type("V", (), {"get": lambda self: {"chain_id": CHAIN, "lease_seconds": LEASE_SECONDS, "n": key.n}})(),
                                   lease_dir, log=lambda m: log(f"lease relay: {m}"))
    rs = await asyncio.start_server(relay.handle, "127.0.0.1", 3350)
    mr, mw = await asyncio.open_connection("127.0.0.1", 3350)
    mw.write(login_line())
    await mw.drain()
    await mr.readline()
    mining = True

    async def miner():  # 10 pseudo-shares a second at difficulty 1000: 10 kH/s
        while mining:
            mw.write(json.dumps({"id": 9, "method": "submit", "params": {"id": "sess", "job_id": "1", "nonce": "good", "result": "00"}}).encode() + b"\n")
            await mw.drain()
            await asyncio.sleep(0.1)

    async def drain():
        while await mr.readline():
            pass

    tasks = [asyncio.ensure_future(miner()), asyncio.ensure_future(drain())]
    t = time.time()
    svc_ip = await asyncio.to_thread(resolve, 5390, snode[SVC], 150, False)
    log(f"client: service {svc_ip}")
    results["hashing_service_reachable"] = bool(svc_ip) and await until(lambda: svc_ok(svc_ip), 150)
    results["hashing_service_after_s"] = round(time.time() - t)
    log(f"2. hashing: service reachable: {results['hashing_service_reachable']} ({results['hashing_service_after_s']} s after starting; first lease needs one period)")
    ok, checks = 0, 0
    end = time.time() + 2 * LEASE_SECONDS  # across several renewals
    while time.time() < end:
        checks += 1
        ok += await svc_ok(svc_ip)
        await asyncio.sleep(4)
    results["hashing_service_checks"] = f"{ok}/{checks}"
    results["leases_received"] = relay.leases
    log(f"2. hashing: service reachable in {ok}/{checks} checks over {2 * LEASE_SECONDS} s; {relay.leases} leases")
    cl = (work / "cl0.log").read_text(errors="replace")
    builds = re.findall(r"SNode::" + re.escape(snode[SVC]) + r" build \[path [^\]]*\]:\s*(.*)", cl)
    results["service_path_hops_while_leased"] = max((b.count("->") for b in builds), default=0)

    # 3. stop hashing
    mining = False
    for tk in tasks:
        tk.cancel()
    mw.close()
    stopped = time.time()
    last_lease = json.loads((lease_dir / "lease.json").read_text())
    fails = 0
    cut_at = None
    while time.time() - stopped < 3 * LEASE_SECONDS:
        started = time.time()  # a failing probe takes its whole timeout: count from its start
        if await svc_ok(svc_ip):
            fails, cut_at = 0, None
        else:
            fails += 1
            cut_at = cut_at or started
            if fails >= 4:
                break
        await asyncio.sleep(2)
    results["stopped_service_cut_after_s"] = round(cut_at - stopped) if cut_at and fails >= 4 else None
    results["last_lease_expiry_after_stop_s"] = round(last_lease["expiry"] - stopped)
    log(f"3. stopped: service cut off {results['stopped_service_cut_after_s']} s after the miner stopped "
        f"(last lease expired {results['last_lease_expiry_after_stop_s']} s after)")
    results["stopped_gateway_still_reachable"] = await until(lambda: gw_ok(gw_ip), 60)
    log(f"3. stopped: gateway still reachable: {results['stopped_gateway_still_reachable']}")

    # 4. the stock client: nothing (it can't hold a lease)
    st_svc = await asyncio.to_thread(resolve, 5391, snode[SVC], 30, False)
    results["stock_client_service_unreachable"] = st_svc is None or await never(lambda: svc_ok(st_svc), 20)
    st_gw = await asyncio.to_thread(resolve, 5391, snode[GW], 30, False)
    results["stock_client_gateway_reachable"] = bool(st_gw) and await until(lambda: gw_ok(st_gw), 20)
    results["edge_refused_paths"] = count(work, f"r{EDGE}", r"refused a path from")
    results["gateway_refused_extensions"] = sum(count(work, f"r{i}", r"refused to extend a lease-free path") for i in pk)
    results["edge_leases_accepted"] = count(work, f"r{EDGE}", r"lease accepted")
    results["edge_dropped_paths_lines"] = re.findall(r"lease ended; dropped \d+ of its paths", (work / f"r{EDGE}.log").read_text(errors="replace"))
    log(f"4. stock client: service unreachable {results['stock_client_service_unreachable']}, gateway reachable {results['stock_client_gateway_reachable']}")
    rs.close()
    for s in servers:
        s.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--llarpd", default=str(ROOT / "llarpd" / "bin" / "llarpd"))
    ap.add_argument("--keep", action="store_true", help="keep the work directory")
    a = ap.parse_args()
    if os.environ.get("G3NET_INNER") != "1":
        os.execvpe("unshare", ["unshare", "-Urn", sys.executable, __file__, *sys.argv[1:]], {**os.environ, "G3NET_INNER": "1"})
    signal.signal(signal.SIGTERM, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    work = Path(tempfile.mkdtemp(prefix="g3net-"))
    log(f"work directory {work}")
    procs = Procs(work)
    results = {}
    try:
        asyncio.run(run(a, work, procs, results))
    finally:
        procs.stop_all()
        print(json.dumps(results, indent=1))
        if not a.keep:
            shutil.rmtree(work, ignore_errors=True)
    period = LEASE_SECONDS
    ok = (results.get("no_lease_gateway_reachable") and results.get("no_lease_service_unreachable_60s")
          and results.get("hashing_service_reachable") and results.get("stopped_service_cut_after_s") is not None
          and results["stopped_service_cut_after_s"] <= period and results.get("stopped_gateway_still_reachable")
          and results.get("stock_client_service_unreachable"))
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
