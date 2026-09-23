"""Pulumi Mock으로 네트워크 리소스 구성을 검증"""

import pulumi

from mate_infra.components.network import Network
from mate_infra.config.network import NetworkConfig
from mate_infra.context import DeploymentContext


@pulumi.runtime.test
def _deploy_network() -> None:
    """테스트용 Pulumi 런타임에서 네트워크를 생성"""
    context = DeploymentContext(
        stack="shared",
        region="ap-northeast-2",
    )
    config = NetworkConfig(
        vpc_cidr="10.50.0.0/16",
        availability_zones=(
            "ap-northeast-2a",
            "ap-northeast-2c",
        ),
        public_subnet_cidr="10.50.0.0/24",
        database_subnet_cidrs=(
            "10.50.10.0/24",
            "10.50.11.0/24",
        ),
    )

    Network(
        "mate-shared-network",
        context=context,
        config=config,
    )


def _resources_of_type(
    resources: list[pulumi.runtime.MockResourceArgs],
    resource_type: str,
) -> list[pulumi.runtime.MockResourceArgs]:
    """지정한 Pulumi 타입의 리소스만 반환"""
    return [resource for resource in resources if resource.typ == resource_type]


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


def test_network_resources_are_configured(pulumi_mocks) -> None:
    """VPC와 서브넷 및 라우팅을 의도한 구조로 생성"""
    _deploy_network()
    resources = pulumi_mocks.resources

    assert len(_resources_of_type(resources, "mate:components:Network")) == 1
    assert len(_resources_of_type(resources, "aws:ec2/vpc:Vpc")) == 1
    assert (
        len(
            _resources_of_type(
                resources,
                "aws:ec2/internetGateway:InternetGateway",
            )
        )
        == 1
    )
    assert len(_resources_of_type(resources, "aws:ec2/subnet:Subnet")) == 3
    assert len(_resources_of_type(resources, "aws:ec2/routeTable:RouteTable")) == 2
    assert (
        len(_resources_of_type(resources, "aws:ec2/routeTableAssociation:RouteTableAssociation"))
        == 3
    )

    vpc = _resource_named(
        resources,
        "aws:ec2/vpc:Vpc",
        "mate-shared-network-vpc",
    )
    assert vpc.inputs["cidrBlock"] == "10.50.0.0/16"
    assert vpc.inputs["enableDnsSupport"] is True
    assert vpc.inputs["enableDnsHostnames"] is True

    public_subnet = _resource_named(
        resources,
        "aws:ec2/subnet:Subnet",
        "mate-shared-network-public-subnet",
    )
    assert public_subnet.inputs["cidrBlock"] == "10.50.0.0/24"
    assert public_subnet.inputs["availabilityZone"] == "ap-northeast-2a"
    assert public_subnet.inputs["mapPublicIpOnLaunch"] is False

    database_subnet_1 = _resource_named(
        resources,
        "aws:ec2/subnet:Subnet",
        "mate-shared-network-database-subnet-1",
    )
    database_subnet_2 = _resource_named(
        resources,
        "aws:ec2/subnet:Subnet",
        "mate-shared-network-database-subnet-2",
    )
    assert database_subnet_1.inputs["cidrBlock"] == "10.50.10.0/24"
    assert database_subnet_1.inputs["availabilityZone"] == "ap-northeast-2a"
    assert database_subnet_1.inputs["mapPublicIpOnLaunch"] is False
    assert database_subnet_2.inputs["cidrBlock"] == "10.50.11.0/24"
    assert database_subnet_2.inputs["availabilityZone"] == "ap-northeast-2c"
    assert database_subnet_2.inputs["mapPublicIpOnLaunch"] is False

    public_route_table = _resource_named(
        resources,
        "aws:ec2/routeTable:RouteTable",
        "mate-shared-network-public-route-table",
    )
    assert public_route_table.inputs["routes"] == [
        {
            "cidrBlock": "0.0.0.0/0",
            "gatewayId": "mate-shared-network-internet-gateway-id",
        }
    ]

    database_route_table = _resource_named(
        resources,
        "aws:ec2/routeTable:RouteTable",
        "mate-shared-network-database-route-table",
    )
    assert database_route_table.inputs["routes"] == []

    tagged_resources = [resource for resource in resources if "tags" in resource.inputs]
    assert len(tagged_resources) == 7

    for resource in tagged_resources:
        assert resource.inputs["tags"]["Project"] == "mate"
        assert resource.inputs["tags"]["ManagedBy"] == "Pulumi"
        assert resource.inputs["tags"]["Environment"] == "shared"
        assert resource.inputs["tags"]["Name"].startswith("mate-shared-")
