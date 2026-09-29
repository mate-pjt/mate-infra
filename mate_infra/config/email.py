import re
from dataclasses import dataclass

import pulumi


@dataclass(frozen=True)
class EmailConfig:
    domain: str
    feedback_email: str | None = None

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
        if self.feedback_email is not None and (
            not isinstance(self.feedback_email, str)
            or len(self.feedback_email) > 254
            or re.fullmatch(
                r"[a-z0-9][a-z0-9._+%-]*@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
                r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+",
                self.feedback_email,
            )
            is None
        ):
            raise ValueError("email:feedbackEmail은 하나의 소문자 운영 알림 이메일이어야 합니다.")

    @classmethod
    def from_pulumi(cls) -> "EmailConfig":
        config = pulumi.Config("email")

        return cls(
            domain=config.require("domain"),
            feedback_email=config.get("feedbackEmail"),
        )
