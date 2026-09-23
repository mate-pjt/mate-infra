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
from mate_infra.config.identity import IdentityConfig, RuntimeConfig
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


@pytest.mark.parametrize("invalid_kind", ["private-key", "multiple-certificates", "invalid-pem"])
def test_ca_validation_rejects_private_keys_and_multiple_certificates(ca, invalid_kind):
    IdentityConfig(ca.decode())
    values = {
        "private-key": "-----BEGIN PRIVATE KEY-----",
        "multiple-certificates": ca.decode() * 2,
        "invalid-pem": "not a cert",
    }
    with pytest.raises(ValueError):
        IdentityConfig(values[invalid_kind])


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
def test_runtime_can_only_read_own_parameters_and_manage_only_document_prefixes(environment):
    policy = json.loads(
        runtime_permission_policy(
            environment=environment,
            region="ap-northeast-2",
            account_id="123456789012",
            document_arn=f"arn:aws:s3:::mate-{environment}-documents",
        )
    )
    text = json.dumps(policy)
    assert "secretsmanager" not in text
    assert "iam:" not in text
    assert "ssm:Put" not in text
    assert "ssm:GetParameterHistory" not in text
    for statement in policy["Statement"]:
        assert statement["Resource"] != "*"
    assert policy["Statement"][0]["Resource"].endswith(f"/mate/{environment}/backend/*")
    assert policy["Statement"][1]["Resource"] == [
        f"arn:aws:s3:::mate-{environment}-documents/quarantine/company-documents/*",
        f"arn:aws:s3:::mate-{environment}-documents/managed/company-documents/*",
    ]


@pulumi.runtime.test
def deploy_identity(cert):
    trust = WorkloadTrust(
        "test-trust",
        context=DeploymentContext(stack="shared", region="ap-northeast-2"),
        config=IdentityConfig(cert.decode()),
    )
    identity = RuntimeIdentity(
        "test-runtime",
        context=DeploymentContext(stack="test", region="ap-northeast-2"),
        config=RuntimeConfig("example-org/mate-infra/shared", session_seconds=3600),
        anchor_arn=trust.arn,
        document_arn="arn:aws:s3:::test-documents",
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


def make_ca(*, kind="valid"):
    """합성 키로 CA 경계 조건을 구성하며 개인키는 직렬화하지 않는다."""
    from cryptography.hazmat.primitives.asymmetric import ec

    key = (
        ec.generate_private_key(ec.SECP256R1())
        if kind == "ec"
        else rsa.generate_private_key(
            public_exponent=65537, key_size=1024 if kind == "weak" else 2048
        )
    )
    signer = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        if kind in {"forged", "subordinate"}
        else key
    )
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic CA")])
    issuer = (
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Different CA")])
        if kind == "subordinate"
        else name
    )
    before = now + timedelta(days=1) if kind == "future" else now - timedelta(days=2)
    after = now + timedelta(days={"expired": -1, "near-expiry": 29}.get(kind, 365))
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(before)
        .not_valid_after(after)
    )
    if kind != "missing-constraints":
        builder = builder.add_extension(
            x509.BasicConstraints(ca=kind != "leaf", path_length=None), critical=True
        )
    if kind != "missing-usage":
        builder = builder.add_extension(
            x509.KeyUsage(
                False, False, False, False, False, kind != "no-signing", True, False, False
            ),
            critical=True,
        )
    certificate = builder.sign(signer, hashes.SHA224() if kind == "weak-hash" else hashes.SHA256())
    return certificate.public_bytes(serialization.Encoding.PEM).decode()


@pytest.mark.parametrize(
    "kind",
    [
        "weak",
        "future",
        "expired",
        "near-expiry",
        "leaf",
        "missing-constraints",
        "missing-usage",
        "no-signing",
        "forged",
        "subordinate",
        "weak-hash",
    ],
)
def test_ca_rejects_invalid_trust_properties(kind):
    with pytest.raises(ValueError):
        IdentityConfig(make_ca(kind=kind))


@pytest.mark.parametrize("kind", ["valid", "ec"])
def test_ca_accepts_strong_self_signed_rsa_and_ec(kind):
    certificate = make_ca(kind=kind)
    assert IdentityConfig(certificate).ca_certificate == certificate


def test_ca_loader_validates_public_file(monkeypatch, tmp_path):
    import pulumi.config

    path = tmp_path / "ca.pem"
    path.write_text(make_ca())
    monkeypatch.setattr(pulumi.config, "get_config", {"identity:caCertificatePath": str(path)}.get)
    assert IdentityConfig.from_pulumi().ca_certificate == path.read_text()
    path.write_text("not a certificate")
    with pytest.raises(ValueError):
        IdentityConfig.from_pulumi()
