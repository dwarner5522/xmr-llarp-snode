"""The mining gateway (G1): difficulty, payout rotation, hashrate, and the stratum proxy
against a fake P2Pool."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp()

from xmrsnode.stratum import (HashrateMeter, PayoutRotation, StratumProxy, payee_weights,  # noqa: E402
                              target_difficulty)

A, B, C = "4" + "A" * 94, "4" + "B" * 94, "4" + "C" * 94


def target_for(diff, size=8):
    t = (2**64 - 1) // diff
    if size == 4:
        t >>= 32
    return t.to_bytes(size, "little").hex()


class DifficultyTests(unittest.TestCase):
    def test_round_trip(self):
        for d in (1000, 5000, 123456, 10**9):
            self.assertAlmostEqual(target_difficulty(target_for(d)), d, delta=1)
        for d in (1000, 5000, 123456):  # 4-byte targets only have the precision for low difficulty
            self.assertAlmostEqual(target_difficulty(target_for(d, 4)) / d, 1, delta=0.001)

    def test_bad_targets(self):
        for t in ("", "00000000", "abcd", "zz" * 4):
            with self.assertRaises(ValueError):
                target_difficulty(t)


class RotationTests(unittest.TestCase):
    payees = [{"snode": "s1", "split": [{"address": A, "ppm": 640000}, {"address": B, "ppm": 360000}]},
              {"snode": "s2", "split": [{"address": C, "ppm": 1000000}]}]

    def test_weights(self):
        w = payee_weights(self.payees)
        self.assertAlmostEqual(w[A], 0.32)
        self.assertAlmostEqual(w[B], 0.18)
        self.assertAlmostEqual(w[C], 0.5)
        self.assertEqual(payee_weights([]), {})
        self.assertEqual(payee_weights([{"snode": "x", "split": []}]), {})

    def test_converges_to_the_split(self):
        r = PayoutRotation()
        self.assertTrue(r.set_payees(5, self.payees))
        self.assertFalse(r.set_payees(6, self.payees))
        for i in range(1000):
            r.credit(r.choose(), 1000 + (i * 7919) % 5000)  # uneven chunks of work
        shares = {p["address"]: p["share"] for p in r.summary()}
        self.assertAlmostEqual(shares[A], 0.32, delta=0.01)
        self.assertAlmostEqual(shares[B], 0.18, delta=0.01)
        self.assertAlmostEqual(shares[C], 0.50, delta=0.01)

    def test_short_epochs_dont_favour_the_first_choice(self):
        # the same payees every epoch, but an epoch lasts only one rotation (as on a fast
        # devnet): the split must still come out right
        r = PayoutRotation()
        for epoch in range(1000):
            self.assertEqual(r.set_payees(epoch, self.payees[:1]), epoch == 0)
            r.credit(r.choose(), 5000)
        shares = {p["address"]: p["share"] for p in r.summary()}
        self.assertAlmostEqual(shares[A], 0.64, delta=0.01)
        self.assertAlmostEqual(shares[B], 0.36, delta=0.01)

    def test_payee_changes_drop_old_addresses(self):
        r = PayoutRotation()
        r.set_payees(5, self.payees)
        r.credit(A, 10**6)
        r.credit("4" + "Z" * 94, 10**6)  # not a payee: ignored
        self.assertNotIn("4" + "Z" * 94, r.work)
        self.assertTrue(r.set_payees(6, self.payees[1:]))
        self.assertEqual((r.work, list(r.balance)), ({}, [C]))
        self.assertEqual(r.choose(), C)
        self.assertTrue(r.set_payees(7, []))
        self.assertIsNone(r.choose())


class MeterTests(unittest.TestCase):
    def test_rate(self):
        m = HashrateMeter(window=300)
        self.assertEqual(m.rate(0), 0.0)
        m.add(5000, now=100)
        self.assertEqual(m.rate(105), 0.0)  # one share is no estimate
        for t in range(110, 210, 10):
            m.add(5000, now=t)
        self.assertAlmostEqual(m.rate(200), 11 * 5000 / 100, delta=1)
        self.assertEqual(m.rate(1000), 0.0)  # all shares left the window


class FakeP2Pool:
    """Answers login with a job at the custom difficulty, and submits: OK for nonce
    'good', 'Low diff share' otherwise. Remembers the logins it saw."""

    def __init__(self):
        self.logins = []

    async def handle(self, reader, writer):
        diff = 1000
        while line := await reader.readline():
            msg = json.loads(line)
            if msg["method"] == "login":
                self.logins.append(msg["params"]["login"])
                diff = int(msg["params"]["login"].rsplit("+", 1)[1])
                job = {"blob": "00" * 76, "job_id": "1", "target": target_for(diff), "height": 1, "seed_hash": "00" * 32}
                reply = {"id": msg["id"], "jsonrpc": "2.0", "error": None, "result": {"id": "sess", "job": job, "status": "OK"}}
            elif msg["method"] == "submit":
                if msg["params"]["nonce"] == "good":
                    reply = {"id": msg["id"], "jsonrpc": "2.0", "error": None, "result": {"status": "OK"}}
                else:
                    reply = {"id": msg["id"], "jsonrpc": "2.0", "error": {"message": "Low diff share"}}
            else:
                reply = {"id": msg["id"], "jsonrpc": "2.0", "error": None, "result": {"status": "KEEPALIVED"}}
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        writer.close()


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeP2Pool()
        self.up = await asyncio.start_server(self.fake.handle, "127.0.0.1", 0)
        up_port = self.up.sockets[0].getsockname()[1]
        self.rotation = PayoutRotation()
        self.rotation.set_payees(1, RotationTests.payees)
        self.proxy = StratumProxy("127.0.0.1", up_port, 5000, self.rotation, lambda: A, log=lambda m: None)
        self.server = await asyncio.start_server(self.proxy.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        self.up.close()

    async def ask(self, r, w, msg):
        w.write(json.dumps(msg).encode() + b"\n")
        await w.drain()
        return json.loads(await asyncio.wait_for(r.readline(), 5))

    async def test_counts_verified_pseudo_shares(self):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        res = await self.ask(r, w, {"id": 1, "method": "login", "params": {"login": "my-own-address", "pass": "x", "agent": "BRSMiner/1.0.0"}})
        self.assertEqual(res["result"]["job"]["job_id"], "1")
        # the client's login (its own payout address) never reaches P2Pool
        self.assertRegex(self.fake.logins[0], r"^c\d+\+5000$")
        for i, nonce in enumerate(["good", "good", "bad", "good"]):
            await self.ask(r, w, {"id": 10 + i, "method": "submit", "params": {"id": "sess", "job_id": "1", "nonce": nonce, "result": "00"}})
        await self.ask(r, w, {"id": 20, "method": "keepalived", "params": {"id": "sess"}})
        [c] = self.proxy.status(min_hashrate=500)
        self.assertEqual((c["accepted"], c["rejected"], c["agent"]), (3, 1, "BRSMiner/1.0.0"))
        self.assertEqual(self.rotation.work, {A: 15000})  # 3 × difficulty, to the wallet the job paid
        w.close()

    async def test_refuses_when_there_are_no_payees(self):
        self.proxy.refuse = "no payees on the ledger this epoch"
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        res = await self.ask(r, w, {"id": 1, "method": "login", "params": {"login": "x"}})
        self.assertEqual(res["error"]["message"], "no payees on the ledger this epoch")
        self.assertEqual(self.fake.logins, [])
        w.close()


if __name__ == "__main__":
    unittest.main()


class LeaseKeyRetryTests(unittest.TestCase):
    """The watchdog republishes the lease key when it's gone from the ledger."""

    def test_retries_and_throttles(self):
        from unittest import mock
        from xmrsnode.gateway import Gateway
        from xmrsnode.settings import Settings
        with tempfile.TemporaryDirectory() as d:
            s = Settings()
            s.values["gateway_home"] = d
            g = Gateway(s)
            results = ["publishing the lease key failed: ledger busy", None]
            with mock.patch.object(Gateway, "publish_lease_key", side_effect=lambda: results.pop(0)) as pub:
                self.assertEqual(g.ensure_lease_key(), ("publishing the lease key failed: ledger busy", True))
                self.assertEqual(g.ensure_lease_key(), ("publishing the lease key failed: ledger busy", False))
                self.assertEqual(pub.call_count, 1)  # throttled
                self.assertEqual(g.ensure_lease_key(every=0), (None, True))
                self.assertEqual(pub.call_count, 2)


class ProblemsLocalNodeTests(unittest.TestCase):
    """problems() with a local Monero node (the Umbrel app): no UnboundLocalError."""

    def test_local_node_branch(self):
        from unittest import mock
        from xmrsnode import gateway
        from xmrsnode.settings import Settings
        s = Settings()
        s.values["gateway_remote_nodes"] = []
        g = gateway.Gateway(s)
        with mock.patch.object(gateway.Gateway, "monerod", return_value=("127.0.0.1", 18081)), \
                mock.patch.object(gateway, "check", return_value=(None, ["unreachable"])) as chk:
            try:
                out = g.problems()
            except gateway.GatewayError:
                out = []
        self.assertTrue(chk.called)
        self.assertIsInstance(out, list)
