#!/usr/bin/env python3
"""Two snodes that have never heard of each other find each other through the ledger.

Inside `unshare -Urn`: monerod --regtest, two real ledger nodes (llarp-ledgerd, cometbft),
two snodes registered with real reserve proofs, and their two patched relays. Neither relay
has a bootstrap that knows the other, and only the second ledger node's RPC takes questions
from outside, as with a snode behind a home router. The relays have to connect anyway.
About a minute and a half.

  python3 tests/e2e/contacts.py [--monero <folder with monerod>] [--llarpd FILE] [--ledgerd FILE] [--keep]
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NODE_RPC = "http://127.0.0.1:18081"
T0 = time.time()


def log(m):
    print(f"{time.time() - T0:5.0f} s  {m}", flush=True)


def rpc(url, method, **params):
    body = json.dumps({"jsonrpc": "2.0", "id": 0, "method": method, "params": params}).encode()
    r = json.load(urllib.request.urlopen(urllib.request.Request(url + "/json_rpc", body, {"Content-Type": "application/json"}), timeout=120))
    if "error" in r:
        raise RuntimeError(f"{method}: {r['error']['message']}")
    return r["result"]


def wait(fn, timeout, what):
    end = time.time() + timeout
    while True:
        try:
            if r := fn():
                return r
        except Exception:  # not up yet
            pass
        if time.time() > end:
            raise RuntimeError(f"timed out: {what}")
        time.sleep(0.3)


def run(a, work, procs, res):
    def start(name, *args):
        p = subprocess.Popen([str(x) for x in args], stdin=subprocess.DEVNULL, stdout=open(work / f"{name}.log", "ab"), stderr=subprocess.STDOUT)
        procs.append(p)
        return p

    def sh(*args):
        subprocess.run(args, check=True)

    sh("ip", "link", "set", "lo", "up")
    sh("ip", "link", "add", "d0", "type", "dummy")
    sh("ip", "link", "set", "d0", "up")
    for i in (1, 2):
        sh("ip", "addr", "add", f"10.99.0.{i}/24", "dev", "d0")

    # Monero, with a wallet that stakes for both snodes
    wallet_rpc = next(p for p in (a.monero / "monero-wallet-rpc", a.monero / "extras" / "monero-wallet-rpc") if p.exists())
    start("monerod", a.monero / "monerod", "--regtest", "--offline", "--fixed-difficulty", "1", "--keep-fakechain",
          "--data-dir", work / "chain", "--non-interactive")
    wait(lambda: rpc(NODE_RPC, "get_info"), 30, "monerod")
    url, addr = {}, {}
    for i in (1, 2):
        (work / f"w{i}").mkdir()
        url[i] = f"http://127.0.0.1:{18200 + i}"
        start(f"wallet{i}", wallet_rpc, "--daemon-address", "127.0.0.1:18081", "--trusted-daemon", "--rpc-bind-port", 18200 + i,
              "--disable-rpc-login", "--wallet-dir", work / f"w{i}", "--allow-mismatched-daemon-version", "--no-initial-sync",
              "--log-file", work / f"wallet{i}.rpc.log")
        wait(lambda: rpc(url[i], "get_version"), 30, "wallet")
        rpc(url[i], "create_wallet", filename="w", password="", language="English")
        addr[i] = rpc(url[i], "get_address")["address"]
        rpc(NODE_RPC, "generateblocks", amount_of_blocks=3, wallet_address=addr[i], starting_nonce=0)
    rpc(NODE_RPC, "generateblocks", amount_of_blocks=80, starting_nonce=0,
        wallet_address="44AFFq5kSiGBoZ4NMDwYtN18obc8AemS33DBLWs3H7otXft3XjrpDtQGv7SqSsaBYBb98uNbr2VBBEt7f2wfn3RVGQBEP3A")
    for i in url:
        rpc(url[i], "refresh")

    # the relays' keys
    def ini(i, extra=""):
        (work / f"r{i}").mkdir(exist_ok=True)
        f = work / f"r{i}" / "llarpd.ini"
        f.write_text(f"[router]\nnetid=ctest\ndata-dir={work}/r{i}\nblock-bogons=false\n{extra}\n[network]\ntype=null\n"
                     f"[dns]\nbind=127.0.0.1:{15350 + i}\n[bind]\ninbound=10.99.0.{i}:1090\n[bootstrap]\nseed-node=true\n[logging]\nlevel=info\n")
        return f

    keys = {i: work / f"r{i}" / "identity.key" for i in (1, 2)}
    for i in keys:
        p = start(f"keys{i}", a.llarpd, "-r", ini(i))
        wait((work / f"r{i}" / "self.signed").exists, 20, "relay keys")
        p.terminate()
        p.wait(20)

    # two ledger nodes; each has its own settings folder, as on two machines
    os.environ["XDG_CONFIG_HOME"] = str(work / "cfg")
    sys.path.insert(0, str(ROOT))
    from xmrsnode import ledger as L
    from xmrsnode import llarp_core
    from xmrsnode.settings import Settings

    class NoChecker:  # node 2 joins after the stakes were checked
        start = stop = lambda self: None
        pid = lambda self: 1
        endpoint = lambda self: ("http://127.0.0.1:1", "")

    nodes = {}
    for i in (1, 2):
        s = Settings()
        home, base = work / f"ledger{i}", 28000 + 10 * i
        s.values = dict(s.values, network="regtest", daemon_host="127.0.0.1", daemon_port=18081, wallet_rpc=str(wallet_rpc),
                        ledgerd=str(a.ledgerd), cometbft=str(a.cometbft), ledger_home=str(home), ledger_rpc=f"http://127.0.0.1:{base}",
                        ledger_p2p_port=base + 1, ledger_abci=f"tcp://127.0.0.1:{base + 2}",
                        ledger_whitelist=str(home / "whitelist.txt"), ledger_contacts=str(home / "contacts.signed"))
        s.save = lambda: None
        nodes[i] = L.Ledger(s, None)
        nodes[i].pids_file = work / f"pids{i}.json"

    def use(i):
        L.STATE_FILE = nodes[i].pids_file  # one machine: keep the two nodes' pids apart
        return nodes[i]

    res["nodes"], res["use"] = nodes, use
    pk = {i: llarp_core.key_pubkey(keys[i]).hex() for i in keys}
    n1 = use(1)
    n1.init_devnet(epoch_blocks=20, stake="1", keyfile=keys[1])
    n1.start(keys[1])
    wait(lambda: n1.query("/params"), 60, "ledger 1")

    def ledgerd(*args):
        r = subprocess.run([str(a.ledgerd), *args, "-rpc", n1.s["ledger_rpc"]], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"{args[0]}: {r.stderr.strip()}")
        return r.stdout.strip()

    for i in (1, 2):
        line = ledgerd("prepare-registration", "-key", str(keys[i]), "-operator", addr[i], "-operator-amount", "1")
        ledgerd("register", "-prepared", line, "-wallet-rpc", url[i])
    log("two snodes registered")
    own = wait(lambda: n1.query("/contacts"), 30, "ledger 1's own contact")
    res["alone_it_knows_only_itself"] = [c["snode"] for c in own] == [pk[1]]

    # the relays, as `ledger enforce on` sets them up; strangers to each other
    for i in (1, 2):
        home = nodes[i].home
        start(f"relay{i}", a.llarpd, "-r", ini(i, f"ledger-whitelist={n1.home}/whitelist.txt\nledger-contacts={home}/contacts.signed"))

    def relay_log(i):
        return re.sub(r"\x1b\[[0-9;]*m", "", (work / f"relay{i}.log").read_text(errors="replace"))

    time.sleep(8)
    res["strangers_at_first"] = not any("Learned how to reach" in relay_log(i) or "] established" in relay_log(i) for i in (1, 2))

    # the second ledger node joins. Node 1 hides its RPC: only node 2 can be asked
    n2 = use(2)
    node_id = subprocess.run([str(a.cometbft), "show-node-id", "--home", str(n1.home)], capture_output=True, text=True, check=True).stdout.strip()
    n2.join(n1.home / "config" / "genesis.json", [f"{node_id}@127.0.0.1:{n1.s['ledger_p2p_port']}"], keys[2])
    n2.checker = NoChecker()
    n2.start(keys[2])
    t = time.time()
    both = sorted(pk.values())
    wait(lambda: [c["snode"] for c in n2.query("/contacts")] == both, 60, "ledger 2 has both contacts")
    wait(lambda: [c["snode"] for c in n1.query("/contacts")] == both, 60, "ledger 1 has both contacts")
    res["contacts_shared_after_s"] = round(time.time() - t)
    log(f"both ledger nodes have both contacts, {res['contacts_shared_after_s']} s after the second joined")
    name = {i: llarp_core.snode_address(bytes.fromhex(pk[i])) for i in pk}
    wait(lambda: all(f"Learned how to reach {name[3 - i]}" in relay_log(i) for i in (1, 2)), 60, "the relays learn each other's contact")
    wait(lambda: any(f"[{name[3 - i]}] established" in relay_log(i) for i in (1, 2)), 90, "the relays connect")
    res["relays_connected_after_s"] = round(time.time() - t)
    log(f"the relays are connected, {res['relays_connected_after_s']} s after")

    # a relay that signs its contact again: the news gets to the other node
    def signed(n, i):
        return next(c["updated"] for c in n.query("/contacts") if c["snode"] == pk[i])
    before = signed(n2, 1)
    procs[-2].terminate()  # relay 1
    procs[-2].wait(20)
    start("relay1", a.llarpd, "-r", work / "r1" / "llarpd.ini")
    wait(lambda: signed(n2, 1) > before, 90, "the newer contact")
    res["update_shared"] = True
    h = n1.query("/state")["height"]
    wait(lambda: n1.query("/state")["height"] > h, 30, "blocks go on")
    log("a newer contact got through; the ledger goes on")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--monero", type=Path, default=Path.home() / "monero-gui-v0.18.5.2")
    ap.add_argument("--llarpd", type=Path, default=ROOT / "llarpd" / "bin" / "llarpd")
    ap.add_argument("--ledgerd", type=Path, default=ROOT / "ledgerd" / "bin" / "llarp-ledgerd")
    ap.add_argument("--cometbft", type=Path, default=Path(shutil.which("cometbft") or Path.home() / "go" / "bin" / "cometbft"))
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    if os.environ.get("CONTACTS_INNER") != "1":
        os.execvpe("unshare", ["unshare", "-Urn", sys.executable, __file__, *sys.argv[1:]], {**os.environ, "CONTACTS_INNER": "1"})
    work = Path(tempfile.mkdtemp(prefix="contacts-"))
    log(f"work directory {work}")
    procs, res, ok = [], {}, False
    try:
        run(a, work, procs, res)
        ok = res["alone_it_knows_only_itself"] and res["strangers_at_first"]
    except Exception as e:  # noqa: BLE001
        log(f"stopped: {e!r}")
    finally:
        for i in res.pop("nodes", {}):
            res["use"](i).stop()
        res.pop("use", None)
        for p in reversed(procs):
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                p.kill()
        print(json.dumps(res, indent=1))
        if ok and not a.keep:
            shutil.rmtree(work, ignore_errors=True)
    print("PASS" if ok else f"FAIL (logs in {work})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
