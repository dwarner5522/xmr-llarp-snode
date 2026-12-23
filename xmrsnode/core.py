"""SnodeController: the router, the Monero node checks and the wallet behind one object,
shared by the GUI and xmr-snodectl."""

import subprocess
from pathlib import Path

from . import llarp_core
from .daemon import check, daemon_rpc, trusted
from .gateway import Gateway
from .leases import LeaseService
from .ledger import Ledger, LedgerError
from .settings import Settings
from .wallet import Wallet, WalletError


class SnodeController:
    def __init__(self):
        self.settings = Settings()
        self.router = llarp_core.Controller()
        self.wallet = Wallet(self.settings)
        self.ledger = Ledger(self.settings, self.wallet)
        self.gateway = Gateway(self.settings, self.router_key())
        self.leases = LeaseService(self.settings, self.router_key())

    def router_key(self):
        """The snode's identity key (llarpd creates it on first start)."""
        return self.router.data_dir() / "identity.key"

    # ---- M6: the router only uses snodes the ledger lists

    ENFORCE_FILE = "60-xmr-ledger.ini"

    def enforce_file(self):
        return self.router.data_dir() / "conf.d" / self.ENFORCE_FILE

    def ledger_enforced(self):
        return self.enforce_file().exists()

    def patched_llarpd_version(self):
        path = self.settings["llarpd_patched"]
        try:
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            return None
        ver = (out.stdout or out.stderr).strip().splitlines()
        return ver[0] if ver and "xmrledger" in ver[0] else None

    def set_ledger_enforcement(self, on):
        """Make the router (llarpd in relay mode) use only snodes the ledger lists, or stop.

        On: switch the router to the patched llarpd and add a conf.d file pointing it at
        the whitelist llarp-ledgerd keeps. Refused while the ledger has no active snodes,
        since a relay with an empty list would talk to nobody."""
        f = self.enforce_file()
        if not on:
            f.unlink(missing_ok=True)
            return None
        version = self.patched_llarpd_version()
        if not version:
            raise LedgerError(f"the patched llarpd isn't built: run llarpd/build.sh ({self.settings['llarpd_patched']})")
        snodes = self.ledger.query("/snodes")
        if not any(s["status"] == "active" for s in snodes):
            raise LedgerError("the ledger has no active snodes yet; enforcing now would cut this relay off")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(self._enforce_conf())
        self.router.set_setting("llarpd", self.settings["llarpd_patched"])
        return version

    def _enforce_conf(self):
        conf = ("# written by xmr-snodectl (ledger enforce on): use only snodes the ledger lists\n"
                "[router]\n"
                f"ledger-whitelist={self.settings['ledger_whitelist']}\n")
        if "ledger-contacts" in self._llarpd_strings():  # an older build stops at an unknown option
            conf += f"ledger-contacts={self.settings['ledger_contacts']}\n"
        return conf

    def update_enforce_conf(self):
        """Bring the ledger settings up to this version. True if the router has to restart."""
        f = self.enforce_file()
        if not f.exists() or f.read_text() == self._enforce_conf():
            return False
        f.write_text(self._enforce_conf())
        return True

    # ---- G3: the router checks clients' access leases

    LEASE_FILE = "61-xmr-leases.ini"

    def lease_enforce_file(self):
        return self.router.data_dir() / "conf.d" / self.LEASE_FILE

    def leases_enforced(self):
        return self.lease_enforce_file().exists()

    def set_lease_enforcement(self, on):
        """Make the router (patched llarpd) require an access lease for a client's paths,
        except paths straight to a mining gateway, or stop.

        Needs ledger enforcement (its whitelist names the gateways), a patched llarpd with
        the lease patch, and the lease service running: the router asks it about every
        lease, and refuses leases while it's down."""
        f = self.lease_enforce_file()
        if not on:
            f.unlink(missing_ok=True)
            return None
        if not self.ledger_enforced():
            raise LedgerError("turn on ledger enforcement first (xmr-snodectl ledger enforce on)")
        version = self.patched_llarpd_version()
        if not version or "lease-edge" not in self._llarpd_strings():
            raise LedgerError(f"the patched llarpd has no lease checks: rebuild it (llarpd/build.sh)")
        if not self.leases.pid():
            raise LedgerError("start the lease service first (xmr-snodectl leases start)")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(self._lease_conf())
        return version

    def _lease_conf(self):
        conf = ("# written by xmr-snodectl (leases enforce on): client paths need an access lease\n"
                "[router]\n"
                f"lease-service={self.settings['leases_listen']}\n")
        if "lease-exempt" in self._llarpd_strings():  # an older build stops at an unknown option
            conf += f"lease-exempt={self.leases.exempt_file}\n"
        return conf

    def update_lease_conf(self):
        """Bring the lease settings up to this version. True if the router has to restart."""
        f = self.lease_enforce_file()
        if not f.exists() or f.read_text() == self._lease_conf():
            return False
        f.write_text(self._lease_conf())
        return True

    def set_exempt(self, pubkey, on, note=""):
        """A client that needs no lease here (a SNApp server). True if the router has to
        restart first (its settings are from before lease-exempt)."""
        if on and "lease-exempt" not in self._llarpd_strings():
            raise LedgerError("the patched llarpd can't exempt clients yet: rebuild it (llarpd/build.sh)")
        self.leases.set_exempt(pubkey, on, note)
        return self.update_lease_conf()

    def _llarpd_strings(self):
        try:
            return Path(self.settings["llarpd_patched"]).read_bytes().decode("latin-1")
        except OSError:
            return ""

    def snode_pubkey(self):
        """The snode's ed25519 pubkey as hex, or None before llarpd has made its key."""
        try:
            return llarp_core.key_pubkey(self.router_key()).hex()
        except (OSError, ValueError):
            return None

    def snode_address(self):
        try:
            return llarp_core.snode_address(llarp_core.key_pubkey(self.router_key()))
        except (OSError, ValueError):
            return None

    def daemon_status(self):
        s = self.settings
        info, problems = check(daemon_rpc(s), s["network"], s.net["nettype"])
        return {
            "ok": not problems,
            "address": s.daemon_address(),
            "trusted": trusted(s),
            "info": info,
            "problems": problems,
        }

    def start_wallet(self):
        """Start the wallet service once the node looks usable."""
        d = self.daemon_status()
        if d["info"] is None:
            raise WalletError("the Monero node isn't reachable: " + "; ".join(d["problems"]))
        if d["info"]["nettype"] != self.settings.net["nettype"]:
            raise WalletError(d["problems"][0])
        return self.wallet.start()  # a node that's still syncing is fine: the wallet waits

    def status(self):
        router = self.router.status()
        router["snode_address"] = self.snode_address()
        wallet = self.wallet.status()
        return {
            "network": self.settings["network"],
            "router": router,
            "daemon": self.daemon_status(),
            "wallet": wallet,
            "ledger": {**self.ledger.status(self.snode_pubkey(), wallet.get("address")), "enforced": self.ledger_enforced(),
                       "leases_enforced": self.leases_enforced()},
        }


__all__ = ["SnodeController", "WalletError", "LedgerError"]
