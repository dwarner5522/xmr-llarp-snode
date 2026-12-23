"""Unit tests for the ledger manager: snode keys, config.toml edits, the devnet genesis,
the proof-checker wallet role, and the regtest network."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="xmrsnode-ledger-test-")
os.environ["XDG_CONFIG_HOME"] = TMP  # before importing: settings paths are module constants
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xmrsnode import daemon, ledger, llarp_core, settings, wallet  # noqa: E402

CONFIG_TOML = """# top
proxy_app = "tcp://127.0.0.1:26658"
moniker = "x"

[rpc]
laddr = "tcp://127.0.0.1:26657"

[p2p]
laddr = "tcp://0.0.0.0:26656"
"""


class SnodeKeyTests(unittest.TestCase):
    def test_hex_and_snode_address(self):
        pk = bytes(range(32))
        addr = llarp_core.snode_address(pk)
        self.assertEqual(ledger.snode_pubkey(addr), pk.hex())
        self.assertEqual(ledger.snode_pubkey(addr.upper()), pk.hex())
        self.assertEqual(ledger.snode_pubkey(pk.hex()), pk.hex())
        # the real one from the M2 test run
        self.assertEqual(ledger.snode_pubkey("njyrgigzuddc6okothqk6bwfnd4f43w3azqhdn8xubj7ihm1t6ry.snode"),
                         "12404354d798c6cf41508f1caf068510f45d6699c5ddc188ef9853daf1728f88")

    def test_rejects_junk(self):
        for bad in ("", "abc", "x" * 52 + ".snode", "00" * 31, "foo.loki"):
            with self.assertRaises(ledger.LedgerError, msg=bad):
                ledger.snode_pubkey(bad)


class TomlTests(unittest.TestCase):
    def test_section_aware(self):
        text = ledger.set_toml(CONFIG_TOML, "p2p", "laddr", '"tcp://127.0.0.1:26666"')
        text = ledger.set_toml(text, "rpc", "laddr", '"tcp://127.0.0.1:26667"')
        text = ledger.set_toml(text, None, "proxy_app", '"tcp://127.0.0.1:26668"')
        self.assertIn('[rpc]\nladdr = "tcp://127.0.0.1:26667"', text)
        self.assertIn('[p2p]\nladdr = "tcp://127.0.0.1:26666"', text)
        self.assertIn('proxy_app = "tcp://127.0.0.1:26668"', text)
        with self.assertRaises(ledger.LedgerError):
            ledger.set_toml(text, "mempool", "laddr", '""')


class NetworkTests(unittest.TestCase):
    def test_regtest(self):
        net = settings.NETWORKS["regtest"]
        self.assertEqual(net["nettype"], "fakechain")
        self.assertEqual(net["address_net"], "mainnet")
        # a regtest node is fine offline; a real network's isn't
        self.assertNotEqual(net["wallet_port"], settings.NETWORKS["mainnet"]["wallet_port"])

    def test_ports_unique_per_network(self):
        ports = [p for n in settings.NETWORKS.values() for p in (n["wallet_port"], n["checker_port"])]
        self.assertEqual(len(ports), len(set(ports)))


class CheckerTests(unittest.TestCase):
    def test_roles_are_separate(self):
        s = settings.Settings()
        s.values.update(network="stagenet", daemon_host="127.0.0.1", daemon_port=None, daemon_login="",
                        daemon_ssl=False, daemon_trusted=None, daemon_proxy="", wallet_port=None)
        w, c = wallet.Wallet(s), wallet.Wallet(s, role="checker")
        self.assertNotEqual(w.port(), c.port())
        self.assertNotEqual(w.wallet_dir(), c.wallet_dir())
        self.assertNotEqual(w.config_file, c.config_file)
        self.assertEqual(c.name(), "checker")
        text = c.write_config(c.port(), "snode:x").read_text()
        self.assertIn(f"wallet-dir={c.wallet_dir()}\n", text)
        self.assertNotIn("allow-mismatched-daemon-version", text)
        s.values["network"] = "regtest"
        self.assertIn("allow-mismatched-daemon-version=1\n", w.write_config(18095, "snode:y").read_text())
        with self.assertRaises(ValueError):
            wallet.Wallet(s, role="other")

    def test_wallet_port_override(self):
        s = settings.Settings()
        s.values.update(network="stagenet", wallet_port=40000)
        self.assertEqual(wallet.Wallet(s).port(), 40000)
        self.assertEqual(wallet.Wallet(s, role="checker").port(), settings.NETWORKS["stagenet"]["checker_port"])


@unittest.skipUnless(shutil.which("cometbft") or Path.home().joinpath("go/bin/cometbft").exists(), "needs cometbft")
class DevnetTests(unittest.TestCase):
    def test_genesis_and_config(self):
        s = settings.Settings()
        s.values.update(network="stagenet", ledger_home=str(Path(TMP) / "ledger"))
        g = ledger.Ledger(s, wallet.Wallet(s))
        home, params = g.init_devnet(epoch_blocks=7, payees=2, stake="50", operator_pct="25", max_contributors=10)
        gen = json.loads((home / "config" / "genesis.json").read_text())
        self.assertEqual(gen["chain_id"], "llarp-monero-devnet")
        p = gen["app_state"]["params"]
        self.assertEqual((p["stake_required"], p["operator_min_bps"], p["max_contributors"], p["monero_network"]),
                         (50 * 10**12, 2500, 10, "stagenet"))
        cfg = (home / "config" / "config.toml").read_text()
        self.assertIn('proxy_app = "tcp://127.0.0.1:26668"', cfg)
        self.assertIn('laddr = "tcp://127.0.0.1:26667"', cfg)
        self.assertIn('laddr = "tcp://127.0.0.1:26666"', cfg)
        with self.assertRaises(ledger.LedgerError):
            g.init_devnet()  # not over an existing ledger


LEDGERD = Path(__file__).resolve().parent.parent / "ledgerd" / "bin" / "llarp-ledgerd"


@unittest.skipUnless((shutil.which("cometbft") or Path.home().joinpath("go/bin/cometbft").exists()) and LEDGERD.exists(),
                     "needs cometbft and a built llarp-ledgerd")
class MultiValidatorTests(unittest.TestCase):
    """M4: the snode validates with its identity key; others join an existing ledger."""

    def setUp(self):
        import base64

        self.b64 = base64
        self.dir = Path(tempfile.mkdtemp(dir=TMP))

    def settings(self, name, port):
        s = settings.Settings()
        s.values.update(network="regtest", ledger_home=str(self.dir / name), ledger_rpc=f"http://127.0.0.1:{port}",
                        ledger_p2p_port=port + 1, ledger_abci=f"tcp://127.0.0.1:{port + 2}", ledger_p2p_listen="127.0.0.1",
                        ledger_p2p_external="", ledger_chain_id="llarp-monero-test")
        s.save = lambda: None
        return s

    def test_genesis_validator_is_the_snode_and_join_writes_peers(self):
        # an llarpd-style identity key (seed || pubkey), made with Go's ed25519 since
        # Python's standard library has none
        key = self.dir / "identity.key"
        tool = self.dir / "mk.go"
        tool.write_text('package main\nimport ("crypto/ed25519";"os")\nfunc main(){ os.Stdout.Write(ed25519.NewKeyFromSeed([]byte(os.Args[1]))) }\n')
        go = shutil.which("go") or str(Path.home() / ".local/go/bin/go")
        out = subprocess.run([go, "run", str(tool), os.urandom(16).hex()], capture_output=True, cwd=self.dir)
        if out.returncode != 0:
            self.skipTest("needs Go to make a test key")
        key.write_bytes(out.stdout)
        pub = out.stdout[32:]

        s1 = self.settings("a", 27010)
        g1 = ledger.Ledger(s1, wallet.Wallet(s1))
        g1.init_devnet(epoch_blocks=10, keyfile=key, min_validators=4)
        genesis = json.loads(g1.genesis_file().read_text())
        self.assertEqual(len(genesis["validators"]), 1)
        self.assertEqual(self.b64.b64decode(genesis["validators"][0]["pub_key"]["value"]), pub)
        self.assertEqual(genesis["app_state"]["params"]["min_validators"], 4)
        node = g1.node_id()
        self.assertRegex(node, r"^[0-9a-f]{40}@127\.0\.0\.1:27011$")

        s2 = self.settings("b", 27020)
        g2 = ledger.Ledger(s2, wallet.Wallet(s2))
        with self.assertRaises(ledger.LedgerError):
            g2.join(g1.genesis_file(), ["not-a-peer"], key)
        with self.assertRaises(ledger.LedgerError):
            g2.join(g1.genesis_file(), [node], None)  # no snode key
        g2.join(g1.genesis_file(), [node], key)
        cfg = (self.dir / "b" / "config" / "config.toml").read_text()
        self.assertIn(f'persistent_peers = "{node}"', cfg)
        self.assertIn("allow_duplicate_ip = true", cfg)
        self.assertIn('laddr = "tcp://127.0.0.1:27021"', cfg)
        self.assertEqual(json.loads((self.dir / "b" / "config" / "genesis.json").read_text())["chain_id"], "llarp-monero-test")
        pv = json.loads((self.dir / "b" / "config" / "priv_validator_key.json").read_text())
        self.assertEqual(self.b64.b64decode(pv["pub_key"]["value"]), pub)


class DaemonRegtestTests(unittest.TestCase):
    def test_offline_ok_only_on_regtest(self):
        class Fake:
            def __init__(self, nettype):
                self.nettype = nettype

            def get(self, _path):
                return {"nettype": self.nettype, "height": 5, "target_height": 5, "synchronized": True, "offline": True}

        _, problems = daemon.check(Fake("fakechain"), "regtest", "fakechain")
        self.assertEqual(problems, [])
        _, problems = daemon.check(Fake("stagenet"), "stagenet")
        self.assertIn("offline", problems[0])


class EnforceTests(unittest.TestCase):
    """M6: `ledger enforce` points the router at the patched llarpd and the whitelist."""

    def setUp(self):
        from xmrsnode.core import SnodeController

        self.ctl = SnodeController()
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        fake = self.dir / "llarpd"
        fake.write_text("#!/bin/sh\necho llarpd-0.11.1-9540db2e7-xmrledger\n")
        fake.chmod(0o755)
        self.ctl.settings.values["llarpd_patched"] = str(fake)
        self.ctl.settings.values["ledger_whitelist"] = str(self.dir / "whitelist.txt")
        self.ctl.router.settings["config"] = str(self.dir / "router" / "llarpd.ini")
        self.snodes = []
        self.ctl.ledger.query = lambda path: self.snodes

    def test_refused_without_active_snodes(self):
        self.snodes = [{"status": "pending"}]
        with self.assertRaises(ledger.LedgerError):
            self.ctl.set_ledger_enforcement(True)
        self.assertFalse(self.ctl.ledger_enforced())

    def test_refused_without_the_patched_build(self):
        self.snodes = [{"status": "active"}]
        self.ctl.settings.values["llarpd_patched"] = "/bin/true"
        with self.assertRaises(ledger.LedgerError):
            self.ctl.set_ledger_enforcement(True)

    def test_on_and_off(self):
        self.snodes = [{"status": "active"}]
        version = self.ctl.set_ledger_enforcement(True)
        self.assertIn("xmrledger", version)
        text = self.ctl.enforce_file().read_text()
        self.assertIn("[router]\nledger-whitelist=" + str(self.dir / "whitelist.txt"), text)
        self.assertEqual(self.ctl.router.settings["llarpd"], self.ctl.settings["llarpd_patched"])
        self.assertTrue(self.ctl.ledger_enforced())
        self.assertNotIn("ledger-contacts", text)  # this llarpd doesn't know it, and would stop
        self.assertFalse(self.ctl.update_enforce_conf())
        with open(self.ctl.settings["llarpd_patched"], "a") as f:
            f.write("# ledger-contacts\n")
        self.assertTrue(self.ctl.update_enforce_conf())  # after an update
        self.assertFalse(self.ctl.update_enforce_conf())
        self.assertIn("\nledger-contacts=" + self.ctl.settings["ledger_contacts"], self.ctl.enforce_file().read_text())
        self.ctl.set_ledger_enforcement(False)
        self.assertFalse(self.ctl.ledger_enforced())
        self.assertFalse(self.ctl.update_enforce_conf())  # off stays off
        self.assertFalse(self.ctl.ledger_enforced())


class PaymentTests(unittest.TestCase):
    """M7: payments are remembered until proven; waiting is normal, hopeless ones end."""

    def setUp(self):
        s = settings.Settings()
        self.g = ledger.Ledger(s, wallet.Wallet(s))
        ledger.PAYMENTS_FILE.unlink(missing_ok=True)
        self.outcomes = {}
        self.calls = []

        def run(*args, wallet=False, timeout=600):
            self.calls.append(args)
            if args[0] == "pay":
                lines = [json.dumps({"snode": "ab" * 32, "epoch": 3, "txid": "11" * 32, "fee": 5, "outputs": 2})]
                return "\n".join(lines)
            txid = args[args.index("-txid") + 1]
            out = self.outcomes[txid]
            if isinstance(out, Exception):
                raise out
            return out

        self.g._run = run

    def test_pay_remembers_only_real_sends(self):
        self.g.pay("2", dry_run=True)
        self.assertEqual(self.g.pending_payments(), [])
        self.assertIn("-dry-run", self.calls[0])
        self.g.pay("2")
        self.assertEqual([p["txid"] for p in self.g.pending_payments()], ["11" * 32])

    def test_prove_pending(self):
        ledger.write_json(ledger.PAYMENTS_FILE, [
            {"snode": "ab" * 32, "epoch": 3, "txid": t, "proved": False} for t in ("aa" * 32, "bb" * 32, "cc" * 32)])
        self.outcomes = {
            "aa" * 32: "X in block 5: ok credited 2 XMR",
            "bb" * 32: ledger.LedgerError("the transaction has 3 of 10 confirmations; try again in a few blocks"),
            "cc" * 32: ledger.LedgerError("rejected (code 2): the output to 4abc in that transaction was already claimed"),
        }
        results = dict((p["txid"], o) for p, o in self.g.prove_pending())
        self.assertIn("credited", results["aa" * 32])
        self.assertTrue(results["cc" * 32].startswith("given up"))
        self.assertEqual([p["txid"] for p in self.g.pending_payments()], ["bb" * 32])  # waits for confirmations


if __name__ == "__main__":
    unittest.main()
