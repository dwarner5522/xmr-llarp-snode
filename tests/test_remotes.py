"""Remote Monero nodes (the VPS package): parsing, choosing, failover, and P2Pool's
command line; plus the CLI's input checks. No network: checks are simulated."""

import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp()

from xmrsnode import remotes  # noqa: E402
from xmrsnode.gateway import Gateway  # noqa: E402
from xmrsnode.settings import Settings  # noqa: E402

NODES = ["a.example:18089:18084", "b.example:18081", "c.example:18089:18083"]


def fake_checks(health):
    """check() replacement: health maps host -> (ok, ms, height, zmq)."""

    def check(node, network):
        ok, ms, height, zmq = health[node["host"]]
        return {"node": remotes.fmt(node), "ok": ok, "height": height, "ms": ms,
                "zmq": zmq if node["zmq"] else None, "problem": None if ok else "unreachable", "checked": 1}

    return mock.patch.object(remotes, "check", side_effect=check)


class ParseTests(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(remotes.parse("n.example:18089"), {"host": "n.example", "rpc": 18089, "zmq": None, "ssl": False})
        self.assertEqual(remotes.parse("n.example:18089:18084")["zmq"], 18084)
        self.assertTrue(remotes.parse("https://n.example:443")["ssl"])
        self.assertEqual(remotes.parse("[2001:db8::1]:18081:18083")["host"], "2001:db8::1")
        for e in ("https://n.example:443", "n.example:18089:18084", "n.example:18081"):
            self.assertEqual(remotes.fmt(remotes.parse(e)), e)
        for bad in ("n.example", "n.example:x", ":18081", "n.example:1:2:3", "n.example:70000"):
            with self.assertRaises(remotes.NodeError):
                remotes.parse(bad)

    def test_defaults_parse(self):
        for net, entries in remotes.DEFAULT_NODES.items():
            self.assertTrue(entries, net)
            for e in entries:
                remotes.parse(e)
        self.assertGreaterEqual(sum(1 for e in remotes.DEFAULT_NODES["mainnet"] if remotes.parse(e)["zmq"]), 3)


class PoolTests(unittest.TestCase):
    def test_picks_fastest_and_keeps_it(self):
        state = {}
        p = remotes.NodePool("mainnet", NODES, state)
        with fake_checks({"a.example": (True, 300, 100, True), "b.example": (True, 50, 100, None),
                          "c.example": (True, 200, 100, True)}):
            node, changed, _ = p.ensure()
        self.assertEqual(node["host"], "b.example")
        self.assertTrue(changed)
        # a faster node later doesn't cause a switch: only failure does
        with fake_checks({"a.example": (True, 10, 101, True), "b.example": (True, 50, 101, None),
                          "c.example": (True, 200, 101, True)}):
            node, changed, _ = p.ensure()
        self.assertEqual((node["host"], changed), ("b.example", False))

    def test_switches_after_two_failures(self):
        state = {}
        p = remotes.NodePool("mainnet", NODES, state)
        up = {"a.example": (True, 300, 100, True), "b.example": (True, 50, 100, None), "c.example": (True, 200, 100, True)}
        with fake_checks(up):
            p.ensure()
        down = dict(up, **{"b.example": (False, None, None, None)})
        with fake_checks(down):
            node, changed, _ = p.ensure()  # one bad check: kept
            self.assertEqual((node["host"], changed), ("b.example", False))
            node, changed, why = p.ensure()
        self.assertEqual((node["host"], changed), ("c.example", True))
        self.assertIn("b.example", why)
        self.assertEqual(state["current"], "c.example:18089")

    def test_drops_nodes_far_behind(self):
        p = remotes.NodePool("mainnet", NODES, {})
        with fake_checks({"a.example": (True, 10, 50, True), "b.example": (True, 50, 100, None),
                          "c.example": (True, 90, 99, True)}):
            node, _, _ = p.ensure()
        self.assertEqual(node["host"], "b.example")  # a is fastest but 50 blocks behind
        self.assertFalse(p.state["checks"]["a.example:18089"]["ok"])
        self.assertTrue(p.state["checks"]["c.example:18089"]["ok"])  # 1 behind is fine

    def test_none_healthy(self):
        p = remotes.NodePool("mainnet", NODES, {})
        with fake_checks({h: (False, None, None, None) for h in ("a.example", "b.example", "c.example")}):
            node, changed, why = p.ensure()
        self.assertIsNone(node)
        self.assertIn("no node", why)

    def test_zmq_nodes_and_use(self):
        p = remotes.NodePool("mainnet", NODES, {})
        self.assertEqual([n["host"] for n in p.zmq_nodes(healthy_only=False)], ["a.example", "c.example"])
        p.use("c.example")
        self.assertEqual([n["host"] for n in p.zmq_nodes(healthy_only=False)], ["c.example", "a.example"])
        with self.assertRaises(remotes.NodeError):
            p.use("z.example")
        with self.assertRaises(remotes.NodeError):
            remotes.NodePool("mainnet", [], {})


class P2PoolCommandTests(unittest.TestCase):
    def test_every_zmq_node_is_a_host(self):
        s = Settings()
        s.values.update(gateway_remote_nodes=["a.example:18089:18084", "https://c.example:443:18083"],
                        daemon_login="user:pw", gateway_sidechain="mini")
        cmd = Gateway(s).p2pool_command("4" + "A" * 94)
        self.assertEqual(cmd[1:9], ["--host", "a.example", "--rpc-port", "18089", "--zmq-port", "18084",
                                    "--host", "c.example"])
        self.assertIn("--rpc-ssl", cmd)
        self.assertNotIn("--rpc-login", cmd)  # the local node's login isn't sent to public nodes
        self.assertIn("--mini", cmd)

    def test_local_node_unchanged(self):
        s = Settings()
        s.values.update(gateway_remote_nodes=[], daemon_host="127.0.0.1", daemon_port=18081, gateway_zmq_port=18083,
                        daemon_login="")
        cmd = Gateway(s).p2pool_command("4" + "A" * 94)
        self.assertEqual(cmd[1:7], ["--host", "127.0.0.1", "--rpc-port", "18081", "--zmq-port", "18083"])


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = str(ROOT / "vps" / "xmr-snode")
        loader = importlib.machinery.SourceFileLoader("xmr_snode_cli", path)
        spec = importlib.util.spec_from_loader("xmr_snode_cli", loader)
        cls.cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cls.cli)

    def test_checks(self):
        c = self.cli
        self.assertIsNone(c.is_amount("12.5"))
        self.assertTrue(c.is_amount("0"))
        self.assertTrue(c.is_amount("x"))
        self.assertIsNone(c.is_percent("5"))
        self.assertTrue(c.is_percent("101"))
        self.assertIsNone(c.is_address("4" + "A" * 94))
        self.assertTrue(c.is_address("4abc"))
        self.assertEqual(c.xmr(1500000000000), "1.5 XMR")
        self.assertEqual(c.xmr(250000000000), "0.25 XMR")

    def test_no_service(self):
        c = self.cli
        with mock.patch.object(c, "SOCKET", "/nonexistent/ctl.sock"):
            with self.assertRaisesRegex(c.Failed, "isn't running"):
                c.call("GET", "/api/status")


if __name__ == "__main__":
    unittest.main()
