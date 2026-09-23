"""도메인 미설정 경계, Cloudflare 생성 계약과 SES DNS를 확인한다."""

import pulumi
import pytest

from mate_infra.components.edge import Edge, create_dkim_dns, create_mail_from_dns, tunnel_ingress
from mate_infra.components.email import Email
from mate_infra.config.edge import EdgeConfig
from mate_infra.config.email import EmailConfig
from mate_infra.context import DeploymentContext


def edge_config(**kwargs):
    return EdgeConfig(account_id="a" * 32, zone_id="b" * 32, domain="example.com", **kwargs)


@pytest.mark.parametrize(
    "domain", ["https://example.com", "example.com/", "*", "EXAMPLE.COM", "bad..com", "-bad.com"]
)
def test_invalid_domain_is_rejected(domain):
    with pytest.raises(ValueError):
        EmailConfig(domain)


def test_test_api_not_published_without_opt_in():
    ingress = tunnel_ingress(edge_config())
    assert ingress == [{"service": "http_status:404"}]
    assert tunnel_ingress(edge_config(publish_test_api=True)) == [
        {"hostname": "api-test.example.com", "service": "http://127.0.0.1:18081"},
        {"service": "http_status:404"},
    ]
    assert tunnel_ingress(edge_config(publish_prod_api=True))[0] == {
        "hostname": "api.example.com",
        "service": "http://127.0.0.1:18080",
    }


@pulumi.runtime.test
def deploy_edge_and_email():
    context = DeploymentContext(stack="shared", region="ap-northeast-2")
    mail = Email(
        "test-email",
        context=DeploymentContext(stack="prod", region="ap-northeast-2"),
        config=EmailConfig("example.com"),
    )
    edge = Edge("test-edge", context=context, config=edge_config(publish_test_api=True))
    create_mail_from_dns(
        name="test-mail-from",
        edge_config=edge_config(),
        email_domain="example.com",
        records=mail.mail_from_dns_records,
    )
    create_dkim_dns(
        name="test-dkim",
        edge_config=edge_config(),
        email_domain="example.com",
        records=mail.dkim_dns_records,
    )

    async def check_token_secret():
        assert await pulumi.Output.is_secret(edge.tunnel_token) is True

    return pulumi.Output.all(
        mail.dkim_dns_records, mail.mail_from_dns_records, check_token_secret()
    )


def test_cloudflare_and_ses_resources(pulumi_mocks):
    deploy_edge_and_email()
    resources = pulumi_mocks.resources
    configuration = next(
        item for item in resources if item.typ == "aws:sesv2/configurationSet:ConfigurationSet"
    )
    assert configuration.inputs["deliveryOptions"]["tlsPolicy"] == "REQUIRE"
    assert configuration.inputs["suppressionOptions"]["suppressedReasons"] == [
        "BOUNCE",
        "COMPLAINT",
    ]
    assert not any(item.typ == "aws:iam/accessKey:AccessKey" for item in resources)
    assert not any("cloudfront" in item.typ.lower() for item in resources)
    tunnel = next(
        item
        for item in resources
        if item.typ == "cloudflare:index/zeroTrustTunnelCloudflared:ZeroTrustTunnelCloudflared"
    )
    assert tunnel.inputs["configSrc"] == "cloudflare"
    assert "tunnelSecret" not in tunnel.inputs
    assert not any("r2" in item.typ.lower() or "pages" in item.typ.lower() for item in resources)
    edge_dns = [item for item in resources if item.name.startswith("test-edge-api")]
    assert len(edge_dns) == 1
    assert edge_dns[0].inputs["name"] == "api-test.example.com"
    assert edge_dns[0].inputs["proxied"] is True
    dns = [item for item in resources if item.name.startswith(("test-mail-from-", "test-dkim-"))]
    assert len(dns) == 5
    assert all(item.inputs["proxied"] is False for item in dns)
    assert {item.inputs["type"] for item in dns} == {"TXT", "MX", "CNAME"}
