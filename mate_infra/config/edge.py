import re
from dataclasses import dataclass
from ipaddress import IPv4Address

import pulumi


@dataclass(frozen=True)
class MailpitAccessConfig:
    """Mailpit 공개 경로는 이메일 allowlist와 기존 OTP 인증 방식이 모두 필요하다."""

    team_name: str
    identity_provider_id: str
    allowed_emails: tuple[str, ...]
    session_duration: str = "24h"

    def __post_init__(self) -> None:
        if (
            not isinstance(self.team_name, str)
            or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", self.team_name) is None
        ):
            raise ValueError("mailpitAccess.teamName은 URL이 아닌 Access 팀 이름이어야 합니다.")
        if (
            not isinstance(self.identity_provider_id, str)
            or re.fullmatch(
                r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", self.identity_provider_id
            )
            is None
        ):
            raise ValueError(
                "mailpitAccess.identityProviderId는 기존 One-time PIN UUID여야 합니다."
            )
        if not isinstance(self.allowed_emails, tuple) or not self.allowed_emails:
            raise ValueError(
                "mailpitAccess.allowedEmails는 비어 있지 않은 이메일 목록이어야 합니다."
            )
        for email in self.allowed_emails:
            if (
                not isinstance(email, str)
                or re.fullmatch(
                    r"[a-z0-9.!#$%&'+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
                    r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+",
                    email,
                )
                is None
            ):
                raise ValueError(
                    "mailpitAccess.allowedEmails에는 소문자 exact 이메일만 허용합니다."
                )
        if len(set(self.allowed_emails)) != len(self.allowed_emails):
            raise ValueError("mailpitAccess.allowedEmails에 중복 이메일을 넣을 수 없습니다.")
        if self.session_duration not in ("30m", "1h", "8h", "24h"):
            raise ValueError("Mailpit 세션은 30m, 1h, 8h, 24h 중 하나여야 합니다.")

    @classmethod
    def from_mapping(cls, value: object) -> "MailpitAccessConfig":
        required = {"teamName", "identityProviderId", "allowedEmails"}
        if (
            not isinstance(value, dict)
            or not required <= value.keys()
            or value.keys() - required - {"sessionDuration"}
            or not isinstance(value["allowedEmails"], list)
        ):
            raise ValueError(
                "edge:mailpitAccess에는 teamName, identityProviderId, allowedEmails가 필요합니다."
            )
        return cls(
            team_name=value["teamName"],
            identity_provider_id=value["identityProviderId"],
            allowed_emails=tuple(value["allowedEmails"]),
            session_duration=value.get("sessionDuration", "24h"),
        )


@dataclass(frozen=True)
class EdgeConfig:
    account_id: str
    zone_id: str
    domain: str
    publish_test_api: bool = False
    publish_prod_api: bool = False
    mailpit_access: MailpitAccessConfig | None = None
    api_proxy_ipv4: str | None = None

    def __post_init__(self) -> None:
        if self.api_proxy_ipv4 is not None:
            IPv4Address(self.api_proxy_ipv4)

        for name, value in (
            ("accountId", self.account_id),
            ("zoneId", self.zone_id),
        ):
            if re.fullmatch(r"[a-f0-9]{32}", value) is None:
                raise ValueError(f"edge:{name}은 32자리 소문자 16진수여야 합니다.")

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
            raise ValueError("edge:domain은 프로토콜이나 경로가 없는 소문자 도메인이어야 합니다.")

    @classmethod
    def from_pulumi(cls) -> "EdgeConfig":
        config = pulumi.Config("edge")
        mailpit = config.get_object("mailpitAccess")

        return cls(
            account_id=config.require("accountId"),
            zone_id=config.require("zoneId"),
            domain=config.require("domain"),
            api_proxy_ipv4=config.get("apiProxyIpv4"),
            publish_test_api=(config.get_bool("publishTestApi") or False),
            publish_prod_api=(config.get_bool("publishProdApi") or False),
            mailpit_access=MailpitAccessConfig.from_mapping(mailpit)
            if mailpit is not None
            else None,
        )
