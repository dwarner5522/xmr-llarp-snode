#!/usr/bin/env python3
"""XMR LLARP Snode for a VPS: runs the snode and answers the `xmr-snode` command.

Like Oxen's service node packages: a systemd service (xmr-llarp-snode.service) runs this,
and the operator uses one command, `xmr-snode`, to set up, register and check on it. It
supervises, through the same SnodeController as xmr-snodectl and the Umbrel app:
  - llarpd in relay mode (the patched build: ledger whitelist, access leases)
  - the ledger node: cometbft, llarp-ledgerd, and a monero-wallet-rpc used only to check
    reserve and payment proofs (an empty throwaway wallet; it holds no funds)
  - optionally the mining gateway: the patched P2Pool, the stratum proxy on the relay's
    tun address, and the lease service

There's no Monero node here and no wallet. The Monero node is a remote public one, chosen
from a list (xmrsnode/remotes.py) and replaced automatically when it stops answering or
falls behind; P2Pool gets every listed node with a ZMQ feed and fails over by itself. The
snode is registered, staked and paid from the operator's XMR LLARP Wallet: `xmr-snode
prepare-registration` makes the signed line to paste into it.

The control API listens only on a unix socket (group xmr-llarp-snode, mode 0660).
"""

import json
import os
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler
from pathlib import Path

DATA = Path(os.environ.get("XMR_DATA", "/var/lib/xmr-llarp-snode"))
os.environ.setdefault("XDG_CONFIG_HOME", str(DATA / "config"))
APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR.parent))

from xmrsnode import llarp_core, remotes  # noqa: E402
from xmrsnode.core import SnodeController  # noqa: E402
from xmrsnode.gateway import GatewayError  # noqa: E402
from xmrsnode.leases import LeaseError  # noqa: E402
from xmrsnode.ledger import PREPARED_FILE, LedgerError  # noqa: E402
from xmrsnode.settings import NETWORKS  # noqa: E402
from xmrsnode.wallet import WalletError  # noqa: E402 - the ledger's proof checker

ENV = os.environ.get
VERSION = "0.2.2"
SOCKET_PATH = Path(ENV("XMR_SOCKET", str(DATA / "run" / "ctl.sock")))
STATE_FILE = DATA / "vps.json"
OUR_CONF_D = "45-vps.ini"
LLARP_PORT = int(ENV("LLARP_PORT", "1090"))
LLARP_DNS_BIND = ENV("LLARP_DNS_BIND", "127.0.0.1:15353")
LLARP_API_BIND = ENV("LLARP_API_BIND", "tcp://127.0.0.1:1190")
GATEWAY_IFNAME = ENV("GATEWAY_IFNAME", "xmrsnode0")
GATEWAY_IFADDR = ENV("GATEWAY_IFADDR", "10.68.0.1/16")
GATEWAY_PORT = 3340  # the client's gateway_port
GATEWAY_P2P = ENV("GATEWAY_P2P", "0.0.0.0:37894")
LEASE_GOSSIP_PORT = int(ENV("LEASE_GOSSIP_PORT", "3346"))
TICK = 3
NODE_CHECK_SECONDS = int(ENV("NODE_CHECK_SECONDS", "60"))

Error = (llarp_core.LlarpError, WalletError, LedgerError, GatewayError, LeaseError, remotes.NodeError, ValueError)

lock = threading.RLock()
ctl = None
pool = None
state = {
    "network": "mainnet",
    "router_on": True,
    "share_ledger_rpc": True,  # XMR LLARP Clients and wallets read the ledger here
    "gateway_on": False,
    "nodes": None,  # None: remotes.DEFAULT_NODES for the network
    "node_state": {},
}
logbuf = deque(maxlen=400)
backoff = {}
node_event = threading.Event()  # set to check the remote nodes now


def log(msg):
    print(f"[xmr-snode] {msg}", flush=True)
    logbuf.append(time.strftime("%Y-%m-%d %H:%M:%S ") + msg)


def save_state():
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


# ---------------------------------------------------------------- remote Monero nodes


def node_list():
    return state["nodes"] if state["nodes"] is not None else remotes.DEFAULT_NODES.get(state["network"], [])


def make_pool():
    global pool
    pool = remotes.NodePool(state["network"], node_list(), state["node_state"])


def apply_node(node):
    """Point the ledger's Monero calls (llarp-ledgerd and its proof checker) at a node."""
    s = ctl.settings
    s.values.update(daemon_host=node["host"], daemon_port=node["rpc"], daemon_ssl=node["ssl"], daemon_login="",
                    daemon_trusted=False, daemon_proxy="")
    s.save()


def apply_gateway_nodes():
    """P2Pool's node list: every listed node with a ZMQ feed. Returns True when it changed."""
    s = ctl.settings
    want = [remotes.fmt(n) for n in pool.zmq_nodes(healthy_only=False)]
    if s["gateway_remote_nodes"] != want:
        s.values["gateway_remote_nodes"] = want
        s.save()
        return True
    return False


def tick_nodes(force=False):
    """Check the remote nodes; switch the ledger to another one if its node failed."""
    last = state["node_state"].get("last_round", 0)
    if not force and time.time() - last < NODE_CHECK_SECONDS:
        return
    node, changed, why = pool.ensure()  # network calls: not under the lock
    with lock:
        state["node_state"]["last_round"] = int(time.time())
        _apply_round(node, changed, why)


def _apply_round(node, changed, why):
    if node is None:
        failed("monero", why or "no remote Monero node is healthy")
    else:
        ok("monero")
        if changed:
            apply_node(node)
            if why:
                log(f"Monero node {why}: switching to {remotes.fmt(node)}")
            else:
                log(f"Monero node: {remotes.fmt(node)}")
            ctl.ledger.stop()  # the watchdog starts it again on the new node
            reset("ledger")
    save_state()


# ---------------------------------------------------------------- setup


def setup():
    global ctl
    (DATA / "run").mkdir(parents=True, exist_ok=True)
    try:
        state.update(json.loads(STATE_FILE.read_text()))
    except (OSError, ValueError):
        pass
    net = (ENV("XMR_NETWORK") or state["network"]).strip().lower()
    if net not in NETWORKS or net == "regtest":
        raise SystemExit(f"network {net!r} isn't mainnet, stagenet or testnet")
    state["network"] = net
    save_state()
    ctl = SnodeController()
    s = ctl.settings
    s.values.update(
        network=net,
        ledger_p2p_listen="0.0.0.0",
        ledger_rpc_listen="0.0.0.0" if state["share_ledger_rpc"] else "127.0.0.1",
        gateway_monerod="",
        gateway_listen=f"{GATEWAY_IFADDR.split('/')[0]}:{GATEWAY_PORT}",
        gateway_p2p=GATEWAY_P2P,
        gateway_light_mode=ENV("GATEWAY_LIGHT_MODE", "") in ("1", "true", "yes"),
        leases_gossip_listen=f"0.0.0.0:{LEASE_GOSSIP_PORT}",
    )
    for key, var in (("wallet_rpc", "MONERO_WALLET_RPC"), ("cometbft", "COMETBFT"), ("ledgerd", "LEDGERD"),
                     ("llarpd_patched", "LLARPD"), ("p2pool", "P2POOL")):
        if ENV(var):
            s.values[key] = ENV(var)
    s.save()
    make_pool()
    cur = pool.current()
    if cur:
        apply_node(cur)
    apply_gateway_nodes()

    r = ctl.router
    r.settings["llarpd"] = s["llarpd_patched"]
    r.settings["router_mode"] = True
    r.settings["exit_node"] = False
    r.settings["use_exit"] = None
    # LLARP_PORT from /etc/default wins when it's set (the router's own default is 1090 too)
    if "LLARP_PORT" in os.environ or not r.settings.get("public_port"):
        r.settings["public_port"] = LLARP_PORT
    r.save()
    known = {b["name"] for b in r.settings["bootstraps"]} | {Path(b["file"]).name for b in r.settings["bootstraps"]}
    for f in r.bundled_bootstraps():
        if f.name not in known:
            try:
                r.add_bootstrap_path(f)
            except llarp_core.LlarpError as e:
                log(f"bundled bootstrap {f.name}: {e}")
    cfg = Path(r.settings["config"])
    if not cfg.exists():
        r.generate_config()
        log(f"generated {cfg}")
    write_router_conf()
    ctl.update_enforce_conf()  # settings from an older version
    log(f"xmr-llarp-snode {VERSION}: network {net}; {len(node_list())} remote Monero nodes; "
        f"llarpd UDP {r.settings['public_port']}")


def write_router_conf():
    path = ctl.router.data_dir() / "conf.d" / OUR_CONF_D
    path.parent.mkdir(parents=True, exist_ok=True)
    text = f"# written by xmr-llarp-snode (VPS)\n[dns]\nbind={LLARP_DNS_BIND}\n[api]\nbind={LLARP_API_BIND}\n"
    if state["gateway_on"]:
        text += f"[network]\ntype=tun\nifname={GATEWAY_IFNAME}\nifaddr={GATEWAY_IFADDR}\n"
    if not path.exists() or path.read_text() != text:
        path.write_text(text)
        return True
    return False


def tun_problem():
    if not os.path.exists("/dev/net/tun"):
        return "this server has no /dev/net/tun (ask your VPS provider to enable TUN/TAP)"
    return None


def public_ip():
    return ctl.router.settings.get("public_ip") or llarp_core.host_public_ipv4() or ""


def prepare_router():
    if public_ip():
        return
    try:
        ip = llarp_core.detect_public_ip()
    except llarp_core.LlarpError as e:
        log(str(e))
        return
    ctl.router.set_setting("public_ip", ip)
    log(f"public IP detected: {ip}")


def sync_ledger_address():
    s = ctl.settings
    want = public_ip()
    if s["ledger_p2p_external"] != want:
        s.values["ledger_p2p_external"] = want
        s.save()
    ctl.ledger.reconfigure()


# ---------------------------------------------------------------- supervision


def due(name):
    b = backoff.setdefault(name, {"next": 0.0, "failures": 0, "error": None})
    return time.time() >= b["next"]


def failed(name, err):
    b = backoff.setdefault(name, {"next": 0.0, "failures": 0, "error": None})
    b["failures"] += 1
    delay = min(300, 10 * 2 ** min(b["failures"] - 1, 5))
    b["next"] = time.time() + delay
    if b.get("error") != str(err) or b["failures"] in (1, 5) or b["failures"] % 20 == 0:
        log(f"{name}: {err} (retrying in {delay}s)")
    b["error"] = str(err)


def ok(name):
    backoff[name] = {"next": 0.0, "failures": 0, "error": None}


def reset(name):
    backoff.pop(name, None)


def tick_router():
    r = ctl.router
    r.enforce_stop_timeout()
    running = r.is_running()
    was = backoff.get("router", {}).get("running")
    if was and not running and not r.state().get("stop_requested_at"):
        failed("router", r.exit_reason() or "llarpd stopped unexpectedly (see `xmr-snode logs router`)")
    elif running and time.time() - backoff.get("router", {}).get("started", 0) > 120:
        backoff.setdefault("router", {})["failures"] = 0
    backoff.setdefault("router", {"next": 0.0, "failures": 0, "error": None})["running"] = running
    if state["router_on"] and not running and due("router"):
        prepare_router()
        write_router_conf()
        if state["gateway_on"] and tun_problem():
            failed("router", tun_problem())
            return
        try:
            r.start()
            backoff["router"].update(started=time.time(), running=True, error=None)
            log("llarpd started")
        except llarp_core.LlarpError as e:
            failed("router", e)
    elif not state["router_on"] and running and not r.stopping():
        r.request_stop()


def tick_ledger():
    g = ctl.ledger
    if not g.local() or not due("ledger") or not pool.current():
        return
    if all(g.pids().values()):
        return
    try:
        sync_ledger_address()
        key = ctl.router_key()
        g.start(key if key.exists() else None)
        ok("ledger")
        log("ledger node started")
    except LedgerError as e:
        failed("ledger", e)


def gateway_stop():
    g = ctl.gateway
    g.stop()
    problem = g.withdraw_lease_key()
    if problem:
        log(f"gateway: {problem}")
    ctl.set_lease_enforcement(False)
    ctl.leases.stop()
    if write_router_conf():
        ctl.router.stop()
        reset("router")


def tick_gateway():
    if not state["gateway_on"] or not due("gateway"):
        return
    r = ctl.router
    if not r.is_running() or r.stopping():
        return
    try:
        if not ctl.leases.pid():
            ctl.leases.start()
            log("lease service started")
        restart = write_router_conf()
        if not ctl.ledger_enforced():
            ctl.set_ledger_enforcement(True)
            log("the router now uses only the ledger's snodes (lease checks need the ledger's list)")
            restart = True
        if not ctl.leases_enforced():
            ctl.set_lease_enforcement(True)
            log("the router now checks clients' access leases")
            restart = True
        restart = ctl.update_lease_conf() or restart
        if restart:
            r.stop()
            reset("router")
            return
        if apply_gateway_nodes() and ctl.gateway.pids()["p2pool"]:
            log("the node list changed: restarting P2Pool")
            ctl.gateway.stop()
        if not all(ctl.gateway.pids().values()):
            ctl.gateway.start()
            log(f"mining gateway started: stratum proxy on {ctl.settings['gateway_listen']}")
        else:
            problem, changed = ctl.gateway.ensure_lease_key()
            if changed:
                log(f"gateway leases: {problem}" if problem else "gateway lease key is on the ledger: issuing leases")
        ok("gateway")
    except (GatewayError, LeaseError, LedgerError, llarp_core.LlarpError, remotes.NodeError) as e:
        failed("gateway", e)


def watchdog():
    while True:
        for step in (tick_nodes, tick_router, tick_ledger, tick_gateway):
            try:
                if step is tick_nodes:
                    force = node_event.is_set()
                    node_event.clear()
                    step(force)  # network calls: outside the lock, so the CLI stays responsive
                    continue
                with lock:
                    step()
            except Exception as e:  # noqa: BLE001 - keep the watchdog alive
                log(f"watchdog {step.__name__}: {e!r}")
        time.sleep(TICK)


def shutdown(*_):
    log("stopping")
    with lock:
        for name, stop in (("gateway", ctl.gateway.stop), ("leases", ctl.leases.stop),
                           ("ledger", ctl.ledger.stop), ("router", ctl.router.stop)):
            try:
                stop()
            except Exception as e:  # noqa: BLE001
                log(f"stopping {name}: {e!r}")
        SOCKET_PATH.unlink(missing_ok=True)
    os._exit(0)


# ---------------------------------------------------------------- status


def status():
    s, r, g = ctl.settings, ctl.router, ctl.ledger
    rst = r.status()
    pk = ctl.snode_pubkey()
    gst = g.status(pk)
    if gst["snode"] and PREPARED_FILE.exists():
        PREPARED_FILE.unlink()  # used: the operator's wallet registered it
    node_id = None
    if g.local():
        try:
            node_id = g.node_id()
        except LedgerError:
            pass
    cur = pool.current()
    return {
        "version": VERSION,
        "network": state["network"],
        "monero": {
            "current": remotes.fmt(cur) if cur else None,
            "check": pool.state["checks"].get(remotes.key(cur)) if cur else None,
            "best_height": pool.state.get("best_height"),
            "healthy": sum(1 for c in pool.state["checks"].values() if c.get("ok")),
            "listed": len(pool.nodes),
            "error": backoff.get("monero", {}).get("error"),
        },
        "router": {
            "on": state["router_on"],
            "running": rst["running"],
            "uptime": llarp_core.format_uptime(rst["uptime"]) if rst.get("uptime") else None,
            "address": ctl.snode_address(),
            "pubkey": pk,
            "public_ip": public_ip(),
            "public_port": r.settings.get("public_port"),
            "error": None if rst["running"] else ("turned off (xmr-snode router on)" if not state["router_on"] else
                                                  backoff.get("router", {}).get("error") or r.startup_problem()),
            "enforced": ctl.ledger_enforced(),
        },
        "ledger": {
            "local": gst["local"],
            "running": gst["running"],
            "node": gst["node"],
            "params": gst["params"],
            "payees": gst["payees"],
            "snode": gst["snode"],
            "error": gst["problem"] or backoff.get("ledger", {}).get("error"),
            "node_id": node_id,
            "rpc_shared": state["share_ledger_rpc"],
            "rpc_port": int(s["ledger_rpc"].rsplit(":", 1)[-1]),
            "p2p_port": s["ledger_p2p_port"],
            "chain_id": s["ledger_chain_id"],
            "prepared": PREPARED_FILE.read_text().strip() if PREPARED_FILE.exists() else None,
        },
        "gateway": gateway_status(),
        "ports": ports(),
        "log": list(logbuf)[-15:],
    }


def stored_height():
    """The last block the ledger node has, from its state file (also while it's stopped)."""
    try:
        f = ctl.ledger.home / "data" / "priv_validator_state.json"
        h = int(json.loads(f.read_text()).get("height") or 0)
    except (OSError, ValueError):
        h = 0
    try:
        h = max(h, int(ctl.ledger.rpc(timeout=3).call("status")["sync_info"]["latest_block_height"]))
    except Exception:
        pass
    return h


def ledger_peers():
    g = ctl.ledger
    out = {"configured": g.persistent_peers() if g.local() else [], "connected": None, "node": None, "error": None}
    try:
        res = g.rpc(timeout=5).call("status")
        out["node"] = {"height": int(res["sync_info"]["latest_block_height"]),
                       "catching_up": res["sync_info"]["catching_up"],
                       "latest_block_time": res["sync_info"]["latest_block_time"]}
        out["connected"] = g.connected_peers()
    except Exception as e:
        out["error"] = str(e)
    return out


def ports():
    s = ctl.settings
    out = [f"UDP {ctl.router.settings.get('public_port')} (llarpd relay)",
           f"TCP {s['ledger_p2p_port']} (ledger P2P)"]
    if state["share_ledger_rpc"]:
        out.append(f"TCP {s['ledger_rpc'].rsplit(':', 1)[-1]} (ledger RPC, for clients and wallets)")
    if state["gateway_on"]:
        out += [f"TCP {LEASE_GOSSIP_PORT} (lease gossip)", f"TCP {GATEWAY_P2P.rsplit(':', 1)[-1]} (P2Pool, optional)"]
    return out


def gateway_status():
    g = ctl.gateway
    st = g.status()
    problems = []
    if state["gateway_on"] and not st["running"]:
        try:
            problems = g.problems()
        except Exception as e:  # noqa: BLE001
            problems = [str(e)]
    return {
        "on": state["gateway_on"],
        "running": st["running"],
        "address": f"{ctl.snode_address()}:{GATEWAY_PORT}" if ctl.snode_address() else None,
        "clients": len(st.get("clients") or []),
        "accepted": st.get("accepted", 0),
        "leases_issued": (st.get("leases") or {}).get("issued", 0),
        "wallet": st.get("wallet"),
        "lease_problem": st.get("lease_problem"),
        "leases_running": ctl.leases.status()["running"],
        "leases_enforced": ctl.leases_enforced(),
        "exempt": ctl.leases.exempt(),
        "monero_nodes": ctl.settings["gateway_remote_nodes"],
        "error": backoff.get("gateway", {}).get("error") or ("; ".join(problems) or None),
    }


def bootstrap_file():
    f = ctl.router.data_dir() / "self.signed"
    return f if f.is_file() and f.stat().st_size > 0 else None


def tail(path, max_bytes=64 * 1024):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            text = f.read().decode(errors="replace")
    except OSError:
        return ""
    return text.split("\n", 1)[-1] if size > max_bytes else text


def log_files():
    g = ctl.ledger
    return {
        "router": llarp_core.LOG_FILE,
        "ledger": g.home / "ledgerd.log",
        "cometbft": g.home / "cometbft.log",
        "checker": ctl.ledger.checker.log_file,
        "gateway": ctl.gateway.home / "gateway.log",
        "p2pool": ctl.gateway.home / "p2pool.log",
        "leases": ctl.leases.home / "leases.log",
    }


# ---------------------------------------------------------------- actions


def api(method, path, body):
    if method == "GET":
        if path == "/api/status":
            return status()
        if path == "/api/nodes":
            cur = pool.current()
            return {"current": remotes.key(cur) if cur else None, "custom": state["nodes"] is not None,
                    "nodes": [{"entry": remotes.fmt(n), "key": remotes.key(n),
                               **(pool.state["checks"].get(remotes.key(n)) or {})} for n in pool.nodes]}
        if path == "/api/log":
            name = body.get("name") or "service"
            if name == "service":
                return {"text": "\n".join(logbuf)}
            files = log_files()
            if name not in files:
                raise ValueError(f"no log called {name}: service, {', '.join(files)}")
            return {"text": tail(files[name], int(body.get("bytes") or 64 * 1024))}
        if path == "/api/ledger/peers":
            return ledger_peers()
        if path == "/api/genesis":
            return json.loads(ctl.ledger.genesis_file().read_text())
        if path == "/api/bootstrap":
            f = bootstrap_file()
            if not f:
                raise ValueError("the router hasn't made its contact yet: start it once")
            return {"base64": __import__("base64").b64encode(f.read_bytes()).decode()}
        raise LookupError(path)

    g = ctl.ledger
    result = {}
    if path == "/api/router":
        state["router_on"] = bool(body.get("on"))
        save_state()
        reset("router")
    elif path == "/api/router/public":
        if body.get("ip") == "auto":
            ctl.router.set_setting("public_ip", llarp_core.detect_public_ip())
        elif body.get("ip") is not None:
            ctl.router.set_setting("public_ip", body["ip"])
        if body.get("port"):
            ctl.router.set_setting("public_port", int(body["port"]))
        ctl.router.stop()
        reset("router")
    elif path == "/api/router/restart":
        ctl.router.stop()
        reset("router")
    elif path == "/api/ledger/create":
        if not ctl.router_key().exists():
            raise ValueError("the router hasn't made the snode key yet: wait for it to start")
        sync_ledger_address()
        g.init_devnet(epoch_blocks=body.get("epoch_blocks", 20), payees=body.get("payees", 3),
                      stake=str(body.get("stake", "50")), operator_pct=body.get("operator_pct", 25),
                      max_contributors=body.get("max_contributors", 10), keyfile=ctl.router_key(),
                      min_validators=body.get("min_validators", 4))
        log("created a new ledger")
        reset("ledger")
    elif path == "/api/ledger/join":
        if g.local():
            raise ValueError(f"this server already has a ledger node ({ctl.settings['ledger_chain_id']}). To keep "
                             "its data and go on syncing from other peers: xmr-snode ledger reconnect --peer …")
        if not ctl.router_key().exists():
            raise ValueError("the router hasn't made the snode key yet: wait for it to start")
        peers = [p.strip() for p in str(body.get("peers", "")).replace(",", "\n").splitlines() if p.strip()]
        if not peers:
            raise ValueError("give at least one peer: <node id>@<host>:<port>")
        sync_ledger_address()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write(body.get("genesis", ""))
        try:
            g.join(f.name, peers, ctl.router_key())
        finally:
            os.unlink(f.name)
        log(f"joined ledger {ctl.settings['ledger_chain_id']}")
        reset("ledger")
    elif path == "/api/ledger/reconnect":
        # keep the chain data; point the node at its peers again and restart it, so it
        # carries on syncing from the last block it stored
        if not g.local():
            raise ValueError("no ledger node here yet: xmr-snode ledger join --genesis … --peer …")
        new = [p.strip() for p in body.get("peers") or [] if p.strip()]
        peers = new if body.get("replace") else g.persistent_peers() + new
        if not peers:
            raise ValueError("no peers to connect to: give one with --peer <node id>@<host>:<port>")
        height = stored_height()  # while it's still up
        g.set_peers(peers)
        forgot = g.forget_addrbook() if body.get("fresh_addrbook", True) else False
        g.stop()
        reset("ledger")
        result = {"peers": g.persistent_peers(), "height": height, "addrbook_reset": forgot}
        log(f"ledger reconnecting to {len(result['peers'])} peer(s) from height {result['height']}")
    elif path == "/api/ledger/share":
        state["share_ledger_rpc"] = bool(body.get("on"))
        save_state()
        ctl.settings.values["ledger_rpc_listen"] = "0.0.0.0" if state["share_ledger_rpc"] else "127.0.0.1"
        ctl.settings.save()
        g.reconfigure()
        g.stop()
        reset("ledger")
    elif path == "/api/ledger/restart":
        g.stop()
        reset("ledger")
    elif path == "/api/prepare":
        result = {"line": prepare(body)}
    elif path == "/api/deregister":
        result = {"output": g.deregister(keyfile=ctl.router_key())}
        log("deregistration sent")
    elif path == "/api/gateway":
        on = bool(body.get("on"))
        if on and not ctl.snode_pubkey():
            raise ValueError("the router hasn't made the snode key yet: wait for it to start")
        if on and not pool.zmq_nodes(healthy_only=False):
            raise ValueError("no node on the list has a ZMQ feed, which P2Pool needs: "
                             "add one with `xmr-snode nodes add host:rpc_port:zmq_port`")
        if on and tun_problem():
            raise ValueError(tun_problem())
        state["gateway_on"] = on
        save_state()
        reset("gateway")
        if on:
            log("mining gateway turned on")
        else:
            gateway_stop()
            log("mining gateway turned off")
    elif path == "/api/exempt":
        on = bool(body.get("on"))
        if ctl.set_exempt(body.get("id"), on, body.get("note")):
            ctl.router.stop()  # the watchdog starts it again with the new setting
            reset("router")
        result = {"exempt": ctl.leases.exempt()}
        log(f"SNApp server {str(body.get('id')).strip()[:12]}… {'needs no lease here' if on else 'needs a lease again'}")
    elif path == "/api/enforce":
        if not body.get("on") and state["gateway_on"]:
            raise ValueError("turn the mining gateway off first: its lease checks need the ledger's snode list")
        result = {"version": ctl.set_ledger_enforcement(bool(body.get("on")))}
        ctl.router.stop()
        reset("router")
    elif path == "/api/nodes":
        result = nodes_action(body)
    else:
        raise LookupError(path)
    return result


def nodes_action(body):
    """add / remove / use / reset / check the remote node list."""
    action = body.get("action")
    if action == "check":
        node_event.set()
        tick_nodes(force=True)
        return {}
    if action == "use":
        n = pool.use(body.get("node", ""))
        apply_node(n)
        save_state()
        ctl.ledger.stop()
        reset("ledger")
        log(f"Monero node chosen by hand: {remotes.fmt(n)}")
        return {"node": remotes.fmt(n)}
    entries = list(node_list())
    if action == "add":
        n = remotes.parse(body.get("node", ""))
        if any(remotes.key(remotes.parse(e)) == remotes.key(n) for e in entries):
            raise ValueError(f"{remotes.key(n)} is already on the list")
        entries.append(remotes.fmt(n))
    elif action == "remove":
        want = body.get("node", "")
        keep = [e for e in entries if remotes.parse(e)["host"] != want and remotes.key(remotes.parse(e)) != want]
        if len(keep) == len(entries):
            raise ValueError(f"{want} isn't on the list")
        if not keep:
            raise ValueError("that's the last node on the list: add another first")
        entries = keep
    elif action == "reset":
        entries = None
    else:
        raise ValueError("action is add, remove, use, reset or check")
    state["nodes"] = entries
    make_pool()
    if not pool.current():
        state["node_state"].pop("current", None)
    save_state()
    node_event.set()
    log(f"remote node list {'reset to the defaults' if entries is None else 'changed'}")
    return {"nodes": node_list()}


def prepare(body):
    if not ctl.router_key().exists():
        raise ValueError("the router hasn't made the snode key yet: wait for it to start")
    operator = (body.get("operator") or "").strip()
    if not operator:
        raise ValueError("give the operator's primary address (from their XMR LLARP Wallet)")
    if not body.get("amount"):
        raise ValueError("give the operator's stake")
    reserves = [f"{r['address'].strip()}={r['amount']}" for r in body.get("reserves") or [] if r.get("address")]
    return ctl.ledger.prepare(ctl.router_key(), operator, body.get("amount", ""), body.get("fee", "0"), reserves,
                              body.get("expiry_days", 13))


# ---------------------------------------------------------------- HTTP on a unix socket


class Handler(BaseHTTPRequestHandler):
    server_version = "xmr-llarp-snode-vps"

    def log_message(self, fmt, *args):
        pass

    def send(self, code, data):
        raw = json.dumps(data, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 2 << 20:
            raise ValueError("request too large")
        body = json.loads(self.rfile.read(length) or b"{}")
        return body if isinstance(body, dict) else {}

    def do_GET(self):
        self.handle_api("GET")

    def do_POST(self):
        self.handle_api("POST")

    def handle_api(self, method):
        path = self.path.split("?", 1)[0]
        try:
            body = self.body()
            if method == "GET" and path != "/api/nodes":
                result = api(method, path, body)
            elif path == "/api/nodes" and body.get("action") == "check":
                result = api(method, path, body)  # network calls: not under the lock
            else:
                with lock:
                    result = api(method, path, body)
        except LookupError:
            return self.send(404, {"error": "not found"})
        except (*Error, OSError) as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            log(f"API error on {path}: {e!r}")
            return self.send(500, {"error": f"internal error: {e}"})
        self.send(200, result)


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        conn, _ = super().get_request()
        return conn, ("local", 0)


def main():
    os.umask(0o007)
    setup()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    SOCKET_PATH.unlink(missing_ok=True)
    server = UnixHTTPServer(str(SOCKET_PATH), Handler)
    os.chmod(SOCKET_PATH, 0o660)
    log(f"control socket {SOCKET_PATH}")
    node_event.set()  # check the nodes right away
    threading.Thread(target=watchdog, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
