"""회사 문서용 비공개·버전 관리 S3 저장소를 정의한다."""

import json
from urllib.parse import urlsplit

import pulumi
import pulumi_aws as aws

from mate_infra.context import DeploymentContext


class DocumentStorage(pulumi.ComponentResource):
    def __init__(self, name: str, *, context: DeploymentContext, origins: list[str]):
        if not isinstance(origins, list) or not origins:
            raise ValueError("Document storage requires explicit browser origins.")
        for origin in origins:
            if not isinstance(origin, str):
                raise ValueError("Document storage origins must be strings.")
            parsed = urlsplit(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
                or "*" in origin
            ):
                raise ValueError("Use an exact HTTP(S) origin without path or wildcard.")
        super().__init__("mate:components:DocumentStorage", name, None)
        opts = pulumi.ResourceOptions(parent=self)
        bucket = aws.s3.Bucket(
            f"{name}-bucket",
            force_destroy=False,
            tags=context.resource_tags("documents"),
            opts=pulumi.ResourceOptions(parent=self, protect=True),
        )
        aws.s3.BucketPublicAccessBlock(
            f"{name}-public-access-block",
            bucket=bucket.id,
            block_public_acls=True,
            ignore_public_acls=True,
            block_public_policy=True,
            restrict_public_buckets=True,
            opts=opts,
        )
        aws.s3.BucketOwnershipControls(
            f"{name}-ownership",
            bucket=bucket.id,
            rule={"object_ownership": "BucketOwnerEnforced"},
            opts=opts,
        )
        aws.s3.BucketVersioning(
            f"{name}-versioning",
            bucket=bucket.id,
            versioning_configuration={"status": "Enabled"},
            opts=opts,
        )
        aws.s3.BucketServerSideEncryptionConfiguration(
            f"{name}-encryption",
            bucket=bucket.id,
            rules=[{"apply_server_side_encryption_by_default": {"sse_algorithm": "AES256"}}],
            opts=opts,
        )
        aws.s3.BucketCorsConfiguration(
            f"{name}-cors",
            bucket=bucket.id,
            cors_rules=[
                {
                    "allowed_origins": origins,
                    "allowed_methods": ["PUT", "GET", "HEAD"],
                    "allowed_headers": ["content-type", "x-amz-*"],
                    "expose_headers": ["ETag", "x-amz-version-id", "x-amz-checksum-sha256"],
                    "max_age_seconds": 3600,
                }
            ],
            opts=opts,
        )
        aws.s3.BucketPolicy(
            f"{name}-policy",
            bucket=bucket.id,
            policy=bucket.arn.apply(
                lambda arn: json.dumps(
                    {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Effect": "Deny",
                                "Principal": "*",
                                "Action": "s3:*",
                                "Resource": [arn, f"{arn}/*"],
                                "Condition": {"Bool": {"aws:SecureTransport": "false"}},
                            }
                        ],
                    }
                )
            ),
            opts=opts,
        )
        # Standard를 그대로 사용한다. 자동 삭제·Glacier 이관은 추가하지 않는다.
        self.bucket_name = bucket.bucket
        self.bucket_arn = bucket.arn
        self.register_outputs({"bucketName": self.bucket_name, "bucketArn": self.bucket_arn})
