"""실제 설정이나 자격증명 없이 미설정 stack의 리소스 생성 경계를 검증한다."""

import pulumi
import pulumi.config
import pytest

from mate_infra.context import DeploymentContext
from mate_infra.stacks.environment import create_environment_infra
from mate_infra.stacks.shared import create_shared_infra


@pytest.fixture
def region_only_config(monkeypatch):
    # Config의 실제 파싱/필수값 검증을 사용하되 프로세스 환경과 실제 stack은 읽지 않는다.
    values = {"aws:region": "ap-northeast-2"}
    monkeypatch.setattr(pulumi.config, "get_config", values.get)


@pulumi.runtime.test
def deploy_missing_config(stack, missing_key):
    context = DeploymentContext.create(stack=stack, region=pulumi.Config("aws").require("region"))
    create = create_shared_infra if stack == "shared" else create_environment_infra
    with pytest.raises(pulumi.ConfigMissingError, match=missing_key):
        create(context)


@pytest.mark.parametrize(
    ("stack", "missing_key"),
    [("shared", "network:vpcCidr"), ("test", "storage:documentAllowedOrigins")],
)
def test_missing_required_config_registers_no_resources(
    pulumi_mocks, region_only_config, stack, missing_key
):
    deploy_missing_config(stack, missing_key)
    assert pulumi_mocks.resources == []


@pulumi.runtime.test
def deploy_empty_prod():
    create_environment_infra(
        DeploymentContext.create(stack="prod", region=pulumi.Config("aws").require("region"))
    )


def test_unconfigured_prod_registers_no_aws_resources(pulumi_mocks, region_only_config):
    deploy_empty_prod()
    assert not any(resource.typ.startswith("aws:") for resource in pulumi_mocks.resources)
    assert not any(resource.custom for resource in pulumi_mocks.resources)
