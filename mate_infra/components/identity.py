"""자체 CA와 Roles Anywhere를 이용한 VM 임시 자격증명을 정의한다."""

import json

import pulumi
import pulumi_aws as aws

from mate_infra.config.identity import IdentityConfig, RuntimeConfig
from mate_infra.context import DeploymentContext


def runtime_trust_policy(anchor_arn: str, common_name: str) -> str:
    """같은 CA로 발급한 test 인증서가 prod 역할을 얻지 못하게 제한한다."""
    account_id = anchor_arn.split(":")[4]
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "rolesanywhere.amazonaws.com"},
                    "Action": ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"],
                    "Condition": {
                        "ArnEquals": {"aws:SourceArn": anchor_arn},
                        "StringEquals": {
                            "aws:SourceAccount": account_id,
                            "aws:PrincipalTag/x509Subject/CN": common_name,
                            "aws:PrincipalTag/x509Subject/O": "Mate",
                        },
                    },
                }
            ],
        }
    )


def runtime_permission_policy(
    *,
    environment: str,
    region: str,
    account_id: str,
    archive_arn: str | None = None,
    document_arn: str | None = None,
    ses_identity_arn: str | None = None,
    sender_address: str | None = None,
) -> str:
    """환경의 설정 조회와 명시적으로 연결한 저장소의 작업만 허용한다."""
    if environment not in {"test", "prod"}:
        raise ValueError("Runtime environment must be test or prod.")
    statements = [
        {
            "Sid": "ReadOwnBackendParameters",
            "Effect": "Allow",
            "Action": ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"],
            "Resource": f"arn:aws:ssm:{region}:{account_id}:parameter/mate/{environment}/backend/*",
        },
        *(
            [
                {
                    "Sid": "UploadPublicArchives",
                    "Effect": "Allow",
                    "Action": ["s3:PutObject"],
                    "Resource": f"{archive_arn}/public/*",
                    "Condition": {"StringEquals": {"s3:x-amz-storage-class": "GLACIER_IR"}},
                },
                {
                    "Sid": "ManageOwnMultipartUploads",
                    "Effect": "Allow",
                    "Action": ["s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"],
                    "Resource": f"{archive_arn}/public/*",
                },
            ]
            if archive_arn
            else []
        ),
    ]
    if document_arn:
        statements.extend(
            [
                {
                    "Sid": "ManageCompanyDocumentObjects",
                    "Effect": "Allow",
                    "Action": [
                        "s3:PutObject",
                        "s3:GetObject",
                        "s3:GetObjectVersion",
                        "s3:DeleteObject",
                        "s3:DeleteObjectVersion",
                    ],
                    "Resource": [
                        f"{document_arn}/{prefix}/company-documents/*"
                        for prefix in ("quarantine", "managed")
                    ],
                },
                {
                    "Sid": "ListCompanyDocumentVersions",
                    "Effect": "Allow",
                    "Action": ["s3:ListBucket", "s3:ListBucketVersions"],
                    "Resource": document_arn,
                    "Condition": {
                        "StringLike": {
                            "s3:prefix": [
                                "quarantine/company-documents/*",
                                "managed/company-documents/*",
                            ]
                        }
                    },
                },
            ]
        )
    if bool(ses_identity_arn) != bool(sender_address):
        raise ValueError("SES identity and sender must be supplied together.")
    if ses_identity_arn and sender_address:
        statements.append(
            {
                "Sid": "SendFromVerifiedIdentity",
                "Effect": "Allow",
                "Action": ["ses:SendEmail", "ses:SendRawEmail"],
                "Resource": ses_identity_arn,
                "Condition": {"StringEquals": {"ses:FromAddress": sender_address}},
            }
        )
    return json.dumps({"Version": "2012-10-17", "Statement": statements})


class WorkloadTrust(pulumi.ComponentResource):
    def __init__(self, name: str, *, context: DeploymentContext, config: IdentityConfig):
        super().__init__("mate:components:WorkloadTrust", name, None)
        anchor = aws.rolesanywhere.TrustAnchor(
            f"{name}-anchor",
            name=context.resource_name("vm-ca"),
            enabled=True,
            source={
                "source_type": "CERTIFICATE_BUNDLE",
                "source_data": {"x509_certificate_data": config.ca_certificate},
            },
            tags=context.resource_tags("vm-ca"),
            opts=pulumi.ResourceOptions(parent=self, protect=True),
        )
        self.arn = anchor.arn
        self.register_outputs({"trustAnchorArn": self.arn})


class RuntimeIdentity(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: RuntimeConfig,
        anchor_arn: pulumi.Input[str],
        archive_arn: pulumi.Input[str] | None = None,
        document_arn: pulumi.Input[str] | None = None,
        ses_identity_arn: pulumi.Input[str] | None = None,
    ):
        super().__init__("mate:components:RuntimeIdentity", name, None)
        options = pulumi.ResourceOptions(parent=self)
        common_name = context.resource_name("backend")
        role = aws.iam.Role(
            f"{name}-role",
            name=context.resource_name("backend-role"),
            assume_role_policy=pulumi.Output.from_input(anchor_arn).apply(
                lambda arn: runtime_trust_policy(arn, common_name)
            ),
            max_session_duration=3600,
            tags=context.resource_tags("backend-role"),
            opts=options,
        )
        policy = aws.iam.RolePolicy(
            f"{name}-policy",
            role=role.id,
            policy=pulumi.Output.all(anchor_arn, archive_arn, ses_identity_arn, document_arn).apply(
                lambda values: runtime_permission_policy(
                    environment=context.stack,
                    region=context.region,
                    account_id=values[0].split(":")[4],
                    archive_arn=values[1],
                    document_arn=values[3],
                    ses_identity_arn=values[2],
                    sender_address=config.sender_address,
                )
            ),
            opts=options,
        )
        profile = aws.rolesanywhere.Profile(
            f"{name}-profile",
            name=context.resource_name("backend"),
            enabled=True,
            role_arns=[role.arn],
            duration_seconds=config.session_seconds,
            accept_role_session_name=False,
            tags=context.resource_tags("backend-profile"),
            opts=pulumi.ResourceOptions(parent=self, depends_on=[policy]),
        )
        self.role_arn = role.arn
        self.profile_arn = profile.arn
        self.common_name = pulumi.Output.from_input(common_name)
        self.register_outputs(
            {
                "roleArn": self.role_arn,
                "profileArn": self.profile_arn,
                "certificateCommonName": self.common_name,
            }
        )
