#!/bin/bash
set -eu
# Caddy에서 VPN 게이트웨이로 들어온 Mate API 요청만 전달한다.
rule() {
    local table=$1 chain=$2
    shift 2
    if ! iptables -w -t "$table" -C "$chain" "$@" 2>/dev/null; then
        iptables -w -t "$table" -I "$chain" 1 "$@"
    fi
}
rule nat PREROUTING -i ens5 -s 10.50.0.209 -d 10.50.0.32 -p tcp --dport 18080:18081 \
    -j DNAT --to-destination 10.60.0.2
rule filter FORWARD -i ens5 -o wg0 -s 10.50.0.209 -d 10.60.0.2 -p tcp --dport 18080:18081 \
    -m conntrack --ctstate NEW,ESTABLISHED --ctorigdst 10.50.0.32 -j ACCEPT
rule filter FORWARD -i wg0 -o ens5 -s 10.60.0.2 -d 10.50.0.209 -p tcp --sport 18080:18081 \
    -m conntrack --ctstate ESTABLISHED --ctorigdst 10.50.0.32 -j ACCEPT
