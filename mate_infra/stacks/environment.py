"""test와 prod에 각각 필요한 AWS 인프라를 정의"""

import pulumi

from mate_infra.components.backend_parameters import BackendParameters
from mate_infra.components.document_storage import DocumentStorage
from mate_infra.components.identity import RuntimeIdentity
from mate_infra.config import BackendParametersConfig
from mate_infra.config.identity import RuntimeConfig
from mate_infra.context import DeploymentContext


def create_environment_infra(context: DeploymentContext) -> None:
    """현재 환경 스택이 소유하는 백엔드 설정을 생성"""
    parameters_config = BackendParametersConfig.from_pulumi()
    runtime_config = RuntimeConfig.from_pulumi()
    origins = (
        pulumi.Config("storage").require_object("documentAllowedOrigins")
        if context.stack == "test"
        else None
    )
    backend_parameters = BackendParameters(
        context.resource_name("backend-parameters"),
        context=context,
        config=parameters_config,
    )

    documents = None
    if context.stack == "test":
        documents = DocumentStorage(
            context.resource_name("documents"),
            context=context,
            origins=origins,
        )
        pulumi.export("documentBucketName", documents.bucket_name)
        pulumi.export("documentBucketArn", documents.bucket_arn)
    if runtime_config:
        shared = pulumi.StackReference(runtime_config.shared_stack)
        runtime = RuntimeIdentity(
            context.resource_name("runtime"),
            context=context,
            config=runtime_config,
            anchor_arn=shared.require_output("trustAnchorArn"),
            archive_arn=None if documents else shared.require_output("archiveBucketArn"),
            document_arn=documents.bucket_arn if documents else None,
            ses_identity_arn=shared.require_output("sesIdentityArn")
            if runtime_config.sender_address
            else None,
        )
        pulumi.export("runtimeRoleArn", runtime.role_arn)
        pulumi.export("runtimeProfileArn", runtime.profile_arn)
        pulumi.export("runtimeCertificateCommonName", runtime.common_name)
        pulumi.export("runtimeTrustAnchorArn", shared.require_output("trustAnchorArn"))
    pulumi.export("runtimeIdentityConfigured", runtime_config is not None)
    pulumi.export("backendParameterCount", len(backend_parameters.parameter_names))

    pulumi.export("backendParameterPath", backend_parameters.path_prefix)
    pulumi.export(
        "backendParameterNames",
        backend_parameters.parameter_names,
    )
