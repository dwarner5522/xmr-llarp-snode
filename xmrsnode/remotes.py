"""Remote Monero nodes: a list to choose from, health checks, and failover.

For a snode without its own monerod (the VPS package). The ledger node (llarp-ledgerd and
its proof checker) uses one node at a time: the first healthy one, kept while it stays
healthy, and replaced by the next healthy one on the list when it fails twice in a row.
P2Pool (the mining gateway) is given every node with a ZMQ feed and fails over by itself.

Every method the snode needs works on a public node's restricted RPC: get_info,
get_block_count, get_block_header_by_height, get_block, /get_transactions and the reserve
proof checks (the ledger); get_miner_data and submit_block plus the ZMQ feed (P2Pool).

A remote node could lie, and validators that use different nodes could see a chain tip a
block or two apart. The ledger only acts on blocks well below the tip, so a node that's
merely a little behind is harmless, and a node that's far behind or on the wrong network
is dropped here.
"""

import json
import socket
import ssl
import time
import urllib.error
import urllib.request

# Checked 2026-12-13: synced mainnet nodes whose restricted RPC allows get_miner_data and
# submit_block and whose ZMQ feed publishes (P2Pool can use them), then RPC-only ones.
DEFAULT_NODES = {
    "mainnet": [
        "node.monerodevs.org:18089:18084",
        "node2.monerodevs.org:18089:18084",
        "node3.monerodevs.org:18089:18084",
        "node.richfowler.net:18089:18084",
        "xmr.support:18081:18083",
        "node.sethforprivacy.com:18089",
        "nodes.hashvault.pro:18081",
        "xmr-node.cakewallet.com:18081",
        "monero.stackwallet.com:18081",
        "node.xmr.rocks:18089",
        "xmr.unshakled.net:18089",
        "opennode.xmr-tw.org:18081",
        "xmr-de.boldsuck.org:18081",
    ],
    "stagenet": [
        # no public stagenet/testnet node with a ZMQ feed was found: add one for a gateway
        "node.monerodevs.org:38089",
        "stagenet.xmr-tw.org:38081",
        "node.sethforprivacy.com:38089",
    ],
    "testnet": [
        "node.monerodevs.org:28089",
    ],
}

NETTYPES = {"mainnet": "mainnet", "stagenet": "stagenet", "testnet": "testnet"}
MAX_BEHIND = 10  # blocks behind the best node we can see before a node counts as unhealthy
FAILS_TO_SWITCH = 2


class NodeError(Exception):
    pass


def parse(entry):
    """'host:rpc_port[:zmq_port]' (a leading https:// means TLS) -> dict."""
    text = entry.strip()
    use_ssl = text.startswith("https://")
    text = text.split("://", 1)[-1].rstrip("/")
    if text.startswith("["):  # [ipv6]:port
        host, _, rest = text[1:].partition("]")
        rest = rest.lstrip(":")
    else:
        host, _, rest = text.partition(":")
    parts = [p for p in rest.split(":") if p]
    if not host or not parts or len(parts) > 2 or not all(p.isdigit() and 0 < int(p) < 65536 for p in parts):
        raise NodeError(f"not a node: {entry!r} (use host:rpc_port or host:rpc_port:zmq_port)")
    return {"host": host, "rpc": int(parts[0]), "zmq": int(parts[1]) if len(parts) == 2 else None, "ssl": use_ssl}


def fmt(node):
    s = ("https://" if node["ssl"] else "") + node["host"] + f":{node['rpc']}"
    return s + (f":{node['zmq']}" if node["zmq"] else "")


def key(node):
    return f"{node['host']}:{node['rpc']}"


def get_info(node, timeout=8):
    scheme = "https" if node["ssl"] else "http"
    req = urllib.request.Request(f"{scheme}://{node['host']}:{node['rpc']}/json_rpc",
                                 data=b'{"jsonrpc":"2.0","id":0,"method":"get_info"}',
                                 headers={"Content-Type": "application/json"})
    ctx = ssl._create_unverified_context() if node["ssl"] else None  # public nodes self-sign
    t = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        body = json.loads(r.read(1 << 20))
    if "result" not in body:
        raise NodeError(body.get("error", {}).get("message", "no result"))
    return body["result"], (time.monotonic() - t) * 1000


def zmq_open(node, timeout=5):
    try:
        socket.create_connection((node["host"], node["zmq"]), timeout=timeout).close()
        return True
    except OSError:
        return False


def check(node, network):
    """One node's health: {ok, height, ms, zmq, problem}."""
    out = {"node": fmt(node), "ok": False, "height": None, "ms": None, "zmq": None, "problem": None,
           "checked": int(time.time())}
    try:
        info, ms = get_info(node)
    except (OSError, ValueError, NodeError, urllib.error.URLError) as e:
        out["problem"] = f"unreachable: {getattr(e, 'reason', e)}"
        return out
    out.update(height=info.get("height"), ms=round(ms))
    nettype = info.get("nettype") or ("mainnet" if not (info.get("stagenet") or info.get("testnet")) else "?")
    if nettype != NETTYPES.get(network, network):
        out["problem"] = f"it's on {nettype}, not {network}"
    elif not info.get("synchronized", True) or info.get("busy_syncing"):
        out["problem"] = "still syncing"
    elif info.get("offline"):
        out["problem"] = "offline"
    else:
        out["ok"] = True
    if node["zmq"]:
        out["zmq"] = zmq_open(node)
    return out


class NodePool:
    """The node list, its last checks, and the node in use. State is a plain dict the
    caller keeps (saved between runs)."""

    def __init__(self, network, entries, state=None):
        self.network = network
        self.nodes = [parse(e) for e in entries]
        if not self.nodes:
            raise NodeError("the remote node list is empty")
        self.state = state if state is not None else {}
        self.state.setdefault("checks", {})
        self.state.setdefault("fails", 0)

    def current(self):
        cur = self.state.get("current")
        return next((n for n in self.nodes if key(n) == cur), None)

    def zmq_nodes(self, healthy_only=True):
        """For P2Pool: nodes with a ZMQ feed, the one in use first when it has one."""
        cur = self.current()
        out = []
        for n in self.nodes:
            c = self.state["checks"].get(key(n))
            if not n["zmq"] or (healthy_only and c and not (c["ok"] and c["zmq"] is not False)):
                continue
            out.append(n)
        if cur in out:
            out.remove(cur)
            out.insert(0, cur)
        return out

    def check_all(self, workers=8):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(workers) as ex:
            results = list(ex.map(lambda n: check(n, self.network), self.nodes))
        best = max((r["height"] or 0 for r in results if r["ok"]), default=0)
        for n, r in zip(self.nodes, results):
            if r["ok"] and best and (r["height"] or 0) < best - MAX_BEHIND:
                r.update(ok=False, problem=f"{best - r['height']} blocks behind")
            self.state["checks"][key(n)] = r
        self.state["best_height"] = best
        return results

    def pick(self, prefer_zmq=False):
        """The best healthy node by latency (with a ZMQ feed first if asked), or None."""
        ok = [n for n in self.nodes if self.state["checks"].get(key(n), {}).get("ok")]
        if prefer_zmq:
            z = [n for n in ok if n["zmq"] and self.state["checks"][key(n)].get("zmq")]
            ok = z or ok
        ok.sort(key=lambda n: self.state["checks"][key(n)].get("ms") or 1e9)
        return ok[0] if ok else None

    def ensure(self, prefer_zmq=False):
        """Check the nodes and keep or replace the one in use. Returns (node, changed, why)."""
        self.check_all()
        cur = self.current()
        if cur:
            c = self.state["checks"].get(key(cur), {})
            if c.get("ok"):
                self.state["fails"] = 0
                return cur, False, None
            self.state["fails"] += 1
            if self.state["fails"] < FAILS_TO_SWITCH:
                return cur, False, None  # one bad check: give it another chance
        new = self.pick(prefer_zmq)
        if not new:
            return cur, False, "no node on the list is healthy"
        why = None
        if cur and key(new) != key(cur):
            why = f"{fmt(cur)}: {self.state['checks'].get(key(cur), {}).get('problem') or 'not chosen'}"
        changed = not cur or key(new) != key(cur)
        self.state["current"] = key(new)
        self.state["fails"] = 0
        return new, changed, why

    def use(self, entry):
        """Choose a node by hand (it must be on the list)."""
        want = parse(entry) if ":" in entry else None
        for n in self.nodes:
            if n["host"] == (want["host"] if want else entry) and (not want or n["rpc"] == want["rpc"]):
                self.state["current"] = key(n)
                self.state["fails"] = 0
                return n
        raise NodeError(f"{entry} isn't on the node list (add it first)")
