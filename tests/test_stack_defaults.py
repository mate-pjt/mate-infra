"""진입점의 stack·적용 승인·필수값 경계를 외부 호출 없이 검증한다."""

import pulumi
import pytest
from stack_settings import run_stack, settings


@pytest.mark.parametrize(
    ("stack", "missing_key"),
    [
        ("shared", "network:availabilityZones"),
        ("test", "storage:documentAllowedOrigins"),
        ("prod", "database:databaseName"),
    ],
)
def test_missing_required_config_registers_no_resources(
    pulumi_mocks, monkeypatch, stack, missing_key
):
    with pytest.raises(pulumi.ConfigMissingError, match=missing_key):
        run_stack(monkeypatch, stack, {"aws:region": "ap-northeast-2"})
    assert not any(item.custom for item in pulumi_mocks.resources)


@pytest.mark.parametrize("stack", ["shared", "prod"])
@pytest.mark.parametrize("approved", [None, "wrong-stack"])
def test_apply_requires_matching_approval(pulumi_mocks, monkeypatch, stack, approved):
    with pytest.raises(pulumi.RunError):
        run_stack(monkeypatch, stack, preview=False, approved=approved)
    assert not any(item.custom for item in pulumi_mocks.resources)


def test_unsupported_stack_is_rejected(pulumi_mocks, monkeypatch):
    with pytest.raises(pulumi.RunError):
        run_stack(monkeypatch, "development")
    assert not any(item.custom for item in pulumi_mocks.resources)


@pytest.mark.parametrize("stack", ["test", "prod"])
def test_environment_resources_follow_stack_ownership(pulumi_mocks, monkeypatch, stack):
    run_stack(monkeypatch, stack)
    types = [item.typ for item in pulumi_mocks.resources]
    assert "aws:s3/bucket:Bucket" in types
    assert "aws:rolesanywhere/profile:Profile" in types
    assert ("aws:rds/instance:Instance" in types) is (stack == "prod")
    assert ("aws-native:ses:EmailIdentity" in types) is (stack == "prod")
    assert not any(item.startswith("cloudflare:index/zeroTrustTunnel") for item in types)


@pytest.mark.parametrize("origins", [[], [123], ["*"], ["http://localhost:3000/path"]])
def test_entrypoint_rejects_invalid_document_origins(pulumi_mocks, monkeypatch, origins):
    import json

    values = settings()
    values["storage:documentAllowedOrigins"] = json.dumps(origins)
    with pytest.raises((pulumi.RunError, ValueError)):
        run_stack(monkeypatch, "test", values)
    assert not any(item.custom for item in pulumi_mocks.resources)
