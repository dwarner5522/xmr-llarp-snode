# llarp-ledgerd (Monero)

The LLARP_Monero snode ledger: a CometBFT v0.38 ABCI application. It records:
- snode registrations
- reserve-proof stakes, up to 10 contributors per node
- the round-robin payee schedule, with each payee's payout split
- proven payments to payees' contributors, and each address's rewards received

It holds no funds. The design is in the project's `SNODE_WALLET_PLAN.md` (kept outside this repo).

This started as a **copy** of `xbt-llarp-snode/ledgerd`: same envelope, epochs and round robin. The registration and stake logic is new.

## Rules (genesis defaults)

| | |
|---|---|
| Stake required | **50 XMR** |
| Operator stake | **at least 25 %** (12.5 XMR) |
| Contributors | **at most 10**, operator included |
| Minimum contribution | Free stake divided by open spots, rounded up (Oxen's rule). Reserved spots are held for their holder. |
| Confirmations | 10, for staked outputs, spends and anchors |
| Withdraw cooldown | 1 epoch before the same outputs can back a stake again |
| Prepared registration | Valid at most 14 days |
| Access (G2) | `min_hashrate` 500 H/s, `lease_seconds` 120, `pseudo_share_seconds` 10 |

## Layout

| File | What |
|---|---|
| `app/codec.go` | Monero base58, address validation (network, primary only, checksum), and `ReserveProofV2` decoding |
| `app/tx.go` | Transaction types, signing, and stateless checks |
| `app/verify.go` | Checks against this validator's own `monerod` and `monero-wallet-rpc`. These run in CheckTx and ProcessProposal, never in FinalizeBlock. |
| `app/state.go` | State, stake accounting, payout split, round robin |
| `app/app.go` | ABCI: PrepareProposal (filters transactions and adds Monero anchors), ProcessProposal, FinalizeBlock, Query |
| `monero/client.go` | monerod and wallet-rpc client with digest auth over one kept-alive connection |
| `app/lease.go` | Access leases (G2): partially blind RSA verification (checked against draft-irtf-cfrg-partially-blind-rsa-02's vectors and a lease made by `xmrsnode/blindrsa.py`), lease claims |
| `leases/service.go` | The lease service: `/check` for the router, `/gossip` between snodes |
| `cmd/llarp-ledgerd` | `serve`, `leases-serve`, and the transaction commands (`lease-config` among them) |

## Build and test

```sh
go build -o bin/llarp-ledgerd ./cmd/llarp-ledgerd
go test ./...
```

The unit tests use a fake Monero node. `app/testdata/real_proofs.json` holds real proofs from `monero-wallet-rpc` v0.18.5.1, so the decoder is checked against the real format.

## Run a validator

```sh
llarp-ledgerd serve -addr tcp://127.0.0.1:26658 \
  -monerod http://127.0.0.1:38081 \
  -wallet-rpc http://127.0.0.1:38094 -wallet-login user:pass   # any wallet open; it only checks proofs
```

Then run `cometbft start` with `proxy_app` pointed at that address. The genesis `app_state` is `{"params": {...}}` (see `Params` in `app/state.go`). Set `monero_network` to match the Monero node; regtest uses `mainnet`.

## Transactions from the command line

Each command takes `-rpc http://127.0.0.1:26657`, the CometBFT RPC, and reads the chain id from it. Proofs and signatures come from a `monero-wallet-rpc` with the staker's wallet open (`-wallet-rpc`, `-wallet-login`, or `$LEDGERD_WALLET_LOGIN`). After broadcasting, each command waits for the block and prints the result.

```sh
# on the snode
llarp-ledgerd prepare-registration -key identity.key -operator <addr> -operator-amount 20 -fee 5 \
    -reserve <friend-addr>=10 > prepared.json

# operator's wallet
llarp-ledgerd register -prepared prepared.json -wallet-rpc http://127.0.0.1:38093
# contributors' wallets
llarp-ledgerd contribute -snode <pubkey> -address <addr> -amount 15 -wallet-rpc ...
llarp-ledgerd withdraw   -snode <pubkey> -address <addr> -wallet-rpc ...
# operator's wallet, or the snode key
llarp-ledgerd deregister -snode <pubkey> -address <operator> -wallet-rpc ...
llarp-ledgerd deregister -key identity.key   # adds a nonce: an old deregistration can't be replayed

# anyone
llarp-ledgerd stake-spent -key-image <hex> -txid <hex>
llarp-ledgerd query -path /snodes         # also /snode/<pk>, /payees, /schedule, /payments, /rewards/<address>,
                                          #      /validators, /params, /state, /keyimage/<hex>

# payers (M7)
llarp-ledgerd pay -amount 2 [-snode <pubkey>] [-dry-run] -wallet-rpc ...   # one Monero tx per payee
llarp-ledgerd prove-payment -snode <pubkey> -epoch <n> -txid <hex> -wallet-rpc ...   # after 10 confirmations
```

## End-to-end test on a private Monero chain

M1 was tested against a regtest `monerod` with real wallets:
- `monerod --regtest --offline --fixed-difficulty 1`
- coins from `generateblocks`
- one `monero-wallet-rpc` for the stakers, and another for the validator

These all worked:
- prepare and register
- a rejected operator stake under 25 %
- contributions, including filling a reserved spot
- a proof refused at 1 of 10 confirmations
- reuse of staked coins for a second snode refused
- withdraw, and the cooldown
- `active` at 50 XMR, with the payee and split published
- `stake-spent`: refused while unconfirmed, refused for a transaction that doesn't spend that output, accepted after 11 blocks
- operator deregister
- restart: replay of 366 blocks with matching app hashes, without the Monero node

## Multi-validator ledger (M4)

| | |
|---|---|
| **Validator key** | A snode validates with its **llarpd identity key**: `llarp-ledgerd validator-key -key identity.key -out priv_validator_key.json` writes CometBFT's key file from it. Snode pubkey and validator pubkey are the same, so the ledger needs no extra mapping. |
| **Joining** | `validator_join` is signed by the snode key and bound to the current epoch (valid in that epoch or the next). That makes each join unique, and an old join can't be replayed to pull an offline snode back in. `serve -key identity.key` sends it by itself once the snode is active and the node is in sync. |
| **Committee** | At each epoch boundary: joined active snodes, with voting power = stake in whole XMR. If there are more than `max_validators` (100), a stake-weighted sample is taken, seeded by the Monero anchor (integer arithmetic only, so every node gets the same set). With fewer than `min_validators` (4), the genesis validators stay in as a bootstrap. The set is never emptied. |
| **Liveness** | Votes come from each block's last commit. A validator that misses more than `max_missed_bps` (50 %) of an epoch's blocks is dropped and must join again, which its node does by itself once it's back and in sync. |
| **Spent stakes** | Every ledger node runs a spend watcher that follows Monero block by block from each stake's recorded anchor height, reading transaction inputs. The block proposer adds `stake_spent` evidence for what it found, and every validator checks it against its own Monero node, including the 10-confirmation depth. |
| **CheckTx** | Asks Monero outside the app lock, so a slow node can't hold up consensus |

New query: `/validators` lists the committee, each validator's power, and the blocks it signed this epoch.

**Tested:** four snodes on one machine, sharing a regtest Monero chain.
- Snode 1 created the ledger; three joined it with `xmr-snodectl ledger join`.
- All four registered 50 XMR each and joined the committee by themselves; the genesis bootstrap ended.
- Snode 4's ledger node was stopped. The chain kept going (3/4 of the voting power) and dropped snode 4 at the epoch boundary.
- After restarting, snode 4 caught up and rejoined by itself within 35 seconds.
- Snode 2's operator spent its staked outputs, and nobody reported it. Within 8 seconds of the 10th confirmation, a proposer had put the `stake_spent` evidence into block 134 and snode 2 was deregistered.
- A restarted node replayed the whole history (joins, committee changes and the evidence) with matching app hashes.

## Payouts (M7)

| | |
|---|---|
| **Schedule** | At each epoch boundary the ledger picks the payees (round robin) and **freezes each one's split**, along with the Monero anchor height. `/payees` shows the current epoch, and `/schedule` the epochs still open for payments (`payment_window_epochs`, 10). |
| **Paying** | `pay` sends each payee `-amount` XMR in **one Monero transaction per snode**: each contributor its share rounded down, the operator the remainder. |
| **Proving** | `prove-payment` makes a `get_tx_proof` for every contributor in the split, over `llarp-monero/v0/<chain>/payment/<snode>/<epoch>`, and posts them with the amounts and the transaction's block height. The paying wallet must do it, since it holds the transaction key. |
| **Checks** (every validator, against its own node) | The transaction is ≥ 10 blocks deep and in the stated block. Each proof verifies and matches the stated amount. |
| **Checks** (ledger state) | The epoch is still open and the snode was its payee. The transaction is no older than the epoch's anchor. Every contributor with a share is paid, nobody else is, and no (txid, address) output was claimed before. |
| **Credit** | The largest payment the outputs fully cover by the split, so overpaying one contributor earns nothing. It's added to the payee's `paid` for the epoch; each contributor's amount is added to `/rewards/<address>`. The last 500 payments are kept in full (`/payments`), and totals for all of them. |

**Tested** on a regtest chain with real `monero-wallet-rpc` wallets and a ledger. A snode with 30 XMR from the operator (10 % fee) and 20 XMR from a contributor became the payee, with a split of 64 % / 36 %. A third wallet ran `pay -amount 2`. Then:
- `prove-payment` was refused while the transaction was in the mempool, and at 1 of 10 confirmations.
- After 11 blocks it was accepted ("credited 2 XMR"). The contributor's wallet shows the 0.72 XMR it received, and `/rewards` shows 1.28 and 0.72 XMR.
- Proving the same transaction again, or for another epoch, was refused ("already claimed").
- A payment to the operator alone couldn't be proven ("doesn't pay contributor …").

## Access leases (G2)

- **`lease-config -key identity.key [-lease-key HEX|none] [-gossip host:port|none]`** sets a snode's lease-signing key (gateways) and lease gossip address (every snode that admits clients). Only the snode key can set them, and a nonce stops old configurations being replayed. No two snodes may share a lease key.
- **`serve -whitelist-out <file>`** writes, after the `active` and `pending` lines, a `gateway <pubkey>` line for each active snode with a lease key. The patched llarpd (G3) lets clients without a lease build paths only to those snodes.
- **`/leases`** lists the active snodes' keys and gossip addresses, with the chain id and the lease parameters. It's all a router or client needs to check or request leases.
- **`leases-serve -key identity.key -listen 127.0.0.1:3345 -gossip-listen 0.0.0.0:3346`** runs the lease service (see the snode README).

## Snode contacts

Snodes can only connect to snodes they have a router contact for. The ledger nodes pass these on, **beside the ledger**: contacts aren't in blocks or the app hash, so nodes with and without this can run one ledger.

- **`serve -contact <self.signed>`** is this snode's own contact, re-read as llarpd renews it. **`-contacts-out <file>`** writes the known ones for llarpd's `ledger-contacts`.
- **`/contacts`** lists them (`snode`, `updated`, `contact` in base64). **`/contacts/exchange`** also takes the asker's contacts as its data, so one side with a reachable RPC is enough for both to learn.
- Once a minute a node asks its peers, at the RPC address each one announces. Older nodes answer "unknown path" and are skipped.
- Only registered snodes' contacts are kept, with a valid signature by the snode's key, and only the newest of each. llarpd ignores expired ones. **They're public:** a contact holds the snode's IP address and port, as in LLARP itself.

## Known limits (v0)

- **Restarts:** the state is held in memory and saved to `<ledger home>/data/llarp-ledgerd.state` (`serve -state`) every minute and on shutdown, so a restart replays only the blocks since the last save. The first start of a version with this feature still replays the whole chain once. A damaged file, or one that another version encoded differently, is ignored and the chain is replayed. If the saved state doesn't fit the blocks (say, `data` was partly restored from a backup), CometBFT refuses to start, and the next start sets the file aside as `.state.bad` and replays. To force a full replay, stop the ledger and delete the file.
- Health votes (reachability between snodes) aren't in yet. Liveness only covers signing ledger blocks, not routing traffic; that needs the patched llarpd (M6).
- The committee sample is approximate (hash ÷ stake ranking) rather than an exact weighted lottery. It's deterministic and favours stake, which is enough for now.
- Pending registrations that never fill are kept until deregistered.
- **Ledger upgrades:** state fields added in M7 and G2 change the app hash, so a ledger started by an older binary won't replay with this one. Restart devnets with `init-devnet`.
- **Lease gossip goes directly to every active snode,** which is fine at the network's size now; an epidemic relay can replace it later. Gossip is plain HTTP; claims are signed, and a lease ID is a hash that reveals nothing about the client.
- **Proven payments are public:** the txid and each contributor's amount. The payer's address isn't revealed.
- **Self-payment:** an operator that is the only contributor can pay itself and have it recorded. Payment records show money reached contributors, not where it came from.
