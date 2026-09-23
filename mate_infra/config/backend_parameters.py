import re
from dataclasses import dataclass

import pulumi

_PROPERTY_NAME = re.compile(r"^[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*$")
_SENSITIVE_WORDS = {"credential", "credentials", "password", "secret", "token"}


def _is_sensitive_property(name: str) -> bool:
    words = set(re.split(r"[.-]", name))
    leaf = name.rsplit(".", maxsplit=1)[-1]
    return bool(words & _SENSITIVE_WORDS) or leaf == "key" or leaf.endswith("-key")


@dataclass(frozen=True)
class BackendParameterConfig:
    name: str
    value: pulumi.Input[str]
    secret: bool
    version: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or _PROPERTY_NAME.fullmatch(self.name) is None:
            raise ValueError("설정 이름은 소문자·숫자·점·하이픈으로 구성해야 합니다.")

        if not self.secret and _is_sensitive_property(self.name):
            raise ValueError(f"비밀 설정 '{self.name}'은 일반값으로 저장할 수 없습니다.")

        if self.secret:
            if type(self.version) is not int or self.version < 1:
                raise ValueError("비밀 설정에는 1 이상의 변경 번호가 필요합니다.")
        else:
            # YAML 일반값은 from_pulumi에서 문자열로 제한한다.
            # 리소스에서 생성한 일반값은 아직 확정되지 않은 Output일 수 있다.
            if not isinstance(self.value, pulumi.Output) and (
                not isinstance(self.value, str) or not self.value
            ):
                raise ValueError("일반 설정값은 문자열 또는 리소스 출력이어야 합니다.")

            if self.version is not None:
                raise ValueError("일반 설정에는 변경 번호를 지정하지 않습니다.")


@dataclass(frozen=True)
class BackendParametersConfig:
    parameters: tuple[BackendParameterConfig, ...]

    def __post_init__(self) -> None:
        names = [parameter.name for parameter in self.parameters]

        if len(names) != len(set(names)):
            raise ValueError("같은 설정을 일반값과 비밀값에 중복 지정할 수 없습니다.")

        logical_names = [name.replace(".", "-") for name in names]
        if len(logical_names) != len(set(logical_names)):
            raise ValueError("점과 하이픈 변환 후 설정 리소스 이름이 중복됩니다.")

    def with_generated(self, values: dict[str, pulumi.Input[str]]) -> "BackendParametersConfig":
        """리소스 출력으로 결정되는 설정을 추가하며 YAML과 중복되면 중단한다."""
        generated = tuple(
            BackendParameterConfig(name=name, value=value, secret=False)
            for name, value in values.items()
        )
        return BackendParametersConfig(parameters=self.parameters + generated)

    @classmethod
    def from_pulumi(cls) -> "BackendParametersConfig":
        config = pulumi.Config("backend")

        plain_values = config.get_object("plainParameters")
        if plain_values is None:
            plain_values = {}

        if not isinstance(plain_values, dict):
            raise ValueError("backend:plainParameters는 이름과 값의 매핑이어야 합니다.")

        parameters: list[BackendParameterConfig] = []

        for name, value in plain_values.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError("일반 설정의 이름과 값은 문자열이어야 합니다.")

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

        if not isinstance(secret_versions, dict):
            raise ValueError(
                "backend:secretParameterVersions는 이름과 변경 번호의 매핑이어야 합니다."
            )

        for name, version in secret_versions.items():
            if (
                not isinstance(name, str)
                or not name.strip()
                or type(version) is not int
                or version < 1
            ):
                raise ValueError("비밀 설정에는 이름과 1 이상의 정수 변경 번호가 필요합니다.")

            parameters.append(
                BackendParameterConfig(
                    name=name,
                    value=config.require_secret(name),
                    secret=True,
                    version=version,
                )
            )

        return cls(parameters=tuple(parameters))
