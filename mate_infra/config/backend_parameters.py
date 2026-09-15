"""백엔드가 사용하는 Spring Parameter Store 설정을 관리"""

import re
from dataclasses import dataclass

import pulumi

_SPRING_PROPERTY_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*$")
_SENSITIVE_PROPERTY_WORDS = frozenset(
    {
        "credential",
        "credentials",
        "password",
        "secret",
        "token",
    }
)


def _is_sensitive_property(name: str) -> bool:
    """속성 이름만 보아도 비밀값인 설정을 보수적으로 판별"""
    words = set(re.split(r"[.-]", name))
    leaf_name = name.rsplit(".", maxsplit=1)[-1]
    return bool(words & _SENSITIVE_PROPERTY_WORDS) or (
        leaf_name == "key" or leaf_name.endswith("-key")
    )


@dataclass(frozen=True)
class BackendParameterConfig:
    """Parameter Store에 저장할 Spring 설정 하나를 표현"""

    name: str
    value: pulumi.Input[str]
    secret: bool
    version: int | None = None

    def __post_init__(self) -> None:
        """Spring 속성 이름과 평문 및 비밀 여부를 검증"""
        if _SPRING_PROPERTY_NAME_PATTERN.fullmatch(self.name) is None:
            raise ValueError(
                "Backend parameter names must use lowercase Spring property "
                "notation with dots and hyphens."
            )

        if not self.secret and _is_sensitive_property(self.name):
            raise ValueError(f"Sensitive backend parameter '{self.name}' must be secret.")

        if not self.secret and (not isinstance(self.value, str) or not self.value):
            raise ValueError(
                f"Plain backend parameter '{self.name}' must have a non-empty string value."
            )

        if self.secret and (type(self.version) is not int or self.version < 1):
            raise ValueError(
                f"Secret backend parameter '{self.name}' must have a positive version."
            )

        if not self.secret and self.version is not None:
            raise ValueError(
                f"Plain backend parameter '{self.name}' cannot have a write-only version."
            )


@dataclass(frozen=True)
class BackendParametersConfig:
    """한 환경의 백엔드가 사용하는 Spring 설정들을 보관"""

    parameters: tuple[BackendParameterConfig, ...]

    @classmethod
    def from_pulumi(cls) -> BackendParametersConfig:
        """Pulumi 설정에서 일반값과 암호화 값을 분리해 읽음"""
        config = pulumi.Config("backend")
        plain_values = config.get_object("plainParameters")
        if plain_values is None:
            plain_values = {}

        if not isinstance(plain_values, dict):
            raise ValueError("Configuration 'backend:plainParameters' must be a string mapping.")

        parameters: list[BackendParameterConfig] = []
        for name, value in plain_values.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError(
                    "Configuration 'backend:plainParameters' must be a string mapping."
                )
            parameters.append(
                BackendParameterConfig(
                    name=name,
                    value=value,
                    secret=False,
                )
            )

        secret_versions = config.get_object("secretParameterVersions")
        if secret_versions is None:
            secret_versions = {}
        if not isinstance(secret_versions, dict) or not all(
            isinstance(name, str) and name and type(version) is int and version >= 1
            for name, version in secret_versions.items()
        ):
            raise ValueError(
                "Configuration 'backend:secretParameterVersions' must map "
                "parameter names to positive integers."
            )

        for name, version in secret_versions.items():
            parameters.append(
                BackendParameterConfig(
                    name=name,
                    value=config.require_secret(name),
                    secret=True,
                    version=version,
                )
            )

        return cls(parameters=tuple(parameters))

    def __post_init__(self) -> None:
        """같은 이름이 일반값과 암호화 값에 중복되지 않게 검증"""
        names = [parameter.name for parameter in self.parameters]
        if len(names) != len(set(names)):
            raise ValueError("Backend parameter names must be unique.")
        logical_names = [name.replace(".", "-") for name in names]
        if len(logical_names) != len(set(logical_names)):
            raise ValueError(
                "Backend parameter names must not collide after dot-to-hyphen conversion."
            )
