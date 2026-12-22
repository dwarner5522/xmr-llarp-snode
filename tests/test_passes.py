"""Session passes at the gateway: who gets paid, and when a pass opens and ends."""

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from xmrsnode import blindrsa, passes  # noqa: E402
from xmrsnode.passes import PassDesk, PassError, pass_outputs, session_of  # noqa: E402
from xmrsnode.stratum import LeaseIssuer, PayoutRotation, StratumProxy  # noqa: E402

PRICE = 10**10
GW = "aa" * 32
SECRET, OTHER = "11" * 32, "22" * 32
TXID = "cc" * 32


def snode(n, *split, status="active"):
    return {"pubkey": f"{n:064x}", "status": status, "split": [{"address": a, "ppm": p} for a, p in split]}


class OutputTests(unittest.TestCase):
    def pay(self, snodes, session="s"):
        out = {o["address"]: o["amount"] for o in pass_outputs(snodes, PRICE, session)}
        self.assertEqual(sum(out.values()), PRICE)
        return out

    def test_every_node_gets_the_same(self):
        out = self.pay([snode(1, ("A", 10**6)), snode(2, ("B", 600000), ("C", 400000)), snode(3, ("D", 10**6), status="pending")])
        self.assertEqual(out, {"A": PRICE // 2, "B": PRICE * 3 // 10, "C": PRICE // 5})

    def test_one_operator_of_two_nodes_is_one_output(self):
        self.assertEqual(self.pay([snode(1, ("A", 10**6)), snode(2, ("A", 10**6))]), {"A": PRICE})

    def test_rounding_keeps_the_price(self):
        self.pay([snode(n, ("A%d" % n, 333333), ("B%d" % n, 666667)) for n in range(1, 4)])

    def test_more_nodes_than_a_transaction_can_pay(self):
        nodes = [snode(n, ("A%d" % n, 10**6)) for n in range(40)]
        times = {}
        for i in range(800):
            out = self.pay(nodes, f"s{i}")
            self.assertEqual(len(out), passes.MAX_RECIPIENTS)
            for a in out:
                times[a] = times.get(a, 0) + 1
        self.assertEqual(len(times), 40)  # each about 300 times
        self.assertGreater(min(times.values()), 220)
        self.assertLess(max(times.values()), 380)

    def test_no_nodes(self):
        with self.assertRaises(PassError):
            pass_outputs([snode(1, ("A", 10**6), status="pending")], PRICE, "s")


class DeskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.view = {"chain_id": "t", "published": True, "pass_price": PRICE, "lease_seconds": 120, "min_hashrate": 500,
                     "pseudo_share_seconds": 10}
        self.tx = {"good": True, "received": PRICE // 2, "in_pool": True, "confirmations": 0}
        self.claims = {}
        self.desk = self.make()

    def make(self):
        def claim(txid, session):
            if self.claims.setdefault(txid, session) != session:
                raise PassError("that payment was already used for another session")

        nodes = [snode(1, ("A" * 95, 10**6)), snode(2, ("B" * 95, 10**6))]
        return PassDesk(Path(self.tmp.name) / "passes.json", GW, lambda: self.view, lambda: nodes,
                        lambda txid, a, m, p: self.tx if p == f"proof {a[0]} {m}" else {"good": False}, claim, log=lambda m: None)

    async def buy(self, secret=SECRET, txid=TXID):
        q = await self.desk.quote(session_of(secret))
        proofs = {o["address"]: f"proof {o['address'][0]} {q['message']}" for o in q["outputs"]}
        return await self.desk.open(secret, txid, proofs)

    async def refused(self, coro, text):
        with self.assertRaises(PassError) as e:
            await coro
        self.assertIn(text, str(e.exception))
        return e.exception

    async def test_payment_opens_one_session(self):
        await self.buy()
        self.assertEqual(self.desk.status(), {"taking": True, "open": 1, "sold": 1})
        await self.refused(self.buy(OTHER), "already used")
        self.assertEqual(self.desk.status()["open"], 1)
        await self.refused(self.desk.quote(session_of(SECRET)), "already paid")

    async def test_bad_payments(self):
        await self.refused(self.desk.open(SECRET, TXID, {}), "no quote")
        q = await self.desk.quote(session_of(SECRET))
        self.assertEqual(q, await self.desk.quote(session_of(SECRET)))  # asked again: the same
        await self.refused(self.desk.open(SECRET, TXID, {}), "doesn't check out")
        self.tx["received"] -= 1
        await self.refused(self.buy(), "less than its share")
        self.tx.update(received=PRICE, in_pool=False)
        self.assertEqual((await self.refused(self.buy(), "hasn't seen")).retry_after, 10)
        self.assertEqual(self.claims, {})

    async def test_disconnecting_ends_it_for_good(self):
        await self.buy()
        self.desk.end(SECRET)
        with self.assertRaisesRegex(PassError, "has ended"):
            self.desk.resume(SECRET)
        await self.refused(self.buy(), "already paid")

    async def test_grace_after_a_drop(self):
        p = await self.buy()
        p["seen"] = time.time() - passes.GRACE_SECONDS + 5
        await self.desk.tick()
        self.desk.resume(SECRET)
        p["seen"] = time.time() - passes.GRACE_SECONDS - 5
        await self.desk.tick()
        with self.assertRaisesRegex(PassError, "has ended"):
            self.desk.resume(SECRET)

    async def test_payment_that_never_confirms(self):
        p = await self.buy()
        self.desk.live[session_of(SECRET)] = object()
        self.tx["in_pool"] = False
        await self.desk.tick()
        self.desk.resume(SECRET)
        p["since"] -= passes.CONFIRM_SECONDS + 1
        p["checked"] = 0
        await self.desk.tick()
        with self.assertRaisesRegex(PassError, "never got into a block"):
            self.desk.resume(SECRET)

    async def test_gateway_restart_keeps_passes(self):
        await self.buy()
        self.desk = self.make()
        self.desk.resume(SECRET)
        self.desk.end(SECRET)
        self.desk = self.make()
        with self.assertRaisesRegex(PassError, "has ended"):
            self.desk.resume(SECRET)

    async def test_ledger_away_during_the_claim(self):
        real = self.desk.claim

        def away(txid, session):
            raise PassError("away", retry_after=10)

        self.desk.claim = away
        await self.refused(self.buy(), "away")
        with self.assertRaisesRegex(PassError, "isn't open yet"):
            self.desk.resume(SECRET)
        self.desk.claim = real
        q = self.desk.quotes[session_of(SECRET)]
        await self.desk.open(SECRET, TXID, {o["address"]: f"proof {o['address'][0]} {q['message']}" for o in q["outputs"]})
        self.desk.resume(SECRET)

    async def test_old_ledger_takes_no_passes(self):
        self.view["pass_price"] = 0
        await self.refused(self.desk.quote(session_of(SECRET)), "doesn't take session passes")

    async def test_over_the_stratum_port(self):
        v = json.loads((ROOT / "tests/data/pbrsa_vectors.json").read_text())["vectors"][0]
        issuer = LeaseIssuer(blindrsa.SigningKey(int(v["p"], 16), int(v["q"], 16)), GW, lambda: self.view, log=lambda m: None)
        proxy = StratumProxy("127.0.0.1", 1, 5000, PayoutRotation(), lambda: "A", log=lambda m: None, issuer=issuer, passes=self.desk)
        proxy.refuse = "no payees"  # mining is off: passes still work
        srv = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        self.addCleanup(srv.close)

        async def conn():
            return await asyncio.open_connection(*srv.sockets[0].getsockname())

        async def ask(c, method, **params):
            c[1].write(json.dumps({"id": 1, "method": method, "params": params}).encode() + b"\n")
            return json.loads(await asyncio.wait_for(c[0].readline(), 20))

        c = await conn()
        q = (await ask(c, "pass_quote", session=session_of(SECRET)))["result"]
        expiry = (int(time.time() // 60) + 2) * 60
        blinded, _ = blindrsa.blind(issuer.key.n, blindrsa.prepare(b"x" * 32), issuer.info("t", expiry))
        self.assertIn("open the pass", (await ask(c, "lease", expiry=expiry, blinded=blinded.hex()))["error"]["message"])
        proofs = {o["address"]: f"proof {o['address'][0]} {q['message']}" for o in q["outputs"]}
        self.assertEqual((await ask(c, "pass_open", secret=SECRET, txid=TXID, proofs=proofs))["result"]["status"], "OK")
        r = await ask(c, "lease", expiry=expiry, blinded=blinded.hex())
        if "wrong expiry" in str(r.get("error")):  # the minute turned over in between
            expiry = r["error"]["expiry"]
            blinded, _ = blindrsa.blind(issuer.key.n, blindrsa.prepare(b"x" * 32), issuer.info("t", expiry))
            r = await ask(c, "lease", expiry=expiry, blinded=blinded.hex())
        self.assertEqual(r["result"]["expiry"], expiry)
        self.assertIsNotNone((await ask(c, "lease", expiry=expiry, blinded=blinded.hex())).get("error"))  # one per period

        d = await conn()  # a second connection takes the pass over, rather than sharing it
        self.assertEqual((await ask(d, "pass_resume", secret=SECRET))["result"]["status"], "OK")
        self.assertIn("open the pass", (await ask(c, "lease", expiry=expiry, blinded=blinded.hex()))["error"]["message"])
        e = await conn()
        await ask(e, "pass_end", secret=SECRET)
        self.assertIsNotNone((await ask(d, "lease", expiry=expiry, blinded=blinded.hex()))["error"])
        for x in (c, d, e):
            x[1].close()


if __name__ == "__main__":
    unittest.main()
