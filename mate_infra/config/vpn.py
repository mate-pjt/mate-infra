import base64
import binascii
import re
from dataclasses import dataclass
from ipaddress import IPv4Interface, IPv4Network

import pulumi


def _validate_wireguard_key(value: str, label: str) -> str:
    """WireGuard 키가 32바이트 Base64 값인지 검증하고 그대로 반환"""
    try:
        decoded_key = base64.b64decode(value, validate=True)
    except binascii.Error, ValueError, TypeError:
        raise ValueError(f"{label} must be valid base64.") from None

    if len(decoded_key) != 32:
        raise ValueError(f"{label} must decode to exactly 32 bytes.")

    return value


@dataclass(frozen=True)
class VpnPeerConfig:
    name: str
    address: str
    public_key: str

    def __post_init__(self) -> None:
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", self.name) is None:
            raise ValueError("피어 이름은 영문 소문자, 숫자, 단일 하이픈으로 작성하세요.")

        interface = IPv4Interface(self.address)

        if interface.network.prefixlen != 32:
            raise ValueError("피어 주소는 /32로 지정해야 합니다.")

        try:
            decoded_key = base64.b64decode(
                self.public_key,
                validate=True,
            )
        except (binascii.Error, ValueError) as error:
            raise ValueError("피어 공개키는 올바른 Base64 형식이어야 합니다.") from error

        if len(decoded_key) != 32:
            raise ValueError("피어 공개키는 디코딩 결과가 32바이트여야 합니다.")

    @classmethod
    def from_value(cls, value: object) -> "VpnPeerConfig":
        if not isinstance(value, dict):
            raise ValueError("각 피어 설정은 객체여야 합니다.")

        for key in ("name", "address", "publicKey"):
            field_value = value.get(key)

            if not isinstance(field_value, str) or not field_value.strip():
                raise ValueError(f"피어의 {key}는 비어 있지 않은 문자열이어야 합니다.")

        return cls(
            name=value["name"],
            address=value["address"],
            public_key=value["publicKey"],
        )


@dataclass(frozen=True)
class VpnConfig:
    instance_type: str
    ami_id: str
    wireguard_cidr: str
    server_address: str
    listen_port: int
    peers: tuple[VpnPeerConfig, ...]
    server_private_key: pulumi.Input[str]

    def __post_init__(self) -> None:
        if not self.instance_type.strip():
            raise ValueError("VPN 인스턴스 유형은 비어 있을 수 없습니다.")

        if re.fullmatch(r"ami-[0-9a-f]{17}", self.ami_id) is None:
            raise ValueError("현재 구성에서는 17자리 AMI ID 형식을 사용합니다.")

        if not 1 <= self.listen_port <= 65535:
            raise ValueError("VPN 포트는 1부터 65535 사이여야 합니다.")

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

        network = IPv4Network(self.wireguard_cidr)
        server = IPv4Interface(self.server_address)

        if server.ip not in network:
            raise ValueError("VPN 서버 주소는 VPN 범위 안에 있어야 합니다.")

        reserved_addresses = {
            network.network_address,
            network.broadcast_address,
        }

        if server.ip in reserved_addresses:
            raise ValueError("VPN 서버에 네트워크·브로드캐스트 주소를 사용할 수 없습니다.")

        if server.network.prefixlen not in (network.prefixlen, 32):
            raise ValueError("서버 접두사는 VPN 범위의 접두사 또는 /32를 사용하세요.")

        if not self.peers:
            raise ValueError("VPN 피어가 최소 한 대는 필요합니다.")

        used_names: set[str] = set()
        used_addresses = {server.ip}
        used_public_keys: set[str] = set()

        for peer in self.peers:
            address = IPv4Interface(peer.address).ip

            if address not in network:
                raise ValueError(f"{peer.name}: 피어 주소가 VPN 범위 밖입니다.")

            if address in reserved_addresses:
                raise ValueError(f"{peer.name}: 예약된 주소는 사용할 수 없습니다.")

            if peer.name in used_names:
                raise ValueError(f"{peer.name}: 피어 이름이 중복됩니다.")

            if address in used_addresses:
                raise ValueError(f"{peer.name}: VPN 주소가 중복됩니다.")

            if peer.public_key in used_public_keys:
                raise ValueError(f"{peer.name}: 피어 공개키가 중복됩니다.")

            used_names.add(peer.name)
            used_addresses.add(address)
            used_public_keys.add(peer.public_key)

    @classmethod
    def from_pulumi(cls) -> "VpnConfig":
        config = pulumi.Config("vpn")

        peer_values = config.require_object("peers")

        if not isinstance(peer_values, list):
            raise ValueError("vpn:peers는 목록이어야 합니다.")

        peers = tuple(VpnPeerConfig.from_value(value) for value in peer_values)

        return cls(
            instance_type=config.require("instanceType"),
            ami_id=config.require("amiId"),
            wireguard_cidr=config.require("wireguardCidr"),
            server_address=config.require("serverAddress"),
            listen_port=config.require_int("listenPort"),
            peers=peers,
            server_private_key=config.require_secret("serverPrivateKey"),
        )

    def validate_against_vpc(self, vpc_cidr: str) -> None:
        vpn_network = IPv4Network(self.wireguard_cidr)
        vpc_network = IPv4Network(vpc_cidr)

        if vpn_network.overlaps(vpc_network):
            raise ValueError("VPN 주소 범위와 AWS VPC 주소 범위가 겹칩니다.")
