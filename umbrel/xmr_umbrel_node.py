#!/usr/bin/env python3
"""XMR LLARP Snode for Umbrel: runs the snode and serves the control page's API.

One process supervises everything, through the same SnodeController as xmr-snodectl:
  - llarpd in relay mode (the M6 build, which can follow the ledger's snode list)
  - the ledger node: cometbft, llarp-ledgerd, and a monero-wallet-rpc used only to check
    reserve and payment proofs (an empty throwaway wallet; it holds no funds)
  - optionally the mining gateway (G1-G3), so clients can pay for access by mining: the
    patched P2Pool on the Monero app's node (full RPC and its ZMQ feed), the stratum proxy
    on the relay's tun address, and the lease service; the relay then checks access leases

There's no snode wallet here: the snode is registered, staked and paid like any other,
from the operator's XMR LLARP Wallet. This app makes the snode's signed registration line
for the operator to paste into that wallet.

It runs on the host network: llarpd needs a public UDP port and the ledger node a public
TCP port. The HTTP API listens only on a unix socket in the app's data dir; the `web`
service (umbrel_bridge.py) hands that socket to Umbrel's app proxy, so the control page is
reachable only through the Umbrel login.

Works the same on umbrelOS 0.5.4 and 1.x: everything it needs comes from the Monero app's
exported variables (MONERO_*) and the app's data dir.
"""

import ipaddress
import json
import os
import signal
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler
from pathlib import Path

DATA = Path(os.environ.get("XMR_DATA", "/data"))
os.environ.setdefault("XDG_CONFIG_HOME", str(DATA / "config"))
APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR.parent))

from xmrsnode import llarp_core  # noqa: E402
from xmrsnode.core import SnodeController  # noqa: E402
from xmrsnode.gateway import GatewayError  # noqa: E402
from xmrsnode.leases import LeaseError  # noqa: E402
from xmrsnode.ledger import PREPARED_FILE, LedgerError  # noqa: E402
from xmrsnode.settings import NETWORKS  # noqa: E402
from xmrsnode.wallet import WalletError  # noqa: E402 - the ledger's proof checker

ENV = os.environ.get
SOCKET_PATH = Path(ENV("XMR_SOCKET", str(DATA / "run" / "ui.sock")))
STATE_FILE = DATA / "umbrel.json"
WEB_DIR = APP_DIR / "web"
OUR_CONF_D = "45-umbrel.ini"
# dwarner-llarp may run its own llarpd on this host: stay off its UDP port (1090), its
# DNS (127.3.2.1:53) and its API port (1190)
DEFAULT_LLARP_PORT = int(ENV("LLARP_PORT", "1091"))
LLARP_DNS_BIND = ENV("LLARP_DNS_BIND", "127.0.0.1:15353")
LLARP_API_BIND = ENV("LLARP_API_BIND", "tcp://127.0.0.1:1191")
# the mining gateway: the relay's tun (clients reach the stratum proxy at its address) and
# P2Pool's sidechain port, clear of P2Pool apps on the same host (37888/37889)
GATEWAY_IFNAME = ENV("GATEWAY_IFNAME", "xmrsnode0")
GATEWAY_IFADDR = ENV("GATEWAY_IFADDR", "10.68.0.1/16")
GATEWAY_PORT = 3340  # the client's gateway_port
GATEWAY_P2P = ENV("GATEWAY_P2P", "0.0.0.0:37894")
LEASE_GOSSIP_PORT = int(ENV("LEASE_GOSSIP_PORT", "3346"))
TICK = 3

Error = (llarp_core.LlarpError, WalletError, LedgerError, GatewayError, LeaseError, ValueError)

lock = threading.RLock()
ctl = None
state = {
    "router_on": True,
    "share_ledger_rpc": True,  # desktop wallets on the LAN may use this ledger node
    "gateway_on": False,  # the mining gateway; P2Pool needs about 2.5 GB of memory
}
logbuf = deque(maxlen=400)
backoff = {}  # component -> {"next": t, "failures": n, "error": text}


def log(msg):
    line = f"[xmr-umbrel] {msg}"
    print(line, flush=True)
    logbuf.append(time.strftime("%H:%M:%S ") + msg)


def save_state():
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


# ---------------------------------------------------------------- setup


def network():
    net = (ENV("MONERO_NETWORK") or "mainnet").strip().lower()
    if net not in NETWORKS:
        raise SystemExit(f"MONERO_NETWORK={net!r} isn't one of {', '.join(NETWORKS)}")
    return net


def setup():
    """Point every part at this Umbrel: its Monero node, our binaries and data dir."""
    global ctl
    (DATA / "run").mkdir(parents=True, exist_ok=True)
    try:
        state.update(json.loads(STATE_FILE.read_text()))
    except (OSError, ValueError):
        save_state()
    ctl = SnodeController()
    s = ctl.settings
    user, pw = ENV("MONERO_RPC_USER", ""), ENV("MONERO_RPC_PASS", "")
    s.values.update(
        network=network(),
        daemon_host=ENV("MONERO_HOST", "127.0.0.1"),
        daemon_port=int(ENV("MONERO_RPC_PORT")) if ENV("MONERO_RPC_PORT") else None,
        daemon_login=f"{user}:{pw}" if user else "",
        daemon_ssl=False,
        daemon_trusted=True,  # the Umbrel's own node
        daemon_proxy="",
        ledger_p2p_listen="0.0.0.0",
        ledger_rpc_listen="0.0.0.0" if state["share_ledger_rpc"] else "127.0.0.1",
        # the gateway: P2Pool on the Monero app's node (the daemon settings above)
        gateway_monerod="",
        gateway_zmq_port=int(ENV("MONERO_ZMQ_PORT") or 18083),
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

    r = ctl.router
    r.settings["llarpd"] = s["llarpd_patched"]
    r.settings["router_mode"] = True
    r.settings["exit_node"] = False
    r.settings["use_exit"] = None
    r.settings.setdefault("public_port", DEFAULT_LLARP_PORT)
    if r.settings.get("public_port") == 1090:  # the copied default; 1090 is dwarner-llarp's
        r.settings["public_port"] = DEFAULT_LLARP_PORT
    r.save()
    known = {b["name"] for b in r.settings["bootstraps"]} | {Path(b["file"]).name for b in r.settings["bootstraps"]}
    for f in r.bundled_bootstraps():
        if f.name not in known:
            try:
                r.add_bootstrap_path(f)
            except llarp_core.LlarpError as e:
                log(f"bundled bootstrap {f.name}: {e}")
    try:
        r.update_bundled_bootstraps()
    except llarp_core.LlarpError as e:
        log(f"bootstraps: {e}")
    cfg = Path(r.settings["config"])
    if not cfg.exists():
        r.generate_config()
        log(f"generated {cfg}")
    write_router_conf()
    ctl.update_enforce_conf()  # settings from an older version
    log(f"network {s['network']}; Monero node {s.daemon_address()}; llarpd UDP {r.settings['public_port']}")


def write_router_conf():
    """Our conf.d file. Returns True when it changed (the router must restart to see it)."""
    path = ctl.router.data_dir() / "conf.d" / OUR_CONF_D
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        "# written by XMR LLARP Snode for Umbrel: stay clear of dwarner-llarp on the same host\n"
        f"[dns]\nbind={LLARP_DNS_BIND}\n[api]\nbind={LLARP_API_BIND}\n"
    )
    if state["gateway_on"]:
        # clients reach the gateway's stratum proxy at this snode's own address, which
        # llarpd delivers on its tun
        text += f"[network]\ntype=tun\nifname={GATEWAY_IFNAME}\nifaddr={GATEWAY_IFADDR}\n"
    if not path.exists() or path.read_text() != text:
        path.write_text(text)
        return True
    return False


def route_net(dest_hex, mask_hex):
    """A /proc/net/route destination and mask (little-endian hex) as a network."""
    dest = ipaddress.IPv4Address(struct.pack("<I", int(dest_hex, 16)))
    mask = ipaddress.IPv4Address(struct.pack("<I", int(mask_hex, 16)))
    return ipaddress.ip_network(f"{dest}/{mask}", strict=False)


def tun_problem():
    """Why the relay can't have a tun for the gateway, or None."""
    if not os.path.exists("/dev/net/tun"):
        return "no /dev/net/tun in the container (the app's compose file must pass it, with NET_ADMIN)"
    net = ipaddress.ip_network(GATEWAY_IFADDR, strict=False)
    try:
        routes = Path("/proc/net/route").read_text().splitlines()[1:]
    except OSError:
        return None
    for line in routes:
        f = line.split()
        if len(f) < 8 or f[0] == GATEWAY_IFNAME or f[1] == "00000000":
            continue
        if route_net(f[1], f[7]).overlaps(net):
            return f"{GATEWAY_IFADDR} is already used on this host by {f[0]}: set GATEWAY_IFADDR to a free range"
    return None


def public_ip():
    r = ctl.router.settings
    return r.get("public_ip") or llarp_core.host_public_ipv4() or ""


def prepare_router():
    """Behind NAT a relay must be told its public IP: detect it once."""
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
    """The ledger node advertises the same public address as the relay."""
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
    b["error"] = str(err)
    log(f"{name}: {err} (retrying in {delay}s)")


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
        failed("router", r.exit_reason() or "llarpd stopped unexpectedly (see its log)")
    elif running and time.time() - backoff.get("router", {}).get("started", 0) > 120:
        backoff.setdefault("router", {})["failures"] = 0  # it stayed up: reset the backoff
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
    if not g.local() or not due("ledger"):
        return
    pids = g.pids()
    if all(pids.values()):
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
    """Stop the gateway and the lease checks, and take the lease key off the ledger."""
    g = ctl.gateway
    g.stop()
    problem = g.withdraw_lease_key()
    if problem:
        log(f"gateway: {problem}")
    ctl.set_lease_enforcement(False)
    ctl.leases.stop()
    if write_router_conf():
        ctl.router.stop()  # the watchdog starts it again without the tun
        reset("router")


def tick_gateway():
    """With the gateway on: the lease service, lease checks in the relay (they need the
    ledger's snode list), then P2Pool and the stratum proxy. The relay restarts once to
    pick up the tun and the lease checks."""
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
        if not all(ctl.gateway.pids().values()):
            ctl.gateway.start()
            log(f"mining gateway started: stratum proxy on {ctl.settings['gateway_listen']}")
        else:
            problem, changed = ctl.gateway.ensure_lease_key()
            if changed:
                log(f"gateway leases: {problem}" if problem else "gateway lease key is on the ledger: issuing leases")
        ok("gateway")
    except (GatewayError, LeaseError, LedgerError, llarp_core.LlarpError) as e:
        failed("gateway", e)


def watchdog():
    while True:
        for step in (tick_router, tick_ledger, tick_gateway):
            try:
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

_cache = {"at": 0.0, "value": None}


def status():
    if _cache["value"] and time.time() - _cache["at"] < 2:
        return _cache["value"]
    s, r, g = ctl.settings, ctl.router, ctl.ledger
    rst = r.status()
    try:
        d = ctl.daemon_status()
    except Exception as e:  # noqa: BLE001
        d = {"ok": False, "address": s.daemon_address(), "info": None, "problems": [str(e)]}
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
    value = {
        "network": s["network"],
        "monero": {"ok": d["ok"], "address": d["address"], "info": d["info"], "problems": d["problems"]},
        "router": {
            "on": state["router_on"],
            "running": rst["running"],
            "uptime": llarp_core.format_uptime(rst["uptime"]) if rst.get("uptime") else None,
            "address": ctl.snode_address(),
            "pubkey": pk,
            "public_ip": public_ip(),
            "public_port": r.settings.get("public_port"),
            "error": None if rst["running"] else (backoff.get("router", {}).get("error") or r.startup_problem()),
            "version": llarpd_version(),
            "enforced": ctl.ledger_enforced(),
            "bootstrap": bool(bootstrap_file()),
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
            "prepared": PREPARED_FILE.read_text().strip() if PREPARED_FILE.exists() else None,
        },
        "gateway": gateway_status(),
        "log": list(logbuf)[-12:],
    }
    _cache.update(at=time.time(), value=value)
    return value


def gateway_status():
    g = ctl.gateway
    st = g.status()
    problems = []
    if state["gateway_on"] and not st["running"]:
        try:
            problems = g.problems()
        except Exception as e:  # noqa: BLE001
            problems = [str(e)]
    leases = ctl.leases.status()
    return {
        "on": state["gateway_on"],
        "running": st["running"],
        "listen": st["listen"],
        "address": f"{ctl.snode_address()}:{GATEWAY_PORT}" if ctl.snode_address() else None,
        "clients": len(st.get("clients") or []),
        "accepted": st.get("accepted", 0),
        "leases_issued": (st.get("leases") or {}).get("issued", 0),
        "issuing": (st.get("leases") or {}).get("issuing", False),
        "wallet": st.get("wallet"),
        "refusing": st.get("refusing"),
        "lease_problem": st.get("lease_problem"),
        "leases_running": leases["running"],
        "leases_enforced": ctl.leases_enforced(),
        "exempt": ctl.leases.exempt(),
        "sidechain": ctl.settings["gateway_sidechain"],
        "error": backoff.get("gateway", {}).get("error") or ("; ".join(problems) or None),
    }


_version = None


def bootstrap_file():
    """llarpd's self.signed, once it has made one."""
    f = ctl.router.data_dir() / "self.signed"
    return f if f.is_file() and f.stat().st_size > 0 else None


def llarpd_version():
    global _version
    if _version is None:
        try:
            out = subprocess.run([ctl.settings["llarpd_patched"], "--version"], capture_output=True, text=True, timeout=10)
            _version = (out.stdout or out.stderr).strip().splitlines()[0]
        except (OSError, IndexError, subprocess.TimeoutExpired):
            _version = "unknown"
    return _version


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
        "gateway": ctl.gateway.home / "gateway.log",
        "p2pool": ctl.gateway.home / "p2pool.log",
        "leases": ctl.leases.home / "leases.log",
    }


# ---------------------------------------------------------------- actions


def api(method, path, body):
    if method == "GET":
        if path == "/api/status":
            return status()
        if path == "/api/log":
            return {"logs": {k: tail(v) for k, v in log_files().items()}, "service": "\n".join(logbuf)}
        if path == "/api/genesis":
            return json.loads(ctl.ledger.genesis_file().read_text())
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
            ctl.router.set_setting("public_port", body["port"])
        ctl.router.stop()
        reset("router")
    elif path == "/api/router/restart":
        ctl.router.stop()
        reset("router")
    elif path == "/api/ledger/create":
        if not ctl.router_key().exists():
            raise ValueError("start the router once first: the ledger uses the snode's key")
        sync_ledger_address()
        g.init_devnet(epoch_blocks=body.get("epoch_blocks", 20), payees=body.get("payees", 3),
                      stake=str(body.get("stake", "50")), operator_pct=body.get("operator_pct", 25),
                      max_contributors=body.get("max_contributors", 10), keyfile=ctl.router_key(),
                      min_validators=body.get("min_validators", 4))
        log("created a new ledger")
        reset("ledger")
    elif path == "/api/ledger/join":
        if not ctl.router_key().exists():
            raise ValueError("start the router once first: the ledger uses the snode's key")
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
            raise ValueError("start the router once first: the gateway signs with the snode's key")
        state["gateway_on"] = on
        save_state()
        reset("gateway")
        if on:
            problem = tun_problem()
            if problem:
                state["gateway_on"] = False
                save_state()
                raise ValueError(problem)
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
        version = ctl.set_ledger_enforcement(bool(body.get("on")))
        ctl.router.stop()  # the watchdog starts it again with the new setting
        reset("router")
        result = {"version": version}
    else:
        raise LookupError(path)
    _cache["value"] = None
    return result


def prepare(body):
    """Sign a registration with the snode key. The operator pastes the line into their XMR
    LLARP Wallet, which adds the operator's reserve proof and sends it to the ledger."""
    if not ctl.router_key().exists():
        raise ValueError("start the router once first: llarpd makes the snode key")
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
    server_version = "xmr-llarp-snode-umbrel"

    def log_message(self, fmt, *args):
        pass

    def send(self, code, data, ctype="application/json", filename=None):
        raw = data if isinstance(data, bytes) else json.dumps(data, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self.send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/icon.svg":
            return self.send(200, (WEB_DIR / "icon.svg").read_bytes(), "image/svg+xml")
        if path == "/api/bootstrap":
            # this relay's signed router contact: XMR LLARP Clients bootstrap from it (it's
            # public: llarpd gossips it to every peer)
            rc = bootstrap_file()
            if not rc:
                return self.send(404, {"error": "the router hasn't made its contact yet: start it once"})
            return self.send(200, rc.read_bytes(), "application/octet-stream", "xmr-llarp-snode.signed")
        self.handle_api("GET", path, {})

    def do_POST(self):
        # JSON only: browsers can't send that cross-site without a preflight we never answer
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            return self.send(415, {"error": "expected application/json"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > 2 << 20:
            return self.send(413, {"error": "request too large"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self.send(400, {"error": "invalid JSON"})
        self.handle_api("POST", self.path.split("?", 1)[0], body if isinstance(body, dict) else {})

    def handle_api(self, method, path, body):
        try:
            if method == "GET":
                result = api(method, path, body)  # reads only; never waits for the watchdog
            else:
                with lock:
                    result = api(method, path, body)
        except LookupError:
            return self.send(404, {"error": "not found"})
        except Error as e:
            return self.send(400, {"error": str(e)})
        except OSError as e:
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
    setup()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    SOCKET_PATH.unlink(missing_ok=True)
    server = UnixHTTPServer(str(SOCKET_PATH), Handler)
    os.chmod(SOCKET_PATH, 0o660)
    log(f"control API on {SOCKET_PATH}")
    threading.Thread(target=watchdog, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
