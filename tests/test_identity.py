"""실제 인증서를 이용해 PKI 검증과 환경별 IAM 권한 경계를 검사한다."""

import json
from datetime import datetime, timedelta, timezone

import pulumi
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from mate_infra.components.identity import (
    RuntimeIdentity,
    WorkloadTrust,
    runtime_permission_policy,
    runtime_trust_policy,
)
from mate_infra.config.identity import IdentityConfig, RuntimeConfig, validate_ca_certificate
from mate_infra.context import DeploymentContext

ANCHOR = "arn:aws:rolesanywhere:ap-northeast-2:123456789012:trust-anchor/test-anchor"


@pytest.fixture(scope="module")
def ca():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Unit Test CA")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def test_ca_validation_rejects_private_keys_and_multiple_certificates(ca):
    validate_ca_certificate(ca.decode())
    for value in ("-----BEGIN PRIVATE KEY-----", ca.decode() * 2, "not a cert"):
        with pytest.raises(ValueError):
            validate_ca_certificate(value)


@pytest.mark.parametrize("environment", ["test", "prod"])
def test_role_trust_is_bound_to_ca_account_and_exact_identity(environment):
    trust = json.loads(runtime_trust_policy(ANCHOR, f"mate-{environment}-backend"))["Statement"][0]
    assert trust["Principal"] == {"Service": "rolesanywhere.amazonaws.com"}
    assert set(trust["Action"]) == {"sts:AssumeRole", "sts:SetSourceIdentity", "sts:TagSession"}
    assert trust["Condition"]["ArnEquals"]["aws:SourceArn"] == ANCHOR
    assert trust["Condition"]["StringEquals"] == {
        "aws:SourceAccount": "123456789012",
        "aws:PrincipalTag/x509Subject/CN": f"mate-{environment}-backend",
        "aws:PrincipalTag/x509Subject/O": "Mate",
    }


@pytest.mark.parametrize("environment", ["test", "prod"])
def test_runtime_can_only_read_own_parameters_and_upload_public_archives(environment):
    policy = json.loads(
        runtime_permission_policy(
            environment=environment,
            region="ap-northeast-2",
            account_id="123456789012",
            archive_arn=f"arn:aws:s3:::mate-{environment}-archive",
        )
    )
    text = json.dumps(policy)
    assert "secretsmanager" not in text
    assert "iam:" not in text
    assert "ssm:Put" not in text
    assert "s3:Delete" not in text
    assert "ssm:GetParameterHistory" not in text
    for statement in policy["Statement"]:
        assert statement["Resource"] != "*"
    assert policy["Statement"][0]["Resource"].endswith(f"/mate/{environment}/backend/*")
    assert policy["Statement"][1]["Condition"] == {
        "StringEquals": {"s3:x-amz-storage-class": "GLACIER_IR"}
    }


@pulumi.runtime.test
def deploy_identity(cert):
    trust = WorkloadTrust(
        "test-trust",
        context=DeploymentContext.create(stack="shared", region="ap-northeast-2"),
        config=IdentityConfig(cert.decode()),
    )
    identity = RuntimeIdentity(
        "test-runtime",
        context=DeploymentContext.create(stack="test", region="ap-northeast-2"),
        config=RuntimeConfig("example-org/mate-infra/shared"),
        anchor_arn=trust.arn,
        archive_arn="arn:aws:s3:::test-archive",
    )
    return identity.profile_arn.apply(lambda arn: assert_profile_arn(arn))


def assert_profile_arn(arn):
    assert ":profile/" in arn


def test_resource_profile_has_one_role_and_short_session(pulumi_mocks, ca):
    deploy_identity(ca)
    resources = pulumi_mocks.resources
    profile = next(item for item in resources if item.typ == "aws:rolesanywhere/profile:Profile")
    assert len(profile.inputs["roleArns"]) == 1
    assert profile.inputs["durationSeconds"] == 3600
    assert profile.inputs["enabled"] is True
    assert profile.inputs["acceptRoleSessionName"] is False
    assert "PRIVATE KEY" not in json.dumps([item.inputs for item in resources])
