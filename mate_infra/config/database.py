from dataclasses import dataclass

import pulumi


@dataclass(frozen=True)
class DatabaseConfig:
    database_name: str
    engine_version: str
    instance_class: str
    allocated_storage: int
    max_allocated_storage: int
    backup_retention_days: int
    multi_az: bool
    deletion_protection: bool

    def __post_init__(self) -> None:
        if (
            not 1 <= len(self.database_name) <= 63
            or not self.database_name.isascii()
            or not (self.database_name[0].isalpha() or self.database_name[0] == "_")
            or not all(character.isalnum() or character == "_" for character in self.database_name)
        ):
            raise ValueError(
                "Database name must be 1-63 ASCII letters, digits, or "
                "underscores and start with a letter or underscore."
            )

        version_parts = self.engine_version.split(".")

        if (
            len(version_parts) != 2
            or version_parts[0] != "16"
            or not all(part.isdigit() for part in version_parts)
        ):
            raise ValueError("현재 구성은 PostgreSQL 16.x 버전을 사용합니다.")

        if not self.instance_class.startswith("db."):
            raise ValueError("RDS 인스턴스 클래스는 db.로 시작해야 합니다.")

        if self.allocated_storage < 20:
            raise ValueError("현재 구성의 초기 저장 용량은 20GiB 이상이어야 합니다.")

        if self.max_allocated_storage < self.allocated_storage:
            raise ValueError("최대 저장 용량은 초기 저장 용량 이상이어야 합니다.")

        if not 1 <= self.backup_retention_days <= 35:
            raise ValueError("백업 보관 기간은 1일부터 35일 사이여야 합니다.")

    @classmethod
    def from_pulumi(cls) -> "DatabaseConfig":
        config = pulumi.Config("database")

        return cls(
            database_name=config.require("databaseName"),
            engine_version=config.require("engineVersion"),
            instance_class=config.require("instanceClass"),
            allocated_storage=config.require_int("allocatedStorage"),
            max_allocated_storage=config.require_int("maxAllocatedStorage"),
            backup_retention_days=config.require_int("backupRetentionDays"),
            multi_az=config.require_bool("multiAz"),
            deletion_protection=config.require_bool("deletionProtection"),
        )
