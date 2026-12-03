"""Settings for the wallet part. The router keeps its own settings in llarp_core (under
CONFIG_DIR / "router"), exactly as LLARP Control does."""

import glob
import json
import os
import shutil
import threading
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "xmr-llarp-snode"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
STATE_FILE = CONFIG_DIR / "state.json"

# per network:
#   daemon_port   monerod's RPC port
#   wallet_port   our own monero-wallet-rpc (localhost only)
#   checker_port  the ledger's proof-checking wallet service (localhost only)
#   flag          monero-wallet-rpc's network flag
#   nettype       what monerod reports in get_info
#   address_net   the address format (and the ledger's monero_network)
# Wallet ports avoid monerod's ZMQ/restricted ports and p2pool's 18083. "regtest" is for
# development: a private `monerod --regtest` chain, which uses mainnet-format addresses.
NETWORKS = {
    "stagenet": {"daemon_port": 38081, "wallet_port": 38093, "checker_port": 38094, "flag": "--stagenet",
                 "nettype": "stagenet", "address_net": "stagenet"},
    "testnet": {"daemon_port": 28081, "wallet_port": 28093, "checker_port": 28094, "flag": "--testnet",
                "nettype": "testnet", "address_net": "testnet"},
    "mainnet": {"daemon_port": 18081, "wallet_port": 18093, "checker_port": 18094, "flag": None,
                "nettype": "mainnet", "address_net": "mainnet"},
    "regtest": {"daemon_port": 18081, "wallet_port": 18095, "checker_port": 18096, "flag": None,
                "nettype": "fakechain", "address_net": "mainnet"},
}


def find_wallet_rpc():
    """monero-wallet-rpc on PATH, or the newest one in an unpacked ~/monero-* release
    (the GUI bundle keeps it in extras/)."""
    found = shutil.which("monero-wallet-rpc")
    if found:
        return found
    home = str(Path.home())
    candidates = glob.glob(f"{home}/monero-*/monero-wallet-rpc") + glob.glob(f"{home}/monero-*/extras/monero-wallet-rpc")
    candidates = [c for c in candidates if os.access(c, os.X_OK)]
    if candidates:
        return max(candidates, key=os.path.getmtime)
    return "/usr/local/bin/monero-wallet-rpc"


DEFAULT_SETTINGS = {
    "network": "stagenet",
    # the existing Monero node (monerod); this program never starts or configures it
    "daemon_host": "127.0.0.1",
    "daemon_port": None,  # None: the network's default
    "daemon_login": "",  # user:password, if the node asks for one
    "daemon_ssl": False,
    # None: trusted when the node is on this machine or the local network, else untrusted
    "daemon_trusted": None,
    # socks proxy for the wallet's connection to the node ([ip:]port), e.g. Tor
    "daemon_proxy": "",
    "wallet_rpc": find_wallet_rpc(),
    "wallet_dir": str(CONFIG_DIR / "wallets"),
    "wallet_name": "snode",
    "wallet_port": None,  # None: the network's default
    # the snode ledger (llarp-ledgerd + CometBFT). Ports differ from xbt-llarp-snode's
    # ledger, so both can run on one machine.
    "cometbft": shutil.which("cometbft") or str(Path.home() / "go" / "bin" / "cometbft"),
    "ledgerd": str(Path(__file__).resolve().parent.parent / "ledgerd" / "bin" / "llarp-ledgerd"),
    "ledger_home": str(CONFIG_DIR / "ledger"),
    "ledger_chain_id": "llarp-monero-devnet",
    "ledger_rpc": "http://127.0.0.1:26667",  # the ledger node to use: this one, or another snode's
    "ledger_p2p_port": 26666,
    # where the ledger's peer-to-peer port listens, and the host other snodes reach it at
    # (127.0.0.1 keeps a devnet private; use 0.0.0.0 and your public host for a real ledger)
    "ledger_p2p_listen": "127.0.0.1",
    # where the ledger node's RPC listens: 0.0.0.0 shares it on the LAN, so desktop
    # wallets can use this snode's ledger (the Umbrel app does)
    "ledger_rpc_listen": "127.0.0.1",
    "ledger_p2p_external": "",
    "checker_port": None,  # None: the network's default
    # M6: llarpd patched to use only snodes the ledger lists (llarpd/build.sh), and the
    # list llarp-ledgerd keeps for it
    "llarpd_patched": str(Path(__file__).resolve().parent.parent / "llarpd" / "bin" / "llarpd"),
    "ledger_whitelist": str(CONFIG_DIR / "ledger" / "whitelist.txt"),
    "ledger_abci": "tcp://127.0.0.1:26668",
}


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, data):
    """Atomic replace through a temp file unique to this writer, readable by its owner only."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds RPC passwords
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=2))
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_private(path, text):
    """A text file only its owner can read (configs and passwords)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(path, 0o600)  # in case it already existed with wider permissions


class Settings:
    def __init__(self):
        self.values = {}
        self.reload()

    def reload(self):
        values = dict(DEFAULT_SETTINGS)
        values.update(read_json(SETTINGS_FILE, {}))
        self.values = values

    def save(self):
        write_json(SETTINGS_FILE, self.values)

    def __getitem__(self, key):
        return self.values[key]

    def set(self, key, value):
        if key not in DEFAULT_SETTINGS:
            raise KeyError(f"unknown setting: {key}")
        if key == "network" and value not in NETWORKS:
            raise ValueError(f"network must be one of: {', '.join(NETWORKS)}")
        if key in ("daemon_port", "wallet_port", "ledger_p2p_port", "checker_port") and value not in (None, ""):
            value = int(value)
        if key in ("daemon_ssl", "daemon_trusted") and isinstance(value, str):
            low = value.lower()
            if low not in ("true", "false", "yes", "no", "on", "off", "1", "0"):
                raise ValueError(f"{key} must be true or false")
            value = low in ("true", "yes", "on", "1")
        if key == "wallet_name" and value and ("/" in value or value.startswith(".")):
            raise ValueError("wallet_name is a file name, not a path")
        self.values[key] = value
        self.save()

    @property
    def net(self):
        return NETWORKS[self.values["network"]]

    def daemon_port(self):
        return self.values["daemon_port"] or self.net["daemon_port"]

    def daemon_address(self):
        return f"{self.values['daemon_host']}:{self.daemon_port()}"

    def wallet_dir(self):
        """One folder per network, so a stagenet wallet can never be opened on mainnet."""
        return Path(self.values["wallet_dir"]).expanduser() / self.values["network"]
