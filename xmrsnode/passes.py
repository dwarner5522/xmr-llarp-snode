"""Session passes (SNODE_WALLET_PLAN.md Section 5b): a client pays the pass price in XMR
instead of mining, and has access until it disconnects.

The payment is one Monero transaction straight from the client's wallet to the service
nodes' stakers, so nobody holds it in between. The client asks a mining gateway, over
LLARP, for four things on its stratum port (JSON lines, like stratum):

  pass_quote  {session}               -> {price, outputs: [{address, amount}], message}
  pass_open   {secret, txid, proofs}  -> {status}   proofs: address -> get_tx_proof
  pass_resume {secret}                -> {status}   after a dropped connection
  pass_end    {secret}                -> {status}   the user disconnected

then `lease` requests on that connection get leases without any hashing. session is
sha256(secret): the client gives the secret only to its gateway, and the wallet's proofs
are signed over a message naming the gateway and the session, so nobody else can use the
payment. The gateway claims the transaction on the ledger (pass_claim), where each one
counts once, so a payment can't open sessions at two gateways.

The outputs are worked out from the ledger alone (pass_outputs), so the client checks
the gateway's quote before anyone pays."""

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path

HEX32 = re.compile(r"^[0-9a-f]{64}$")
MAX_RECIPIENTS = 15  # a Monero transaction has 16 outputs; one is the change
QUOTE_SECONDS = 24 * 3600  # how long a quote can still be paid
MAX_QUOTES = 5000
GRACE_SECONDS = 300  # a dropped connection has this long to come back
CONFIRM_SECONDS = 3600  # the payment must be in a block by then


class PassError(Exception):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def session_of(secret):
    return hashlib.sha256(bytes.fromhex(secret)).hexdigest()


def pass_message(chain_id, gateway, session):
    """What the wallet's transaction proofs are signed over."""
    return f"llarp-monero/v0/{chain_id}/pass/{gateway}/{session}"


def pass_outputs(snodes, price, session):
    """Who a pass pays: [{"address", "amount"}], adding up to exactly price.

    Every active snode gets the same part, divided by its own split (operator fee, then
    stake). Monero allows MAX_RECIPIENTS addresses; when there are more, the session
    decides which snodes this pass pays, so over many passes it evens out."""
    active = [s for s in snodes if s.get("status") == "active" and s.get("split")]
    active.sort(key=lambda s: hashlib.sha256(f"{session}/{s['pubkey']}".encode()).digest())
    chosen, addresses = [], set()
    for s in active:
        new = addresses | {x["address"] for x in s["split"]}
        if len(new) <= MAX_RECIPIENTS:
            chosen.append(s)
            addresses = new
    if not chosen:
        raise PassError("the ledger has no active service nodes to pay")
    pay = {}
    part, extra = divmod(price, len(chosen))
    for i, s in enumerate(chosen):
        amount = part + (extra if i == 0 else 0)
        shares = [amount * x["ppm"] // 1_000_000 for x in s["split"]]
        shares[0] += amount - sum(shares)  # rounding goes to the operator
        for x, a in zip(s["split"], shares):
            pay[x["address"]] = pay.get(x["address"], 0) + a
    return [{"address": a, "amount": n} for a, n in sorted(pay.items()) if n > 0]


class PassDesk:
    """The gateway's side: quotes, payments, and who has a pass right now.

    view()                -> lease_view() with pass_price (0: the ledger has no passes yet)
    snodes()              -> the ledger's /snodes
    check(txid, address, message, proof) -> {"good", "received", "in_pool", "confirmations"}
    claim(txid, session)  -> None, or raises PassError; may be repeated after a crash
    check and claim block, so they run in a thread."""

    def __init__(self, path, gateway, view, snodes, check, claim, log=print):
        self.path = Path(path)
        self.gateway = gateway
        self.view, self.snodes, self.check, self.claim = view, snodes, check, claim
        self.log = log
        self.lock = asyncio.Lock()
        self.live = {}  # session -> the connection's token
        try:
            d = json.loads(self.path.read_text())
        except (OSError, ValueError):
            d = {}
        self.quotes = d.get("quotes", {})
        self.passes = d.get("passes", {})
        # time the gateway itself was down doesn't count against anyone
        for p in self.passes.values():
            p["seen"] = time.time()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.touch(mode=0o600)
        tmp.write_text(json.dumps({"quotes": self.quotes, "passes": self.passes}))
        tmp.replace(self.path)

    async def quote(self, session):
        v = self.view()
        if not v or not v.get("pass_price"):
            raise PassError("this gateway doesn't take session passes yet")
        if not v.get("published"):
            raise PassError("this gateway's lease key isn't on the ledger yet")
        if not HEX32.match(str(session)):
            raise PassError("bad session")
        if session in self.passes:
            raise PassError("that session was already paid for")
        q = self.quotes.get(session)
        if not q:
            price = int(v["pass_price"])
            snodes = await asyncio.to_thread(self.snodes)
            q = {"price": price, "outputs": pass_outputs(snodes or [], price, session), "at": time.time(),
                 "message": pass_message(v["chain_id"], self.gateway, session)}
            self.quotes[session] = q
            while len(self.quotes) > MAX_QUOTES:  # anyone can ask: keep the newest
                self.quotes.pop(next(iter(self.quotes)))
            self.save()
        return {"price": q["price"], "outputs": q["outputs"], "message": q["message"], "gateway": self.gateway,
                "expires": int(q["at"] + QUOTE_SECONDS)}

    async def open(self, secret, txid, proofs):
        session = self._session(secret)
        if not HEX32.match(str(txid)) or not isinstance(proofs, dict):
            raise PassError("pass_open needs the payment's txid and its proofs")
        async with self.lock:  # monero-wallet-rpc checks one at a time anyway
            p = self.passes.get(session)
            if p and p["state"] != "claiming":
                return self._active(session)
            q = self.quotes.get(session)
            if not q:
                raise PassError("this gateway has no quote for that session (or it expired)")
            confirmed = True
            for o in q["outputs"]:
                r = await asyncio.to_thread(self.check, txid, o["address"], q["message"], str(proofs.get(o["address"], "")))
                if not r.get("good"):
                    raise PassError(f"the payment proof for {o['address'][:12]}… doesn't check out")
                if int(r.get("received") or 0) < o["amount"]:
                    raise PassError(f"the payment gives {o['address'][:12]}… less than its share")
                confirmed = confirmed and int(r.get("confirmations") or 0) > 0
                if not confirmed and not r.get("in_pool"):
                    raise PassError("this gateway's Monero node hasn't seen the payment yet", retry_after=10)
            # noted before the claim, so a crash in between doesn't lose a paid pass
            self.passes[session] = {"state": "claiming", "txid": txid, "since": time.time(), "seen": time.time(),
                                    "confirmed": confirmed, "period": None, "leases": 0, "proof_of": q["outputs"][0]["address"],
                                    "proof": proofs[q["outputs"][0]["address"]], "message": q["message"]}
            self.save()
            try:
                await asyncio.to_thread(self.claim, txid, session)
            except PassError as e:
                if e.retry_after is None:
                    self.passes.pop(session)
                    self.save()
                raise
            self.passes[session]["state"] = "open"
            self.quotes.pop(session, None)
            self.save()
            self.log(f"pass {session[:8]} opened (payment {txid[:12]}…)")
            return self.passes[session]

    def _session(self, secret):
        if not HEX32.match(str(secret)):
            raise PassError("bad session secret")
        return session_of(secret)

    def _active(self, session):
        p = self.passes.get(session)
        if not p:
            raise PassError("this gateway doesn't know that pass")
        if p["state"] == "ended":
            raise PassError(f"this pass has ended ({p.get('why', 'disconnected')})")
        if p["state"] == "claiming":
            raise PassError("this pass isn't open yet")
        if session not in self.live and time.time() - p["seen"] > GRACE_SECONDS:
            self._end(session, "disconnected")
            raise PassError("this pass has ended (disconnected)")
        return p

    def resume(self, secret):
        return self._active(self._session(secret))

    def _end(self, session, why):
        p = self.passes[session]
        # what stays is enough to never open this session again
        self.passes[session] = {"state": "ended", "txid": p["txid"], "seen": p["seen"], "why": why}
        self.live.pop(session, None)
        self.save()
        self.log(f"pass {session[:8]} ended: {why}")

    def end(self, secret):
        session = self._session(secret)
        if self.passes.get(session, {}).get("state") == "open":
            self._end(session, "disconnected")

    async def tick(self):
        """Every few seconds: end passes whose client is gone or whose payment vanished."""
        now = time.time()
        for session, p in list(self.passes.items()):
            if p["state"] != "open":
                continue
            if session in self.live:
                p["seen"] = now
            elif now - p["seen"] > GRACE_SECONDS:
                self._end(session, "disconnected")
                continue
            if not p["confirmed"] and now - p.get("checked", 0) > 60:
                p["checked"] = now
                try:
                    r = await asyncio.to_thread(self.check, p["txid"], p["proof_of"], p["message"], p["proof"])
                    p["confirmed"] = int(r.get("confirmations") or 0) > 0
                except PassError:
                    pass  # the node is away, or lost the transaction: the deadline decides
                if p["confirmed"]:
                    self.save()
                elif now - p["since"] > CONFIRM_SECONDS and self.passes.get(session) is p:
                    self._end(session, "the payment never got into a block")
        for session, q in list(self.quotes.items()):
            if now - q["at"] > QUOTE_SECONDS:
                del self.quotes[session]

    def status(self):
        opened = [p for p in self.passes.values() if p["state"] != "claiming"]
        return {"taking": bool((self.view() or {}).get("pass_price")), "open": sum(p["state"] == "open" for p in opened),
                "sold": len(opened)}

    async def handle(self, msg, reader, writer, issuer):
        """One client's connection, from its first message on."""
        token, session = object(), None
        try:
            while True:
                session, reply = await self._answer(msg, session, token, issuer)
                writer.write(json.dumps({"id": msg.get("id"), "jsonrpc": "2.0", "error": None, **reply}).encode() + b"\n")
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), 600)
                if not line:
                    return
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    return
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            if session and self.live.get(session) is token:
                self.live.pop(session)
                if session in self.passes:
                    self.passes[session]["seen"] = time.time()
            writer.close()

    async def _answer(self, msg, session, token, issuer):
        a = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        method = msg.get("method")
        try:
            if method == "pass_quote":
                return session, {"result": await self.quote(a.get("session"))}
            if method in ("pass_open", "pass_resume"):
                p = await self.open(a.get("secret"), a.get("txid"), a.get("proofs")) if method == "pass_open" \
                    else self.resume(a.get("secret"))
                session = self._session(a["secret"])
                self.live[session] = token  # a new connection takes over from an old one
                return session, {"result": {"status": "OK", "since": int(p["since"])}}
            if method == "pass_end":
                self.end(a.get("secret"))
                return None, {"result": {"status": "OK"}}
            if method == "lease":
                if not session or self.live.get(session) is not token:
                    raise PassError("open the pass on this connection first")
                return session, issuer.issue_pass(self._active(session), a.get("expiry"), a.get("blinded"))
            raise PassError("unknown request")
        except PassError as e:
            err = {"code": -4, "message": str(e)}
            if e.retry_after:
                err["retry_after"] = e.retry_after
            return session, {"error": err}
