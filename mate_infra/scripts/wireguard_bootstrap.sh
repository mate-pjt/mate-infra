#!/bin/bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive

if [ ! -f /swapfile ]; then
    fallocate -l 512M /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
swapon -a

apt-get update
apt-get install -y --no-install-recommends ca-certificates curl unzip gnupg wireguard iptables

__AWS_CLI_INSTALLER__

install -d -m 700 /etc/wireguard
umask 077

PRIVATE_KEY_FILE=/etc/wireguard/server-private.key
TEMPORARY_KEY_FILE=$(mktemp)
trap 'rm -f "$TEMPORARY_KEY_FILE"' EXIT

for attempt in $(seq 1 12); do
    if aws ssm get-parameter \
        --name '__SERVER_PRIVATE_KEY_PARAMETER_NAME__' \
        --with-decryption \
        --region '__AWS_REGION__' \
        --query 'Parameter.Value' \
        --output text \
        > "$TEMPORARY_KEY_FILE"; then
        break
    fi

    if [ "$attempt" -eq 12 ]; then
        echo 'Failed to retrieve the WireGuard server private key.' >&2
        exit 1
    fi
    sleep 5
done

install -m 600 "$TEMPORARY_KEY_FILE" "$PRIVATE_KEY_FILE"
wg pubkey \
    < "$PRIVATE_KEY_FILE" \
    > /etc/wireguard/server-public.key
rm -f "$TEMPORARY_KEY_FILE"
trap - EXIT

cat > /etc/sysctl.d/99-mate-wireguard.conf <<'EOF'
net.ipv4.ip_forward = 1
EOF
sysctl --system

DEFAULT_INTERFACE=$(ip route show default | awk '{print $5; exit}')
PRIVATE_KEY=$(cat /etc/wireguard/server-private.key)

cat > /etc/wireguard/wg0.conf <<EOF
[Interface]
Address = __SERVER_ADDRESS__
ListenPort = __LISTEN_PORT__
PrivateKey = $PRIVATE_KEY
PostUp = iptables -A FORWARD -i %i -d __VPC_CIDR__ -p tcp --dport 5432 -j ACCEPT
PostUp = iptables -A FORWARD -i %i -o %i -s 10.60.0.3/32 -d 10.60.0.2/32 -p tcp -m multiport --dports 22,15432,1025,8025,8100 -m conntrack --ctstate NEW,ESTABLISHED -j ACCEPT
PostUp = iptables -A FORWARD -i %i -o %i -s 10.60.0.2/32 -d 10.60.0.3/32 -p tcp -m multiport --sports 22,15432,1025,8025,8100 -m conntrack --ctstate ESTABLISHED -j ACCEPT
PostUp = iptables -A FORWARD -i %i -j DROP
PostUp = iptables -A FORWARD -o %i -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
PostUp = iptables -t nat -A POSTROUTING -s __WIREGUARD_CIDR__ -d __VPC_CIDR__ -o $DEFAULT_INTERFACE -j MASQUERADE
PostDown = iptables -D FORWARD -i %i -d __VPC_CIDR__ -p tcp --dport 5432 -j ACCEPT
PostDown = iptables -D FORWARD -i %i -o %i -s 10.60.0.3/32 -d 10.60.0.2/32 -p tcp -m multiport --dports 22,15432,1025,8025,8100 -m conntrack --ctstate NEW,ESTABLISHED -j ACCEPT
PostDown = iptables -D FORWARD -i %i -o %i -s 10.60.0.2/32 -d 10.60.0.3/32 -p tcp -m multiport --sports 22,15432,1025,8025,8100 -m conntrack --ctstate ESTABLISHED -j ACCEPT
PostDown = iptables -D FORWARD -i %i -j DROP
PostDown = iptables -D FORWARD -o %i -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
PostDown = iptables -t nat -D POSTROUTING -s __WIREGUARD_CIDR__ -d __VPC_CIDR__ -o $DEFAULT_INTERFACE -j MASQUERADE

__PEER_CONFIGURATION__
EOF

chmod 600 /etc/wireguard/wg0.conf
systemctl enable --now wg-quick@wg0
