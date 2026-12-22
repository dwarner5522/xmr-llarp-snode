"""Access leases (G2): partially blind RSA, the gateway's issuing rules, unlinkability,
and the client relay end to end against the stratum proxy and a fake P2Pool."""

import asyncio
import json
import math
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp()

from test_gateway import A, FakeP2Pool, RotationTests  # noqa: E402

from xmrsnode import blindrsa, leaseclient  # noqa: E402
from xmrsnode.stratum import Client, LeaseIssuer, PayoutRotation, StratumProxy, poisson_floor  # noqa: E402

VECTORS = json.loads((Path(__file__).parent / "data" / "pbrsa_vectors.json").read_text())["vectors"]
# the draft's key (two safe primes): reused so the tests don't generate keys
KEY = blindrsa.SigningKey(int(VECTORS[0]["p"], 16), int(VECTORS[0]["q"], 16))
GW = "ab" * 32


class ExemptTests(unittest.TestCase):
    def test_list(self):
        from xmrsnode.leases import LeaseError, LeaseService

        ls = LeaseService({"leases_home": str(Path(tempfile.mkdtemp()) / "leases")})
        self.assertEqual(ls.exempt(), {})
        ls.set_exempt("AB" * 32, True, "my\nsite")  # a note can't add a line
        ls.set_exempt("cd" * 32, True)
        self.assertEqual(ls.exempt(), {"ab" * 32: "my site", "cd" * 32: ""})
        self.assertEqual(ls.exempt_file.read_text(), "ab" * 32 + " my site\n" + "cd" * 32 + "\n")
        ls.set_exempt("ab" * 32, False)
        self.assertEqual(ls.exempt(), {"cd" * 32: ""})
        for bad in ("", None, "ab", "zz" * 32, "ab" * 32 + "\n" + "cd" * 32):
            with self.assertRaises(LeaseError):
                ls.set_exempt(bad, True)
        with self.assertRaises(LeaseError):
            ls.set_exempt("ab" * 32, False)

    def test_router_settings(self):
        from types import SimpleNamespace

        from xmrsnode.core import SnodeController as Controller

        d = Path(tempfile.mkdtemp())
        f = d / "61.ini"
        for binary, has in ((b"lease-edge", False), (b"lease-edge lease-exempt", True)):
            c = SimpleNamespace(settings={"leases_listen": "127.0.0.1:1"}, leases=SimpleNamespace(exempt_file=d / "e"),
                                lease_enforce_file=lambda: f, _llarpd_strings=lambda b=binary: b.decode())
            c._lease_conf = lambda c=c: Controller._lease_conf(c)
            f.unlink(missing_ok=True)
            self.assertFalse(Controller.update_lease_conf(c))  # not enforced: nothing is written
            self.assertFalse(f.exists())
            f.write_text("old")
            self.assertTrue(Controller.update_lease_conf(c))
            self.assertFalse(Controller.update_lease_conf(c))
            self.assertEqual("lease-exempt=" in f.read_text(), has)


class VectorTests(unittest.TestCase):
    def test_draft_vectors(self):
        for v in VECTORS:
            h, i = (lambda k: bytes.fromhex(v[k])), (lambda k: int(v[k], 16))
            n, msg, info = i("n"), h("msg"), h("info")
            self.assertEqual(blindrsa.derive_exponent(n, info), i("eprime"))
            bm, inv = blindrsa.blind(n, msg, info, r=i("r"), salt=h("salt"))
            self.assertEqual(bm, h("blind_msg"))
            bs = KEY.blind_sign(bm, info)
            self.assertEqual(bs, h("blind_sig"))
            self.assertEqual(blindrsa.finalize(n, msg, info, bs, inv), h("sig"))

    def test_metadata_binds_the_expiry(self):
        msg = blindrsa.prepare(os.urandom(32))
        info = LeaseIssuer.info("c", 1200)
        bm, inv = blindrsa.blind(KEY.n, msg, info)
        sig = blindrsa.finalize(KEY.n, msg, info, KEY.blind_sign(bm, info), inv)
        self.assertTrue(blindrsa.verify(KEY.n, msg, info, sig))
        self.assertFalse(blindrsa.verify(KEY.n, msg, LeaseIssuer.info("c", 1260), sig))  # can't be moved later
        # a blind signature made under one expiry doesn't finalize under another
        with self.assertRaises(blindrsa.BlindRsaError):
            blindrsa.finalize(KEY.n, msg, info, KEY.blind_sign(bm, LeaseIssuer.info("c", 1260)), inv)

    def test_unlinkable(self):
        """The signer, even with its private key, finds every lease consistent with every
        session it signed for: for each (blinded request, lease) pair there is exactly one
        blinding factor r that would connect them, and it's a valid one. So what the gateway
        saw tells it nothing about which session a lease came from."""
        info = LeaseIssuer.info("c", 1200)
        e = blindrsa.derive_exponent(KEY.n, info)
        _, d = KEY._keys(info)
        sessions, leases = [], []
        for _ in range(4):
            msg = blindrsa.prepare(os.urandom(32))
            bm, inv = blindrsa.blind(KEY.n, msg, info)
            sessions.append(int.from_bytes(bm, "big"))  # all the gateway ever sees
            leases.append((msg, blindrsa.finalize(KEY.n, msg, info, KEY.blind_sign(bm, info), inv)))
        for z in sessions:
            for msg, sig in leases:
                m = pow(int.from_bytes(sig, "big"), e, KEY.n)  # the encoded message the lease signs
                # the r that would link them: z = m * r^e  =>  r = (z / m)^d
                r = pow(z * pow(m, -1, KEY.n) % KEY.n, d, KEY.n)
                self.assertEqual(m * pow(r, e, KEY.n) % KEY.n, z)
                self.assertEqual(math.gcd(r, KEY.n), 1)


class IssuerTests(unittest.TestCase):
    VIEW = {"chain_id": "c", "min_hashrate": 500, "lease_seconds": 120, "pseudo_share_seconds": 10, "published": True}

    def setUp(self):
        self.issuer = LeaseIssuer(KEY, GW, lambda: self.VIEW, log=lambda m: None)

    def client(self, connected, shares, rate_hs=500, now=10_000.0):
        c = Client("x")
        c.login_id = 1
        c.connected = now - connected
        step = 5000 / rate_hs
        t = now - min(connected, shares * step)
        for _ in range(shares):
            t += step
            c.meter.add(5000, now=min(t, now))
        return c

    def ask(self, c, now=10_000.0, expiry=None):
        expiry = expiry or (int(now // 60) + 2) * 60
        bm, _ = blindrsa.blind(KEY.n, blindrsa.prepare(os.urandom(32)), LeaseIssuer.info("c", expiry))
        return self.issuer.issue(c, expiry, bm.hex(), 5000, now=now)

    def test_poisson_floor(self):
        self.assertEqual(poisson_floor(12, 0.02), 5)
        self.assertEqual(poisson_floor(24, 0.02), 15)

    def test_rules(self):
        self.assertIn("after one period", self.ask(self.client(30, 3))["error"]["message"])
        self.assertIn("below the minimum", self.ask(self.client(120, 2))["error"]["message"])
        stopped = self.client(120, 12)
        stopped.meter.last -= 40  # last pseudo-share 40 s ago
        self.assertIn("no recent", self.ask(stopped)["error"]["message"])
        c = self.client(120, 12)
        self.assertEqual(self.ask(c)["result"]["status"], "OK")
        again = self.ask(c)
        self.assertIn("one lease per period", again["error"]["message"])
        self.assertGreater(again["error"]["retry_after"], 0)
        c.meter.add(5000, now=10_055.0)  # still hashing
        self.assertEqual(self.ask(c, now=10_060.0)["result"]["status"], "OK")  # the next period
        self.assertIn("wrong expiry", self.ask(self.client(120, 12), expiry=99_960)["error"]["message"])

    def test_not_published(self):
        issuer = LeaseIssuer(KEY, GW, lambda: {**self.VIEW, "published": False}, log=lambda m: None)
        self.assertIn("isn't on the ledger", issuer.issue(self.client(120, 12), 0, "", 5000)["error"]["message"])

    def test_a_miner_at_the_minimum_keeps_its_leases(self):
        # simulate Poisson pseudo-shares at exactly min_hashrate for an hour: the client
        # must never go two periods without a lease (it would lose access)
        import random
        rnd = random.Random(7)
        c = Client("x")
        c.login_id, c.connected = 1, 0.0
        t, next_share, gaps, last_lease = 0.0, rnd.expovariate(1 / 10), [], None
        while t < 3600:
            while next_share <= t:
                c.meter.add(5000, now=next_share)
                next_share += rnd.expovariate(1 / 10)
            if self.issuer.decide(c, 5000, t) is None:
                c.lease_period = int(t // 60)
                if last_lease is not None:
                    gaps.append(c.lease_period - last_lease)
                last_lease = c.lease_period
            t += 5  # the relay asks every few seconds
        self.assertTrue(gaps and max(gaps) <= 2, f"periods between leases: {max(gaps)}")


class RelayTests(unittest.IsolatedAsyncioTestCase):
    """miner -> LeaseRelay -> StratumProxy (with LeaseIssuer) -> fake P2Pool, with 4 s
    leases (2 s periods) so it runs quickly."""

    async def asyncSetUp(self):
        self.view = {"chain_id": "c", "min_hashrate": 100, "lease_seconds": 4, "pseudo_share_seconds": 1, "published": True}
        self.fake = FakeP2Pool()
        self.up = await asyncio.start_server(self.fake.handle, "127.0.0.1", 0)
        rot = PayoutRotation()
        rot.set_payees(1, RotationTests.payees)
        issuer = LeaseIssuer(KEY, GW, lambda: self.view, log=lambda m: None)
        self.proxy = StratumProxy("127.0.0.1", self.up.sockets[0].getsockname()[1], 1000, rot, lambda: A,
                                  log=lambda m: None, issuer=issuer)
        self.gw = await asyncio.start_server(self.proxy.handle, "127.0.0.1", 0)
        self.out = Path(tempfile.mkdtemp())

        class View:
            def get(_):
                return {"chain_id": "c", "lease_seconds": 4, "n": KEY.n}

        leaseclient.ROUND = 0.2
        self.relay = leaseclient.LeaseRelay(("127.0.0.1", self.gw.sockets[0].getsockname()[1]), GW, View(), self.out, log=lambda m: None)
        self.rs = await asyncio.start_server(self.relay.handle, "127.0.0.1", 0)

    async def asyncTearDown(self):
        for s in (self.rs, self.gw, self.up):
            s.close()

    async def test_leases_flow_while_hashing_and_stop_after(self):
        r, w = await asyncio.open_connection("127.0.0.1", self.rs.sockets[0].getsockname()[1])
        w.write(json.dumps({"id": 1, "method": "login", "params": {"login": "x", "pass": "x"}}).encode() + b"\n")
        await w.drain()
        login = json.loads(await r.readline())
        self.assertEqual(login["result"]["id"], "sess")

        async def mine(seconds):  # 10 pseudo-shares a second at difficulty 1000: 10 kH/s
            end = time.time() + seconds
            while time.time() < end:
                w.write(json.dumps({"id": 9, "method": "submit", "params": {"id": "sess", "job_id": "1", "nonce": "good", "result": "00"}}).encode() + b"\n")
                await w.drain()
                await asyncio.sleep(0.1)

        reader = asyncio.ensure_future(self._drain(r))
        await mine(9)
        got = self.relay.leases
        self.assertGreaterEqual(got, 2, "leases should flow while hashing")
        lease = json.loads((self.out / "lease.json").read_text())
        self.assertTrue(blindrsa.verify(KEY.n, bytes.fromhex(lease["msg"]), LeaseIssuer.info("c", lease["expiry"]), bytes.fromhex(lease["sig"])))
        self.assertGreater(lease["expiry"], time.time())
        # the miner saw no lease traffic
        self.assertFalse(any(str(m.get("id", "")).startswith("lease-") for m in self.seen))
        # stop hashing: within one lease period (4 s) no more leases, and the last expires
        stopped = time.time()
        await asyncio.sleep(6)
        after = self.relay.leases
        await asyncio.sleep(4)
        self.assertEqual(self.relay.leases, after, "leases kept coming after hashing stopped")
        last = json.loads((self.out / "lease.json").read_text())
        # issued at most RECENT_SHARES pseudo-share intervals (3 s) after the stop, and a
        # lease lasts at most lease_seconds (4 s)
        self.assertLessEqual(last["expiry"] - stopped, 4 + 3 + 0.5, "the last lease outlives the stop by too much")
        reader.cancel()
        w.close()

    async def _drain(self, r):
        self.seen = []
        while line := await r.readline():
            self.seen.append(json.loads(line))


if __name__ == "__main__":
    unittest.main()
