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
