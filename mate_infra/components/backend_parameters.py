"""환경별 백엔드 설정을 AWS Parameter Store에 생성"""

import pulumi
import pulumi_aws as aws

from mate_infra.config import BackendParametersConfig
from mate_infra.context import DeploymentContext


class BackendParameters(pulumi.ComponentResource):
    """Spring 설정을 백엔드 전용 환경 경로 아래에 저장"""

    path_prefix: pulumi.Output[str]
    parameter_names: dict[str, pulumi.Output[str]]
    parameter_arns: dict[str, pulumi.Output[str]]

    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: BackendParametersConfig,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        """`/mate/{환경}/backend` 아래에 Standard 파라미터를 생성"""
        super().__init__(
            "mate:components:BackendParameters",
            name,
            None,
            opts,
        )

        child_options = pulumi.ResourceOptions(parent=self)
        path_prefix = f"/mate/{context.stack}/backend"
        parameter_names: dict[str, pulumi.Output[str]] = {}
        parameter_arns: dict[str, pulumi.Output[str]] = {}

        for parameter_config in sorted(
            config.parameters,
            key=lambda parameter: parameter.name,
        ):
            logical_suffix = parameter_config.name.replace(".", "-")
            parameter_path = f"{path_prefix}/{parameter_config.name}"
            parameter_args: dict[str, object] = {
                "name": parameter_path,
                "description": (f"Mate {context.stack} backend setting: {parameter_config.name}"),
                "tier": "Standard",
                "type": ("SecureString" if parameter_config.secret else "String"),
                "tags": context.resource_tags(f"backend-{logical_suffix}"),
            }

            if parameter_config.secret:
                parameter_args.update(
                    {
                        "value_wo": parameter_config.value,
                        "value_wo_version": parameter_config.version,
                    }
                )
            else:
                parameter_args["value"] = parameter_config.value

            parameter = aws.ssm.Parameter(
                f"{name}-{logical_suffix}",
                **parameter_args,
                opts=child_options,
            )
            parameter_names[parameter_config.name] = parameter.name
            parameter_arns[parameter_config.name] = parameter.arn

        self.path_prefix = pulumi.Output.from_input(path_prefix)
        self.parameter_names = parameter_names
        self.parameter_arns = parameter_arns

        self.register_outputs(
            {
                "pathPrefix": self.path_prefix,
                "parameterNames": self.parameter_names,
                "parameterArns": self.parameter_arns,
            }
        )
