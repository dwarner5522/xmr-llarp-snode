# llarpd, patched for the snode ledger (M6) and access leases (G3)

It's upstream llarpd at commit `9540db2e7` (the version the network runs, `0.11.1`) plus eight patches. It speaks the same protocol as other 0.11.1-9540db2e7 nodes and reports its version as `0.11.1-9540db2e7-xmrledger`.

- [`patches/0001-ledger-whitelist.patch`](patches/0001-ledger-whitelist.patch) (M6, about 95 lines): a relay built from this folder **uses only snodes the LLARP snode ledger lists**.
- [`patches/0002-access-leases.patch`](patches/0002-access-leases.patch) (G3, about 1,200 lines, most of it the new `llarp/router/lease_gate.cpp`): **a client's paths need a current access lease**, except paths straight to a mining gateway. See [Access leases (G3)](#access-leases-g3).
- [`patches/0003-lease-gateways.patch`](patches/0003-lease-gateways.patch) (G4, about 170 lines): a client option, `lease-gateway`, so that **without a lease only sessions to the gateway build paths**.
- [`patches/0004-lease-free-rebuild.patch`](patches/0004-lease-free-rebuild.patch) (about 10 lines): **a gateway session whose path dies without a lease builds a fresh lease-free path**, instead of rebuilding the old one.
- [`patches/0005-peer-address.patch`](patches/0005-peer-address.patch) (about 50 lines): a client option, `peer-address=<snode>=<ip[:port]>`, to **reach a snode at another address** than its router contact's, e.g. a snode on your own network when the home router can't loop back to its public address. Relays ignore it.
- [`patches/0006-lease-exempt.patch`](patches/0006-lease-exempt.patch) (about 180 lines): **a relay lets the clients its operator lists in without a lease** (`[router] lease-exempt=<file>`). See [Lease-exempt clients](#lease-exempt-clients).
- [`patches/0007-ledger-contacts.patch`](patches/0007-ledger-contacts.patch): **a relay learns how to reach the ledger's snodes from its ledger node** (`[router] ledger-contacts=<file>`). See [Contacts from the ledger node](#contacts-from-the-ledger-node).
- [`patches/0008-receive-wakeup.patch`](patches/0008-receive-wakeup.patch) (one line moved): **a received packet no longer waits for the next one.** The reader threads woke the event loop before queueing the packet, so it could find nothing to do. Handshakes stalled for 5 s at a time ("intro ack decrypt failed").

## The ledger whitelist (M6)

llarpd still has the service node whitelist Oxen's blockchain used to feed: relays refuse sessions with unlisted relays, drop their routing records, don't gossip them, and only build paths through listed ones. In this fork the whitelist was dead code: it was hard-coded off and nothing fed it. The patch:

- **Adds the relay-only option `[router] ledger-whitelist=<file>`.** Setting it turns the whitelist on; without it llarpd behaves exactly as upstream.
- **Reads that file**, which `llarp-ledgerd serve -whitelist-out <file>` keeps current:

  ```
  active <snode pubkey hex>     fully staked: may connect and carry paths (whitelist)
  pending <snode pubkey hex>    registered, stake not complete: may connect, no paths (greylist)
  ```

  It re-reads the file every 30 seconds when it changes, skips malformed lines, and keeps the previous list if a new one has **no active snodes**, so a broken file can't cut a relay off.
- **Turns on llarpd's built-in reachability testing** between relays, as whitelist mode always did. The results aren't sent to the ledger yet; that's future health-vote work.

Clients aren't changed: a stock client can use a network of patched relays.

## Contacts from the ledger node

A relay that follows the ledger connects only to the ledger's snodes, but it can only find those it has a router contact for. If its bootstrap relays aren't on the ledger, it never meets the others. So `llarp-ledgerd` nodes swap the snodes' contacts (see [the ledger's README](../ledgerd/README.md#snode-contacts)) and write them to a file:

- **Relay:** `[router] ledger-contacts=<file>`, a bencoded list of router contacts. It needs `ledger-whitelist`. The file is checked every 30 seconds, without a restart. Each contact must be signed by its snode, not expired, and on the ledger's list; the newer one wins.
- `ledger enforce on` sets it, and the Umbrel and VPS packages add it when they start.

[`tests/e2e/contacts.py`](../tests/e2e/contacts.py) runs it with real ledger nodes, registrations and relays.

## Access leases (G3)

A client has full access only while it mines through a gateway. The gateway signs it a short access lease each period (see the snode README's *Access leases (G2)*). This patch makes the relays check it.

**On a relay** (`[router] lease-service=127.0.0.1:3345`, which needs `ledger-whitelist`):

- **A client presents its lease to one relay, its edge.** It sends a new DHT message, `L`, straight over the link, never along a path. The edge asks the snode's lease service (`/check`: signature, expiry, not in use at another snode) and answers with `K`.
- **The edge checks every path a client builds through it**, including the periodic rebuilds:
  - with a current lease, the path is built as usual;
  - without one, it's built only if the next hop is a **mining gateway** (a `gateway <pubkey>` line in the whitelist; `llarp-ledgerd` writes one for each active snode with a lease key). Otherwise it's refused;
  - a client straight to a gateway (one hop) is allowed there, and nowhere else.
- **The edge marks each lease-free path for the gateway.** Every hop adds a frame of random padding to the build message (`frames[7]`). On a lease-free path the edge writes in its place a marker encrypted to the gateway, holding the path's ID. Only the gateway can read it, and the client can't remove it. To anyone else it looks like the usual padding.
- **The gateway ends a marked path there.** It refuses to extend it. It also refuses to let it reach hidden services, to exit to the internet, or to take over an existing exit. All the path can reach is the gateway's own address, where the stratum proxy listens.
- **When a client's lease runs out, the edge drops every path it built on that lease** (checked every 2 s). The client can then rebuild only lease-free paths.

**On a client** (`[network] lease-edge=<edge>.snode`, `lease-file=<lease.json>`, kept current by `xmrsnode.leaseclient`):

- It presents each new lease to the edge, and again every 30 s.
- **Every path starts at the edge.**
- **Without a current lease,** `.snode` sessions are built as edge → snode (only gateways accept them), and nothing else is built. With `lease-gateway=<gateway>.snode` (0003; may be repeated), only sessions to those snodes build. Without it, a session to any other snode keeps trying edge → snode builds, which the edge refuses. Those builds use up the client's build limit for its edge, so the gateway session may never rebuild after a lease runs out. The G4 client found this, and the client always sets it.
- **With a lease,** paths are built as usual, with the configured `hops`.
- **When a path of a gateway session dies without a lease** (0004), the session builds a new lease-free path (edge → gateway, or only the gateway when it's the edge). It used to rebuild the dead path on its old hops: a path built with a lease has several, which the edge refuses and the client skips, so the session was left with no path. The G4 test found this with the client's edge being the gateway itself (`tests/e2e/g4_client.py --edge-is-gateway`, a network with one gateway snode): the gateway stayed unreachable for minutes after a lease ran out, or for good.

**Config errors:** `lease-service` without `ledger-whitelist`, or `lease-edge` without `lease-file`, stops llarpd at start.

**The snode side:**

```sh
xmr-snodectl leases start          # the lease service
xmr-snodectl leases enforce on     # adds conf.d/61-xmr-leases.ini; needs ledger enforcement and this build
# then restart the router
```

## Lease-exempt clients

A SNApp server (xmr-llarp-snapp) has to stay reachable whether or not it mines. The operator of a snode can let one in without a lease:

- **Relay:** `[router] lease-exempt=<file>`, one client identity pubkey (hex) per line, then an optional note. Those clients get full access at this relay, as if they always held a lease. No file means nobody is exempt. It's re-read when it changes, and a client taken off it loses its paths within seconds. `leases enforce on` sets it to `exempt.txt` in the lease service's folder; `xmr-snodectl leases exempt|unexempt <ID>` edits it.
- **Client:** `[network] identity-key=<file>` keeps the router identity that's listed (clients otherwise make a new one at every start). `exempt-edge=<snode>.snode`, repeatable, names the relays that list it. The client stays connected to all of them, and every path starts at one that's connected.

The list is each operator's own: it isn't on the ledger, and other relays don't see it. **Whoever holds a listed key has free access through that relay**, so list only servers you trust.

## Build

```sh
./build.sh          # -> bin/llarpd
```

It clones your existing `../../../llarp` checkout **read-only** into `work/` (that checkout is never modified), checks out `9540db2e7`, fetches the pinned submodules from GitHub, applies the patches and builds. It needs cmake, g++, and libuv, libsodium, openssl, sqlite3 and libunbound development packages.

## Use it

```sh
xmr-snodectl ledger enforce on    # refused until the ledger has active snodes
# then restart the ledger (keeps the list current) and the router
xmr-snodectl ledger stop && xmr-snodectl ledger start
xmr-snodectl router stop && xmr-snodectl router start
```

`enforce on` switches the router to `bin/llarpd` and adds `conf.d/60-xmr-ledger.ini` to the router's data dir. LLARP Control's own override is left alone. `enforce off` removes the file.

## Tested (M6)

Six patched relays on one machine, on a private network (`netid=xmrtest`):

| Step | Result |
|---|---|
| No whitelist file yet | No relay connects to anyone (strict by design; that's why `enforce on` waits for active snodes) |
| Relays 1–5 listed as active, relay 6 unlisted | 1–5 formed a full mesh and passed reachability tests. None opened a session to 6, and relay 1 closed each session relay 6 opened to it within 150 ms ("has been de-registered"). |
| Relay 6 made active, relay 5 made pending | After the 30-second reload, relay 6's sessions stayed open and it passed reachability tests. Relay 5 kept its sessions, as pending (greylisted) relays do. |
| Relay 5 removed (deregistered) | Every relay dropped relay 5 within 30 seconds and opened no new sessions to it |
| A file with no active snodes and malformed lines | Bad lines skipped, the empty list refused, and connections kept |

The list came from a real `llarp-ledgerd`, which wrote the active snodes of the M4 test ledger.

## Tested (G3)

[`tests/e2e/g3_network.py`](../tests/e2e/g3_network.py) runs a whole private network inside a user and network namespace (`unshare -Urn`), so it needs no root and doesn't touch the real network:

- **Six relays** built by `build.sh`, each with a lease service. Relay 2 is a gateway, relay 3 hosts a plain TCP service, and relay 4 is the client's edge.
- **The gateway's stratum proxy and lease issuer**, in front of a fake P2Pool.
- **A patched client with a tun interface,** with the lease relay and a simulated miner (10 kH/s) going through it to the gateway's `.snode` address.
- **A stock client.**
- **Leases of 40 s,** so the run takes about 6 minutes.
- **A stand-in for the ledger's `/leases` query.** The real ledger, and BRSMiner, were run end to end in G2.

Two clean runs both passed. These are the numbers from the second:

| Step | Result |
|---|---|
| No lease | The gateway answered stratum at once. The other snode stayed unreachable for 60 s: llarpd doesn't even resolve its `.snode` name, since no path to it can be built. |
| Hashing | The first lease came after one period. The other snode was reachable 34 s after mining started, over a 3-hop path (edge, relay, snode), and in 20 of 20 checks over the next 80 s, across 6 lease renewals. |
| Mining stopped | The last lease expired 30 s later. The edge dropped the client's 8 paths 0.6 s after that, and the snode was unreachable from 31 s on, within one lease period. The gateway stayed reachable. |
| Stock client | It reached nothing: it can't hold a lease, and its default 3-hop paths to a gateway pass a non-gateway hop. |
| Refusals | The edge refused 110 lease-free paths to non-gateways. Gateways refused 152 attempts to extend a marked path past them. |

## Limits

- **It only works as patched relays become common.** Unpatched relays still talk to anyone, so enforcement grows as operators switch.
- **Bootstrap relays must be registered snodes**, or patched relays drop them.
- **Lease checks only bind at patched edges.** A client that picks an edge without the G3 patch, or one whose operator hasn't turned on `leases enforce`, gets full access. The ledger could make lease checks a condition of being active; that's still to decide.
- **The edge sees more than other hops do.** It sees the client's IP, that the client holds a lease (though not which miner earned it: leases are blind), and, for a lease-free path, which gateway it goes to. All of a client's paths start at one edge, like a Tor guard.
- **A lease-free session is two hops** (edge, gateway), so the edge sees the client talking to that gateway. That's mining traffic only.
- **Stock clients can't use a network that checks leases.** They can't hold a lease, and their default paths to a gateway are refused. G4's client runs this build.
- **A client forgets a snode that refused it.** llarpd treats the refusal as a deregistration and drops the snode's contact. After the client gets a lease it looks the snode up again; in the test that took a few seconds.
- **The lease service must be up.** While it's down, the edge refuses every new lease, so clients reach only gateways.
- **Reachability results stay local** for now. Feeding them to the ledger as health votes is the next step for snode health.
