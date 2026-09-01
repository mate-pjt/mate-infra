"""공통 배포 정보와 리소스 이름 및 태그 규칙을 관리"""

from dataclasses import dataclass


PROJECT_NAME = "mate"
SUPPORTED_STACKS = frozenset({"shared", "test", "prod"})


@dataclass(frozen=True)
class DeploymentContext:
    """하나의 Pulumi 스택에서 공통으로 사용하는 값을 보관"""

    stack: str
    region: str

    @classmethod
    def create(cls, *, stack: str, region: str) -> DeploymentContext:
        """허용된 스택인지 확인하고 배포 정보를 생성"""
        if stack not in SUPPORTED_STACKS:
            supported = ", ".join(sorted(SUPPORTED_STACKS))
            raise ValueError(
                f"Unsupported stack '{stack}'. Expected one of: {supported}."
            )
        return cls(stack=stack, region=region)

    def resource_name(self, resource: str) -> str:
        """공통 규칙이 적용된 AWS 리소스 이름을 반환"""
        return f"{PROJECT_NAME}-{self.stack}-{resource}"

    @property
    def tags(self) -> dict[str, str]:
        """공통 규칙이 적용된 AWS 리소스 태그를 반환"""
        return {
            "Project": PROJECT_NAME,
            "ManagedBy": "Pulumi",
            "Environment": self.stack,
        }