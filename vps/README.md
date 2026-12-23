# XMR LLARP Snode for a VPS

An XMR LLARP service node on a Linux server, set up the way Oxen's service node packages
were: install one package, and a systemd service runs everything. One command,
`xmr-snode`, registers the snode and checks on it.

It runs:

| Part | What | Port |
|---|---|---|
| `llarpd` | the relay, patched to follow the snode ledger and check access leases | UDP **1090** |
| `cometbft` + `llarp-ledgerd` | a node of the snode ledger | TCP **26666** (P2P), TCP **26667** (RPC, for clients and wallets) |
| `monero-wallet-rpc` | the ledger's proof checker only: an empty wallet that checks reserve and payment proofs; it holds nothing | 127.0.0.1 |
| `p2pool` + stratum proxy + lease service | the mining gateway, off until you turn it on | TCP **3346** (lease gossip), TCP 37894 (P2Pool, optional) |

**No Monero node and no wallet.** The service uses remote public Monero nodes. It keeps the
one it's using while that node stays healthy, and switches to the next healthy node on the
list when it stops answering, falls behind or is on the wrong network. P2Pool is given every
listed node with a ZMQ feed and fails over between them by itself. The snode is registered,
staked and paid from your **XMR LLARP Wallet**; your stake never leaves it.

## Requirements

- Debian 12 or 13, or Ubuntu 22.04 or 24.04, on amd64 or arm64.
- A public IPv4 address.
- About 1 GB of memory for the relay and ledger node. The gateway needs about 2.5 GB more for
  P2Pool's RandomX dataset, or 256 MB with `GATEWAY_LIGHT_MODE=1`.
- For the gateway: `/dev/net/tun` (most VPS providers have it; some OpenVZ plans need it turned on).

## Install

```sh
wget https://github.com/dwarner5522/xmr-llarp-snode/releases/download/vps-v0.2.2/xmr-llarp-snode_0.2.2_amd64.deb
sudo apt install ./xmr-llarp-snode_0.2.2_amd64.deb
```

(`arm64` for ARM servers.) The service starts at once and at every boot. The user who ran
`sudo` joins the `xmr-llarp-snode` group, so after logging in again `xmr-snode` works
without `sudo`.

The install also opens the relay and ledger ports in the server's firewall: UDP 1090
(llarpd), TCP 26666 (ledger P2P) and TCP 26667 (ledger RPC). It uses ufw if it is installed
(the rules are added even while ufw is off, so they're there when you turn it on), else
firewalld if it is running, else iptables rules saved in `/etc/iptables/rules.v4` (as on
Oracle Cloud's Ubuntu images). It never turns a firewall on. Removing the package takes the
rules out again; `OPEN_FIREWALL=no` in `/etc/default/xmr-llarp-snode` skips this.

```sh
sudo xmr-snode firewall show     # what's open
sudo xmr-snode firewall open     # open them again (e.g. after changing LLARP_PORT)
```

A cloud provider's firewall (AWS security groups, Oracle security lists, Hetzner/Vultr/
DigitalOcean cloud firewalls) sits outside the server: open the same ports there. TCP 3346 is
needed too if you turn on the mining gateway; it is not opened automatically.

## Set up and register

```sh
xmr-snode status                                   # everything at a glance
xmr-snode ledger join --genesis genesis.json --peer <node id>@<host>:26666
xmr-snode prepare-registration                     # asks for your address and stake
```

Get `genesis.json` and a peer address from any snode on the ledger (`xmr-snode ledger
genesis` and `xmr-snode ledger info` on that snode). `prepare-registration` signs the
registration with the snode's key and prints a `llarp-register:…` line. In the XMR LLARP
Wallet, go to **Service Nodes → Register** and paste it: the wallet adds the reserve proof for
your stake and sends it. Then:

```sh
xmr-snode sn-status          # active?, stake, contributors, payouts
```

It also works in one line, for scripts:

```sh
xmr-snode prepare-registration --operator <address> --stake 10 --fee 5 --reserve <address>=2.5 --quiet
```

## When the ledger stops syncing

If the ledger node lost its peers (the peer moved, went offline, or the connection dropped)
and is stuck at a height, point it at a peer again. It keeps the blocks it already has and
carries on downloading from there:

```sh
xmr-snode ledger peers                                    # height, configured and connected peers
xmr-snode ledger reconnect                                # redial the peers it has
xmr-snode ledger reconnect --peer <node id>@<host>:26666  # add a peer (repeatable)
xmr-snode ledger reconnect --replace --peer <node id>@<host>:26666   # use only this peer
```

`reconnect` updates the peer list, starts the address book afresh (CometBFT can give up on a
peer and stop dialing it; `--keep-addrbook` keeps it), restarts the ledger node and shows it
catching up until it's synced. Ctrl-C stops watching, not syncing; `--no-wait` doesn't watch.
`ledger join` is only for a server with no ledger yet: it refuses to touch an existing one.

## The mining gateway

```sh
xmr-snode gateway on         # P2Pool, the stratum proxy and the lease service
xmr-snode gateway            # clients, pseudo-shares, leases, who the mining pays now
xmr-snode router bootstrap   # writes the bootstrap file XMR LLARP Clients start from
```

Turning it on also makes the relay use only the ledger's snodes and check clients' access
leases, and gives it a tun interface (`xmrsnode0`, `10.68.0.1/16`).

A SNApp server (xmr-llarp-snapp) can be let in without mining. It gets full access through this
snode, so add only servers you trust:

```sh
xmr-snode router exempt ID --note "my site"   # the ID is from `xmr-snapp id`
xmr-snode router exempt                       # list them
xmr-snode router unexempt ID
```

**Session passes (0.2.0).** With the gateway on, clients can also pay 0.01 XMR once instead
of mining, split equally between all active service nodes. Update every node on the ledger
before the first pass is sold: an older one would stop agreeing with the ledger from then on.

## Remote Monero nodes

```sh
xmr-snode nodes              # the list, health, latency; ● marks the one in use
xmr-snode nodes check        # check them all now
xmr-snode nodes add node.example.com:18089:18084    # host:rpc_port[:zmq_port]
xmr-snode nodes add https://node.example.com:443    # TLS
xmr-snode nodes use node.example.com                # choose one by hand
xmr-snode nodes remove node.example.com
xmr-snode nodes reset        # back to the default list
```

The default list (`xmrsnode/remotes.py`) was checked on 2026-12-13. The first five are mainnet
nodes whose restricted RPC allows everything P2Pool needs and whose ZMQ feed publishes. A node
with a ZMQ port is one P2Pool can use. Your own `monerod` works too: add it like any other
(`--zmq-pub tcp://0.0.0.0:18083` for the gateway).

**Trust:** a remote node could lie. The ledger checks stakes against the Monero chain through
these nodes, so a validator whose node lies could disagree with the others. Using several
independent nodes, and dropping any that fall behind or are on the wrong network, keeps that
unlikely. Run your own node if you want to remove it.

## Everything else

```sh
xmr-snode logs [service|router|ledger|cometbft|checker|gateway|p2pool|leases] [-f]
xmr-snode router restart | public-ip <ip>|auto | on | off
xmr-snode ledger info | peers | reconnect | genesis --file genesis.json | share on|off | restart
xmr-snode ledger create      # a new ledger, with this snode as its first validator
xmr-snode deregister         # stakes unlock after the cooldown
sudo systemctl restart xmr-llarp-snode
```

Settings: `/etc/default/xmr-llarp-snode` (network, ports, light mode). Data, including the
snode's identity key: `/var/lib/xmr-llarp-snode`. Back the key up:
`/var/lib/xmr-llarp-snode/config/xmr-llarp-snode/router/llarpd/identity.key`.
`sudo apt purge xmr-llarp-snode` deletes it.

## Build

GitHub Actions ([`.github/workflows/vps-deb.yml`](../.github/workflows/vps-deb.yml)) builds both
architectures on native runners with [`vps/Dockerfile`](Dockerfile), test-installs each package on
Debian 12 and 13 and Ubuntu 22.04 and 24.04, and attaches it to the release when a `vps-v*` tag is
pushed. By hand, with Docker:

```sh
cd xmr-llarp-snode
docker buildx build -f vps/Dockerfile --build-arg VERSION=0.2.2 --target out --output type=local,dest=dist .
```
