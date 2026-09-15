"""S3 장기 보관소에 사용하는 Pulumi 설정을 관리"""

from dataclasses import dataclass

import pulumi


@dataclass(frozen=True)
class ArchiveStorageConfig:
    """R2에서 옮겨온 원본 파일의 장기 보관 설정을 보관"""

    storage_class: str
    abort_incomplete_multipart_upload_days: int

    @classmethod
    def from_pulumi(cls) -> ArchiveStorageConfig:
        """Pulumi 설정에서 ArchiveStorageConfig를 생성"""
        config = pulumi.Config("storage")

        return cls(
            storage_class=config.require("archiveStorageClass"),
            abort_incomplete_multipart_upload_days=config.require_int(
                "abortIncompleteMultipartUploadDays"
            ),
        )

    def __post_init__(self) -> None:
        """객체 생성 직후 장기 보관 설정의 안전한 범위를 검증"""
        if self.storage_class != "GLACIER_IR":
            raise ValueError("Archive storage class must be 'GLACIER_IR'.")

        if self.abort_incomplete_multipart_upload_days < 1:
            raise ValueError("Incomplete multipart uploads must be aborted after at least 1 day.")
