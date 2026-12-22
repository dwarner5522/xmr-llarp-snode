"""The mining gateway's stratum proxy (milestone G1, SNODE_WALLET_PLAN.md Section 5).

Clients mine through this proxy, which sits in front of a local P2Pool:

  client (BRSMiner or ARM-xmr-miner)  --stratum-->  proxy  --stratum-->  p2pool

  - Each client gets its own upstream connection, logged in as "<client id>+<difficulty>":
    P2Pool's fixed custom difficulty. That's the pseudo-share difficulty, set so that a
    client hashing at min_hashrate submits about once every pseudo_share_seconds.
  - P2Pool recomputes the RandomX hash of every result and answers OK only for valid work
    at that difficulty, so the proxy counts OK answers: each is worth `difficulty` hashes.
    That gives a rolling hashrate per client (G2 turns it into access leases).
  - Results strong enough to be P2Pool shares are P2Pool's business: they enter its
    sidechain and pay, through PPLNS, the wallet it was mining to.
  - While a client's verified hashing keeps up with min_hashrate, it may ask for an access
    lease over the same connection (method "lease", G2): a partially blind RSA signature
    on a lease ID the gateway never sees (LeaseIssuer, blindrsa.py).
  - The proxy decides that wallet. PayoutRotation spreads the verified work over the
    contributors of this epoch's payees in proportion to the ledger's split, and the
    gateway switches P2Pool's wallet (patched P2Pool's `wallet` console command). Clients
    never choose the payout address.

Nothing here touches funds or keys.
"""

import asyncio
import itertools
import json
import math
import time
from collections import deque

from .blindrsa import BlindRsaError

MAX_LINE = 64 * 1024  # longest stratum message accepted from either side
IDLE_TIMEOUT = 600  # seconds without a message from the client before it's dropped


# ---------------------------------------------------------------- difficulty


def target_difficulty(target_hex):
    """The difficulty a stratum job's target stands for. Monero stratum sends the target
    little-endian: 4 bytes (compared against the hash's top 32 bits) or 8 bytes."""
    raw = bytes.fromhex(target_hex)
    t = int.from_bytes(raw, "little")
    if t == 0:
        raise ValueError("zero target")
    if len(raw) == 4:
        t <<= 32
    elif len(raw) != 8:
        raise ValueError("target must be 4 or 8 bytes")
    return (2**64 - 1) // t


# ---------------------------------------------------------------- payout rotation


def payee_weights(payees):
    """{address: weight} from the ledger's /payees: each payee snode gets an equal part,
    divided among its contributors by the frozen split (ppm). Weights sum to 1."""
    weights = {}
    snodes = [p for p in payees if p.get("split")]
    for p in snodes:
        total = sum(int(s["ppm"]) for s in p["split"]) or 1
        for s in p["split"]:
            if int(s["ppm"]) > 0:
                weights[s["address"]] = weights.get(s["address"], 0.0) + int(s["ppm"]) / total / len(snodes)
    return weights


class PayoutRotation:
    """Chooses the wallet P2Pool mines to, so that verified work is spread over the
    payees' contributors in proportion to their weights.

    Weighted fair queueing with carried balances: every verified hash adds weight × hashes
    to each address's balance and takes the hashes off the address it was mined to; the
    address with the largest balance is mined to next. Balances carry over when the payee
    list changes (addresses that leave are dropped, new ones start at zero), so short
    epochs don't favour whoever happens to be chosen first in each epoch."""

    def __init__(self):
        self.epoch = None
        self.weights = {}
        self.balance = {}  # address -> hashes it's owed (negative: mined ahead of its share)
        self.work = {}  # address -> verified hashes mined to it since its payee list began

    def set_payees(self, epoch, payees):
        """A new payee list. Returns True when the addresses or weights changed."""
        weights = payee_weights(payees)
        self.epoch = epoch
        if weights == self.weights:
            return False
        if set(weights) != set(self.weights):
            self.work = {}
        self.weights = weights
        self.balance = {a: self.balance.get(a, 0.0) for a in weights}
        return True

    def credit(self, address, hashes):
        if address not in self.weights:
            return
        for a, w in self.weights.items():
            self.balance[a] += w * hashes
        self.balance[address] -= hashes
        self.work[address] = self.work.get(address, 0) + hashes

    def choose(self):
        """The address furthest behind its share, or None when there are no payees."""
        if not self.weights:
            return None
        return max(self.weights, key=lambda a: (self.balance.get(a, 0.0), self.weights[a]))

    def summary(self):
        total = sum(self.work.values())
        return [{"address": a, "weight": round(w, 6), "work": self.work.get(a, 0),
                 "share": round(self.work.get(a, 0) / total, 6) if total else 0.0}
                for a, w in sorted(self.weights.items(), key=lambda kv: -kv[1])]


# ---------------------------------------------------------------- hashrate


class HashrateMeter:
    """Rolling hashrate from verified pseudo-shares."""

    def __init__(self, window=300):
        self.window = window
        self.events = deque()  # (time, hashes)
        self.first = None
        self.last = None
        self.total = 0

    def add(self, hashes, now=None):
        now = time.time() if now is None else now
        self.events.append((now, hashes))
        self.first = self.first or now
        self.last = now
        self.total += hashes
        self._trim(now)

    def hashes_since(self, t):
        return sum(h for when, h in self.events if when >= t)

    def _trim(self, now):
        while self.events and self.events[0][0] < now - self.window:
            self.events.popleft()

    def rate(self, now=None):
        """Hashes per second over the window, or since the first share if that's shorter.
        Without at least two shares in the window there's no estimate (0)."""
        now = time.time() if now is None else now
        self._trim(now)
        if len(self.events) < 2:
            return 0.0
        span = min(self.window, now - self.first)
        return sum(h for _, h in self.events) / span if span > 0 else 0.0


# ---------------------------------------------------------------- the proxy


class Client:
    _ids = itertools.count(1)

    def __init__(self, peer):
        self.id = f"c{next(self._ids)}"
        self.peer = peer
        self.connected = time.time()
        self.meter = HashrateMeter()
        self.accepted = 0
        self.rejected = 0
        self.agent = ""
        self.jobs = {}  # job id -> (difficulty, wallet it pays)
        self.pending = {}  # submit request id -> job id
        self.login_id = None
        self.lease_period = None  # the period this client last got a lease in
        self.leases = 0


class StratumProxy:
    """One upstream P2Pool connection per client; counts verified pseudo-shares."""

    def __init__(self, upstream_host, upstream_port, difficulty, rotation, wallet_getter, log=print, issuer=None, passes=None):
        self.upstream = (upstream_host, upstream_port)
        self.difficulty = max(1000, int(difficulty))  # P2Pool won't go below 1000
        self.rotation = rotation
        self.wallet = wallet_getter  # the wallet P2Pool is mining to right now
        self.log = log
        self.clients = {}
        self.refuse = None  # a reason to turn new clients away (e.g. no payees)
        self.accepted_total = 0
        self.issuer = issuer  # LeaseIssuer, or None: no leases from this gateway
        self.passes = passes  # passes.PassDesk, or None: mining is the only way in

    async def handle(self, reader, writer):
        peer = writer.get_extra_info("peername")
        client = Client(f"{peer[0]}:{peer[1]}" if isinstance(peer, tuple) else str(peer))
        try:
            first = await asyncio.wait_for(reader.readline(), IDLE_TIMEOUT)
            msg = json.loads(first)
        except (OSError, ValueError, asyncio.TimeoutError):
            writer.close()
            return
        if isinstance(msg, dict) and str(msg.get("method")).startswith("pass_"):
            if self.passes and self.issuer:
                await self.passes.handle(msg, reader, writer, self.issuer)
            else:
                await self._reply_error(writer, first, "this gateway doesn't take session passes")
            return
        if self.refuse:
            await self._reply_error(writer, first, self.refuse)
            return
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(*self.upstream, limit=MAX_LINE), 10)
        except (OSError, asyncio.TimeoutError) as e:
            self.log(f"{client.id}: p2pool unreachable: {e}")
            await self._reply_error(writer, first, "the mining gateway isn't ready")
            return
        self.clients[client.id] = client
        self.log(f"{client.id} connected from {client.peer}")
        try:
            done, pending = await asyncio.wait(
                [asyncio.ensure_future(self._from_client(client, first, reader, up_writer, writer)),
                 asyncio.ensure_future(self._from_upstream(client, up_reader, writer))],
                return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
        finally:
            self.clients.pop(client.id, None)
            for w in (writer, up_writer):
                w.close()
            self.log(f"{client.id} disconnected ({client.accepted} accepted, {client.rejected} rejected)")

    async def _reply_error(self, writer, line, message):
        try:
            req = json.loads(line)
            req = req if isinstance(req, dict) else {}
            writer.write(json.dumps({"id": req.get("id"), "jsonrpc": "2.0", "error": {"code": -1, "message": message}}).encode() + b"\n")
            await writer.drain()
        except (OSError, ValueError, asyncio.TimeoutError, asyncio.LimitOverrunError):
            pass
        writer.close()

    async def _from_client(self, client, first, reader, up_writer, writer):
        while True:
            line = first or await asyncio.wait_for(reader.readline(), IDLE_TIMEOUT)
            first = None
            if not line:
                return
            try:
                msg = json.loads(line)
            except ValueError:
                return  # not stratum
            if not isinstance(msg, dict):
                return
            method = msg.get("method")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if method == "login":
                if client.login_id is not None:
                    return
                client.login_id = msg.get("id")
                client.agent = str(params.get("agent", ""))[:80]
                # the client's own login (often a wallet address) is ignored: the gateway pays
                msg["params"] = {**params, "login": f"{client.id}+{self.difficulty}", "pass": "x"}
            elif method == "lease":  # answered here: P2Pool never sees leases
                writer.write(json.dumps(self._lease(client, msg.get("id"), params)).encode() + b"\n")
                await writer.drain()
                continue
            elif method == "submit":
                job = str(params.get("job_id", ""))
                client.pending[msg.get("id")] = job
                if len(client.pending) > 256:  # answers never came; don't grow forever
                    client.pending.pop(next(iter(client.pending)))
            up_writer.write(json.dumps(msg).encode() + b"\n")
            await up_writer.drain()

    async def _from_upstream(self, client, up_reader, writer):
        while True:
            line = await up_reader.readline()
            if not line:
                return
            try:
                msg = json.loads(line)
            except ValueError:
                return
            if isinstance(msg, dict):
                self._observe(client, msg)
            writer.write(line if line.endswith(b"\n") else line + b"\n")
            await writer.drain()

    def _record_job(self, client, job):
        if isinstance(job, dict) and job.get("job_id") and job.get("target"):
            try:
                client.jobs[str(job["job_id"])] = (target_difficulty(job["target"]), self.wallet())
            except ValueError:
                return
            if len(client.jobs) > 64:
                client.jobs.pop(next(iter(client.jobs)))

    def _observe(self, client, msg):
        if msg.get("method") == "job":
            self._record_job(client, msg.get("params"))
            return
        result = msg.get("result")
        if msg.get("id") == client.login_id and isinstance(result, dict):
            self._record_job(client, result.get("job"))
            return
        if msg.get("id") in client.pending:
            job = client.pending.pop(msg["id"])
            if isinstance(result, dict) and result.get("status") == "OK" and job in client.jobs:
                diff, wallet = client.jobs[job]
                client.accepted += 1
                self.accepted_total += 1
                client.meter.add(diff)
                self.rotation.credit(wallet, diff)
            else:
                client.rejected += 1

    def _lease(self, client, req_id, params):
        if self.issuer is None:
            res = {"error": {"code": -2, "message": "this gateway doesn't issue leases"}}
        elif client.login_id is None:
            res = {"error": {"code": -2, "message": "log in first"}}
        else:
            res = self.issuer.issue(client, params.get("expiry"), params.get("blinded"), self.difficulty)
        return {"id": req_id, "jsonrpc": "2.0", "error": None, **res}

    def status(self, min_hashrate=0):
        now = time.time()
        out = []
        for c in self.clients.values():
            rate = c.meter.rate(now)
            out.append({"id": c.id, "peer": c.peer, "agent": c.agent, "since": int(c.connected),
                        "accepted": c.accepted, "rejected": c.rejected, "hashrate": round(rate, 1),
                        "last_share": int(c.meter.last) if c.meter.last else None,
                        "meets_minimum": bool(min_hashrate) and rate >= min_hashrate, "leases": c.leases})
        return out


# ---------------------------------------------------------------- access leases (G2)


def poisson_floor(expected, alpha):
    """The fewest events k such that a Poisson count with this mean falls below k with
    probability at most alpha: a client hashing at exactly the minimum passes the test
    `count >= k` with probability at least 1 - alpha."""
    k, below, term = 0, 0.0, math.exp(-expected)
    while below + term <= alpha:
        below += term
        k += 1
        term *= expected / k
    return k


class LeaseIssuer:
    """Signs access leases for clients whose verified hashing keeps up.

    Time is cut into periods of lease_seconds / 2. A client may get one lease per period;
    a lease issued in period k expires at the end of period k+1, so a client that misses
    one renewal keeps access, and one that stops hashing loses it within a lease period
    of its last lease. The rules:
      - it has been connected for at least one period (so there's something to measure);
      - its verified pseudo-shares over the last lease_seconds (or since it connected)
        reach the count a client at min_hashrate would reach with probability 1 - ALPHA;
      - its last pseudo-share is recent (RECENT_SHARES pseudo-share intervals at the
        minimum rate), so a client that stops is cut off quickly.
    The client blinds the lease, so the gateway learns only that this session got a
    lease for this period, never which lease it was."""

    ALPHA = 0.02
    RECENT_SHARES = 3

    def __init__(self, key, gateway, view_getter, log=print):
        self.key = key  # blindrsa.SigningKey
        self.gateway = gateway  # this snode's pubkey
        self.view = view_getter  # -> {"chain_id", "min_hashrate", "lease_seconds", "pseudo_share_seconds", "published"}
        self.log = log
        self.issued = 0

    @staticmethod
    def info(chain_id, expiry):
        return f"xmr-llarp/v1/{chain_id}/lease/{expiry}".encode()

    def decide(self, client, difficulty, now):
        """None if the client may have a lease now, else (reason, seconds to wait)."""
        v = self.view()
        period = v["lease_seconds"] // 2
        k = int(now // period)
        next_period = (k + 1) * period - now
        if client.lease_period == k:
            return "one lease per period", next_period
        connected = now - client.connected
        if connected < period:
            return "keep mining: the first lease comes after one period", period - connected
        window = min(v["lease_seconds"], connected)
        shares = client.meter.hashes_since(now - window) / difficulty
        need = max(2, poisson_floor(v["min_hashrate"] * window / difficulty, self.ALPHA))
        if shares < need:
            return f"hashing below the minimum ({shares:.0f} pseudo-shares in {window:.0f} s, {need} needed)", 10
        if not client.meter.last or now - client.meter.last > self.RECENT_SHARES * v["pseudo_share_seconds"]:
            return "no recent pseudo-shares", 10
        return None

    def issue(self, client, expiry, blinded, difficulty, now=None):
        now = time.time() if now is None else now
        res = self._sign(expiry, blinded, now, lambda: self.decide(client, difficulty, now))
        if "result" in res:
            client.lease_period = int(now // (self.view()["lease_seconds"] // 2))
            client.leases += 1
        return res

    def issue_pass(self, p, expiry, blinded, now=None):
        """A lease for an open session pass (passes.py): no hashing, one per period."""
        now = time.time() if now is None else now
        period = ((self.view() or {}).get("lease_seconds") or 120) // 2
        k = int(now // period)
        res = self._sign(expiry, blinded, now, lambda: ("one lease per period", (k + 1) * period - now) if p["period"] == k else None)
        if "result" in res:
            p["period"] = k
            p["leases"] += 1
        return res

    def _sign(self, expiry, blinded, now, decide):
        v = self.view()
        if not v or not v.get("published"):
            return {"error": {"code": -2, "message": "this gateway's lease key isn't on the ledger yet"}}
        period = v["lease_seconds"] // 2
        want = (int(now // period) + 2) * period
        if expiry != want:
            return {"error": {"code": -2, "message": f"wrong expiry: leases issued now expire at {want}", "expiry": want}}
        refusal = decide()
        if refusal:
            reason, wait = refusal
            return {"error": {"code": -3, "message": reason, "retry_after": max(1, math.ceil(wait))}}
        try:
            blind_sig = self.key.blind_sign(bytes.fromhex(str(blinded)), self.info(v["chain_id"], expiry))
        except (ValueError, BlindRsaError) as e:
            return {"error": {"code": -2, "message": f"bad blinded message: {e}"}}
        self.issued += 1
        return {"result": {"status": "OK", "gateway": self.gateway, "expiry": expiry, "blind_sig": blind_sig.hex()}}


async def send_console_command(port, cookie, command, timeout=5):
    """A command for P2Pool's local console port (--local-api): the cookie, then the line."""
    reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout)
    try:
        writer.write(cookie.encode() + command.encode() + b"\n")
        await writer.drain()
    finally:
        writer.close()
