"""운영 도메인 또는 임시 이메일 주소의 SES 발송 설정."""

import re
from dataclasses import dataclass

import pulumi


def validate_domain(value: str) -> str:
    if (
        len(value) > 253
        or "." not in value
        or any(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) is None
            for part in value.split(".")
        )
    ):
        raise ValueError("Use a lowercase DNS domain without a scheme or path.")
    return value


@dataclass(frozen=True)
class EmailConfig:
    domain: str | None = None
    email_address: str | None = None

    def __post_init__(self) -> None:
        # Gmail 같은 외부 도메인 전체를 실수로 인증하지 않도록 두 모드를 분리한다.
        if (self.domain is None) == (self.email_address is None):
            raise ValueError("Set exactly one of 'email:domain' or 'email:address'.")
        if self.domain is not None:
            validate_domain(self.domain)
        else:
            address = self.email_address
            if not isinstance(address, str) or len(address) > 254 or address.count("@") != 1:
                raise ValueError("Use one plain email address without a display name.")
            local, domain = address.split("@")
            if (
                not 1 <= len(local) <= 64
                or re.fullmatch(r"[A-Za-z0-9_+.-]+", local) is None
                or local.startswith(".")
                or local.endswith(".")
                or ".." in local
            ):
                raise ValueError("Use one plain email address without a display name.")
            validate_domain(domain)

    @property
    def identity_name(self) -> str:
        """SES에 등록할 도메인 또는 이메일 주소를 반환한다."""
        if self.domain is not None:
            return self.domain
        assert self.email_address is not None
        return self.email_address

    @classmethod
    def from_pulumi(cls) -> "EmailConfig | None":
        config = pulumi.Config("email")
        if not config.get_bool("enabled"):
            return None
        return cls(domain=config.get("domain"), email_address=config.get("address"))
