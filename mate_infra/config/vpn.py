"""WireGuard VPN 게이트웨이에 사용하는 Pulumi 설정을 관리"""

import base64
import binascii
import re
from dataclasses import dataclass

import pulumi

from mate_infra.config.network import NetworkConfig
from mate_infra.config.validation import (
    parse_ipv4_interface,
    parse_ipv4_network,
)


def _validate_wireguard_key(value: str, label: str) -> str:
    """WireGuard 키가 32바이트 Base64 값인지 검증하고 그대로 반환"""
    try:
        decoded_key = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"{label} must be valid base64.") from e

    if len(decoded_key) != 32:
        raise ValueError(f"{label} must decode to exactly 32 bytes.")

    return value


@dataclass(frozen=True)
class VpnPeerConfig:
    """WireGuard에 접속하는 장치 한 대의 설정을 보관"""

    name: str
    address: str
    public_key: str

    @classmethod
    def from_value(cls, value: object) -> VpnPeerConfig:
        """Pulumi 객체 설정 한 개를 VpnPeerConfig로 변환"""
        if not isinstance(value, dict):
            raise ValueError("Each VPN peer must be an object.")

        fields = {}
        for key in ("name", "address", "publicKey"):
            field_value = value.get(key)
            if not isinstance(field_value, str) or not field_value:
                raise ValueError(f"VPN peer field '{key}' must be a non-empty string.")
            fields[key] = field_value

        return cls(
            name=fields["name"],
            address=fields["address"],
            public_key=fields["publicKey"],
        )

    def __post_init__(self) -> None:
        """장치 이름과 WireGuard 주소 및 공개키 형식을 검증"""
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", self.name) is None:
            raise ValueError(
                "VPN peer name must use lowercase letters, numbers, and single hyphens."
            )

        peer_interface = parse_ipv4_interface(
            self.address,
            f"VPN peer '{self.name}' address",
        )
        if peer_interface.network.prefixlen != 32:
            raise ValueError("VPN peer address must use a /32 prefix.")

        _validate_wireguard_key(
            self.public_key,
            "VPN peer public key",
        )


@dataclass(frozen=True)
class VpnConfig:
    """shared 스택의 WireGuard VPN 게이트웨이 설정을 보관"""

    instance_type: str
    ami_id: str
    wireguard_cidr: str
    server_address: str
    listen_port: int
    peers: tuple[VpnPeerConfig, ...]
    server_private_key: pulumi.Input[str]

    @classmethod
    def from_pulumi(cls) -> VpnConfig:
        """Pulumi 설정에서 VpnConfig를 생성"""
        config = pulumi.Config("vpn")
        peer_values = config.require_object("peers")
        if not isinstance(peer_values, list):
            raise ValueError("vpn:peers must be a list.")

        return cls(
            instance_type=config.require("instanceType"),
            ami_id=config.require("amiId"),
            wireguard_cidr=config.require("wireguardCidr"),
            server_address=config.require("serverAddress"),
            listen_port=config.require_int("listenPort"),
            peers=tuple(VpnPeerConfig.from_value(value) for value in peer_values),
            server_private_key=config.require_secret("serverPrivateKey"),
        )

    def __post_init__(self) -> None:
        """객체 생성 직후 WireGuard 주소와 키 형식을 검증"""
        if not self.instance_type:
            raise ValueError("VPN instance type must not be empty.")

        if re.fullmatch(r"ami-[0-9a-f]{17}", self.ami_id) is None:
            raise ValueError("VPN AMI ID must use the 17-character AWS AMI format.")

        if not 1 <= self.listen_port <= 65535:
            raise ValueError("VPN listen port must be between 1 and 65535.")

        if isinstance(self.server_private_key, str):
            _validate_wireguard_key(
                self.server_private_key,
                "VPN server private key",
            )
        else:
            validated_private_key = pulumi.Output.from_input(self.server_private_key).apply(
                lambda value: _validate_wireguard_key(
                    value,
                    "VPN server private key",
                )
            )
            object.__setattr__(
                self,
                "server_private_key",
                validated_private_key,
            )

        wireguard_network = parse_ipv4_network(
            self.wireguard_cidr,
            "vpn:wireguardCidr",
        )
        server_interface = parse_ipv4_interface(
            self.server_address,
            "vpn:serverAddress",
        )

        if server_interface.network != wireguard_network:
            raise ValueError("VPN server address must use the WireGuard network prefix.")

        if not self.peers:
            raise ValueError("At least one VPN peer is required.")

        peer_names: set[str] = set()
        peer_addresses = set()
        peer_public_keys: set[str] = set()

        for peer in self.peers:
            peer_interface = parse_ipv4_interface(
                peer.address,
                f"VPN peer '{peer.name}' address",
            )

            if peer_interface.ip not in wireguard_network:
                raise ValueError("VPN peer address must be inside the WireGuard network.")

            if peer_interface.ip in {
                wireguard_network.network_address,
                wireguard_network.broadcast_address,
            }:
                raise ValueError("VPN peer address must not use a reserved network address.")

            if server_interface.ip == peer_interface.ip:
                raise ValueError("VPN server and peer addresses must be different.")

            if peer.name in peer_names:
                raise ValueError("VPN peer names must be unique.")
            if peer_interface.ip in peer_addresses:
                raise ValueError("VPN peer addresses must be unique.")
            if peer.public_key in peer_public_keys:
                raise ValueError("VPN peer public keys must be unique.")

            peer_names.add(peer.name)
            peer_addresses.add(peer_interface.ip)
            peer_public_keys.add(peer.public_key)

    def validate_against_network(self, network: NetworkConfig) -> None:
        """WireGuard 주소 범위가 AWS VPC와 겹치지 않는지 검증"""
        wireguard_network = parse_ipv4_network(
            self.wireguard_cidr,
            "vpn:wireguardCidr",
        )
        vpc_network = parse_ipv4_network(
            network.vpc_cidr,
            "network:vpcCidr",
        )

        if wireguard_network.overlaps(vpc_network):
            raise ValueError("WireGuard network must not overlap the AWS VPC network.")
