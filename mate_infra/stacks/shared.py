"""환경이 공유하는 기반과 운영 RDS를 포함한 AWS 인프라를 정의"""

import pulumi

from mate_infra.components.database import Database
from mate_infra.components.edge import Edge, create_email_dns
from mate_infra.components.email import Email
from mate_infra.components.identity import WorkloadTrust
from mate_infra.components.network import Network
from mate_infra.components.storage import ArchiveStorage
from mate_infra.components.vpn import WireGuardGateway
from mate_infra.config import (
    ArchiveStorageConfig,
    DatabaseConfig,
    NetworkConfig,
    VpnConfig,
)
from mate_infra.config.edge import EdgeConfig
from mate_infra.config.email import EmailConfig
from mate_infra.config.identity import IdentityConfig
from mate_infra.context import DeploymentContext


def create_shared_infra(context: DeploymentContext) -> None:
    """shared 스택이 소유하는 리소스를 생성"""
    network_config = NetworkConfig.from_pulumi()
    database_config = DatabaseConfig.from_pulumi()
    vpn_config = VpnConfig.from_pulumi()
    storage_config = ArchiveStorageConfig.from_pulumi()
    identity_config = IdentityConfig.from_pulumi()
    email_config = EmailConfig.from_pulumi()
    edge_config = EdgeConfig.from_pulumi()
    vpn_config.validate_against_network(network_config)

    archive_storage = ArchiveStorage(
        context.resource_name("archive-storage"),
        context=context,
        config=storage_config,
    )

    network = Network(
        context.resource_name("network"),
        context=context,
        config=network_config,
    )

    database = Database(
        context.resource_name("database"),
        context=context,
        config=database_config,
        vpc_id=network.vpc_id,
        database_subnet_ids=network.database_subnet_ids,
    )

    vpn = WireGuardGateway(
        context.resource_name("vpn"),
        context=context,
        config=vpn_config,
        vpc_cidr=network_config.vpc_cidr,
        vpc_id=network.vpc_id,
        public_subnet_id=network.public_subnet_id,
        database_security_group_id=database.security_group_id,
    )

    pulumi.export("vpcId", network.vpc_id)
    pulumi.export("publicSubnetId", network.public_subnet_id)
    pulumi.export(
        "databaseSubnetIds",
        network.database_subnet_ids,
    )
    pulumi.export("databaseInstanceId", database.instance_id)
    pulumi.export("databaseName", database.database_name)
    pulumi.export("databaseHost", database.host)
    pulumi.export("databasePort", database.port)
    pulumi.export(
        "databaseSecurityGroupId",
        database.security_group_id,
    )
    pulumi.export(
        "databaseMasterSecretArn",
        database.master_secret_arn,
    )
    pulumi.export("vpnInstanceId", vpn.instance_id)
    pulumi.export("vpnPublicIp", vpn.public_ip)
    pulumi.export("vpnSecurityGroupId", vpn.security_group_id)
    pulumi.export("archiveBucketName", archive_storage.bucket_name)
    pulumi.export("archiveBucketArn", archive_storage.bucket_arn)
    pulumi.export("archivePublicBaseUrl", archive_storage.public_base_url)
    pulumi.export("archiveStorageClass", archive_storage.storage_class)

    pending = []
    if identity_config:
        trust = WorkloadTrust(
            context.resource_name("identity"), context=context, config=identity_config
        )
        pulumi.export("trustAnchorArn", trust.arn)
    else:
        pending.append("identity: CA certificate and identity:enabled are required")
    email = None
    if email_config:
        email = Email(context.resource_name("email"), context=context, config=email_config)
        pulumi.export("sesIdentityArn", email.identity_arn)
        pulumi.export("sesDnsRecords", email.dns_records)
        pulumi.export("sesConfigurationSetName", email.configuration_set_name)
    else:
        pending.append("email: domain or address, and email:enabled are required")
    if edge_config:
        edge = Edge(context.resource_name("edge"), context=context, config=edge_config)
        pulumi.export("tunnelId", edge.tunnel_id)
        pulumi.export("tunnelToken", edge.tunnel_token)
        if email and email_config and email_config.domain is not None:
            create_email_dns(
                edge_config=edge_config, email_domain=email_config.domain, records=email.dns_records
            )
    else:
        pending.append("edge: domain, Cloudflare account/zone and token are required")
    pulumi.export("pendingConfiguration", pending)
