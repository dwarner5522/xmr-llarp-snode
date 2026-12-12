# xmr-llarp-snode: plan

One program for running an LLARP **service node (snode)** with a **built-in Monero wallet**:

1. **Router:** manages `llarpd` in relay (snode) mode.
2. **Wallet:** manages the official `monero-wallet-rpc`, connected to a Monero node you already run (or any node you choose). The wallet's primary address is the snode's payout address.

Front ends: a **Linux desktop GUI** (`xmr_snode_gui.py`) and a **CLI** (`xmr-snodectl`), over one shared controller. An Umbrel app comes later (milestone W4).

Design background: `STRATEGY.md` (the project's design documents, `STRATEGY.md` and `SNODE_WALLET_PLAN.md`, are kept outside this repo). This program is the first building block. It gives every snode a wallet that can receive payouts and produce the Monero proofs STRATEGY.md relies on (reserve proofs, transaction proofs).

> **Status:** milestone W1 done (router + wallet, desktop GUI + CLI). **Stagenet by default.** Not reviewed for mainnet funds.

---

## 1. Ground rules

- **Don't modify existing LLARP programs** (`../../llarp`, `../../llarp-gui`, `../../umbrel-app-store`). Reused code is **copied** in, and the copy is noted: `xmrsnode/llarp_core.py` is `llarp-gui/llarp_core.py` at `0af6597`, changed only in its config directory, default llarpd config path, router mode default and bootstrap directory.
- **Only connect to an existing Monero node.** The program never installs, starts or configures `monerod`.
- **Stagenet first.** Testnet and mainnet are explicit settings.
- **Snode only.** No client, VPN or exit-user features.
- **Standard library only** in Python, like LLARP Control. The GUI also needs GTK 3 and PyGObject.
- **Official Monero binaries.** The wallet is upstream `monero-wallet-rpc`, unmodified. By default the program uses the one from your Monero GUI bundle (`~/monero-gui-v0.18.5.2/extras/`, v0.18.5.1).

---

## 2. Components

```
 ┌──────────────────────── xmr-llarp-snode ────────────────────────┐
 │   xmr_snode_gui.py (GTK 3)            xmr-snodectl (CLI)        │
 │                 └───────────┬───────────┘                       │
 │                     xmrsnode/core.py                            │
 │   ┌───────────────┬─────────┴───────┬──────────────────┐        │
 │   │ llarp_core    │ wallet.py       │ daemon.py        │        │
 │   │ (copied)      │ service + RPC   │ node checks      │        │
 └───┼───────────────┼─────────────────┼──────────────────┼────────┘
     ▼               ▼                 │                  │
   llarpd     monero-wallet-rpc ───────┴──► monerod ◄─────┘
   (relay)    127.0.0.1 only,             (existing node: local,
              digest login                 LAN/Umbrel, or remote)
```

| File | Role |
|---|---|
| `xmrsnode/rpc.py` | Monero HTTP RPC client (JSON-RPC and plain endpoints) with its own digest auth (see Section 3) |
| `xmrsnode/daemon.py` | Checks the node: network type, sync state, restricted RPC. Decides whether the node is trusted |
| `xmrsnode/wallet.py` | Runs `monero-wallet-rpc` detached, plus the wallet operations and XMR amount handling |
| `xmrsnode/settings.py` | Settings in `~/.config/xmr-llarp-snode/settings.json` |
| `xmrsnode/core.py` | `SnodeController`: one status view across router, node and wallet |
| `ledgerd/` | `llarp-ledgerd`, the snode ledger in Go (CometBFT). Milestone M1 of `SNODE_WALLET_PLAN.md`; see [`ledgerd/README.md`](ledgerd/README.md) |
| `p2pool/`, `xmrsnode/gateway.py`, `xmrsnode/stratum.py` | The mining gateway (milestone G1): patched P2Pool and the stratum proxy that pays this epoch's payees; see [`p2pool/README.md`](p2pool/README.md) |
| `xmrsnode/blindrsa.py`, `xmrsnode/leases.py`, `xmrsnode/leaseclient.py`, `ledgerd/leases/` | Access leases (milestone G2): partially blind RSA, the lease service and gossip, and the client's lease relay |
| `llarpd/` | The patched llarpd: the ledger whitelist (M6) and access-lease checks (G3); see [`llarpd/README.md`](llarpd/README.md). `tests/e2e/g3_network.py` tests G3 on a private network in a namespace |

### Ports and files

| Network | monerod RPC (default) | Our wallet RPC (localhost) |
|---|---|---|
| stagenet | 38081 | 38093 |
| testnet | 28081 | 28093 |
| mainnet | 18081 | 18093 |

The wallet ports avoid monerod's ZMQ and restricted-RPC ports and p2pool's 18083.

Under `~/.config/xmr-llarp-snode/`:
- `wallets/<network>/`: wallet files, mode 0700. Keeping one folder per network means a stagenet wallet can never be opened on mainnet.
- `secrets/<network>-<name>.password`: only if you choose "remember". Mode 0600.
- `wallet-rpc.conf`: regenerated on each start, mode 0600. It holds the random RPC login.
- `state.json`: the pid, port and login. Mode 0600.
- `router/`: the router's own settings, kept separate from LLARP Control.

---

## 3. Decisions and findings

1. **The wallet service listens on 127.0.0.1 only, behind a fresh random login on every start.** The login is written to a 0600 config file rather than the command line, where other users could read it in `/proc`.
2. **Monero's digest auth ties each challenge to its TCP connection.** Python's `urllib` opens a new connection per request, so the server always answers "stale" and the login never succeeds. `rpc.py` instead does digest auth over a single kept-alive `http.client` connection. This is regression-tested against a fake server that behaves the same way.
3. **Trusted vs untrusted node.** A trusted node learns which outputs are the wallet's. The default (`daemon_trusted: null`) trusts only a node on this machine or the local network; you can override it either way. Remote nodes run untrusted, which is slower to sync.
4. **The password is never stored unless you ask.** An unattended snode has to open its wallet after a reboot, so "remember" exists as an opt-in. Without it, you open the wallet by hand after each start.
5. **Sending is two-step.** The transaction is built and signed without being relayed (`do_not_relay`), and the amount, fee and total are shown before `relay_tx`. Addresses for another network are refused before anything is built.
6. **Amounts use exact decimals.** XMR is parsed with `Decimal` to piconero. More than 12 decimals, values ≤ 0 and values ≥ 2⁶⁴ are refused, never rounded.
7. **The router can run beside LLARP Control but not alongside it.** Both would start an `llarpd` on the same ports, and so would `xbt-llarp-snode`. Run only one router per machine.
8. **Payout and stake model: decided 2026-11-29.** There's no treasury, and staking uses reserve proofs (soft staking), with registration through an Oxen-style desktop wallet. See `SNODE_WALLET_PLAN.md`. It replaces the multisig treasury in STRATEGY.md Section 9.

---

## 4. Milestones

| # | Milestone | Status |
|---|---|---|
| **W1** | Router + wallet in one program: GUI + CLI. Create, restore and open wallets; payout address; subaddresses; balance; history; send with fee confirmation; seed; node checks | **done**, stagenet-tested (see README) |
| W2 | Proofs a ledger needs: `get_reserve_proof`/`check_reserve_proof` (soft staking, STRATEGY.md Section 4), `get_tx_proof`/`check_tx_proof` (payment proofs), shown in GUI and CLI | next |
| W3 | Download and verify Monero CLI releases ourselves (hashes.txt signed by binaryFate), instead of relying on the GUI bundle | |
| W4 | Umbrel app: router + ledger node (no wallet: the snode is registered through the XMR LLARP Wallet), connected to the Umbrel's Monero node app; web page on a new port (2122) | Built as M5 in [`umbrel/`](umbrel/README.md); not yet on the Umbrel |
| W5 | Snode ledger and registration (**M1, M2, M4, M6 and M7 done**): milestones M1, M2 and M4 to M8 in `SNODE_WALLET_PLAN.md`. The Electron wallet fork (E1 to E3) is a separate project, `../xmr-llarp-wallet`. | next, after W2 |
| W5b | Mining gateway for client access (P2Pool + stratum proxy + rolling access leases, valid at any snode): milestones G1–G3 in `SNODE_WALLET_PLAN.md` Section 5. **A snode with a gateway needs its own full `monerod` with ZMQ**; a remote node only works for snodes without one. | after M7 |
| W6 | Optional: route the wallet's node traffic over LLARP or Tor (`daemon_proxy` already passes `--proxy`) | |
| W7 | Mainnet, after review | |

---

## 5. Open questions

1. ~~**Payout model for Monero**~~ Decided: no treasury, with reserve-proof staking (`SNODE_WALLET_PLAN.md`).
2. **Umbrel node:** use the Umbrel's existing Monero app over the LAN (trusted). Which app is it, and does it expose its RPC to other apps?
3. **Wallet password on a headless VPS:** is the 0600 "remember" file acceptable, or should the CLI support a systemd credential or a prompt at boot?
