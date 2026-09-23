from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pulumi
from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric import ec, rsa


def validate_ca_certificate(pem: str) -> str:
    """공개 CA 인증서만 받아 키 유출과 잘못된 신뢰 앵커를 막는다."""
    if "PRIVATE KEY" in pem or pem.count("-----BEGIN CERTIFICATE-----") != 1:
        raise ValueError("Provide exactly one public CA certificate, never a private key.")
    try:
        cert = x509.load_pem_x509_certificate(pem.encode())
        constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
        public_key = cert.public_key()
        strong_key = (isinstance(public_key, rsa.RSAPublicKey) and public_key.key_size >= 2048) or (
            isinstance(public_key, ec.EllipticCurvePublicKey) and public_key.key_size >= 256
        )
        now = datetime.now(timezone.utc)
        if not (
            cert.version == x509.Version.v3
            and constraints.ca
            and usage.key_cert_sign
            and strong_key
            and cert.signature_hash_algorithm is not None
            and cert.signature_hash_algorithm.name in {"sha256", "sha384", "sha512"}
            and cert.not_valid_before_utc <= now
            and cert.not_valid_after_utc > now + timedelta(days=30)
        ):
            raise ValueError("CA certificate is invalid, weak, or expires within 30 days.")
        # 이번 구성은 직접 발급하는 자체 서명 루트 CA만 허용한다.
        cert.verify_directly_issued_by(cert)
    except (
        ValueError,
        TypeError,
        x509.ExtensionNotFound,
        InvalidSignature,
        UnsupportedAlgorithm,
    ) as error:
        raise ValueError("A valid self-signed X.509 CA certificate is required.") from error
    return pem


@dataclass(frozen=True)
class IdentityConfig:
    ca_certificate: str

    def __post_init__(self) -> None:
        validate_ca_certificate(self.ca_certificate)

    @classmethod
    def from_pulumi(cls) -> "IdentityConfig":
        config = pulumi.Config("identity")

        certificate_path = Path(config.require("caCertificatePath"))

        return cls(ca_certificate=certificate_path.read_text(encoding="ascii"))


@dataclass(frozen=True)
class RuntimeConfig:
    shared_stack: str
    session_seconds: int

    def __post_init__(self) -> None:
        if not self.shared_stack.strip():
            raise ValueError("runtime:sharedStack은 비어 있을 수 없습니다.")

        if not 900 <= self.session_seconds <= 3600:
            raise ValueError("runtime:sessionSeconds는 900부터 3600 사이여야 합니다.")

    @classmethod
    def from_pulumi(cls) -> "RuntimeConfig":
        config = pulumi.Config("runtime")

        return cls(
            shared_stack=config.require("sharedStack"),
            session_seconds=config.require_int("sessionSeconds"),
        )
