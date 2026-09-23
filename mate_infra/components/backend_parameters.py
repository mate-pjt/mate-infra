import pulumi
import pulumi_aws as aws

from mate_infra.config.backend_parameters import BackendParametersConfig
from mate_infra.context import DeploymentContext


class BackendParameters(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: BackendParametersConfig,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            "mate:components:BackendParameters",
            name,
            None,
            opts,
        )

        if context.stack not in {"test", "prod"}:
            raise ValueError("백엔드 설정은 test 또는 prod 환경에만 생성합니다.")

        path_prefix = f"/mate/{context.stack}/backend"
        parameter_names: dict[str, pulumi.Output[str]] = {}

        for parameter_config in sorted(
            config.parameters,
            key=lambda parameter: parameter.name,
        ):
            logical_suffix = parameter_config.name.replace(".", "-")
            parameter_path = f"{path_prefix}/{parameter_config.name}"

            parameter_args = {
                "name": parameter_path,
                "description": (f"Mate {context.stack} backend setting: {parameter_config.name}"),
                "tier": "Standard",
                "type": ("SecureString" if parameter_config.secret else "String"),
                "tags": context.resource_tags(f"backend-{logical_suffix}"),
            }

            if parameter_config.secret:
                parameter_args["value_wo"] = parameter_config.value
                parameter_args["value_wo_version"] = parameter_config.version
            else:
                parameter_args["value"] = parameter_config.value

            parameter = aws.ssm.Parameter(
                f"{name}-{logical_suffix}",
                **parameter_args,
                opts=pulumi.ResourceOptions(parent=self),
            )

            parameter_names[parameter_config.name] = parameter.name

        self.path_prefix = pulumi.Output.from_input(path_prefix)
        self.parameter_names = parameter_names

        self.register_outputs(
            {
                "pathPrefix": self.path_prefix,
                "parameterNames": self.parameter_names,
            }
        )
