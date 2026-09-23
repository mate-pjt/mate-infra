import re
from dataclasses import dataclass

import pulumi


@dataclass(frozen=True)
class EmailConfig:
    domain: str

    def __post_init__(self) -> None:
        if (
            len(self.domain) > 253
            or "." not in self.domain
            or any(
                re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
                    part,
                )
                is None
                for part in self.domain.split(".")
            )
        ):
            raise ValueError("email:domain은 경로나 프로토콜이 없는 소문자 도메인이어야 합니다.")

    @classmethod
    def from_pulumi(cls) -> "EmailConfig":
        config = pulumi.Config("email")

        return cls(
            domain=config.require("domain"),
        )
