# Patched P2Pool for the mining gateway (milestone G1)

The mining gateway (`xmrsnode/gateway.py`) runs P2Pool, the decentralized Monero pool,
so that clients' hashing pays this epoch's payee snodes directly in Monero coinbase
outputs. There's no treasury and no pool operator holding funds.

## Why a patch

Stock P2Pool pays exactly one wallet, the `--wallet` it was started with: its stratum
login only sets a worker name and a fixed difficulty (`name+difficulty`). The gateway has to spread
the hashing over every contributor of every payee, weighted by the ledger's split, so it
must change that wallet while P2Pool runs.

[`patches/0001-wallet-console-command.patch`](patches/0001-wallet-console-command.patch)
adds one console command:

```
wallet <primary address>
```

- The address must be on the same Monero network, and a primary address (P2Pool needs the
  main address for subaddresses).
- The new wallet is queued and applied on P2Pool's main loop at the next block template
  update, which the command triggers, so the template is never built from a half-written
  wallet. Shares already submitted keep paying the wallet they were mined to.
- The sidechain protocol is untouched: a patched P2Pool pools with stock P2Pool nodes.

The gateway sends the command through P2Pool's local console port (`--local-api` writes
its port and cookie to `<data-api>/local/console`).

## Build

```sh
./build.sh        # clones SChernykh/p2pool v4.18.1 into ./work, patches, builds ./bin/p2pool
```

It needs P2Pool's usual build dependencies (`build-essential cmake libuv1-dev libzmq3-dev
libsodium-dev libcurl4-openssl-dev`). gRPC (Tari merge mining) is left out. Only the
BoringSSL copy inside it is fetched, because P2Pool's TLS support builds from it.

## What P2Pool needs from the snode

- **A full local `monerod`.** P2Pool uses `get_miner_data` and `submit_block`, so it can't
  use a restricted or remote public node.
- **Monero's ZMQ feed:** `monerod --zmq-pub tcp://127.0.0.1:18083`.
- **Memory:** about 2.5 GB for RandomX verification, or 256 MB with
  `gateway_light_mode` (slower checks).

## Testing on regtest

Stock P2Pool refuses a regtest node, because `get_info` reports none of mainnet, testnet or
stagenet there ("fakechain"). The G1 test put a small test-only relay in front of the
regtest node that reports `mainnet: true` (setting `gateway_monerod`). It also used a
private sidechain (`gateway_sidechain` pointing at a config with its own name and
password) so it could never pool with real P2Pool nodes. See SNODE_WALLET_PLAN.md,
"What G1 found".
