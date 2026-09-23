import json

import pulumi
import pulumi_aws as aws

from mate_infra.config.identity import IdentityConfig, RuntimeConfig
from mate_infra.context import DeploymentContext


def runtime_trust_policy(
    anchor_arn: str,
    common_name: str,
) -> str:
    account_id = anchor_arn.split(":")[4]

    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {
                        "Service": "rolesanywhere.amazonaws.com",
                    },
                    "Action": [
                        "sts:AssumeRole",
                        "sts:TagSession",
                        "sts:SetSourceIdentity",
                    ],
                    "Condition": {
                        "ArnEquals": {
                            "aws:SourceArn": anchor_arn,
                        },
                        "StringEquals": {
                            "aws:SourceAccount": account_id,
                            "aws:PrincipalTag/x509Subject/CN": common_name,
                            "aws:PrincipalTag/x509Subject/O": "Mate",
                        },
                    },
                },
            ],
        }
    )


def runtime_permission_policy(
    *,
    environment: str,
    region: str,
    account_id: str,
    document_arn: str,
) -> str:
    if environment not in {"test", "prod"}:
        raise ValueError("백엔드 실행 권한은 test 또는 prod 환경에만 생성합니다.")

    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "ReadOwnBackendParameters",
                    "Effect": "Allow",
                    "Action": [
                        "ssm:GetParameter",
                        "ssm:GetParameters",
                        "ssm:GetParametersByPath",
                    ],
                    "Resource": (
                        f"arn:aws:ssm:{region}:{account_id}:parameter/mate/{environment}/backend/*"
                    ),
                },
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
                        f"{document_arn}/quarantine/company-documents/*",
                        f"{document_arn}/managed/company-documents/*",
                    ],
                },
                {
                    "Sid": "ListCompanyDocumentVersions",
                    "Effect": "Allow",
                    "Action": [
                        "s3:ListBucket",
                        "s3:ListBucketVersions",
                    ],
                    "Resource": document_arn,
                    "Condition": {
                        "StringLike": {
                            "s3:prefix": [
                                "quarantine/company-documents/*",
                                "managed/company-documents/*",
                            ],
                        },
                    },
                },
            ],
        }
    )


def runtime_email_permission_policy(
    *,
    identity_arn: str,
    configuration_set_arn: str,
    from_address: str,
) -> str:
    """지정한 SES 자원과 발신 주소에 한정된 발송 권한 문서를 만든다."""
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "SendApplicationEmail",
                    "Effect": "Allow",
                    "Action": [
                        "ses:SendEmail",
                    ],
                    "Resource": [
                        identity_arn,
                        configuration_set_arn,
                    ],
                    "Condition": {
                        "StringEquals": {
                            "ses:FromAddress": from_address,
                        },
                    },
                },
            ],
        }
    )


class WorkloadTrust(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: IdentityConfig,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            "mate:components:WorkloadTrust",
            name,
            None,
            opts,
        )

        anchor = aws.rolesanywhere.TrustAnchor(
            f"{name}-anchor",
            name=context.resource_name("vm-ca"),
            enabled=True,
            source={
                "source_type": "CERTIFICATE_BUNDLE",
                "source_data": {
                    "x509_certificate_data": config.ca_certificate,
                },
            },
            tags=context.resource_tags("vm-ca"),
            opts=pulumi.ResourceOptions(
                parent=self,
                protect=True,
            ),
        )

        self.arn = anchor.arn

        self.register_outputs(
            {
                "trustAnchorArn": self.arn,
            }
        )


class RuntimeIdentity(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: RuntimeConfig,
        anchor_arn: pulumi.Input[str],
        document_arn: pulumi.Input[str],
        ses_identity_arn: pulumi.Input[str] | None = None,
        ses_configuration_set_arn: pulumi.Input[str] | None = None,
        email_from_address: str | None = None,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            "mate:components:RuntimeIdentity",
            name,
            None,
            opts,
        )

        common_name = context.resource_name("backend")

        role = aws.iam.Role(
            f"{name}-role",
            name=context.resource_name("backend-role"),
            assume_role_policy=pulumi.Output.from_input(anchor_arn).apply(
                lambda arn: runtime_trust_policy(
                    arn,
                    common_name,
                )
            ),
            max_session_duration=3600,
            tags=context.resource_tags("backend-role"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        policy = aws.iam.RolePolicy(
            f"{name}-policy",
            role=role.id,
            policy=pulumi.Output.all(
                anchor_arn=anchor_arn,
                document_arn=document_arn,
            ).apply(
                lambda values: runtime_permission_policy(
                    environment=context.stack,
                    region=context.region,
                    account_id=values["anchor_arn"].split(":")[4],
                    document_arn=values["document_arn"],
                )
            ),
            opts=pulumi.ResourceOptions(parent=self),
        )

        policies = [policy]

        email_inputs = (
            ses_identity_arn,
            ses_configuration_set_arn,
            email_from_address,
        )

        if context.stack == "prod":
            if any(value is None for value in email_inputs):
                raise ValueError("prod에는 SES 자원과 발신 주소가 필요합니다.")

            if not email_from_address.strip():
                raise ValueError("메일 발신 주소는 비어 있을 수 없습니다.")

            email_policy = aws.iam.RolePolicy(
                f"{name}-email-policy",
                role=role.id,
                policy=pulumi.Output.all(
                    identity_arn=ses_identity_arn,
                    configuration_set_arn=ses_configuration_set_arn,
                ).apply(
                    lambda values: runtime_email_permission_policy(
                        identity_arn=values["identity_arn"],
                        configuration_set_arn=(values["configuration_set_arn"]),
                        from_address=email_from_address,
                    )
                ),
                opts=pulumi.ResourceOptions(parent=self),
            )

            policies.append(email_policy)

        elif any(value is not None for value in email_inputs):
            raise ValueError("SES 발송 권한은 prod에만 연결합니다.")

        profile = aws.rolesanywhere.Profile(
            f"{name}-profile",
            name=context.resource_name("backend"),
            enabled=True,
            role_arns=[role.arn],
            duration_seconds=config.session_seconds,
            accept_role_session_name=False,
            tags=context.resource_tags("backend-profile"),
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=policies,
            ),
        )

        self.role_arn = role.arn
        self.profile_arn = profile.arn
        self.common_name = common_name

        self.register_outputs(
            {
                "roleArn": self.role_arn,
                "profileArn": self.profile_arn,
                "certificateCommonName": self.common_name,
            }
        )
