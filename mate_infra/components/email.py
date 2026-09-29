import pulumi
import pulumi_aws as aws
import pulumi_aws_native as aws_native

from mate_infra.config.email import EmailConfig
from mate_infra.context import DeploymentContext


def ses_backend_parameters(
    *,
    context: DeploymentContext,
    config: EmailConfig,
    configuration_set_name: pulumi.Input[str],
) -> dict[str, pulumi.Input[str]]:
    """운영 SES 출력으로 백엔드 설정을 구성하며 SMTP 비밀값은 생성하지 않는다."""
    if context.stack != "prod":
        raise ValueError("SES 백엔드 설정은 prod에서만 생성합니다.")
    sender = f"noreply@{config.domain}"
    return {
        "mate.mail.ses.region": context.region,
        "mate.mail.ses.configuration-set-name": configuration_set_name,
        "mate.notification-email.from": sender,
        "mate.company-membership.invitation-mail.from": sender,
    }


class Email(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: EmailConfig,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        if config.feedback_email is not None and context.stack != "prod":
            raise ValueError("SES 반송·신고 알림은 prod에서만 관리합니다.")
        super().__init__(
            "mate:components:Email",
            name,
            None,
            opts,
        )

        configuration = aws.sesv2.ConfigurationSet(
            f"{name}-configuration",
            configuration_set_name=context.resource_name("email"),
            delivery_options={
                "tls_policy": "REQUIRE",
            },
            suppression_options={
                "suppressed_reasons": ["BOUNCE", "COMPLAINT"],
            },
            reputation_options={
                "reputation_metrics_enabled": True,
            },
            tags=context.resource_tags("email"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        identity = aws_native.ses.EmailIdentity(
            f"{name}-identity",
            email_identity=config.domain,
            configuration_set_attributes={
                "configuration_set_name": (configuration.configuration_set_name),
            },
            dkim_signing_attributes={
                "next_signing_key_length": "RSA_2048_BIT",
            },
            tags=[
                {"key": key, "value": value}
                for key, value in context.resource_tags("email-identity").items()
            ],
            opts=pulumi.ResourceOptions(parent=self),
        )

        mail_from = aws.sesv2.EmailIdentityMailFromAttributes(
            f"{name}-mail-from",
            email_identity=identity.email_identity,
            mail_from_domain=f"mail.{config.domain}",
            behavior_on_mx_failure="REJECT_MESSAGE",
            opts=pulumi.ResourceOptions(parent=self),
        )

        caller = aws.get_caller_identity_output(
            opts=pulumi.InvokeOptions(parent=self),
        )
        partition = aws.get_partition_output(
            opts=pulumi.InvokeOptions(parent=self),
        )

        self.identity_arn = pulumi.Output.all(
            partition=partition.partition,
            account_id=caller.account_id,
            domain=identity.email_identity,
        ).apply(
            lambda values: (
                f"arn:{values['partition']}:ses:"
                f"{context.region}:{values['account_id']}:"
                f"identity/{values['domain']}"
            )
        )

        self.configuration_set_name = configuration.configuration_set_name
        self.configuration_set_arn = configuration.arn
        if config.feedback_email is not None:
            # 운영 알림 경로만 추가하며 기존 발송 identity/configuration set은 유지한다.
            feedback_options = pulumi.ResourceOptions(parent=self, protect=True)
            topic = aws.sns.Topic(
                f"{name}-feedback",
                name=context.resource_name("ses-feedback"),
                tags=context.resource_tags("ses-feedback"),
                opts=feedback_options,
            )
            policy = aws.sns.TopicPolicy(
                f"{name}-feedback-policy",
                arn=topic.arn,
                policy=pulumi.Output.json_dumps(
                    {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Sid": "AllowExactSesIdentity",
                                "Effect": "Allow",
                                "Principal": {"Service": "ses.amazonaws.com"},
                                "Action": "sns:Publish",
                                "Resource": topic.arn,
                                "Condition": {
                                    "StringEquals": {
                                        "AWS:SourceAccount": caller.account_id,
                                        "AWS:SourceArn": self.identity_arn,
                                    }
                                },
                            }
                        ],
                    }
                ),
                opts=feedback_options,
            )
            aws.sns.TopicSubscription(
                f"{name}-feedback-email",
                topic=topic.arn,
                protocol="email",
                endpoint=config.feedback_email,
                endpoint_auto_confirms=False,
                opts=pulumi.ResourceOptions(parent=self, protect=True, depends_on=[policy]),
            )
            for notification_type in ("Bounce", "Complaint"):
                aws.ses.IdentityNotificationTopic(
                    f"{name}-feedback-{notification_type.lower()}",
                    identity=identity.email_identity,
                    notification_type=notification_type,
                    topic_arn=topic.arn,
                    # 알림은 운영 메타데이터만 다루며 원본 메일 헤더를 추가하지 않는다.
                    include_original_headers=False,
                    opts=pulumi.ResourceOptions(parent=self, protect=True, depends_on=[policy]),
                )
        dkim_pairs = (
            (
                identity.dkim_dns_token_name1,
                identity.dkim_dns_token_value1,
            ),
            (
                identity.dkim_dns_token_name2,
                identity.dkim_dns_token_value2,
            ),
            (
                identity.dkim_dns_token_name3,
                identity.dkim_dns_token_value3,
            ),
        )

        self.dkim_dns_records = pulumi.Output.all(
            *[
                pulumi.Output.all(
                    name=record_name,
                    content=record_value,
                )
                for record_name, record_value in dkim_pairs
            ]
        )
        self.mail_from_domain = mail_from.mail_from_domain
        self.mail_from_dns_records = self.mail_from_domain.apply(
            lambda domain: [
                {
                    "name": domain,
                    "type": "MX",
                    "priority": 10,
                    "content": (f"feedback-smtp.{context.region}.amazonses.com"),
                },
                {
                    "name": domain,
                    "type": "TXT",
                    "content": "v=spf1 include:amazonses.com ~all",
                },
            ]
        )

        self.register_outputs(
            {
                "identityArn": self.identity_arn,
                "configurationSetName": self.configuration_set_name,
                "dkimDnsRecords": self.dkim_dns_records,
                "mailFromDomain": self.mail_from_domain,
                "mailFromDnsRecords": self.mail_from_dns_records,
                "configurationSetArn": self.configuration_set_arn,
            }
        )
