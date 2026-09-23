import json
from urllib.parse import urlsplit

import pulumi
import pulumi_aws as aws

from mate_infra.context import DeploymentContext


class DocumentStorage(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        origins: list[str],
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        if not isinstance(origins, list) or not origins:
            raise ValueError("Document storage requires explicit browser origins.")
        for origin in origins:
            if not isinstance(origin, str):
                raise ValueError("Document storage origins must be strings.")
            try:
                parsed = urlsplit(origin)
                valid = (
                    parsed.scheme in {"http", "https"}
                    and bool(parsed.hostname)
                    and parsed.username is None
                    and parsed.password is None
                    and not parsed.path
                    and not parsed.query
                    and not parsed.fragment
                    and not any(character.isspace() for character in origin)
                    and not any(character in origin for character in "*?\\#")
                    and not parsed.netloc.endswith(":")
                    and (parsed.port is None or 1 <= parsed.port <= 65535)
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("Use an exact HTTP(S) origin without path or wildcard.")
        super().__init__(
            "mate:components:DocumentStorage",
            name,
            None,
            opts,
        )

        bucket = aws.s3.Bucket(
            f"{name}-bucket",
            force_destroy=False,
            tags=context.resource_tags("documents"),
            opts=pulumi.ResourceOptions(
                parent=self,
                protect=True,
            ),
        )

        aws.s3.BucketPublicAccessBlock(
            f"{name}-public-access-block",
            bucket=bucket.id,
            block_public_acls=True,
            ignore_public_acls=True,
            block_public_policy=True,
            restrict_public_buckets=True,
            opts=pulumi.ResourceOptions(parent=self),
        )

        aws.s3.BucketOwnershipControls(
            f"{name}-ownership",
            bucket=bucket.id,
            rule=aws.s3.BucketOwnershipControlsRuleArgs(
                object_ownership="BucketOwnerEnforced",
            ),
            opts=pulumi.ResourceOptions(parent=self),
        )

        aws.s3.BucketServerSideEncryptionConfiguration(
            f"{name}-encryption",
            bucket=bucket.id,
            rules=[
                {
                    "apply_server_side_encryption_by_default": {
                        "sse_algorithm": "AES256",
                    },
                }
            ],
            opts=pulumi.ResourceOptions(parent=self),
        )

        aws.s3.BucketVersioning(
            f"{name}-versioning",
            bucket=bucket.id,
            versioning_configuration=(
                aws.s3.BucketVersioningVersioningConfigurationArgs(
                    status="Enabled",
                )
            ),
            opts=pulumi.ResourceOptions(parent=self),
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
                                "Resource": [
                                    arn,
                                    f"{arn}/*",
                                ],
                                "Condition": {
                                    "Bool": {
                                        "aws:SecureTransport": "false",
                                    }
                                },
                            }
                        ],
                    }
                )
            ),
            opts=pulumi.ResourceOptions(parent=self),
        )

        aws.s3.BucketCorsConfiguration(
            f"{name}-cors",
            bucket=bucket.id,
            cors_rules=[
                aws.s3.BucketCorsConfigurationCorsRuleArgs(
                    allowed_origins=origins,
                    allowed_methods=["PUT", "GET", "HEAD"],
                    allowed_headers=["content-type", "x-amz-*"],
                    expose_headers=[
                        "ETag",
                        "x-amz-version-id",
                        "x-amz-checksum-sha256",
                    ],
                    max_age_seconds=3600,
                )
            ],
            opts=pulumi.ResourceOptions(parent=self),
        )

        self.bucket_name = bucket.bucket
        self.bucket_arn = bucket.arn

        self.register_outputs(
            {
                "bucketName": self.bucket_name,
                "bucketArn": self.bucket_arn,
            }
        )
