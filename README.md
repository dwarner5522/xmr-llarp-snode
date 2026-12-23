# xmr-llarp-snode

Run an **LLARP service node (snode)** with a **Monero wallet** built in. One program for:

- **Router:** `llarpd` in relay mode.
- **Wallet:** the official `monero-wallet-rpc`, connected to a Monero node you already have. Its primary address is the snode's payout address.

It has two front ends: a GTK desktop app (`xmr_snode_gui.py`) and a CLI (`xmr-snodectl`). Both share the same settings and running services. See [PLAN.md](PLAN.md) for the design and milestones, and `STRATEGY.md` for the incentive ideas. (`STRATEGY.md` and `SNODE_WALLET_PLAN.md` are the project's design documents, kept outside this repo.)

**On a VPS?** Use the Debian/Ubuntu package in [`vps/`](vps/README.md) instead: a systemd
service with the relay, ledger node and mining gateway on remote Monero nodes (with
automatic failover), no wallet, and the `xmr-snode` command (`prepare-registration`,
`status`, `sn-status`). On an Umbrel, use the app in [`umbrel/`](umbrel/README.md).

> **Stagenet by default.** Stagenet coins have no value. Not yet reviewed for mainnet funds.

## Requirements

- Python 3, plus GTK 3 and PyGObject for the GUI.
- `monero-wallet-rpc` (v0.18.x). It's found on `PATH` or in an unpacked `~/monero-*` release; the Monero GUI bundle keeps it in `extras/`.
- A Monero node (`monerod`) on the same network: your own, your Umbrel's, or a public one. Defaults to `127.0.0.1:38081` (stagenet).
- `llarpd` for the router. Relay mode needs a public IP or a forwarded UDP port.

Run only one `llarpd` per machine: this program, LLARP Control and `xbt-llarp-snode` each start their own.

## Quick start (CLI)

```sh
./xmr-snodectl config daemon_host 127.0.0.1    # your Monero node (stagenet)
./xmr-snodectl node                            # check it
./xmr-snodectl wallet start
./xmr-snodectl wallet create --remember        # then: ./xmr-snodectl wallet seed (write it down)
./xmr-snodectl status

./xmr-snodectl wallet newaddr --label payer-1  # a subaddress
./xmr-snodectl wallet balance
./xmr-snodectl wallet history
./xmr-snodectl wallet send --to <address> --amount 0.5   # shows the fee, asks before broadcasting

./xmr-snodectl router generate-config
./xmr-snodectl router start
```

Other wallet actions: `restore` (with `--height`), `open`, `close`, `sync`, `stop`, `restart`, `forget-password`.

`xmr-snodectl config` lists all settings:
- `network`: stagenet, testnet or mainnet
- `daemon_host`, `daemon_port`
- `daemon_login`
- `daemon_ssl`
- `daemon_trusted`: true, false or `default`, which means automatic
- `daemon_proxy`
- `wallet_rpc`, `wallet_dir`, `wallet_name`

## Desktop app

```sh
./xmr_snode_gui.py
```

It has three tabs:
- **Wallet:** start or stop the service; create, restore or open a wallet; balance; payout address; Receive, Send, Sync now, Show seed; transaction history.
- **Router:** start, stop, generate config, and the snode address.
- **Monero node:** where the node is, whether to trust it, and what it reports.

## Ledger: registering and staking

The snode ledger (`ledgerd/`, see [ledgerd/README.md](ledgerd/README.md)) records registrations and reserve-proof stakes: 50 XMR per snode, operator at least 25 %, up to 10 contributors. Building it needs Go 1.27, and running it needs CometBFT v0.38.

```sh
# a single-validator ledger on this machine (until the multi-validator ledger, M4)
./xmr-snodectl ledger init-devnet          # --stake, --operator-pct, --max-contributors to change
./xmr-snodectl ledger start                # proof checker + llarp-ledgerd + cometbft

# register this snode (like Oxen's prepare_registration + register_service_node)
./xmr-snodectl ledger prepare --amount 20 --fee 5 [--reserve <address>=10]
./xmr-snodectl ledger register             # the wallet makes the reserve proof

# stake in any snode (another machine can do this; point ledger_rpc at a ledger node)
./xmr-snodectl ledger contribute --snode <pubkey or .snode> --amount 15
./xmr-snodectl ledger withdraw --snode <...>

./xmr-snodectl ledger snodes               # also: show [--snode ...], payees, status
./xmr-snodectl ledger stake-spent --key-image <hex> --txid <hex>
./xmr-snodectl ledger deregister           # with the snode key (or --snode X with the operator wallet)
```

A ledger run by several snodes (M4):

```sh
# the first snode creates it; this snode is its genesis validator
./xmr-snodectl config ledger_p2p_listen 0.0.0.0
./xmr-snodectl config ledger_p2p_external <your public host>
./xmr-snodectl ledger init-devnet
./xmr-snodectl ledger node-id               # <id>@<host>:<port> for others

# every other snode joins with the genesis file and a peer
./xmr-snodectl ledger join --genesis genesis.json --peer <id>@<host>:<port>
./xmr-snodectl ledger start
./xmr-snodectl ledger validators            # the committee; snodes join it by themselves once active
```

**Paying snodes (M7).** Each epoch the ledger names its payee snodes and freezes each one's split. Anyone with XMR can pay them, and the coins go straight to the contributors' wallets:

```sh
./xmr-snodectl ledger payees                     # this epoch's payees, their splits, paid so far
./xmr-snodectl ledger pay --amount 2             # 2 XMR to each payee (shows the fees, asks first)
./xmr-snodectl ledger prove                      # after 10 confirmations: posts the tx proofs
./xmr-snodectl ledger rewards                    # what this wallet has received as a contributor
```

`pay` remembers each payment it sends. `prove` proves every remembered payment that's deep enough and keeps the rest for later. Only the paying wallet can prove a payment.

**Routing only through the ledger's snodes (M6).** Build the patched llarpd with [`llarpd/build.sh`](llarpd/README.md), then run `xmr-snodectl ledger enforce on` (it's refused while the ledger has no active snodes) and restart the ledger and the router. The router then refuses unlisted relays and routes only through active snodes.

`prepare` prints a single `llarp-register:…` line that holds the signed registration. The operator's wallet submits it. Staking reveals the staked outputs' key images, so stake from a separate account (`--account 1`).

The `regtest` network (`xmr-snodectl config network regtest`) is for development. It works with a private `monerod --regtest --keep-fakechain --offline --fixed-difficulty 1` chain, where `generateblocks` mints test coins.

## Mining gateway (G1)

Clients pay for the network by mining Monero (SNODE_WALLET_PLAN.md Section 5). A snode
with a **mining gateway** lets them mine through it, and the mining pays this epoch's
payee snodes directly, through P2Pool coinbase outputs. There's no treasury.

```sh
p2pool/build.sh                          # the patched P2Pool (see p2pool/README.md)
xmr-snodectl gateway problems            # what's missing (local monerod, ZMQ, ...)
xmr-snodectl gateway start               # P2Pool plus the stratum proxy
xmr-snodectl gateway status              # clients, hashrates, the payout split so far
```

- **Clients mine at `gateway_listen`** (default `127.0.0.1:3340`; G3 and G4 move this behind LLARP).
- **The login is ignored.** Every client is logged in to P2Pool at the pseudo-share difficulty, `min_hashrate × pseudo_share_seconds` (500 H/s × 10 s = 5000).
- **P2Pool checks every result** (it recomputes the RandomX hash), and the proxy counts what it accepts. That gives each client a rolling hashrate, which decides its access leases (below).
- **The proxy picks the payout wallet.** It switches P2Pool's wallet (the patch's `wallet` console command) among the contributors of this epoch's payees, so the verified work follows the ledger's split. Results strong enough to be P2Pool shares then pay those wallets in Monero coinbases.
- **A gateway snode needs its own full `monerod`,** with ZMQ (`--zmq-pub tcp://127.0.0.1:18083`).
- **Settings:** `gateway_*`, shown by `xmr-snodectl config`. `min_hashrate` and `pseudo_share_seconds` come from the ledger (G2); the settings are only a fallback.

## Access leases (G2)

A client has access only while it keeps hashing. The gateway signs it a short **access lease** each period, and the routers check the lease (G3, below).

```sh
xmr-snodectl leases start                # this snode's lease service; publishes leases_public
xmr-snodectl leases status
xmr-snodectl leases check lease.json     # what this snode decides about a client's lease
```

- **Partially blind RSA** (`xmrsnode/blindrsa.py`, RSAPBSSA-SHA384-PSS-Randomized from draft-irtf-cfrg-partially-blind-rsa-02, checked against its test vectors):
  - **The client chooses the lease and blinds it,** so the gateway signs without seeing it and can't link a lease to the mining session it signed for.
  - **The expiry is public metadata,** bound into the signature, so a lease can't be stored up and used later.
- **The ledger holds the keys.** The gateway's lease key, and each snode's gossip address, go on the ledger in a `lease_config` transaction signed by the snode key. `/leases` lists them for active snodes, along with the parameters `min_hashrate` (500 H/s), `lease_seconds` (120) and `pseudo_share_seconds` (10).
- **Issuing** (`stratum.LeaseIssuer`, method `lease` on the miner's own stratum connection): at most one lease per period (60 s); a lease expires at the end of the next period. To get one, the client must:
  - have been connected for at least one period;
  - have enough verified pseudo-shares over the last 120 s that a client at exactly `min_hashrate` passes 98 % of the time;
  - have a pseudo-share in the last 30 s.
- **Checking** (`llarp-ledgerd leases-serve`, run by `xmr-snodectl leases`): the local API `/check` verifies a lease against the ledger's keys and its expiry, then claims it for this snode. Claims are gossiped to every active snode (`/gossip`, signed with the snode key). A lease in use at another snode is refused; when two snodes claim at once, the earlier claim wins.
- **The client relay** (`python3 -m xmrsnode.leaseclient`) sits between an unchanged miner and the gateway. It keeps `lease.json` current while the miner hashes. G4 builds the desktop client around it.

**Routers check the leases (G3).** With the patched llarpd (`llarpd/build.sh`), ledger enforcement on and the lease service running:

```sh
xmr-snodectl leases enforce on    # then restart the router
```

A client's paths through this relay then need a current lease, except paths straight to a mining gateway. The router asks the lease service about each lease a client presents, and drops the client's paths when the lease runs out. Clients need the patched llarpd too (`lease-edge`, `lease-file`). See [llarpd/README.md](llarpd/README.md#access-leases-g3).

**SNApp servers can be let in without a lease**, so that they stay reachable while they aren't mining: `xmr-snodectl leases exempt <ID> [note]` (the ID is from `xmr-snapp id`), `unexempt <ID>`, or `exempt` alone to list them. They get full access through this snode, so add only servers you trust.

## Session passes

Instead of mining, a client can pay `pass_price` (0.01 XMR) once and get leases until it
disconnects. The payment is one Monero transaction, split equally over the active service
nodes and then by each one's stake; no node holds money for others. The gateway checks
the payment proofs with its own `monero-wallet-rpc`, and records the transaction on the
ledger (`pass_claim`), where each counts once. `xmrsnode/passes.py` describes the exchange.

**Upgrading:** every validator needs a version with `pass_claim` before the first pass is
sold; an older one would disagree about the ledger from then on.

## Umbrel

[`umbrel/`](umbrel/README.md) packages the snode (relay and ledger node, no wallet) as an Umbrel app (`dwarner-xmr-llarp-snode`, port 2122) for umbrelOS 0.5.4 and 1.x, using the Umbrel's Monero Node app.

## Tests

```sh
python3 -m unittest discover -s tests
(cd ledgerd && go test ./...)
```

The G3 network test runs six relays and two clients inside an unprivileged user and network namespace, so it needs no root and doesn't touch the real network. It takes about 6 minutes:

```sh
python3 tests/e2e/ledger_restart.py # restarts, crashes and a damaged saved state; needs cometbft and ledgerd/bin/llarp-ledgerd
python3 tests/e2e/contacts.py       # two snodes find each other through the ledger; needs monerod, cometbft and both builds
python3 tests/e2e/g3_network.py     # needs llarpd/bin/llarpd, ledgerd/bin/llarp-ledgerd, dig
```

To mine through the gateway in tests, use BRSMiner (desktop) or ARM-xmr-miner (ARM), pointed at `gateway_listen`, e.g. `brsminer -a randomx -o 127.0.0.1:3340 -u x`. The gateway ignores the login, so any wallet string works. Don't use XMRig.

## What has been tried

On stagenet, against a public node (`node.monerodevs.org:38089`, untrusted) with `monero-wallet-rpc` v0.18.5.1, these all worked:
- creating a wallet
- making a subaddress
- syncing
- stopping, with the wallet saved
- restarting, which reopened the wallet with the remembered password
- restoring from the seed, which gave the same address
- clear errors for a wrong password, a short seed, a mainnet address, and "not enough money"

**Not yet tried:** an actual send and receive. That needs stagenet coins from a faucet.

**Ledger (M2), on the regtest network.** I ran two separate setups: an operator snode running the ledger, and a contributor that only pointed `ledger_rpc` at it. Through `xmr-snodectl`:
- prepare, then register
- a contribution by `.snode` address
- a duplicate contribution, refused
- withdraw
- the cooldown, then rejoining, to reach `active` at 50 XMR
- the payee with a correct split
- the contributor spending its staked coins, `stake-spent`, then `pending`
- deregister with the snode key

## License

GPL-3.0-only (see [LICENSE](LICENSE)), like the LLARP code it builds on.
