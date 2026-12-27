import json

import pulumi
import pulumi_aws as aws

from mate_infra.context import DeploymentContext


class DatabaseBackup(pulumi.ComponentResource):
    """서버 운영 DB의 백업을 보관하는 비공개 버킷과, 그 버킷만 쓰는 계정.

    계정에는 지난 버전을 지우는 권한이 없다. 서버가 침해되거나 실수로 지워도 14일 동안 되살릴 수 있다.
    접근 키는 상태 파일에 남지 않도록 여기서 만들지 않고 `ops/database/connect-prod-backup.py`가 만든다.
    """

    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__("mate:components:DatabaseBackup", name, None, opts)
        child = pulumi.ResourceOptions(parent=self)
        tags = context.resource_tags("database-backup")

        bucket = aws.s3.Bucket(
            f"{name}-bucket",
            force_destroy=False,
            tags=tags,
            opts=pulumi.ResourceOptions(parent=self, protect=True),
        )
        aws.s3.BucketPublicAccessBlock(
            f"{name}-public-access-block",
            bucket=bucket.id,
            block_public_acls=True,
            ignore_public_acls=True,
            block_public_policy=True,
            restrict_public_buckets=True,
            opts=child,
        )
        aws.s3.BucketOwnershipControls(
            f"{name}-ownership",
            bucket=bucket.id,
            rule=aws.s3.BucketOwnershipControlsRuleArgs(object_ownership="BucketOwnerEnforced"),
            opts=child,
        )
        aws.s3.BucketServerSideEncryptionConfiguration(
            f"{name}-encryption",
            bucket=bucket.id,
            rules=[{"apply_server_side_encryption_by_default": {"sse_algorithm": "AES256"}}],
            opts=child,
        )
        versioning = aws.s3.BucketVersioning(
            f"{name}-versioning",
            bucket=bucket.id,
            versioning_configuration=aws.s3.BucketVersioningVersioningConfigurationArgs(
                status="Enabled"
            ),
            opts=child,
        )
        aws.s3.BucketLifecycleConfiguration(
            f"{name}-lifecycle",
            bucket=bucket.id,
            rules=[
                {
                    "id": "expire-deleted-backups",
                    "status": "Enabled",
                    "filter": {"prefix": ""},
                    "noncurrent_version_expiration": {"noncurrent_days": 14},
                    "abort_incomplete_multipart_upload": {"days_after_initiation": 2},
                }
            ],
            opts=pulumi.ResourceOptions(parent=self, depends_on=[versioning]),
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
                                "Sid": "DenyInsecureTransport",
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
            opts=child,
        )

        user = aws.iam.User(f"{name}-user", tags=tags, opts=child)
        aws.iam.UserPolicy(
            f"{name}-user-policy",
            user=user.name,
            policy=bucket.arn.apply(
                lambda arn: json.dumps(
                    {
                        "Version": "2012-10-17",
                        "Statement": [
                            {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": arn},
                            {
                                "Effect": "Allow",
                                "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                                "Resource": f"{arn}/*",
                            },
                        ],
                    }
                )
            ),
            opts=child,
        )

        self.bucket_name = bucket.bucket
        self.user_name = user.name
        self.register_outputs({"bucketName": self.bucket_name, "userName": self.user_name})
