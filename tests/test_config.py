"""인프라 설정의 유효성 검사 규칙을 검증"""

import pulumi
import pytest

from mate_infra.config.backend_parameters import BackendParameterConfig, BackendParametersConfig
from mate_infra.config.database import DatabaseConfig
from mate_infra.config.network import NetworkConfig
from mate_infra.config.vpn import VpnConfig, VpnPeerConfig

PEER_PUBLIC_KEY = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
SECOND_PEER_PUBLIC_KEY = "ICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8="
SERVER_PRIVATE_KEY = "QEFCQ0RFRkdISUpLTE1OT1BRUlNUVVZXWFlaW1xdXl8="


def _create_network_config(
    *,
    vpc_cidr: str = "10.50.0.0/16",
    availability_zones: tuple[str, ...] = (
        "ap-northeast-2a",
        "ap-northeast-2c",
    ),
    public_subnet_cidr: str = "10.50.0.0/24",
    database_subnet_cidrs: tuple[str, ...] = (
        "10.50.10.0/24",
        "10.50.11.0/24",
    ),
) -> NetworkConfig:
    """테스트마다 필요한 값만 바꿀 수 있는 정상 설정을 생성"""
    return NetworkConfig(
        vpc_cidr=vpc_cidr,
        availability_zones=availability_zones,
        public_subnet_cidr=public_subnet_cidr,
        database_subnet_cidrs=database_subnet_cidrs,
    )


def test_valid_network_config_is_created() -> None:
    """올바른 네트워크 설정이면 객체를 생성"""
    config = _create_network_config()

    assert config.vpc_cidr == "10.50.0.0/16"
    assert config.public_subnet_cidr == "10.50.0.0/24"


def test_at_least_two_availability_zones_are_required() -> None:
    """가용 영역이 하나뿐이면 설정을 거부"""
    with pytest.raises(
        ValueError,
    ):
        _create_network_config(
            availability_zones=("ap-northeast-2a",),
            database_subnet_cidrs=("10.50.10.0/24",),
        )


def test_duplicate_availability_zones_are_rejected() -> None:
    """같은 가용 영역을 중복 지정하면 설정을 거부"""
    with pytest.raises(
        ValueError,
    ):
        _create_network_config(
            availability_zones=(
                "ap-northeast-2a",
                "ap-northeast-2a",
            ),
        )


def test_each_availability_zone_requires_database_subnet() -> None:
    """가용 영역과 DB 서브넷 개수가 다르면 설정을 거부"""
    with pytest.raises(
        ValueError,
    ):
        _create_network_config(
            database_subnet_cidrs=("10.50.10.0/24",),
        )


def test_subnet_outside_vpc_is_rejected() -> None:
    """VPC 범위 밖에 있는 서브넷이면 설정을 거부"""
    with pytest.raises(
        ValueError,
    ):
        _create_network_config(
            public_subnet_cidr="10.60.0.0/24",
        )


def test_overlapping_subnets_are_rejected() -> None:
    """서로 주소 범위가 겹치는 서브넷이면 설정을 거부"""
    with pytest.raises(
        ValueError,
    ):
        _create_network_config(
            database_subnet_cidrs=(
                "10.50.0.128/25",
                "10.50.11.0/24",
            ),
        )


def test_invalid_network_cidr_is_rejected() -> None:
    """네트워크 시작 주소가 아닌 CIDR이면 설정을 거부"""
    with pytest.raises(
        ValueError,
    ):
        _create_network_config(
            vpc_cidr="10.50.0.1/16",
        )


def _create_database_config(
    *,
    database_name: str = "mate_prod",
    engine_version: str = "16.15",
    instance_class: str = "db.t4g.micro",
    allocated_storage: int = 20,
    max_allocated_storage: int = 100,
    backup_retention_days: int = 7,
) -> DatabaseConfig:
    """테스트마다 필요한 값만 바꿀 수 있는 정상 DB 설정을 생성"""
    return DatabaseConfig(
        database_name=database_name,
        engine_version=engine_version,
        instance_class=instance_class,
        allocated_storage=allocated_storage,
        max_allocated_storage=max_allocated_storage,
        backup_retention_days=backup_retention_days,
        multi_az=False,
        deletion_protection=True,
    )


def test_valid_database_config_is_created() -> None:
    """올바른 RDS 설정이면 객체를 생성"""
    config = _create_database_config()

    assert config.database_name == "mate_prod"
    assert config.engine_version == "16.15"
    assert config.instance_class == "db.t4g.micro"


@pytest.mark.parametrize(
    "database_name",
    ["", "1mate", "mate-prod", "mate prod", "한글DB"],
)
def test_invalid_database_name_is_rejected(database_name: str) -> None:
    """RDS PostgreSQL 이름 규칙을 위반한 초기 DB 이름을 거부"""
    with pytest.raises(ValueError):
        _create_database_config(database_name=database_name)


@pytest.mark.parametrize(
    "parameter_name",
    [
        "",
        "SPRING_DATASOURCE_URL",
        "1invalid",
        "invalid_name",
        "invalid..name",
        "invalid-",
        "한글",
    ],
)
def test_invalid_backend_parameter_name_is_rejected(
    parameter_name: str,
) -> None:
    """Spring 속성 형식이 아닌 Parameter Store 이름을 거부"""
    with pytest.raises(ValueError):
        BackendParameterConfig(
            name=parameter_name,
            value="value",
            secret=False,
        )


@pytest.mark.parametrize(
    "parameter_name",
    [
        "spring.datasource.password",
        "mate.auth.google.client-secret",
        "mate.internal.token",
        "mate.auth.jwt.current-key.base64-key",
    ],
)
def test_sensitive_backend_parameter_cannot_be_plain_text(
    parameter_name: str,
) -> None:
    """민감한 이름의 설정을 일반 String으로 선언하지 못하게 함"""
    with pytest.raises(ValueError):
        BackendParameterConfig(
            name=parameter_name,
            value="plain-secret",
            secret=False,
        )


def test_duplicate_backend_parameter_name_is_rejected() -> None:
    """같은 Spring 설정 이름의 중복 선언을 거부"""
    duplicate = BackendParameterConfig(
        name="mate.app.environment",
        value="test",
        secret=False,
    )

    with pytest.raises(ValueError):
        BackendParametersConfig(parameters=(duplicate, duplicate))


def test_secret_backend_parameter_requires_positive_version() -> None:
    """write-only 비밀값에는 변경 감지용 양수 버전을 요구"""
    with pytest.raises(ValueError):
        BackendParameterConfig(
            name="spring.datasource.password",
            value="secret",
            secret=True,
        )


@pytest.mark.parametrize("engine_version", ["15.10", "16", "16.latest"])
def test_invalid_database_engine_version_is_rejected(
    engine_version: str,
) -> None:
    """PostgreSQL 16의 숫자형 마이너 버전이 아니면 거부"""
    with pytest.raises(ValueError):
        _create_database_config(engine_version=engine_version)


def test_invalid_database_instance_class_is_rejected() -> None:
    """RDS 인스턴스 클래스 형식이 아니면 거부"""
    with pytest.raises(ValueError):
        _create_database_config(instance_class="t4g.micro")


def test_database_storage_below_minimum_is_rejected() -> None:
    """gp3의 최소 용량보다 작으면 거부"""
    with pytest.raises(ValueError):
        _create_database_config(allocated_storage=19)


def test_database_maximum_storage_below_initial_size_is_rejected() -> None:
    """자동 확장 상한이 초기 용량보다 작으면 거부"""
    with pytest.raises(ValueError):
        _create_database_config(
            allocated_storage=40,
            max_allocated_storage=20,
        )


@pytest.mark.parametrize("backup_retention_days", [1, 7, 35])
def test_database_positive_backup_retention_is_preserved(backup_retention_days: int) -> None:
    """최소 보존부터 향후 확장까지 요청한 기간을 유지하며 백업을 끄지 않음"""
    config = _create_database_config(backup_retention_days=backup_retention_days)

    assert config.backup_retention_days == backup_retention_days


@pytest.mark.parametrize("backup_retention_days", [0, 36])
def test_database_backup_retention_outside_range_is_rejected(
    backup_retention_days: int,
) -> None:
    """RDS가 지원하는 백업 보존 범위를 벗어나면 거부"""
    with pytest.raises(ValueError):
        _create_database_config(
            backup_retention_days=backup_retention_days,
        )


def _create_vpn_peer(
    *,
    name: str = "mate-service",
    address: str = "10.60.0.2/32",
    public_key: str = PEER_PUBLIC_KEY,
) -> VpnPeerConfig:
    """테스트마다 필요한 값만 바꿀 수 있는 정상 peer를 생성"""
    return VpnPeerConfig(
        name=name,
        address=address,
        public_key=public_key,
    )


def _create_vpn_config(
    *,
    ami_id: str = "ami-034081fee4d2f6678",
    wireguard_cidr: str = "10.60.0.0/24",
    server_address: str = "10.60.0.1/24",
    listen_port: int = 51820,
    peers: tuple[VpnPeerConfig, ...] | None = None,
    server_private_key: str = SERVER_PRIVATE_KEY,
) -> VpnConfig:
    """테스트마다 필요한 값만 바꿀 수 있는 정상 VPN 설정을 생성"""
    return VpnConfig(
        instance_type="t4g.nano",
        ami_id=ami_id,
        wireguard_cidr=wireguard_cidr,
        server_address=server_address,
        listen_port=listen_port,
        peers=peers if peers is not None else (_create_vpn_peer(),),
        server_private_key=server_private_key,
    )


def test_valid_vpn_config_is_created() -> None:
    """올바른 WireGuard 설정이면 객체를 생성"""
    config = _create_vpn_config()

    assert config.wireguard_cidr == "10.60.0.0/24"
    assert config.ami_id == "ami-034081fee4d2f6678"
    assert config.listen_port == 51820
    assert config.peers[0].public_key == PEER_PUBLIC_KEY
    assert config.server_private_key == SERVER_PRIVATE_KEY


def test_invalid_vpn_ami_id_is_rejected() -> None:
    """고정된 AWS AMI ID 형식이 아니면 설정을 거부"""
    with pytest.raises(ValueError):
        _create_vpn_config(ami_id="current")


@pulumi.runtime.test
def _load_invalid_private_key():
    config = _create_vpn_config(server_private_key=pulumi.Output.secret("YWJjZA=="))
    return config.server_private_key


def test_vpn_server_private_key_must_be_wireguard_length(pulumi_mocks) -> None:
    """실제 설정과 같은 secret Output도 32바이트 검증을 거쳐야 한다."""
    with pytest.raises(ValueError):
        _load_invalid_private_key()


@pytest.mark.parametrize("listen_port", [0, 65536])
def test_vpn_port_outside_range_is_rejected(listen_port: int) -> None:
    """UDP 포트 범위를 벗어나면 설정을 거부"""
    with pytest.raises(ValueError):
        _create_vpn_config(listen_port=listen_port)


def test_vpn_server_address_must_match_network_prefix() -> None:
    """서버 주소가 WireGuard 네트워크와 다른 prefix이면 거부"""
    with pytest.raises(ValueError):
        _create_vpn_config(server_address="10.60.0.1/25")


def test_vpn_peer_address_requires_host_prefix() -> None:
    """피어 주소가 단일 호스트를 나타내는 /32가 아니면 거부"""
    with pytest.raises(ValueError):
        _create_vpn_peer(address="10.60.0.2/24")


def test_vpn_peer_address_must_be_inside_network() -> None:
    """피어 주소가 WireGuard 네트워크 밖이면 거부"""
    with pytest.raises(ValueError):
        _create_vpn_config(peers=(_create_vpn_peer(address="10.61.0.2/32"),))


def test_vpn_public_key_must_be_wireguard_length() -> None:
    """WireGuard 공개키가 32바이트로 해석되지 않으면 거부"""
    with pytest.raises(ValueError):
        _create_vpn_peer(public_key="YWJjZA==")


def test_vpn_requires_at_least_one_peer() -> None:
    """접속 장치가 하나도 없으면 VPN 설정을 거부"""
    with pytest.raises(ValueError):
        _create_vpn_config(peers=())


@pytest.mark.parametrize(
    ("peers", "message"),
    [
        (
            (
                _create_vpn_peer(),
                _create_vpn_peer(
                    address="10.60.0.3/32",
                    public_key=SECOND_PEER_PUBLIC_KEY,
                ),
            ),
            "names must be unique",
        ),
        (
            (
                _create_vpn_peer(),
                _create_vpn_peer(
                    name="example-client",
                    public_key=SECOND_PEER_PUBLIC_KEY,
                ),
            ),
            "addresses must be unique",
        ),
        (
            (
                _create_vpn_peer(),
                _create_vpn_peer(
                    name="example-client",
                    address="10.60.0.3/32",
                ),
            ),
            "public keys must be unique",
        ),
    ],
)
def test_vpn_peer_identity_must_be_unique(
    peers: tuple[VpnPeerConfig, ...],
    message: str,
) -> None:
    """장치 이름과 주소 및 공개키를 다른 peer와 공유하면 거부"""
    with pytest.raises(ValueError):
        _create_vpn_config(peers=peers)


def test_vpn_network_must_not_overlap_vpc() -> None:
    """WireGuard와 VPC 주소 범위가 겹치면 설정을 거부"""
    vpn_config = _create_vpn_config(
        wireguard_cidr="10.50.20.0/24",
        server_address="10.50.20.1/24",
        peers=(_create_vpn_peer(address="10.50.20.2/32"),),
    )

    with pytest.raises(ValueError):
        vpn_config.validate_against_vpc(_create_network_config().vpc_cidr)


@pytest.mark.parametrize("version", [0, -1, True, "1", 1.5])
def test_secret_version_must_be_positive_integer(version):
    with pytest.raises(ValueError):
        BackendParameterConfig(
            name="spring.datasource.password", value="synthetic", secret=True, version=version
        )


def test_parameter_logical_names_cannot_collide():
    with pytest.raises(ValueError):
        BackendParametersConfig(
            parameters=tuple(
                BackendParameterConfig(name=name, value="unit", secret=False)
                for name in ("mate.app-mode", "mate.app.mode")
            )
        )


def test_generated_parameter_cannot_override_configured_value():
    config = BackendParametersConfig(
        parameters=(
            BackendParameterConfig(
                name="mate.company-document.storage.bucket", value="unit", secret=False
            ),
        )
    )
    with pytest.raises(ValueError):
        config.with_generated({"mate.company-document.storage.bucket": "generated"})


@pytest.mark.parametrize("value", [[], "invalid", 1])
def test_backend_parameter_mappings_are_required(monkeypatch, value):
    import json

    import pulumi.config

    monkeypatch.setattr(
        pulumi.config, "get_config", {"backend:plainParameters": json.dumps(value)}.get
    )
    with pytest.raises(ValueError):
        BackendParametersConfig.from_pulumi()


@pytest.mark.parametrize("address", ["10.60.0.0/32", "10.60.0.255/32", "10.60.0.1/32"])
def test_peer_cannot_use_reserved_or_server_address(address):
    with pytest.raises(ValueError):
        _create_vpn_config(peers=(_create_vpn_peer(address=address),))


def test_server_host_prefix_is_supported():
    assert _create_vpn_config(server_address="10.60.0.1/32").server_address == "10.60.0.1/32"


@pytest.mark.parametrize("name", ["a" * 64, "has.dot", "name\n"])
def test_database_name_rejects_length_and_invalid_characters(name):
    with pytest.raises(ValueError):
        _create_database_config(database_name=name)


@pytest.mark.parametrize("name", ["a", "_mate", "a" * 63])
def test_database_name_accepts_original_identifier_contract(name):
    assert _create_database_config(database_name=name).database_name == name


@pytest.mark.parametrize("kind", ["invalid-base64", "short", "long"])
def test_server_key_rejects_invalid_input_without_echo(kind):
    import base64

    value = {
        "invalid-base64": "synthetic%%%",
        "short": base64.b64encode(b"x" * 31).decode(),
        "long": base64.b64encode(b"x" * 33).decode(),
    }[kind]
    with pytest.raises(ValueError) as error:
        _create_vpn_config(server_private_key=value)
    assert value not in str(error.value)


@pulumi.runtime.test
def check_secret_key_is_preserved():
    config = _create_vpn_config(server_private_key=pulumi.Output.secret(SERVER_PRIVATE_KEY))

    async def verify():
        assert await pulumi.Output.is_secret(config.server_private_key)
        assert await config.server_private_key.future() == SERVER_PRIVATE_KEY

    return verify()


def test_valid_server_key_keeps_secret_output(pulumi_mocks):
    check_secret_key_is_preserved()
