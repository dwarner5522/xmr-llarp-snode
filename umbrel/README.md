# XMR LLARP Snode for Umbrel (milestone M5)

`dwarner-xmr-llarp-snode`: an XMR LLARP service node (relay, snode-ledger node and, if you turn it
on, a mining gateway) on an Umbrel, run from a web control page.

**No wallet.** The snode is registered, staked and paid like any other, through the operator's
separate XMR LLARP Wallet. The page makes the snode's registration line (signed with the snode
key), and the operator pastes it into the wallet under Service Nodes → Register; the wallet adds
the operator's reserve proof and sends it to the ledger. Contributors, withdrawals and rewards
are all handled in the wallet too.

Works on **umbrelOS 1.x and Umbrel 0.5.4**: it follows the
same pattern as `dwarner-llarp` (manifest version 1, compose 3.7, the app proxy, no hooks).

**Status:** 0.1.0 (relay and ledger node) is published in `umbrel-app-store`. 0.2.0 adds the
mining gateway.

## What runs

| Service | What | Network |
|---|---|---|
| `web` | [`umbrel_bridge.py`](umbrel_bridge.py), copied from `dwarner-llarp`: hands the app proxy's requests to the node service's unix socket, so the page is only reachable through the Umbrel login | app network, port 7092 behind the proxy (Umbrel port **2122**) |
| `node` | [`xmr_umbrel_node.py`](xmr_umbrel_node.py): supervises everything below through the same `SnodeController` as `xmr-snodectl`, restarts what stops (with backoff), and serves the API | **host** network |
| ↳ `llarpd` | relay, built with the M6 ledger-whitelist patch | UDP **1091** (forward it) |
| ↳ `cometbft` + `llarp-ledgerd` | the ledger node, validating with the snode's key | P2P TCP **26666** (forward it); RPC **26667** on the LAN for desktop wallets (can be turned off) |
| ↳ `monero-wallet-rpc` | the ledger's proof checker only: an empty wallet that checks reserve and payment proofs (v0.18.5.4, hash-checked at build) | 127.0.0.1 only |
| ↳ `p2pool` (gateway) | the patched P2Pool (`p2pool/build.sh`), mini sidechain, on the Monero app's node | sidechain P2P TCP **37894** (forwarding it is optional); its stratum on 127.0.0.1:3341 |
| ↳ stratum proxy (gateway) | `xmrsnode.gateway serve`: clients mine here and get access leases | the relay's tun address, **10.68.0.1:3340**, reached over LLARP at `<snode>.snode:3340` |
| ↳ lease service (gateway) | `llarp-ledgerd leases-serve`: the relay's lease checks, and lease gossip with other snodes | checks on 127.0.0.1:3345; gossip TCP **3346** |

**Monero:** depends on the **Monero Node** app from the official Umbrel App Store (`monero`;
checked against its 0.18.5.4-patch.1 `exports.sh`). It supports mainnet (its default), stagenet
and testnet, chosen in that app's settings; this app follows it. It uses its full RPC
(`APP_MONERO_NODE_IP`, `APP_MONERO_RPC_PORT`, `APP_MONERO_RPC_USER`/`PASS` with digest login) and
its network (`APP_MONERO_NETWORK`). The node is treated as trusted.

**Next to `dwarner-llarp`:** both run `llarpd` on the host network, so this app keeps off LLARP's
ports: UDP 1091 instead of 1090, DNS on 127.0.0.1:15353 instead of 127.3.2.1:53, and the API on
1191 instead of 1190 (`conf.d/45-umbrel.ini`).

## The mining gateway

XMR LLARP Clients pay for network access by mining Monero through a gateway snode; the hashing
pays each epoch's payee snodes directly, through P2Pool. Without at least one gateway on the
ledger, clients have nothing to connect to ("the ledger has no mining gateways yet").

**Off until you turn it on** (Mining gateway → Turn on). Then the node service:

1. starts the lease service;
2. makes the relay use only the ledger's snodes (M6) and check clients' access leases (G3), and
   gives it a tun interface (`xmrsnode0`, `10.68.0.1/16`; set `GATEWAY_IFADDR` if that range is
   taken), then restarts it once;
3. starts P2Pool and the stratum proxy, and publishes the gateway's lease key on the ledger, so
   clients can choose it.

Turning it off stops all three, takes the lease key off the ledger, and drops the lease checks
and the tun. The ledger list stays followed (turn it off separately).

**Needs:** the Monero app synced, with its full RPC and the ZMQ feed it publishes
(`--zmq-pub tcp://0.0.0.0:18083`, `APP_MONERO_ZMQ_PORT`), reached from the host network at
`APP_MONERO_NODE_IP`; about 2.5 GB of memory for P2Pool's RandomX dataset
(`GATEWAY_LIGHT_MODE=1` uses 256 MB, checking hashes more slowly); this snode active on the
ledger, with payees this epoch. The compose file passes `/dev/net/tun` with `NET_ADMIN` for the
relay's tun.

**One snode:** a relay that follows the ledger builds paths only through the ledger's snodes.
While this snode is the only one, a client can reach it (as its edge and its gateway), mine and
get leases, but it can't reach anything beyond it until more snodes are active.

**Mainnet:** the Umbrel Monero app defaults to mainnet. The app holds no funds, so it no longer asks
for a mainnet notice; stakes are made, and money is at risk, only in the operator's wallet.

## The control page

- **Monero node:** synced or not, and any problem (wrong network, login refused).
- **Router:** address, public IP and port (detected, or set by hand), on/off, restart,
  whether it follows the ledger's snode list (M6), and **Download bootstrap file**: the relay's
  `self.signed`, which XMR LLARP Clients start from (`/api/bootstrap`, behind the Umbrel login).
- **Ledger node:** join a ledger (paste its genesis file and a peer) or start a new one; height,
  validator, peer address to give others, genesis download, LAN sharing.
- **This snode:** until it's registered, a form for the operator's address, stake, fee and
  reserved spots that makes the registration line to paste into the XMR LLARP Wallet (the line is
  dropped once the snode appears on the ledger). Once registered: status, stake bar,
  contributors, following the ledger's snode list, and deregistering with the snode's own key.
- **Mining gateway:** on/off, the address clients reach, miners and pseudo-shares, leases issued,
  and the payee address P2Pool is mining to now.
- **This epoch's payees** and the logs (service, router, ledger, cometbft, gateway, p2pool,
  leases).

## Build

GitHub Actions builds the image ([`.github/workflows/umbrel-image.yml`](../.github/workflows/umbrel-image.yml),
copied from `llarp-control`): native amd64 and arm64 runners, joined into one multi-arch tag.
Push a tag like `umbrel-v0.1.0` to release `:0.1.0`, or run the workflow by hand for a
`dev-<commit>` tag. The run's summary gives the `image:tag@sha256:…` reference for
`app/docker-compose.yml`. By hand:

```sh
cd xmr-llarp-snode
docker build -f umbrel/Dockerfile -t ghcr.io/dwarner5522/xmr-llarp-snode-umbrel:0.1.0 .
# both architectures:
docker buildx build --platform linux/amd64,linux/arm64 -f umbrel/Dockerfile \
  -t ghcr.io/dwarner5522/xmr-llarp-snode-umbrel:0.1.0 --provenance=false --push .
```

The image builds `llarpd` from `majestrate/llarp` at `9540db2e7` plus
`llarpd/patches/0001-ledger-whitelist.patch`, `llarp-ledgerd` and `cometbft` v0.38.26 with Go
1.27 (running the ledger tests first), and fetches `monero-wallet-rpc` v0.18.5.4 checked against
hashes from binaryFate's signed `hashes.txt` (pinned in the Dockerfile).

Then pin the image by digest in `app/docker-compose.yml`, copy `app/` (with `icon.svg`) to
`umbrel-app-store/dwarner-xmr-llarp-snode/`, and install it from the store.

## Tested (outside Docker)

The node service ran on this machine with the same environment variables Umbrel sets. It used
a regtest `monerod` that asks for a digest login, like the Monero app's.

- **Monero:** the login worked, and the page showed the node synced.
- **Router:** the relay started on UDP 1091 with its API and DNS moved, and detected its public IP.
  - A relay that exits at once now backs off instead of restarting every 3 seconds (a bug found in this test).
- **Ledger:** started from the page, with this snode as validator, its RPC on `*:26667` and its peer address on the public IP.
- **Registration from a separate wallet:** the page made the registration line for an operator
  address in a separate funded wallet. `llarp-ledgerd register` with that wallet (what the desktop
  wallet does) made the snode **active** with 50 XMR at a 5 % fee, and the page showed it.
- **Deregistering** from the page with the snode key worked, twice in a row after re-registering.
  This test found a ledger bug, now fixed: a deregistration signed with the snode key had no nonce,
  so anyone could replay an old one after the snode registered again. It now needs a nonce, and
  each signature is accepted once (test `TestKeyDeregisterNotReplayable`).
- **Following the ledger:** switched on from the page. The router restarted with `Snode ledger whitelist: 1 active`.
- **Restart:** stopping the service stopped every process. Starting it again brought back the router and the ledger (replayed), with no clicks.
- **Wrong network:** with `MONERO_NETWORK=mainnet` against the regtest node, the page reported the mismatch.
- **Page:** checked in a browser through the bridge.

**Not yet tried:** the Docker build, and running on a real Umbrel (0.5.4 or 1.x).
