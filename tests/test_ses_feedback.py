"""SES 운영 알림의 opt-in, 게시 권한, 구독 및 원본 헤더 비노출 계약."""

import json

import pulumi
import pytest

from mate_infra.components.email import Email
from mate_infra.config.email import EmailConfig
from mate_infra.context import DeploymentContext


@pytest.mark.parametrize(
    "value",
    [
        "",
        "Team@example.com",
        "*@example.com",
        "a@example.com,b@example.com",
        "a@example.com\n",
        "https://example.com",
        "a@localhost",
        "a@-example.com",
        1,
    ],
)
def test_invalid_feedback_email_fails(value):
    with pytest.raises(ValueError, match="feedbackEmail"):
        EmailConfig("example.com", feedback_email=value)


def test_feedback_email_config_load(monkeypatch):
    monkeypatch.setattr(pulumi.Config, "require", lambda self, key: "example.com")
    monkeypatch.setattr(pulumi.Config, "get", lambda self, key: "ops+ses@example.com")
    assert EmailConfig.from_pulumi().feedback_email == "ops+ses@example.com"


@pytest.mark.parametrize("stack", ["shared", "test"])
def test_feedback_outside_prod_fails_before_resources(stack, pulumi_mocks):
    with pytest.raises(ValueError, match="prod"):
        Email(
            "wrong-stack-email",
            context=DeploymentContext(stack=stack, region="ap-northeast-2"),
            config=EmailConfig("example.com", feedback_email="ops@example.com"),
        )
    assert pulumi_mocks.resources == []


@pulumi.runtime.test
def deploy_email(feedback_email):
    email = Email(
        "feedback-email",
        context=DeploymentContext(stack="prod", region="ap-northeast-2"),
        config=EmailConfig("example.com", feedback_email=feedback_email),
    )
    return email.identity_arn


def test_feedback_is_opt_in(pulumi_mocks):
    deploy_email(None)
    assert not any(
        r.typ.startswith("aws:sns/") or r.typ.startswith("aws:ses/identityNotificationTopic:")
        for r in pulumi_mocks.resources
    )


def test_feedback_has_exact_ses_publisher_and_only_bounce_complaint(pulumi_mocks):
    deploy_email("ops@example.com")
    resources = pulumi_mocks.resources
    topic = next(r for r in resources if r.typ == "aws:sns/topic:Topic")
    assert topic.inputs["name"] == "mate-prod-ses-feedback"
    policy = next(r for r in resources if r.typ == "aws:sns/topicPolicy:TopicPolicy")
    topic_arn = "arn:aws:sns:ap-northeast-2:123456789012:mate-prod-ses-feedback"
    assert json.loads(policy.inputs["policy"]) == {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "AllowExactSesIdentity",
                "Effect": "Allow",
                "Principal": {"Service": "ses.amazonaws.com"},
                "Action": "sns:Publish",
                "Resource": topic_arn,
                "Condition": {
                    "StringEquals": {
                        "AWS:SourceAccount": "123456789012",
                        "AWS:SourceArn": "arn:aws:ses:ap-northeast-2:123456789012:identity/example.com",
                    }
                },
            }
        ],
    }
    subscriptions = [r for r in resources if r.typ == "aws:sns/topicSubscription:TopicSubscription"]
    assert len(subscriptions) == 1
    assert subscriptions[0].inputs["endpoint"] == "ops@example.com"
    assert subscriptions[0].inputs["protocol"] == "email"
    assert subscriptions[0].inputs["endpointAutoConfirms"] is False
    assert subscriptions[0].inputs["topic"] == topic_arn
    notifications = [
        r
        for r in resources
        if r.typ == "aws:ses/identityNotificationTopic:IdentityNotificationTopic"
    ]
    assert {r.inputs["notificationType"] for r in notifications} == {"Bounce", "Complaint"}
    assert len(notifications) == 2
    for notification in notifications:
        assert notification.inputs["identity"] == "example.com"
        assert notification.inputs["topicArn"] == topic_arn
        assert notification.inputs["includeOriginalHeaders"] is False
    assert not any(
        r.typ == "aws:ses/identityFeedbackForwarding:IdentityFeedbackForwarding" for r in resources
    )
