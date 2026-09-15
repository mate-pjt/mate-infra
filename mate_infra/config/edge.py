"""도메인과 Cloudflare 계정이 준비된 경우에만 엣지 구성을 활성화한다."""

import re
from dataclasses import dataclass

import pulumi

from mate_infra.config.email import validate_domain


@dataclass(frozen=True)
class EdgeConfig:
    account_id: str
    zone_id: str
    domain: str
    # 테스트 API는 기본적으로 외부 공개하지 않는다.
    publish_test_api: bool = False
    publish_prod_api: bool = False

    def __post_init__(self) -> None:
        for value in (self.account_id, self.zone_id):
            if re.fullmatch(r"[a-f0-9]{32}", value) is None:
                raise ValueError("Cloudflare account and zone IDs must be 32 hex characters.")
        validate_domain(self.domain)

    @classmethod
    def from_pulumi(cls) -> "EdgeConfig | None":
        config = pulumi.Config("edge")
        if not config.get_bool("enabled"):
            return None
        return cls(
            account_id=config.require("accountId"),
            zone_id=config.require("zoneId"),
            domain=config.require("domain"),
            publish_test_api=config.get_bool("publishTestApi") or False,
            publish_prod_api=config.get_bool("publishProdApi") or False,
        )
