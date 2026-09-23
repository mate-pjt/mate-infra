"""Pulumi Mock으로 PostgreSQL RDS 구성을 검증"""

import pulumi
import pytest

from mate_infra.components.database import Database
from mate_infra.config.database import DatabaseConfig
from mate_infra.context import DeploymentContext


@pulumi.runtime.test
def _deploy_database(backup_retention_days: int = 7) -> None:
    """테스트용 Pulumi 런타임에서 PostgreSQL RDS를 생성"""
    context = DeploymentContext(
        stack="shared",
        region="ap-northeast-2",
    )
    config = DatabaseConfig(
        database_name="mate_prod",
        engine_version="16.15",
        instance_class="db.t4g.micro",
        allocated_storage=20,
        max_allocated_storage=100,
        backup_retention_days=backup_retention_days,
        multi_az=False,
        deletion_protection=True,
    )

    Database(
        "mate-shared-database",
        context=context,
        config=config,
        vpc_id="test-vpc-id",
        vpn_security_group_id="test-vpn-security-group-id",
        database_subnet_ids=[
            "test-database-subnet-1-id",
            "test-database-subnet-2-id",
        ],
    )


def _resource_named(
    resources: list[pulumi.runtime.MockResourceArgs],
    resource_type: str,
    name: str,
) -> pulumi.runtime.MockResourceArgs:
    """Pulumi 타입과 논리 이름이 모두 일치하는 리소스를 반환"""
    return next(
        resource
        for resource in resources
        if resource.typ == resource_type and resource.name == name
    )


@pytest.mark.parametrize("backup_retention_days", [1, 7])
def test_database_resources_are_secure_by_default(pulumi_mocks, backup_retention_days: int) -> None:
    """보존 기간을 바꿔도 RDS의 비공개·암호화·백업·삭제 방지는 유지됨"""
    _deploy_database(backup_retention_days)
    resources = pulumi_mocks.resources

    security_group = _resource_named(
        resources,
        "aws:ec2/securityGroup:SecurityGroup",
        "mate-shared-database-security-group",
    )
    assert security_group.inputs["vpcId"] == "test-vpc-id"
    assert "ingress" not in security_group.inputs

    subnet_group = _resource_named(
        resources,
        "aws:rds/subnetGroup:SubnetGroup",
        "mate-shared-database-subnet-group",
    )
    assert subnet_group.inputs["subnetIds"] == [
        "test-database-subnet-1-id",
        "test-database-subnet-2-id",
    ]

    parameter_group = _resource_named(
        resources,
        "aws:rds/parameterGroup:ParameterGroup",
        "mate-shared-database-parameter-group",
    )
    assert parameter_group.inputs["family"] == "postgres16"
    assert parameter_group.inputs["parameters"] == [
        {
            "applyMethod": "immediate",
            "name": "rds.force_ssl",
            "value": "1",
        }
    ]

    instance = _resource_named(
        resources,
        "aws:rds/instance:Instance",
        "mate-shared-database-instance",
    )
    assert instance.inputs["engine"] == "postgres"
    assert instance.inputs["dbName"] == "mate_prod"
    assert instance.inputs["engineVersion"] == "16.15"
    assert instance.inputs["instanceClass"] == "db.t4g.micro"
    assert instance.inputs["username"] == "mate_admin"
    assert instance.inputs["manageMasterUserPassword"] is True
    assert "password" not in instance.inputs
    assert instance.inputs["publiclyAccessible"] is False
    assert instance.inputs["storageEncrypted"] is True
    assert instance.inputs["storageType"] == "gp3"
    assert instance.inputs["allocatedStorage"] == 20
    assert instance.inputs["maxAllocatedStorage"] == 100
    assert instance.inputs["backupRetentionPeriod"] == backup_retention_days
    assert instance.inputs["multiAz"] is False
    assert instance.inputs["deletionProtection"] is True
    assert instance.inputs["skipFinalSnapshot"] is False
    assert "iamDatabaseAuthenticationEnabled" not in instance.inputs
    assert instance.inputs["enabledCloudwatchLogsExports"] == [
        "postgresql",
        "upgrade",
    ]


def test_database_only_accepts_postgres_from_vpn(pulumi_mocks):
    _deploy_database()
    ingress = [
        r.inputs
        for r in pulumi_mocks.resources
        if r.typ == "aws:vpc/securityGroupIngressRule:SecurityGroupIngressRule"
    ]
    egress = [
        r.inputs
        for r in pulumi_mocks.resources
        if r.typ == "aws:vpc/securityGroupEgressRule:SecurityGroupEgressRule"
    ]
    assert len(ingress) == len(egress) == 1
    assert ingress[0]["securityGroupId"] == "mate-shared-database-security-group-id"
    assert ingress[0]["referencedSecurityGroupId"] == "test-vpn-security-group-id"
    assert egress[0]["securityGroupId"] == "test-vpn-security-group-id"
    assert egress[0]["referencedSecurityGroupId"] == "mate-shared-database-security-group-id"
    for rule in ingress + egress:
        assert rule["ipProtocol"] == "tcp"
        assert rule["fromPort"] == rule["toPort"] == 5432
        assert "cidrIpv4" not in rule and "cidrIpv6" not in rule
