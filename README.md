# xmr-llarp-snode

Run an **LLARP service node (snode)** with a **Monero wallet** built in. One program for:

- **Router:** `llarpd` in relay mode.
- **Wallet:** the official `monero-wallet-rpc`, connected to a Monero node you already have. Its primary address is the snode's payout address.

It has two front ends: a GTK desktop app (`xmr_snode_gui.py`) and a CLI (`xmr-snodectl`). Both share the same settings and running services. See [PLAN.md](PLAN.md) for the design and milestones, and [../STRATEGY.md](../STRATEGY.md) for the incentive ideas.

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

## Umbrel

[`umbrel/`](umbrel/README.md) packages the snode (relay and ledger node, no wallet) as an Umbrel app (`dwarner-xmr-llarp-snode`, port 2122) for umbrelOS 0.5.4 and 1.x, using the Umbrel's Monero Node app.

## Tests

```sh
python3 -m unittest discover -s tests
(cd ledgerd && go test ./...)
```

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
