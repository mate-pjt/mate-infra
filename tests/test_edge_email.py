"""도메인 미설정 경계, Cloudflare 생성 계약과 SES DNS를 확인한다."""

import pulumi
import pytest

from mate_infra.components.edge import Edge, create_email_dns, tunnel_ingress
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


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"domain": "example.com", "email_address": "team@example.com"},
        {"email_address": ""},
        {"email_address": "Team <team@example.com>"},
        {"email_address": "team@example.com\n"},
        {"email_address": "team@example.com,other@example.com"},
        {"email_address": "team@@example.com"},
        {"email_address": "team@https://example.com"},
        {"email_address": "team..test@example.com"},
        {"email_address": ".team@example.com"},
        {"email_address": "team.@example.com"},
        {"email_address": "team@-bad.com"},
    ],
)
def test_email_identity_requires_exactly_one_valid_mode(kwargs):
    with pytest.raises(ValueError):
        EmailConfig(**kwargs)


def test_email_config_loads_address_without_domain(monkeypatch):
    class AddressSettings:
        def get_bool(self, name):
            assert name == "enabled"
            return True

        def get(self, name):
            return {"address": "team@example.com"}.get(name)

    monkeypatch.setattr(pulumi, "Config", lambda namespace: AddressSettings())
    config = EmailConfig.from_pulumi()
    assert config.domain is None
    assert config.identity_name == "team@example.com"


@pulumi.runtime.test
def deploy_email_address():
    mail = Email(
        "test-address-email",
        context=DeploymentContext.create(stack="shared", region="ap-northeast-2"),
        config=EmailConfig(email_address="team@example.com"),
    )

    def check_outputs(values):
        assert values[0].endswith("identity/team@example.com")
        assert values[1] == []

    return pulumi.Output.all(mail.identity_arn, mail.dns_records).apply(check_outputs)


def test_email_address_has_no_domain_configuration(pulumi_mocks):
    deploy_email_address()
    resources = pulumi_mocks.resources
    identities = [item for item in resources if item.typ == "aws:sesv2/emailIdentity:EmailIdentity"]
    assert len(identities) == 1
    assert identities[0].inputs["emailIdentity"] == "team@example.com"
    assert "dkimSigningAttributes" not in identities[0].inputs
    assert {item.typ for item in resources if item.custom} == {
        "aws:sesv2/emailIdentity:EmailIdentity",
        "aws:sesv2/configurationSet:ConfigurationSet",
    }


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
    context = DeploymentContext.create(stack="shared", region="ap-northeast-2")
    mail = Email("test-email", context=context, config=EmailConfig("example.com"))
    edge = Edge("test-edge", context=context, config=edge_config(publish_test_api=True))
    create_email_dns(
        edge_config=edge_config(), email_domain="example.com", records=mail.dns_records
    )

    async def check_token_secret():
        assert await pulumi.Output.is_secret(edge.tunnel_token) is True

    return pulumi.Output.all(mail.dns_records, check_token_secret())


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
    dns = [item for item in resources if item.name.startswith("mate-shared-email-dns-")]
    assert len(dns) == 6
    assert all(item.inputs["proxied"] is False for item in dns)
    assert {item.inputs["type"] for item in dns} == {"TXT", "MX", "CNAME"}
