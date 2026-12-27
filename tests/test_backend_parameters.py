"""Pulumi Mock으로 환경별 백엔드 Parameter Store 구성을 검증"""

from urllib.parse import parse_qs, urlsplit

import pulumi
import pytest

from mate_infra.components.backend_parameters import BackendParameters
from mate_infra.config.backend_parameters import BackendParameterConfig, BackendParametersConfig
from mate_infra.context import DeploymentContext


@pulumi.runtime.test
def _deploy_backend_parameters() -> None:
    """테스트용 Pulumi 런타임에서 일반값과 암호화 값을 생성"""
    context = DeploymentContext(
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
        context=DeploymentContext(stack="prod", region="ap-northeast-2"),
        config=config,
    )


def test_prod_database_config_publishes_app_only_with_verified_tls(pulumi_mocks, monkeypatch):
    """새 진입점에서 생성한 DB URL과 일반 앱 사용자만 전달되는지 확인한다."""
    from stack_settings import run_stack

    run_stack(monkeypatch, "prod")
    parameters = {
        resource.inputs["name"]: resource.inputs
        for resource in pulumi_mocks.resources
        if resource.typ == "aws:ssm/parameter:Parameter"
    }
    prefix = "/mate/prod/backend/"

    def plain(name):
        value = parameters[prefix + name]["value"]
        return value["value"] if isinstance(value, dict) else value

    assert plain("spring.datasource.username") == "mate_prod_app"
    parsed = urlsplit(plain("spring.datasource.url").removeprefix("jdbc:"))
    assert parsed.scheme == "postgresql" and parsed.path == "/mate_prod"
    # 운영 백엔드는 같은 서버의 DB를 쓴다. RDS 주소가 다시 들어오면 옛 자료로 돌아간다.
    assert (parsed.hostname, parsed.port) == ("localhost", 25432)
    assert parsed.username is None and parsed.password is None
    assert parse_qs(parsed.query) == {
        "sslmode": ["verify-full"],
        "sslrootcert": ["/run/rds-ca-bundle.pem"],
    }
    password = parameters[prefix + "spring.datasource.password"]
    assert password["type"] == "SecureString" and password["tier"] == "Standard"
    assert password["valueWoVersion"] == 1
    assert "value" not in password and "insecureValue" not in password
    assert not any("migrator" in name.lower() or "master" in name.lower() for name in parameters)


def test_airflow_config_reuses_plain_and_versioned_write_only_secret(pulumi_mocks, monkeypatch):
    """실제 stack/비밀을 읽지 않고 세 Airflow 키를 기존 설정 로더부터 검증한다."""
    plain = {
        "mate.api.airflow.base-url": "http://127.0.0.1:18082",
        "mate.api.airflow.username": "fixture-backend-dispatch",
    }
    password_name = "mate.api.airflow.password"
    requested_secrets = []

    class SyntheticConfig:
        def __init__(self, namespace):
            assert namespace == "backend"

        def get_object(self, name):
            return {"plainParameters": plain, "secretParameterVersions": {password_name: 3}}[name]

        def require_secret(self, name):
            requested_secrets.append(name)
            return pulumi.Output.secret("fixture-password-never-a-real-secret")

    monkeypatch.setattr(pulumi, "Config", SyntheticConfig)
    config = BackendParametersConfig.from_pulumi()
    _deploy_prod_parameters(config)
    parameters = {
        resource.inputs["name"]: resource.inputs
        for resource in pulumi_mocks.resources
        if resource.typ == "aws:ssm/parameter:Parameter"
    }
    prefix = "/mate/prod/backend/"
    assert set(parameters) == {prefix + name for name in (*plain, password_name)}
    for name, expected in plain.items():
        parameter = parameters[prefix + name]
        assert parameter["type"] == "String"
        value = parameter["value"]
        assert (value["value"] if isinstance(value, dict) else value) == expected
        assert "valueWo" not in parameter and "valueWoVersion" not in parameter
    password = parameters[prefix + password_name]
    assert requested_secrets == [password_name]
    assert password["type"] == "SecureString" and password["valueWoVersion"] == 3
    assert "value" not in password and "insecureValue" not in password
    assert pulumi.runtime.rpc.is_rpc_secret(password["valueWo"])
    assert all("jwt" not in name and "auth-token" not in name for name in parameters)


@pytest.mark.parametrize("secret,version", [(False, None), (True, None), (True, 0), (True, True)])
def test_airflow_password_cannot_be_plain_or_unversioned(secret, version):
    with pytest.raises(ValueError):
        BackendParameterConfig(
            name="mate.api.airflow.password",
            value=pulumi.Output.secret("fixture-only") if secret else "fixture-only",
            secret=secret,
            version=version,
        )
