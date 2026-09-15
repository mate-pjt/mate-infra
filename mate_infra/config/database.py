"""PostgreSQL RDS에 사용하는 Pulumi 설정을 관리"""

from dataclasses import dataclass

import pulumi


@dataclass(frozen=True)
class DatabaseConfig:
    """shared 스택의 운영 PostgreSQL RDS 설정을 보관"""

    database_name: str
    engine_version: str
    instance_class: str
    allocated_storage: int
    max_allocated_storage: int
    backup_retention_days: int
    multi_az: bool
    deletion_protection: bool

    @classmethod
    def from_pulumi(cls) -> DatabaseConfig:
        """Pulumi 설정에서 DatabaseConfig를 생성"""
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

    def __post_init__(self) -> None:
        """객체 생성 직후 RDS 설정의 안전한 범위를 검증"""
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
            raise ValueError("Database engine version must be a PostgreSQL 16 minor version.")

        if not self.instance_class.startswith("db."):
            raise ValueError("Database instance class must start with 'db.'.")

        if self.allocated_storage < 20:
            raise ValueError("Database allocated storage must be at least 20 GiB.")

        if self.max_allocated_storage < self.allocated_storage:
            raise ValueError(
                "Database maximum storage must be greater than or equal to allocated storage."
            )

        if not 1 <= self.backup_retention_days <= 35:
            raise ValueError("Database backup retention must be between 1 and 35 days.")
