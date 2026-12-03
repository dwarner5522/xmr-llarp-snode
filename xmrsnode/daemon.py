"""Checks on the existing Monero node (monerod). This program never starts, configures or
manages monerod; it only asks it questions."""

import ipaddress
import socket

from .rpc import MoneroRpc, RpcError

# the wallet refuses to work with a node that's this far behind its peers anyway, but the
# message from monerod is clearer when we say it first
SYNC_SLACK = 2  # blocks


def daemon_rpc(settings, timeout=15):
    s = settings
    return MoneroRpc(s["daemon_host"], s.daemon_port(), login=s["daemon_login"], use_ssl=s["daemon_ssl"], timeout=timeout)


def is_local(host):
    """True when the node is on this machine or the local network."""
    try:
        addrs = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addrs = {ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, None)}
        except (OSError, ValueError):
            return False
    return bool(addrs) and all(a.is_loopback or a.is_private for a in addrs)


def trusted(settings):
    """Whether the wallet should treat the node as trusted. A trusted node learns which of
    its outputs the wallet owns (for spent-key checks and faster sync), so only a node the
    user runs should be trusted."""
    if settings["daemon_trusted"] is not None:
        return bool(settings["daemon_trusted"])
    return is_local(settings["daemon_host"])


def check(rpc, network, nettype=None):
    """(info, problems) for the node. info is None when the node can't be reached.
    nettype is what monerod should report (default: the network's name)."""
    nettype_wanted = nettype or network
    try:
        gi = rpc.get("/get_info")
    except RpcError as e:
        return None, [str(e)]
    nettype = gi.get("nettype") or next((n for n in ("mainnet", "stagenet", "testnet") if gi.get(n)), "unknown")
    height = gi.get("height", 0)
    target = gi.get("target_height") or height
    info = {
        # restricted (public) nodes leave the version out
        "version": gi.get("version") or ("hidden" if gi.get("restricted") else "unknown"),
        "nettype": nettype,
        "height": height,
        "target_height": target,
        "synchronized": bool(gi.get("synchronized")),
        "restricted": bool(gi.get("restricted")),
        "offline": bool(gi.get("offline")),
        "busy_syncing": bool(gi.get("busy_syncing")),
        "database_size": gi.get("database_size"),
        "outgoing": gi.get("outgoing_connections_count"),
        "incoming": gi.get("incoming_connections_count"),
    }
    problems = []
    if nettype != nettype_wanted:
        problems.append(f"the node is on {nettype}, but this snode is set to {network}")
    if info["offline"] and nettype != "fakechain":  # a private regtest chain has no peers
        problems.append("the node is offline (no peers)")
    if not info["synchronized"] or target - height > SYNC_SLACK:
        problems.append(f"the node is still syncing: block {height} of {target}")
    return info, problems
