"""AWS 호출 없이 운영 SES 출력과 백엔드 설정 사이의 계약을 검증한다."""

import asyncio

import pulumi
import pytest

from mate_infra.components.email import ses_backend_parameters
from mate_infra.config.email import EmailConfig
from mate_infra.context import DeploymentContext


def test_prod_parameters_match_sender_and_do_not_create_smtp_credentials():
    values = ses_backend_parameters(
        context=DeploymentContext(stack="prod", region="ap-northeast-2"),
        config=EmailConfig(domain="example.com"),
        configuration_set_name="mate-prod-email",
    )
    assert values == {
        "mate.mail.ses.region": "ap-northeast-2",
        "mate.mail.ses.configuration-set-name": "mate-prod-email",
        "mate.notification-email.from": "noreply@example.com",
        "mate.company-membership.invitation-mail.from": "noreply@example.com",
    }


def test_configuration_set_output_is_preserved_without_string_conversion():
    async def verify():
        name = pulumi.Output.from_input("mate-prod-email")
        values = ses_backend_parameters(
            context=DeploymentContext(stack="prod", region="ap-northeast-2"),
            config=EmailConfig(domain="example.com"),
            configuration_set_name=name,
        )
        assert values["mate.mail.ses.configuration-set-name"] is name
        assert await name.future() == "mate-prod-email"

    asyncio.run(verify())


@pytest.mark.parametrize("stack", ["shared", "test"])
def test_non_prod_cannot_receive_ses_runtime_settings(stack):
    with pytest.raises(ValueError, match="prod"):
        ses_backend_parameters(
            context=DeploymentContext(stack=stack, region="ap-northeast-2"),
            config=EmailConfig(domain="example.com"),
            configuration_set_name="unused",
        )
