"""test와 prod에 각각 필요한 AWS 인프라를 정의"""

from mate_infra.context import DeploymentContext


def create_environment_infra(context: DeploymentContext) -> None:
    """현재 환경 스택이 소유하는 리소스를 생성"""