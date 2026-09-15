"""SES 발신 신원과 정책을 관리하고 도메인 모드에만 DNS 인증을 적용한다."""

import pulumi
import pulumi_aws as aws

from mate_infra.config.email import EmailConfig
from mate_infra.context import DeploymentContext


class Email(pulumi.ComponentResource):
    def __init__(self, name: str, *, context: DeploymentContext, config: EmailConfig):
        super().__init__("mate:components:Email", name, None)
        options = pulumi.ResourceOptions(parent=self)
        configuration = aws.sesv2.ConfigurationSet(
            f"{name}-configuration",
            configuration_set_name=context.resource_name("email"),
            delivery_options={"tls_policy": "REQUIRE"},
            suppression_options={"suppressed_reasons": ["BOUNCE", "COMPLAINT"]},
            reputation_options={"reputation_metrics_enabled": True},
            tags=context.resource_tags("email"),
            opts=options,
        )
        identity = aws.sesv2.EmailIdentity(
            f"{name}-identity",
            email_identity=config.identity_name,
            configuration_set_name=configuration.configuration_set_name,
            dkim_signing_attributes={"next_signing_key_length": "RSA_2048_BIT"}
            if config.domain is not None
            else None,
            tags=context.resource_tags("email-identity"),
            opts=options,
        )
        self.identity_arn = identity.arn
        self.configuration_set_name = configuration.configuration_set_name

        # 주소 인증은 받은 인증 메일을 클릭하는 방식이다. 소유하지 않은 DNS는 건드리지 않는다.
        if config.domain is None:
            self.dkim_tokens = pulumi.Output.from_input([])
            self.dns_records = pulumi.Output.from_input([])
            self.register_outputs(
                {
                    "identityArn": self.identity_arn,
                    "configurationSetName": self.configuration_set_name,
                    "dnsRecords": self.dns_records,
                }
            )
            return

        mail_from = aws.sesv2.EmailIdentityMailFromAttributes(
            f"{name}-mail-from",
            email_identity=identity.email_identity,
            mail_from_domain=f"mail.{config.domain}",
            behavior_on_mx_failure="REJECT_MESSAGE",
            opts=options,
        )
        self.dkim_tokens = identity.dkim_signing_attributes.apply(
            lambda attributes: attributes.tokens
        )
        self.dns_records = self.dkim_tokens.apply(
            lambda tokens: (
                [
                    {
                        "name": f"{token}._domainkey.{config.domain}",
                        "type": "CNAME",
                        "content": f"{token}.dkim.amazonses.com",
                    }
                    for token in tokens
                ]
                + [
                    {
                        "name": f"mail.{config.domain}",
                        "type": "MX",
                        "priority": 10,
                        "content": f"feedback-smtp.{context.region}.amazonses.com",
                    },
                    {
                        "name": f"mail.{config.domain}",
                        "type": "TXT",
                        "content": '"v=spf1 include:amazonses.com ~all"',
                    },
                    {
                        "name": f"_dmarc.{config.domain}",
                        "type": "TXT",
                        "content": '"v=DMARC1; p=none;"',
                    },
                ]
            )
        )
        self.register_outputs(
            {
                "identityArn": self.identity_arn,
                "configurationSetName": self.configuration_set_name,
                "dnsRecords": self.dns_records,
                "mailFromDomain": mail_from.mail_from_domain,
            }
        )
