"""Mailpit 공개 경로의 인증 우회, SMTP 노출, 기존 API 변경을 막는 계약."""

from dataclasses import replace
from types import SimpleNamespace

import pulumi
import pulumi_cloudflare as cloudflare
import pytest

from mate_infra.components.edge import Edge, tunnel_ingress
from mate_infra.config.edge import EdgeConfig, MailpitAccessConfig
from mate_infra.context import DeploymentContext

OTP_ID = "11111111-2222-4333-8444-555555555555"


def access_config(**kwargs):
    return MailpitAccessConfig(
        **dict(
            {
                "team_name": "mate-test-team",
                "identity_provider_id": OTP_ID,
                "allowed_emails": ("team@example.com",),
            },
            **kwargs,
        )
    )


def edge_config(**kwargs):
    return EdgeConfig(account_id="a" * 32, zone_id="b" * 32, domain="example.com", **kwargs)


@pytest.mark.parametrize(
    "emails",
    [
        (),
        [],
        "team@example.com",
        ("*",),
        ("*@example.com",),
        ("gmail.com",),
        ("Team@example.com",),
        ("team@example.com ",),
        ("team@example.com\n",),
        ("team@example.com", "team@example.com"),
        (None,),
        (True,),
    ],
)
def test_email_allowlist_rejects_empty_broad_malformed_and_duplicate_inputs(emails):
    with pytest.raises(ValueError):
        access_config(allowed_emails=emails)


@pytest.mark.parametrize("team", ["", None, "https://mate", "mate.cloudflareaccess.com", "*"])
def test_team_must_be_bare_access_slug(team):
    with pytest.raises(ValueError):
        access_config(team_name=team)


@pytest.mark.parametrize("idp", ["", None, "all", "google", "not-a-uuid"])
def test_explicit_identity_provider_uuid_required(idp):
    with pytest.raises(ValueError):
        access_config(identity_provider_id=idp)


@pytest.mark.parametrize("duration", ["", "0", "forever", "720h", None, True])
def test_session_duration_is_bounded(duration):
    with pytest.raises(ValueError):
        access_config(session_duration=duration)


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        True,
        {},
        {"teamName": "mate"},
        {"teamName": "mate", "identityProviderId": OTP_ID, "allowedEmails": "team@example.com"},
        {"teamName": "mate", "identityProviderId": OTP_ID, "allowedEmails": [], "bypass": True},
    ],
)
def test_mapping_rejects_incomplete_or_unknown_settings(value):
    with pytest.raises(ValueError):
        MailpitAccessConfig.from_mapping(value)


def test_mapping_parses_complete_config():
    assert MailpitAccessConfig.from_mapping(
        {
            "teamName": "mate-test-team",
            "identityProviderId": OTP_ID,
            "allowedEmails": ["team@example.com"],
            "sessionDuration": "8h",
        }
    ) == access_config(session_duration="8h")


def test_non_otp_identity_provider_is_rejected_before_custom_resources(monkeypatch, pulumi_mocks):
    monkeypatch.setattr(
        cloudflare,
        "get_zero_trust_access_identity_provider",
        lambda **kwargs: SimpleNamespace(type="google"),
    )
    with pytest.raises(ValueError, match="One-time PIN"):
        Edge(
            "invalid-idp-edge",
            context=DeploymentContext(stack="shared", region="ap-northeast-2"),
            config=edge_config(mailpit_access=access_config()),
        )
    assert not any(r.custom for r in pulumi_mocks.resources)


@pytest.mark.parametrize("aud", [None, "", " "])
def test_mailpit_cannot_be_published_without_access_audience(aud):
    with pytest.raises(ValueError):
        tunnel_ingress(edge_config(mailpit_access=access_config()), mailpit_aud=aud)


def test_existing_api_routes_preserved_and_access_only_on_mailpit():
    before = edge_config(publish_prod_api=True, publish_test_api=True)
    config = replace(before, mailpit_access=access_config())
    rules = tunnel_ingress(config, mailpit_aud="test-audience")
    assert rules[:2] == tunnel_ingress(before)[:2]
    assert rules[-1] == {"service": "http_status:404"}
    assert rules[2] == {
        "hostname": "mailpit.example.com",
        "service": "http://127.0.0.1:8025",
        "origin_request": {
            "access": {
                "required": True,
                "team_name": "mate-test-team",
                "aud_tags": ["test-audience"],
            }
        },
    }
    assert all(":1025" not in rule["service"] for rule in rules)


@pulumi.runtime.test
def deploy_mailpit_edge(**kwargs):
    edge = Edge(
        "mailpit-edge",
        context=DeploymentContext(stack="shared", region="ap-northeast-2"),
        config=edge_config(publish_test_api=True, mailpit_access=access_config(), **kwargs),
    )
    assert edge.mailpit_url == "https://mailpit.example.com"
    return edge.tunnel_id


def test_api_proxy_only_changes_api_dns(pulumi_mocks):
    deploy_mailpit_edge(publish_prod_api=True, api_proxy_ipv4="192.0.2.1")
    resources = {r.name: r.inputs for r in pulumi_mocks.resources}
    for label in ("api", "api-test"):
        record = resources[f"mailpit-edge-{label}"]
        assert record["name"] == f"{label}.example.com"
        assert record["type"] == "A"
        assert record["content"] == "192.0.2.1"
        assert record["proxied"] is False
        assert record["ttl"] == 60

    mailpit = resources["mailpit-edge-mailpit"]
    assert mailpit["type"] == "CNAME"
    assert mailpit["proxied"] is True
    assert mailpit["content"] == "mailpit-edge-tunnel-id.cfargotunnel.com"
    rules = resources["mailpit-edge-tunnel-config"]["config"]["ingresses"]
    assert (
        rules[:2] == tunnel_ingress(edge_config(publish_prod_api=True, publish_test_api=True))[:2]
    )


def test_access_resources_and_tunnel_inputs(pulumi_mocks):
    deploy_mailpit_edge()
    resources = pulumi_mocks.resources
    policy = next(r for r in resources if r.name == "mailpit-edge-mailpit-policy")
    assert policy.inputs["decision"] == "allow"
    assert policy.inputs["sessionDuration"] == "24h"
    assert policy.inputs["includes"] == [{"email": {"email": "team@example.com"}}]
    assert policy.inputs["requires"] == [{"loginMethod": {"id": OTP_ID}}]
    assert not policy.inputs.get("excludes")

    app = next(r for r in resources if r.name == "mailpit-edge-mailpit-access")
    assert app.inputs["domain"] == "mailpit.example.com"
    assert app.inputs["destinations"] == [{"type": "public", "uri": "mailpit.example.com"}]
    assert app.inputs["type"] == "self_hosted"
    assert app.inputs["allowedIdps"] == [OTP_ID]
    assert app.inputs["allowAuthenticateViaWarp"] is False
    assert app.inputs["autoRedirectToIdentity"] is True
    assert app.inputs["sessionDuration"] == policy.inputs["sessionDuration"]
    assert app.inputs["policies"] == [{"id": "mailpit-edge-mailpit-policy-id", "precedence": 1}]

    tunnel = next(r for r in resources if r.name == "mailpit-edge-tunnel-config")
    rules = tunnel.inputs["config"]["ingresses"]
    assert len(rules) == 3
    assert rules[0] == {"hostname": "api-test.example.com", "service": "http://127.0.0.1:18081"}
    assert rules[1]["originRequest"]["access"] == {
        "required": True,
        "teamName": "mate-test-team",
        "audTags": ["mailpit-mock-audience"],
    }
    assert rules[-1] == {"service": "http_status:404"}
    assert "originRequest" not in tunnel.inputs["config"]
    dns = next(r for r in resources if r.name == "mailpit-edge-mailpit")
    assert dns.inputs["type"] == "CNAME"
    assert dns.inputs["name"] == "mailpit.example.com"
    assert dns.inputs["proxied"] is True
    assert dns.inputs["content"] == "mailpit-edge-tunnel-id.cfargotunnel.com"


@pulumi.runtime.test
def deploy_edge_without_mailpit():
    edge = Edge(
        "no-mailpit-edge",
        context=DeploymentContext(stack="shared", region="ap-northeast-2"),
        config=edge_config(publish_test_api=True),
    )
    assert edge.mailpit_url is None
    return edge.tunnel_id


def test_access_is_opt_in_and_does_not_affect_existing_stacks(pulumi_mocks):
    deploy_edge_without_mailpit()
    assert not any("zeroTrustAccess" in r.typ for r in pulumi_mocks.resources)
    assert not any(r.name == "no-mailpit-edge-mailpit" for r in pulumi_mocks.resources)
