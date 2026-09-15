"""Pulumi Mock으로 S3 장기 보관소 구성을 검증"""

import json
from fnmatch import fnmatchcase

import pulumi

from mate_infra.components.storage import ArchiveStorage
from mate_infra.config import ArchiveStorageConfig
from mate_infra.context import DeploymentContext


@pulumi.runtime.test
def _deploy_archive_storage() -> None:
    """테스트용 Pulumi 런타임에서 S3 장기 보관소를 생성"""
    context = DeploymentContext.create(
        stack="shared",
        region="ap-northeast-2",
    )
    config = ArchiveStorageConfig(
        storage_class="GLACIER_IR",
        abort_incomplete_multipart_upload_days=7,
    )

    ArchiveStorage(
        "mate-shared-archive-storage",
        context=context,
        config=config,
    )


def _resource_named(
    resources: list[pulumi.runtime.MockResourceArgs],
    resource_type: str,
    name: str,
) -> pulumi.runtime.MockResourceArgs:
    """Pulumi 타입과 논리 이름이 모두 일치하는 리소스를 반환"""
    return next(
        resource
        for resource in resources
        if resource.typ == resource_type and resource.name == name
    )


def test_archive_bucket_is_protected_encrypted_and_versioned(
    pulumi_mocks,
) -> None:
    """보관 버킷이 제한적 공개·암호화·버전 관리 상태로 생성됨"""
    _deploy_archive_storage()
    resources = pulumi_mocks.resources

    bucket = _resource_named(
        resources,
        "aws:s3/bucket:Bucket",
        "mate-shared-archive-storage-bucket",
    )
    assert bucket.inputs["forceDestroy"] is False
    assert bucket.inputs["tags"]["Project"] == "mate"
    assert bucket.inputs["tags"]["Environment"] == "shared"

    ownership = _resource_named(
        resources,
        "aws:s3/bucketOwnershipControls:BucketOwnershipControls",
        "mate-shared-archive-storage-ownership-controls",
    )
    assert ownership.inputs["rule"] == {"objectOwnership": "BucketOwnerEnforced"}

    public_access = _resource_named(
        resources,
        "aws:s3/bucketPublicAccessBlock:BucketPublicAccessBlock",
        "mate-shared-archive-storage-public-access-block",
    )
    assert public_access.inputs["blockPublicAcls"] is True
    assert public_access.inputs["blockPublicPolicy"] is False
    assert public_access.inputs["ignorePublicAcls"] is True
    assert public_access.inputs["restrictPublicBuckets"] is False

    cors = _resource_named(
        resources,
        "aws:s3/bucketCorsConfiguration:BucketCorsConfiguration",
        "mate-shared-archive-storage-cors",
    )
    assert cors.inputs["corsRules"] == [
        {
            "allowedHeaders": ["*"],
            "allowedMethods": ["GET", "HEAD"],
            "allowedOrigins": ["*"],
            "exposeHeaders": [
                "ETag",
                "Content-Length",
                "Content-Disposition",
            ],
            "maxAgeSeconds": 3600,
        }
    ]

    encryption = _resource_named(
        resources,
        ("aws:s3/bucketServerSideEncryptionConfiguration:BucketServerSideEncryptionConfiguration"),
        "mate-shared-archive-storage-encryption",
    )
    assert encryption.inputs["rules"] == [
        {"applyServerSideEncryptionByDefault": {"sseAlgorithm": "AES256"}}
    ]

    versioning = _resource_named(
        resources,
        "aws:s3/bucketVersioning:BucketVersioning",
        "mate-shared-archive-storage-versioning",
    )
    assert versioning.inputs["versioningConfiguration"] == {"status": "Enabled"}


def test_archive_lifecycle_moves_objects_and_cleans_failed_uploads(
    pulumi_mocks,
) -> None:
    """객체를 Glacier IR로 보내고 실패한 업로드를 정리함"""
    _deploy_archive_storage()

    lifecycle = _resource_named(
        pulumi_mocks.resources,
        ("aws:s3/bucketLifecycleConfiguration:BucketLifecycleConfiguration"),
        "mate-shared-archive-storage-lifecycle",
    )
    assert lifecycle.inputs["rules"] == [
        {
            "abortIncompleteMultipartUpload": {"daysAfterInitiation": 7},
            "filter": {"prefix": ""},
            "id": "archive-and-clean-incomplete-uploads",
            "status": "Enabled",
            "transitions": [
                {
                    "days": 0,
                    "storageClass": "GLACIER_IR",
                }
            ],
        }
    ]


def test_archive_bucket_allows_only_public_reads_over_https(
    pulumi_mocks,
) -> None:
    """공개 객체 읽기는 허용하고 HTTP 요청은 거부함"""
    _deploy_archive_storage()

    bucket_policy = _resource_named(
        pulumi_mocks.resources,
        "aws:s3/bucketPolicy:BucketPolicy",
        "mate-shared-archive-storage-policy",
    )
    policy = json.loads(bucket_policy.inputs["policy"])
    public_read = policy["Statement"][0]
    secure_transport = policy["Statement"][1]

    assert public_read == {
        "Sid": "AllowPublicObjectRead",
        "Effect": "Allow",
        "Principal": "*",
        "Action": "s3:GetObject",
        "Resource": ("arn:aws:s3:::mate-shared-archive-storage-bucket-test/public/*"),
    }
    anonymous_allows = [
        statement
        for statement in policy["Statement"]
        if statement["Effect"] == "Allow" and statement["Principal"] == "*"
    ]
    assert anonymous_allows == [public_read]
    bucket_arn = "arn:aws:s3:::mate-shared-archive-storage-bucket-test"
    assert fnmatchcase(f"{bucket_arn}/public/attachment.pdf", public_read["Resource"])
    for key in ("attachment.pdf", "private/document.pdf", "publicity/file.pdf", "public"):
        assert not any(
            fnmatchcase(f"{bucket_arn}/{key}", statement["Resource"])
            for statement in anonymous_allows
        )
    assert secure_transport["Effect"] == "Deny"
    assert secure_transport["Principal"] == "*"
    assert secure_transport["Action"] == "s3:*"
    assert secure_transport["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    assert secure_transport["Resource"] == [
        "arn:aws:s3:::mate-shared-archive-storage-bucket-test",
        "arn:aws:s3:::mate-shared-archive-storage-bucket-test/*",
    ]
