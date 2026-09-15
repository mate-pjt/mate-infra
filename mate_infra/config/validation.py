"""여러 인프라 설정에서 함께 사용하는 검증 함수를 제공"""

from ipaddress import IPv4Interface, IPv4Network, ip_interface, ip_network

import pulumi


def require_string_list(
    config: pulumi.Config,
    key: str,
) -> tuple[str, ...]:
    """Pulumi 설정에서 비어 있지 않은 문자열 목록을 읽음"""
    value = config.require_object(key)

    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item for item in value)
    ):
        raise ValueError(f"Configuration '{config.name}:{key}' must be a non-empty string list.")

    return tuple(value)


def parse_ipv4_network(value: str, key: str) -> IPv4Network:
    """CIDR 문자열을 올바른 IPv4 네트워크로 변환"""
    try:
        network = ip_network(value, strict=True)
    except ValueError as e:
        raise ValueError(f"Configuration '{key}' must be a valid IPv4 network. Got: {value}") from e

    if not isinstance(network, IPv4Network):
        raise ValueError(f"Configuration '{key}' must be a valid IPv4 network. Got: {value}")

    return network


def parse_ipv4_interface(value: str, key: str) -> IPv4Interface:
    """CIDR이 포함된 문자열을 올바른 IPv4 인터페이스로 변환"""
    try:
        interface = ip_interface(value)
    except ValueError as e:
        raise ValueError(
            f"Configuration '{key}' must be a valid IPv4 interface. Got: {value}"
        ) from e

    if not isinstance(interface, IPv4Interface):
        raise ValueError(f"Configuration '{key}' must be a valid IPv4 interface. Got: {value}")

    return interface
