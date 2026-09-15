"""shared 스택에서 사용하는 운영 PostgreSQL RDS를 생성"""

import pulumi
import pulumi_aws as aws

from mate_infra.config import DatabaseConfig
from mate_infra.context import DeploymentContext


class Database(pulumi.ComponentResource):
    """운영 PostgreSQL 인스턴스와 네트워크 및 보안 설정을 함께 관리"""

    instance_id: pulumi.Output[str]
    database_name: pulumi.Output[str]
    host: pulumi.Output[str]
    port: pulumi.Output[int]
    security_group_id: pulumi.Output[str]
    master_secret_arn: pulumi.Output[str]

    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: DatabaseConfig,
        vpc_id: pulumi.Input[str],
        database_subnet_ids: pulumi.Input[list[str]],
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        """운영 전용 비공개 PostgreSQL RDS와 관련 리소스를 생성"""
        super().__init__(
            "mate:components:Database",
            name,
            None,
            opts,
        )

        child_options = pulumi.ResourceOptions(parent=self)

        security_group = aws.ec2.SecurityGroup(
            f"{name}-security-group",
            name=context.resource_name("database-security-group"),
            description="Allow PostgreSQL only from explicitly trusted sources",
            vpc_id=vpc_id,
            revoke_rules_on_delete=True,
            tags=context.resource_tags("database-security-group"),
            opts=child_options,
        )

        subnet_group = aws.rds.SubnetGroup(
            f"{name}-subnet-group",
            name=context.resource_name("database-subnet-group"),
            subnet_ids=database_subnet_ids,
            tags=context.resource_tags("database-subnet-group"),
            opts=child_options,
        )

        parameter_group = aws.rds.ParameterGroup(
            f"{name}-parameter-group",
            name=context.resource_name("postgres16-parameter-group"),
            family="postgres16",
            parameters=[
                aws.rds.ParameterGroupParameterArgs(
                    name="rds.force_ssl",
                    value="1",
                    apply_method="immediate",
                ),
            ],
            tags=context.resource_tags("postgres16-parameter-group"),
            opts=child_options,
        )

        instance = aws.rds.Instance(
            f"{name}-instance",
            identifier=context.resource_name("postgres"),
            db_name=config.database_name,
            engine="postgres",
            engine_version=config.engine_version,
            instance_class=config.instance_class,
            username="mate_admin",
            manage_master_user_password=True,
            port=5432,
            allocated_storage=config.allocated_storage,
            max_allocated_storage=config.max_allocated_storage,
            storage_type="gp3",
            storage_encrypted=True,
            db_subnet_group_name=subnet_group.name,
            vpc_security_group_ids=[security_group.id],
            parameter_group_name=parameter_group.name,
            publicly_accessible=False,
            network_type="IPV4",
            multi_az=config.multi_az,
            backup_retention_period=config.backup_retention_days,
            backup_window="17:00-18:00",
            maintenance_window="sun:18:00-sun:19:00",
            auto_minor_version_upgrade=True,
            allow_major_version_upgrade=False,
            apply_immediately=False,
            deletion_protection=config.deletion_protection,
            skip_final_snapshot=False,
            final_snapshot_identifier=context.resource_name("postgres-final"),
            delete_automated_backups=False,
            copy_tags_to_snapshot=True,
            enabled_cloudwatch_logs_exports=["postgresql", "upgrade"],
            tags=context.resource_tags("postgres"),
            opts=child_options,
        )

        self.instance_id = instance.id
        self.database_name = instance.db_name
        self.host = instance.address
        self.port = instance.port
        self.security_group_id = security_group.id
        self.master_secret_arn = instance.master_user_secrets.apply(
            lambda secrets: secrets[0].secret_arn
        )

        self.register_outputs(
            {
                "instanceId": self.instance_id,
                "databaseName": self.database_name,
                "host": self.host,
                "port": self.port,
                "securityGroupId": self.security_group_id,
                "masterSecretArn": self.master_secret_arn,
            }
        )
