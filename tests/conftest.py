"""Pulumi 리소스 테스트에서 공유하는 Mock 런타임을 제공"""

import asyncio

import pulumi
import pytest


def _ensure_event_loop() -> None:
    """Python 3.14에서 Pulumi Mock이 사용할 이벤트 루프를 준비"""
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


class RecordingMocks(pulumi.runtime.Mocks):
    """실제 AWS 대신 Pulumi가 요청한 리소스와 입력을 기록"""

    def __init__(self) -> None:
        self.resources: list[pulumi.runtime.MockResourceArgs] = []

    def call(
        self,
        args: pulumi.runtime.MockCallArgs,
    ) -> tuple[dict, list[tuple[str, str]]]:
        """Provider 함수 호출에 테스트용 조회 결과를 반환"""
        if "getZeroTrustTunnelCloudflaredToken" in args.token:
            return {"token": "mock-token-never-a-real-secret"}, []
        if "getZeroTrustAccessIdentityProvider" in args.token:
            return {
                "id": args.args["identityProviderId"],
                "type": "onetimepin",
                "name": "One-time PIN",
            }, []
        if args.token == "aws:index/getCallerIdentity:getCallerIdentity":
            return {
                "accountId": "123456789012",
                "arn": "arn:aws:iam::123456789012:root",
                "userId": "mock",
            }, []
        if args.token == "aws:index/getPartition:getPartition":
            return {
                "partition": "aws",
                "dnsSuffix": "amazonaws.com",
                "reverseDnsPrefix": "com.amazonaws",
            }, []
        raise AssertionError(f"Unmocked provider call: {args.token}")

    def new_resource(
        self,
        args: pulumi.runtime.MockResourceArgs,
    ) -> tuple[str | None, dict]:
        """리소스 입력을 기록하고 테스트에 필요한 출력을 추가"""
        self.resources.append(args)

        state = dict(args.inputs)
        if args.typ == "cloudflare:index/zeroTrustAccessApplication:ZeroTrustAccessApplication":
            state["aud"] = "mailpit-mock-audience"
        if args.typ == "aws-native:ses:EmailIdentity":
            for index in range(1, 4):
                state[f"dkimDnsTokenName{index}"] = f"dkim-{index}._domainkey.example.com"
                state[f"dkimDnsTokenValue{index}"] = f"dkim-{index}.dkim.amazonses.com"
        elif args.typ == "aws:sesv2/configurationSet:ConfigurationSet":
            state["arn"] = f"arn:aws:ses:ap-northeast-2:123456789012:configuration-set/{args.name}"
        elif args.typ == "aws:sns/topic:Topic":
            state["arn"] = f"arn:aws:sns:ap-northeast-2:123456789012:{args.inputs['name']}"
        elif args.typ == "pulumi:pulumi:StackReference":
            state["outputs"] = {
                "vpcId": "mock-vpc",
                "databaseSubnetIds": ["mock-subnet-a", "mock-subnet-c"],
                "vpnSecurityGroupId": "mock-vpn-sg",
                "trustAnchorArn": "arn:aws:rolesanywhere:ap-northeast-2:123456789012:trust-anchor/test-anchor",
            }
            state["secretOutputNames"] = []
        if args.typ == "aws:iam/role:Role":
            state["arn"] = f"arn:aws:iam::123456789012:role/{args.name}"
        elif args.typ == "aws:rolesanywhere/trustAnchor:TrustAnchor":
            state["arn"] = (
                "arn:aws:rolesanywhere:ap-northeast-2:123456789012:trust-anchor/test-anchor"
            )
        elif args.typ == "aws:rolesanywhere/profile:Profile":
            state["arn"] = f"arn:aws:rolesanywhere:ap-northeast-2:123456789012:profile/{args.name}"
        elif args.typ == "aws:sesv2/emailIdentity:EmailIdentity":
            state["arn"] = (
                f"arn:aws:ses:ap-northeast-2:123456789012:identity/{args.inputs['emailIdentity']}"
            )
            state["dkimSigningAttributes"] = dict(
                state.get("dkimSigningAttributes", {}),
                tokens=["dkim-one", "dkim-two", "dkim-three"],
            )
        if args.typ == "aws:rds/instance:Instance":
            state.update(
                {
                    "address": f"{args.name}.example.internal",
                    "port": 5432,
                    "masterUserSecrets": [
                        {
                            "kmsKeyId": "test-kms-key-id",
                            "secretArn": (
                                "arn:aws:secretsmanager:ap-northeast-2:"
                                "123456789012:secret:mate-shared-postgres"
                            ),
                            "secretStatus": "active",
                        }
                    ],
                }
            )
        elif args.typ == "aws:ec2/eip:Eip":
            state["publicIp"] = "203.0.113.10"
        elif args.typ == "aws:ssm/parameter:Parameter":
            state["arn"] = f"arn:aws:ssm:ap-northeast-2:123456789012:parameter{args.inputs['name']}"
        elif args.typ == "aws:s3/bucket:Bucket":
            state.update(
                {
                    "arn": f"arn:aws:s3:::{args.name}-test",
                    "bucket": f"{args.name}-test",
                    "bucketRegionalDomainName": (
                        f"{args.name}-test.s3.ap-northeast-2.amazonaws.com"
                    ),
                }
            )

        resource_id = f"{args.name}-id" if args.custom else None
        return resource_id, state


_mocks = RecordingMocks()

_ensure_event_loop()

pulumi.runtime.set_mocks(
    _mocks,
    project="mate-infra",
    stack="shared",
    preview=True,
)


@pytest.fixture
def pulumi_mocks() -> RecordingMocks:
    """각 테스트가 빈 리소스 기록으로 시작하도록 초기화"""
    _ensure_event_loop()
    _mocks.resources.clear()
    return _mocks


@pytest.fixture(autouse=True)
def block_external_network(monkeypatch):
    """Mock 누락이 실제 서비스 접속으로 이어지지 않게 TCP/UDP 접속을 차단한다."""
    import socket

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError("Unit tests cannot connect to external services")
        return original_connect(sock, address)

    def connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise AssertionError("Unit tests cannot connect to external services")
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
