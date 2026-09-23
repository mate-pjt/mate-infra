from dataclasses import dataclass
from pathlib import Path

import pulumi


@dataclass(frozen=True)
class IdentityConfig:
    ca_certificate: str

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
