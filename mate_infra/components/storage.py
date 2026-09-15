"""shared 스택에서 사용하는 S3 장기 보관소를 생성"""

import json

import pulumi
import pulumi_aws as aws

from mate_infra.config import ArchiveStorageConfig
from mate_infra.context import DeploymentContext


def _public_read_policy(bucket_arn: str) -> str:
    """public/ 객체만 공개 읽기를 허용하고 모든 비암호화 통신을 거부"""
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "AllowPublicObjectRead",
                    "Effect": "Allow",
                    "Principal": "*",
                    "Action": "s3:GetObject",
                    "Resource": f"{bucket_arn}/public/*",
                },
                {
                    "Sid": "DenyInsecureTransport",
                    "Effect": "Deny",
                    "Principal": "*",
                    "Action": "s3:*",
                    "Resource": [bucket_arn, f"{bucket_arn}/*"],
                    "Condition": {"Bool": {"aws:SecureTransport": "false"}},
                },
            ],
        },
        separators=(",", ":"),
    )


class ArchiveStorage(pulumi.ComponentResource):
    """공개 공고 첨부파일의 읽기 전용 공개 S3 장기 보관소를 관리"""

    bucket_name: pulumi.Output[str]
    bucket_arn: pulumi.Output[str]
    public_base_url: pulumi.Output[str]
    storage_class: pulumi.Output[str]

    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: ArchiveStorageConfig,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        """암호화·버전 관리·Glacier IR 정책이 적용된 버킷을 생성"""
        super().__init__(
            "mate:components:ArchiveStorage",
            name,
            None,
            opts,
        )

        child_options = pulumi.ResourceOptions(parent=self)

        bucket = aws.s3.Bucket(
            f"{name}-bucket",
            force_destroy=False,
            tags=context.resource_tags("archive-bucket"),
            opts=pulumi.ResourceOptions(parent=self, protect=True),
        )

        aws.s3.BucketOwnershipControls(
            f"{name}-ownership-controls",
            bucket=bucket.id,
            rule=aws.s3.BucketOwnershipControlsRuleArgs(
                object_ownership="BucketOwnerEnforced",
            ),
            opts=child_options,
        )

        public_access = aws.s3.BucketPublicAccessBlock(
            f"{name}-public-access-block",
            bucket=bucket.id,
            block_public_acls=True,
            block_public_policy=False,
            ignore_public_acls=True,
            restrict_public_buckets=False,
            opts=child_options,
        )

        aws.s3.BucketCorsConfiguration(
            f"{name}-cors",
            bucket=bucket.id,
            cors_rules=[
                aws.s3.BucketCorsConfigurationCorsRuleArgs(
                    allowed_methods=["GET", "HEAD"],
                    allowed_origins=["*"],
                    allowed_headers=["*"],
                    expose_headers=[
                        "ETag",
                        "Content-Length",
                        "Content-Disposition",
                    ],
                    max_age_seconds=3600,
                )
            ],
            opts=child_options,
        )

        encryption_defaults = aws.s3.BucketServerSideEncryptionConfigurationRuleApplyServerSideEncryptionByDefaultArgs(
            sse_algorithm="AES256",
        )
        aws.s3.BucketServerSideEncryptionConfiguration(
            f"{name}-encryption",
            bucket=bucket.id,
            rules=[
                aws.s3.BucketServerSideEncryptionConfigurationRuleArgs(
                    apply_server_side_encryption_by_default=(encryption_defaults),
                )
            ],
            opts=child_options,
        )

        versioning = aws.s3.BucketVersioning(
            f"{name}-versioning",
            bucket=bucket.id,
            versioning_configuration=(
                aws.s3.BucketVersioningVersioningConfigurationArgs(
                    status="Enabled",
                )
            ),
            opts=child_options,
        )

        incomplete_upload_cleanup = (
            aws.s3.BucketLifecycleConfigurationRuleAbortIncompleteMultipartUploadArgs(
                days_after_initiation=(config.abort_incomplete_multipart_upload_days),
            )
        )
        aws.s3.BucketLifecycleConfiguration(
            f"{name}-lifecycle",
            bucket=bucket.id,
            rules=[
                aws.s3.BucketLifecycleConfigurationRuleArgs(
                    id="archive-and-clean-incomplete-uploads",
                    status="Enabled",
                    filter=(
                        aws.s3.BucketLifecycleConfigurationRuleFilterArgs(
                            prefix="",
                        )
                    ),
                    transitions=[
                        aws.s3.BucketLifecycleConfigurationRuleTransitionArgs(
                            days=0,
                            storage_class=config.storage_class,
                        )
                    ],
                    abort_incomplete_multipart_upload=(incomplete_upload_cleanup),
                )
            ],
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[versioning],
            ),
        )

        aws.s3.BucketPolicy(
            f"{name}-policy",
            bucket=bucket.id,
            policy=bucket.arn.apply(_public_read_policy),
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[public_access],
            ),
        )

        self.bucket_name = bucket.id
        self.bucket_arn = bucket.arn
        self.public_base_url = bucket.bucket_regional_domain_name.apply(
            lambda domain: f"https://{domain}"
        )
        self.storage_class = pulumi.Output.from_input(config.storage_class)

        self.register_outputs(
            {
                "bucketName": self.bucket_name,
                "bucketArn": self.bucket_arn,
                "publicBaseUrl": self.public_base_url,
                "storageClass": self.storage_class,
            }
        )
