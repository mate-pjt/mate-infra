"""Pulumi Mock으로 환경별 백엔드 Parameter Store 구성을 검증"""

from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pulumi
import yaml

from mate_infra.components.backend_parameters import BackendParameters
from mate_infra.config import BackendParameterConfig, BackendParametersConfig
from mate_infra.context import DeploymentContext


@pulumi.runtime.test
def _deploy_backend_parameters() -> None:
    """테스트용 Pulumi 런타임에서 일반값과 암호화 값을 생성"""
    context = DeploymentContext.create(
        stack="test",
        region="ap-northeast-2",
    )
    config = BackendParametersConfig(
        parameters=(
            BackendParameterConfig(
                name="spring.datasource.url",
                value="jdbc:postgresql://database:5432/mate_test",
                secret=False,
            ),
            BackendParameterConfig(
                name="spring.datasource.password",
                value=pulumi.Output.secret("test-password"),
                secret=True,
                version=1,
            ),
        )
    )

    BackendParameters(
        "mate-test-backend-parameters",
        context=context,
        config=config,
    )


def _resource_named(
    resources: list[pulumi.runtime.MockResourceArgs],
    name: str,
) -> pulumi.runtime.MockResourceArgs:
    """논리 이름이 일치하는 SSM 파라미터를 반환"""
    return next(
        resource
        for resource in resources
        if resource.typ == "aws:ssm/parameter:Parameter" and resource.name == name
    )


def test_backend_parameters_use_spring_names_and_safe_types(
    pulumi_mocks,
) -> None:
    """일반값은 String, 비밀값은 write-only SecureString으로 생성"""
    _deploy_backend_parameters()

    datasource_url = _resource_named(
        pulumi_mocks.resources,
        "mate-test-backend-parameters-spring-datasource-url",
    )
    assert datasource_url.inputs["name"] == ("/mate/test/backend/spring.datasource.url")
    assert datasource_url.inputs["type"] == "String"
    assert datasource_url.inputs["tier"] == "Standard"
    assert datasource_url.inputs["value"]["value"] == ("jdbc:postgresql://database:5432/mate_test")
    assert datasource_url.inputs["tags"]["Environment"] == "test"

    password = _resource_named(
        pulumi_mocks.resources,
        "mate-test-backend-parameters-spring-datasource-password",
    )
    assert password.inputs["name"] == ("/mate/test/backend/spring.datasource.password")
    assert password.inputs["type"] == "SecureString"
    assert password.inputs["valueWoVersion"] == 1
    assert "value" not in password.inputs


@pulumi.runtime.test
def _deploy_prod_parameters(config: BackendParametersConfig) -> None:
    BackendParameters(
        "mate-prod-backend-parameters",
        context=DeploymentContext.create(stack="prod", region="ap-northeast-2"),
        config=config,
    )


def test_prod_database_config_publishes_app_only_with_verified_tls(pulumi_mocks, monkeypatch):
    """실제 운영 스택 설정을 읽되, 비밀값과 AWS 호출은 mock으로 검증한다."""
    values = yaml.safe_load((Path(__file__).resolve().parents[1] / "Pulumi.prod.yaml").read_text())[
        "config"
    ]
    source = Mock()
    source.get_object.side_effect = lambda name: values.get(f"backend:{name}")

    def fake_secret(name):
        assert name in values["backend:secretParameterVersions"]
        return pulumi.Output.secret("fake-test-value-not-a-real-credential")

    source.require_secret.side_effect = fake_secret
    with monkeypatch.context() as patch:
        patch.setattr(pulumi, "Config", lambda namespace: source)
        config = BackendParametersConfig.from_pulumi()
    _deploy_prod_parameters(config)

    parameters = {
        resource.inputs["name"]: resource.inputs
        for resource in pulumi_mocks.resources
        if resource.typ == "aws:ssm/parameter:Parameter"
    }
    prefix = "/mate/prod/backend/"
    username = parameters[prefix + "spring.datasource.username"]
    assert username["type"] == "String"
    assert username["value"]["value"] == "mate_prod_app"
    url = parameters[prefix + "spring.datasource.url"]["value"]["value"]
    parsed = urlsplit(url.removeprefix("jdbc:"))
    assert parsed.scheme == "postgresql" and parsed.path == "/mate_prod"
    assert parsed.hostname == ("mate-shared-postgres.cpuwu4ck845d.ap-northeast-2.rds.amazonaws.com")
    assert parsed.port == 5432 and parsed.username is None and parsed.password is None
    assert parse_qs(parsed.query) == {
        "sslmode": ["verify-full"],
        "sslrootcert": ["/run/rds-ca-bundle.pem"],
    }
    password = parameters[prefix + "spring.datasource.password"]
    assert password["type"] == "SecureString" and password["tier"] == "Standard"
    assert password["valueWoVersion"] >= 1
    assert "value" not in password and "insecureValue" not in password
    assert not any("migrator" in name.lower() or "master" in name.lower() for name in parameters)
    assert all(
        "migrator" not in call.args[0].lower() for call in source.require_secret.call_args_list
    )
