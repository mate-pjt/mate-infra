"""test와 prod가 함께 사용하는 aws 인프라를 정의"""

from mate_infra.context import DeploymentContext


def create_shared_infra(context: DeploymentContext) -> None:
    """shared 스택이 소유하는 리소스를 생성"""