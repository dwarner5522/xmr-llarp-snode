# llarpd, patched for the snode ledger (M6)

A relay (snode) built from this folder **uses only snodes the LLARP snode ledger lists**. It's upstream llarpd at commit `9540db2e7` (the version the network runs, `0.11.1`) plus one small patch, [`patches/0001-ledger-whitelist.patch`](patches/0001-ledger-whitelist.patch), about 95 lines. It speaks the same protocol as other 0.11.1-9540db2e7 nodes and reports its version as `0.11.1-9540db2e7-xmrledger`.

## What the patch does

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

## Build

```sh
./build.sh          # -> bin/llarpd
```

It clones your existing `../../../llarp` checkout **read-only** into `work/` (that checkout is never modified), checks out `9540db2e7`, fetches the pinned submodules from GitHub, applies the patch and builds. It needs cmake, g++, and libuv, libsodium, openssl, sqlite3 and libunbound development packages.

## Use it

```sh
xmr-snodectl ledger enforce on    # refused until the ledger has active snodes
# then restart the ledger (keeps the list current) and the router
xmr-snodectl ledger stop && xmr-snodectl ledger start
xmr-snodectl router stop && xmr-snodectl router start
```

`enforce on` switches the router to `bin/llarpd` and adds `conf.d/60-xmr-ledger.ini` to the router's data dir. LLARP Control's own override is left alone. `enforce off` removes the file.

## Tested

Six patched relays on one machine, on a private network (`netid=xmrtest`):

| Step | Result |
|---|---|
| No whitelist file yet | No relay connects to anyone (strict by design; that's why `enforce on` waits for active snodes) |
| Relays 1–5 listed as active, relay 6 unlisted | 1–5 formed a full mesh and passed reachability tests. None opened a session to 6, and relay 1 closed each session relay 6 opened to it within 150 ms ("has been de-registered"). |
| Relay 6 made active, relay 5 made pending | After the 30-second reload, relay 6's sessions stayed open and it passed reachability tests. Relay 5 kept its sessions, as pending (greylisted) relays do. |
| Relay 5 removed (deregistered) | Every relay dropped relay 5 within 30 seconds and opened no new sessions to it |
| A file with no active snodes and malformed lines | Bad lines skipped, the empty list refused, and connections kept |

The list came from a real `llarp-ledgerd`, which wrote the active snodes of the M4 test ledger.

## Limits

- **It only works as patched relays become common.** Unpatched relays still talk to anyone, so enforcement grows as operators switch.
- **Bootstrap relays must be registered snodes**, or patched relays drop them.
- **Reachability results stay local** for now. Feeding them to the ledger as health votes is the next step for snode health.
