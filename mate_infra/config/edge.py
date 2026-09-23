import re
from dataclasses import dataclass

import pulumi


@dataclass(frozen=True)
class EdgeConfig:
    account_id: str
    zone_id: str
    domain: str
    publish_test_api: bool = False
    publish_prod_api: bool = False

    def __post_init__(self) -> None:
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

        return cls(
            account_id=config.require("accountId"),
            zone_id=config.require("zoneId"),
            domain=config.require("domain"),
            publish_test_api=(config.get_bool("publishTestApi") or False),
            publish_prod_api=(config.get_bool("publishProdApi") or False),
        )
