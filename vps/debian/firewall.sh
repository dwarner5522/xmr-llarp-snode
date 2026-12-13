#!/bin/sh
# Opens (or closes) the service node's ports in the server's own firewall:
#   llarpd relay UDP $LLARP_PORT (1090), ledger P2P TCP 26666, ledger RPC TCP 26667.
# Handles ufw, firewalld, and plain iptables saved by iptables-persistent (as on Oracle
# Cloud's Ubuntu images). With none of them the ports are already open on the server.
# A cloud provider's firewall (security group) is outside the server: open them there too.
# Set OPEN_FIREWALL=no in /etc/default/xmr-llarp-snode to leave the firewall alone.
# Usage: firewall.sh open|close|show
set -u
action="${1:-show}"
[ -r /etc/default/xmr-llarp-snode ] && . /etc/default/xmr-llarp-snode
LLARP_PORT="${LLARP_PORT:-1090}"
PORTS="$LLARP_PORT/udp 26666/tcp 26667/tcp"
TAG=xmr-llarp-snode

say() { echo "xmr-llarp-snode firewall: $*"; }

if [ "$(id -u)" != 0 ]; then
    say "run it as root (sudo)"; exit 1
fi
if [ "$action" = open ] && [ "${OPEN_FIREWALL:-yes}" = no ]; then
    say "OPEN_FIREWALL=no: left alone. Open $PORTS yourself."; exit 0
fi

if command -v ufw >/dev/null 2>&1; then
    state=$(ufw status 2>/dev/null | head -n1)
    for p in $PORTS; do
        case "$action" in
            open)  ufw allow "$p" comment "$TAG" >/dev/null 2>&1 || ufw allow "$p" >/dev/null ;;
            close) ufw delete allow "$p" >/dev/null 2>&1 || true ;;
        esac
    done
    case "$action" in
        open)  say "ufw allows $PORTS ($state)" ;;
        close) say "removed the ufw rules for $PORTS" ;;
        show)  say "ufw: $state"; ufw status 2>/dev/null | grep -E "^($(echo "$PORTS" | sed 's/ /|/g'))" || true ;;
    esac
    exit 0
fi

if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    for p in $PORTS; do
        case "$action" in
            open)  firewall-cmd --quiet --permanent --add-port="$p" || true ;;
            close) firewall-cmd --quiet --permanent --remove-port="$p" 2>/dev/null || true ;;
        esac
    done
    case "$action" in
        open|close) firewall-cmd --quiet --reload || true; say "firewalld: $action $PORTS" ;;
        show) say "firewalld open ports: $(firewall-cmd --list-ports)" ;;
    esac
    exit 0
fi

if command -v iptables >/dev/null 2>&1 && [ -f /etc/iptables/rules.v4 ]; then
    for p in $PORTS; do
        port=${p%/*}; proto=${p#*/}
        rule="INPUT -p $proto --dport $port -m comment --comment $TAG -j ACCEPT"
        case "$action" in
            open)  iptables -C $rule 2>/dev/null || iptables -I $rule ;;
            close) while iptables -D $rule 2>/dev/null; do :; done ;;
        esac
    done
    case "$action" in
        open|close)
            if command -v netfilter-persistent >/dev/null 2>&1; then
                netfilter-persistent save >/dev/null 2>&1 || true
            else
                iptables-save > /etc/iptables/rules.v4
            fi
            say "iptables: $action $PORTS (saved to /etc/iptables/rules.v4)" ;;
        show) say "iptables rules:"; iptables -S INPUT 2>/dev/null | grep "$TAG" || echo "  (none)" ;;
    esac
    exit 0
fi

say "no ufw, firewalld or saved iptables rules found: $PORTS should already be open on this server"
exit 0
