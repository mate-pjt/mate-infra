"""인프라 재작성 중 검토하지 않은 shared/prod 적용을 차단한다."""

# 실행 차단은 자원 모듈을 읽기 전에 수행한다.
# ruff: noqa: E402

import os

import pulumi

stack = pulumi.get_stack()
is_preview = pulumi.runtime.is_dry_run()

# 재작성 중 적용은 검토한 스택을 실행 환경에서 명시한 경우에만 허용한다.
approved_apply = os.environ.get("MATE_INFRA_APPROVED_APPLY") == stack
if stack != "test" and not (stack in {"shared", "prod"} and (is_preview or approved_apply)):
    raise pulumi.RunError(
        "shared/prod 적용은 검토 후 MATE_INFRA_APPROVED_APPLY에 스택을 지정해야 합니다."
    )

from mate_infra.components.backend_parameters import BackendParameters
from mate_infra.components.database import Database
from mate_infra.components.database_backup import DatabaseBackup
from mate_infra.components.document_storage import DocumentStorage
from mate_infra.components.edge import Edge, create_dkim_dns, create_mail_from_dns
from mate_infra.components.email import Email, ses_backend_parameters
from mate_infra.components.identity import RuntimeIdentity, WorkloadTrust
from mate_infra.components.network import Network
from mate_infra.components.vpn import WireGuardGateway
from mate_infra.config.backend_parameters import BackendParametersConfig
from mate_infra.config.database import DatabaseConfig
from mate_infra.config.edge import EdgeConfig
from mate_infra.config.email import EmailConfig
from mate_infra.config.identity import IdentityConfig, RuntimeConfig
from mate_infra.config.network import NetworkConfig
from mate_infra.config.vpn import VpnConfig
from mate_infra.context import DeploymentContext

stack_name = pulumi.get_stack()

allowed_stacks = {"shared", "test", "prod"}

if stack_name not in allowed_stacks:
    raise pulumi.RunError(
        f"지원하지 않는 스택입니다: {stack_name}. shared, test, prod 중 선택하세요."
    )

aws_config = pulumi.Config("aws")
region = aws_config.require("region")

context = DeploymentContext(stack=stack_name, region=region)

# test는 SES를 사용하지 않는다. prod 분기에서만 실제 출력으로 채운다.
ses_identity_arn: pulumi.Input[str] | None = None
ses_configuration_set_arn: pulumi.Input[str] | None = None
email_from_address: str | None = None

if context.stack == "shared":
    network_config = NetworkConfig.from_pulumi()
    vpn_config = VpnConfig.from_pulumi()
    identity_config = IdentityConfig.from_pulumi()
    edge_config = EdgeConfig.from_pulumi()

    vpn_config.validate_against_vpc(network_config.vpc_cidr)

    network = Network(
        context.resource_name("network"),
        context=context,
        config=network_config,
    )

    vpn = WireGuardGateway(
        context.resource_name("vpn"),
        context=context,
        config=vpn_config,
        vpc_cidr=network_config.vpc_cidr,
        vpc_id=network.vpc_id,
        public_subnet_id=network.public_subnet_id,
    )

    trust = WorkloadTrust(
        context.resource_name("identity"),
        context=context,
        config=identity_config,
    )

    edge = Edge(
        context.resource_name("edge"),
        context=context,
        config=edge_config,
    )

    pulumi.export("tunnelId", edge.tunnel_id)
    pulumi.export("tunnelToken", edge.tunnel_token)
    if edge.mailpit_url is not None:
        pulumi.export("mailpitUrl", edge.mailpit_url)
    pulumi.export("vpcId", network.vpc_id)
    pulumi.export("databaseSubnetIds", network.database_subnet_ids)
    pulumi.export("vpnInstanceId", vpn.instance_id)
    pulumi.export("vpnPublicIp", vpn.public_ip)
    pulumi.export("vpnSecurityGroupId", vpn.security_group_id)
    pulumi.export("trustAnchorArn", trust.arn)

elif context.stack == "prod":
    database_config = DatabaseConfig.from_pulumi()

    network_settings = pulumi.Config("network")
    shared_stack = pulumi.StackReference(network_settings.require("sharedStack"))

    vpc_id = shared_stack.require_output("vpcId")
    database_subnet_ids = shared_stack.require_output("databaseSubnetIds")
    vpn_security_group_id = shared_stack.require_output("vpnSecurityGroupId")

    database = Database(
        context.resource_name("database"),
        context=context,
        config=database_config,
        vpc_id=vpc_id,
        database_subnet_ids=database_subnet_ids,
        vpn_security_group_id=vpn_security_group_id,
    )

    # 서버(mate-service)에서 도는 운영 DB의 백업 저장소
    database_backup = DatabaseBackup(context.resource_name("database-backup"), context=context)
    pulumi.export("databaseBackupBucket", database_backup.bucket_name)

    pulumi.export("databaseHost", database.host)
    pulumi.export("databasePort", database.port)
    pulumi.export("databaseName", database.database_name)
    pulumi.export("databaseSecurityGroupId", database.security_group_id)
    pulumi.export("databaseMasterSecretArn", database.master_secret_arn)

    # 운영 메일 자원은 prod에서 생성하고 출력도 같은 스택에서 관리한다.
    email_config = EmailConfig.from_pulumi()
    edge_config = EdgeConfig.from_pulumi()

    email = Email(
        context.resource_name("email"),
        context=context,
        config=email_config,
    )

    ses_identity_arn = email.identity_arn
    ses_configuration_set_arn = email.configuration_set_arn
    email_from_address = f"noreply@{email_config.domain}"

    create_mail_from_dns(
        name=context.resource_name("email-mail-from"),
        edge_config=edge_config,
        email_domain=email_config.domain,
        records=email.mail_from_dns_records,
    )

    create_dkim_dns(
        name=context.resource_name("email-dkim"),
        edge_config=edge_config,
        email_domain=email_config.domain,
        records=email.dkim_dns_records,
    )

    pulumi.export("sesIdentityArn", email.identity_arn)
    pulumi.export(
        "sesConfigurationSetName",
        email.configuration_set_name,
    )
    pulumi.export(
        "sesDkimDnsRecords",
        email.dkim_dns_records,
    )
    pulumi.export("sesMailFromDomain", email.mail_from_domain)
    pulumi.export(
        "sesMailFromDnsRecords",
        email.mail_from_dns_records,
    )

if context.stack in {"test", "prod"}:
    storage_config = pulumi.Config("storage")
    document_origins = storage_config.require_object("documentAllowedOrigins")

    if (
        not isinstance(document_origins, list)
        or not document_origins
        or not all(isinstance(origin, str) and origin.strip() for origin in document_origins)
    ):
        raise pulumi.RunError(
            "storage:documentAllowedOrigins는 비어 있지 않은 문자열 목록이어야 합니다."
        )

    documents = DocumentStorage(
        context.resource_name("documents"),
        context=context,
        origins=document_origins,
    )

    # 인프라가 만든 이름·주소는 YAML에 복사하지 않고 리소스 출력을 연결한다.
    generated_parameters: dict[str, pulumi.Input[str]] = {
        "mate.company-document.storage.bucket": documents.bucket_name,
    }
    if context.stack == "prod":
        generated_parameters.update(
            ses_backend_parameters(
                context=context,
                config=email_config,
                configuration_set_name=email.configuration_set_name,
            )
        )
        generated_parameters["spring.datasource.url"] = pulumi.Output.all(
            host=database.host,
            port=database.port,
            name=database.database_name,
        ).apply(
            lambda db: (
                f"jdbc:postgresql://{db['host']}:{db['port']}/{db['name']}"
                "?sslmode=verify-full&sslrootcert=/run/rds-ca-bundle.pem"
            )
        )

    backend_config = BackendParametersConfig.from_pulumi().with_generated(generated_parameters)
    backend_parameters = BackendParameters(
        context.resource_name("backend-parameters"),
        context=context,
        config=backend_config,
    )

    runtime_config = RuntimeConfig.from_pulumi()

    runtime_shared = pulumi.StackReference(
        "runtime-shared",
        stack_name=runtime_config.shared_stack,
    )

    trust_anchor_arn = runtime_shared.require_output("trustAnchorArn")

    runtime = RuntimeIdentity(
        context.resource_name("runtime"),
        context=context,
        config=runtime_config,
        anchor_arn=trust_anchor_arn,
        document_arn=documents.bucket_arn,
        ses_identity_arn=ses_identity_arn,
        ses_configuration_set_arn=ses_configuration_set_arn,
        email_from_address=email_from_address,
    )

    pulumi.export(
        "backendParameterPath",
        backend_parameters.path_prefix,
    )
    pulumi.export(
        "backendParameterNames",
        backend_parameters.parameter_names,
    )

    pulumi.export("documentBucketName", documents.bucket_name)
    pulumi.export("documentBucketArn", documents.bucket_arn)
    pulumi.export("runtimeRoleArn", runtime.role_arn)
    pulumi.export("runtimeProfileArn", runtime.profile_arn)
    pulumi.export("runtimeTrustAnchorArn", trust_anchor_arn)
    pulumi.export("runtimeCertificateCommonName", runtime.common_name)
