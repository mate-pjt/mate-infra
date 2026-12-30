"""Pulumi Mock으로 WireGuard VPN 게이트웨이 구성을 검증"""

import json
import re
import subprocess
from importlib.resources import files

import pulumi
import pulumi_aws as aws
import pytest

from mate_infra.components.vpn import WireGuardGateway, _build_user_data
from mate_infra.config.vpn import VpnConfig, VpnPeerConfig
from mate_infra.context import DeploymentContext

PEER_PUBLIC_KEY = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
SECOND_PEER_PUBLIC_KEY = "ICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8="
SERVER_PRIVATE_KEY = "QEFCQ0RFRkdISUpLTE1OT1BRUlNUVVZXWFlaW1xdXl8="


def _vpn_config(instance_type: str = "t4g.nano") -> VpnConfig:
    """테스트에서 공통으로 사용할 WireGuard 설정을 생성"""
    return VpnConfig(
        instance_type=instance_type,
        ami_id="ami-034081fee4d2f6678",
        wireguard_cidr="10.60.0.0/24",
        server_address="10.60.0.1/24",
        listen_port=51820,
        peers=(
            VpnPeerConfig(
                name="mate-service",
                address="10.60.0.2/32",
                public_key=PEER_PUBLIC_KEY,
            ),
            VpnPeerConfig(
                name="sanghoon-mac",
                address="10.60.0.3/32",
                public_key=SECOND_PEER_PUBLIC_KEY,
            ),
        ),
        server_private_key=SERVER_PRIVATE_KEY,
    )


@pulumi.runtime.test
def _deploy_vpn(instance_type: str = "t4g.nano") -> None:
    """테스트용 Pulumi 런타임에서 WireGuard 게이트웨이를 생성"""
    context = DeploymentContext(
        stack="shared",
        region="ap-northeast-2",
    )
    config = _vpn_config(instance_type)

    WireGuardGateway(
        "mate-shared-vpn",
        context=context,
        config=config,
        vpc_cidr="10.50.0.0/16",
        vpc_id="test-vpc-id",
        public_subnet_id="test-public-subnet-id",
    )


def _resource_named(
    resources: list[pulumi.runtime.MockResourceArgs],
    resource_type: str,
    name: str,
) -> pulumi.runtime.MockResourceArgs:
    """Pulumi 타입과 논리 이름이 모두 일치하는 리소스를 반환"""
    return next(
        resource
        for resource in resources
        if resource.typ == resource_type and resource.name == name
    )


@pytest.mark.parametrize("instance_type", ["t4g.nano", "t4g.micro"])
def test_vpn_gateway_uses_minimum_network_access(pulumi_mocks, instance_type: str) -> None:
    """인스턴스 크기를 바꿔도 공개 SSH 없이 VPN·SSM 관리와 기존 키를 유지함"""
    _deploy_vpn(instance_type)
    resources = pulumi_mocks.resources

    role = _resource_named(
        resources,
        "aws:iam/role:Role",
        "mate-shared-vpn-role",
    )
    trust_policy = json.loads(role.inputs["assumeRolePolicy"])
    assert trust_policy["Statement"][0]["Principal"] == {"Service": "ec2.amazonaws.com"}

    server_private_key_parameter = _resource_named(
        resources,
        "aws:ssm/parameter:Parameter",
        "mate-shared-vpn-server-private-key",
    )
    assert server_private_key_parameter.inputs["name"] == ("/mate/shared/vpn/server-private-key")
    assert server_private_key_parameter.inputs["type"] == "SecureString"
    assert server_private_key_parameter.inputs["tier"] == "Standard"
    assert server_private_key_parameter.inputs["valueWoVersion"] == 1
    assert "value" not in server_private_key_parameter.inputs

    instance_policy = _resource_named(
        resources,
        "aws:iam/rolePolicy:RolePolicy",
        "mate-shared-vpn-instance-policy",
    )
    policy = json.loads(instance_policy.inputs["policy"])
    private_key_statement = next(
        statement
        for statement in policy["Statement"]
        if statement["Sid"] == "ReadWireGuardServerPrivateKey"
    )
    assert private_key_statement["Action"] == "ssm:GetParameter"
    assert private_key_statement["Resource"].endswith(
        "parameter/mate/shared/vpn/server-private-key"
    )
    assert "ssm:GetParameters" not in json.dumps(policy)

    security_group = _resource_named(
        resources,
        "aws:ec2/securityGroup:SecurityGroup",
        "mate-shared-vpn-security-group",
    )
    assert "ingress" not in security_group.inputs
    assert "egress" not in security_group.inputs

    wireguard_ingress = _resource_named(
        resources,
        "aws:vpc/securityGroupIngressRule:SecurityGroupIngressRule",
        "mate-shared-vpn-wireguard-ingress",
    )
    assert wireguard_ingress.inputs["cidrIpv4"] == "0.0.0.0/0"
    assert wireguard_ingress.inputs["ipProtocol"] == "udp"
    assert wireguard_ingress.inputs["fromPort"] == 51820
    assert wireguard_ingress.inputs["toPort"] == 51820
    assert [
        resource.name
        for resource in resources
        if resource.typ == "aws:vpc/securityGroupIngressRule:SecurityGroupIngressRule"
    ] == ["mate-shared-vpn-wireguard-ingress"]

    instance = _resource_named(
        resources,
        "aws:ec2/instance:Instance",
        "mate-shared-vpn-instance",
    )
    assert instance.inputs["ami"] == "ami-034081fee4d2f6678"
    assert instance.inputs["instanceType"] == instance_type
    assert instance.inputs["subnetId"] == "test-public-subnet-id"
    assert instance.inputs["associatePublicIpAddress"] is True
    assert instance.inputs["sourceDestCheck"] is False
    assert instance.inputs["userDataReplaceOnChange"] is True
    assert instance.inputs["monitoring"] is False
    assert "keyName" not in instance.inputs
    assert instance.inputs["metadataOptions"]["httpTokens"] == "required"
    assert instance.inputs["rootBlockDevice"]["encrypted"] is True
    assert instance.inputs["rootBlockDevice"]["volumeType"] == "gp3"
    assert instance.inputs["rootBlockDevice"]["volumeSize"] == 8

    user_data = instance.inputs["userData"]
    assert "fallocate -l 512M /swapfile" in user_data
    assert "aws ssm get-parameter" in user_data
    assert "--no-install-recommends awscli " not in user_data
    assert 'cli_version="2.36.40"' in user_data
    assert "__AWS_CLI_PUBLIC_KEY__" not in user_data
    assert "-----BEGIN PGP PUBLIC KEY BLOCK-----" in user_data
    assert len(user_data.encode()) < 16_384
    assert "/mate/shared/vpn/server-private-key" in user_data
    assert "--region 'ap-northeast-2'" in user_data
    assert "wg genkey" not in user_data
    assert SERVER_PRIVATE_KEY not in user_data
    assert "# mate-service" in user_data
    assert f"PublicKey = {PEER_PUBLIC_KEY}" in user_data
    assert "AllowedIPs = 10.60.0.2/32" in user_data
    assert "# sanghoon-mac" in user_data
    assert f"PublicKey = {SECOND_PEER_PUBLIC_KEY}" in user_data
    assert "AllowedIPs = 10.60.0.3/32" in user_data
    assert "--dport 5432" in user_data
    assert "-d 10.50.0.0/16" in user_data
    assert "PrivateKey = $PRIVATE_KEY" in user_data

    elastic_ip = _resource_named(
        resources,
        "aws:ec2/eip:Eip",
        "mate-shared-vpn-elastic-ip",
    )
    assert elastic_ip.inputs["domain"] == "vpc"


def test_wireguard_peer_forwarding_is_limited_to_mac_vm_services() -> None:
    """Mac의 VM SSH·테스트 DB·메일·공유 OCR과 그 응답만 허용한다."""
    user_data = _build_user_data(
        config=_vpn_config(),
        region="ap-northeast-2",
        private_key_parameter_name="/mate/shared/vpn/server-private-key",
        vpc_cidr="10.50.0.0/16",
    )
    up = [
        line.removeprefix("PostUp = ")
        for line in user_data.splitlines()
        if line.startswith("PostUp = ")
    ]
    down = [
        line.removeprefix("PostDown = ")
        for line in user_data.splitlines()
        if line.startswith("PostDown = ")
    ]
    request = (
        "iptables -A FORWARD -i %i -o %i -s 10.60.0.3/32 -d 10.60.0.2/32 "
        "-p tcp -m multiport --dports 22,15432,1025,8025,8100 -m conntrack --ctstate NEW,ESTABLISHED -j ACCEPT"
    )
    response = (
        "iptables -A FORWARD -i %i -o %i -s 10.60.0.2/32 -d 10.60.0.3/32 "
        "-p tcp -m multiport --sports 22,15432,1025,8025,8100 -m conntrack --ctstate ESTABLISHED -j ACCEPT"
    )
    drop = "iptables -A FORWARD -i %i -j DROP"
    rds = "iptables -A FORWARD -i %i -d 10.50.0.0/16 -p tcp --dport 5432 -j ACCEPT"

    # DROP 이전의 예외 전체를 비교하여 광범위 허용이나 중복 규칙도 검출한다.
    assert up.count(drop) == 1
    assert up[: up.index(drop)] == [rds, request, response]
    assert [rule for rule in up if "-i %i -o %i" in rule] == [request, response]
    assert down == [rule.replace(" -A ", " -D ", 1) for rule in up]
    assert "cat > /etc/wireguard/wg0.conf <<EOF" in user_data
    assert "systemctl enable --now wg-quick@wg0" in user_data


def test_wireguard_bootstrap_script_has_valid_bash_syntax() -> None:
    """렌더링한 EC2 부팅 스크립트의 Bash 문법을 검사"""
    user_data = _build_user_data(
        config=_vpn_config(),
        region="ap-northeast-2",
        private_key_parameter_name=("/mate/shared/vpn/server-private-key"),
        vpc_cidr="10.50.0.0/16",
    )

    result = subprocess.run(
        ["bash", "-n"],
        input=user_data,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert re.findall(r"__[A-Z][A-Z0-9_]*__", user_data) == []


@pytest.mark.parametrize(
    ("architecture", "fingerprint", "signature_status", "download_status", "expected_code"),
    [
        ("aarch64", "FB5DB77FD5C118B80511ADA8A6310ACC4672475C", 0, 0, 23),
        ("x86_64", "FB5DB77FD5C118B80511ADA8A6310ACC4672475C", 0, 0, 23),
        ("aarch64", "WRONG", 0, 0, 1),
        ("aarch64", "FB5DB77FD5C118B80511ADA8A6310ACC4672475C", 19, 0, 19),
        ("aarch64", "FB5DB77FD5C118B80511ADA8A6310ACC4672475C", 0, 22, 22),
        ("armv7l", "FB5DB77FD5C118B80511ADA8A6310ACC4672475C", 0, 0, 1),
    ],
)
def test_cli_installer_stops_before_extraction_on_verification_failure(
    architecture, fingerprint, signature_status, download_status, expected_code
) -> None:
    """명령 대역으로 다운로드·서명 실패와 미지원 CPU에서 설치가 차단됨을 확인한다."""
    installer = files("mate_infra.scripts").joinpath("install_aws_cli.sh").read_text()
    # 성공 경로도 압축 해제 대역에서 중단하므로 호스트에 CLI를 설치하지 않는다.
    stubs = f"""
uname() {{ printf '%s\\n' '{architecture}'; }}
gpg() {{
    case " $* " in
        *" --fingerprint "*) printf 'fpr:::::::::{fingerprint}:\\n' ;;
        *" --verify "*) echo VERIFIED; return {signature_status} ;;
    esac
}}
curl() {{ echo "DOWNLOAD $*"; return {download_status}; }}
unzip() {{ echo EXTRACT; return 23; }}
"""
    result = subprocess.run(
        ["bash", "-s"], input=stubs + installer, text=True, capture_output=True, check=False
    )
    assert result.returncode == expected_code, result.stderr
    assert ("EXTRACT" in result.stdout) is (expected_code == 23)
    if expected_code == 23:
        assert f"awscli-exe-linux-{architecture}-2.36.40.zip" in result.stdout
        assert result.stdout.index("VERIFIED") < result.stdout.index("EXTRACT")
    if fingerprint == "WRONG" or architecture == "armv7l":
        assert "DOWNLOAD" not in result.stdout


def test_bootstrap_change_does_not_replace_the_running_gateway(pulumi_mocks, monkeypatch) -> None:
    """서버에만 있는 VPN 규칙이 사라지지 않게 부팅 스크립트 변경을 무시하는지 확인"""
    create_instance = aws.ec2.Instance
    ignored = []

    def record_options(*args, **kwargs):
        ignored.append(kwargs["opts"].ignore_changes)
        return create_instance(*args, **kwargs)

    monkeypatch.setattr(aws.ec2, "Instance", record_options)

    _deploy_vpn()

    assert ignored == [["user_data"]]
