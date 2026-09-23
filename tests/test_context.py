"""배포 정보의 스택 검증과 이름 및 태그 규칙을 검사"""

import pytest

from mate_infra.context import DeploymentContext


@pytest.mark.parametrize("stack", ["shared", "test", "prod"])
def test_supported_stacks_create_context(stack: str) -> None:
    """허용된 스택이면 DeploymentContext 생성"""
    context = DeploymentContext(
        stack=stack,
        region="ap-northeast-2",
    )

    assert context.stack == stack
    assert context.region == "ap-northeast-2"


def test_resource_name_uses_project_and_stack() -> None:
    """리소스 이름은 프로젝트명과 스택명을 포함"""
    context = DeploymentContext(
        stack="shared",
        region="ap-northeast-2",
    )

    assert context.resource_name("vpc") == "mate-shared-vpc"


def test_common_tags_identify_environment() -> None:
    """공통 태그는 프로젝트명과 스택명을 포함"""
    context = DeploymentContext(
        stack="prod",
        region="ap-northeast-2",
    )

    assert context.resource_tags("backend") == {
        "Name": "mate-prod-backend",
        "Project": "mate",
        "ManagedBy": "Pulumi",
        "Environment": "prod",
    }
