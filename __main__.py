"""선택한 Pulumi 스택에 맞는 인프라 생성을 시작"""

import pulumi

from mate_infra.context import DeploymentContext
from mate_infra.stacks.environment import create_environment_infra
from mate_infra.stacks.shared import create_shared_infra


stack_name = pulumi.get_stack()
aws_config = pulumi.Config("aws")

try:
    context = DeploymentContext.create(
        stack=stack_name,
        region=aws_config.require("region"),
    )
except ValueError as e:
    raise pulumi.RunError(str(e)) from e

if context.stack == "shared":
    create_shared_infra(context)
else:
    create_environment_infra(context)
