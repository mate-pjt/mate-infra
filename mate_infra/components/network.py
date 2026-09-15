"""shared 스택에서 사용하는 VPC와 서브넷을 생성"""

import pulumi
import pulumi_aws as aws

from mate_infra.config import NetworkConfig
from mate_infra.context import DeploymentContext


class Network(pulumi.ComponentResource):
    """VPC와 공개 및 데이터베이스 서브넷을 하나의 단위로 관리"""

    vpc_id: pulumi.Output[str]
    public_subnet_id: pulumi.Output[str]
    database_subnet_ids: list[pulumi.Output[str]]

    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: NetworkConfig,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        """네트워크 리소스를 생성하고 필요한 ID를 외부에 공개"""
        super().__init__(
            "mate:components:Network",
            name,
            None,
            opts,
        )

        child_options = pulumi.ResourceOptions(parent=self)

        vpc = aws.ec2.Vpc(
            f"{name}-vpc",
            cidr_block=config.vpc_cidr,
            enable_dns_support=True,
            enable_dns_hostnames=True,
            tags=context.resource_tags("vpc"),
            opts=child_options,
        )

        internet_gateway = aws.ec2.InternetGateway(
            f"{name}-internet-gateway",
            vpc_id=vpc.id,
            tags=context.resource_tags("internet-gateway"),
            opts=child_options,
        )

        public_subnet = aws.ec2.Subnet(
            f"{name}-public-subnet",
            vpc_id=vpc.id,
            cidr_block=config.public_subnet_cidr,
            availability_zone=config.availability_zones[0],
            map_public_ip_on_launch=False,
            tags=context.resource_tags("public-subnet"),
            opts=child_options,
        )

        database_subnets: list[aws.ec2.Subnet] = []

        for index, (availability_zone, cidr) in enumerate(
            zip(
                config.availability_zones,
                config.database_subnet_cidrs,
                strict=True,
            ),
            start=1,
        ):
            database_subnet = aws.ec2.Subnet(
                f"{name}-database-subnet-{index}",
                vpc_id=vpc.id,
                cidr_block=cidr,
                availability_zone=availability_zone,
                map_public_ip_on_launch=False,
                tags=context.resource_tags(
                    f"database-subnet-{index}",
                ),
                opts=child_options,
            )
            database_subnets.append(database_subnet)

        public_route_table = aws.ec2.RouteTable(
            f"{name}-public-route-table",
            vpc_id=vpc.id,
            routes=[
                aws.ec2.RouteTableRouteArgs(
                    cidr_block="0.0.0.0/0",
                    gateway_id=internet_gateway.id,
                ),
            ],
            tags=context.resource_tags("public-route-table"),
            opts=child_options,
        )

        aws.ec2.RouteTableAssociation(
            f"{name}-public-route-table-association",
            subnet_id=public_subnet.id,
            route_table_id=public_route_table.id,
            opts=child_options,
        )

        database_route_table = aws.ec2.RouteTable(
            f"{name}-database-route-table",
            vpc_id=vpc.id,
            routes=[],
            tags=context.resource_tags("database-route-table"),
            opts=child_options,
        )

        for index, database_subnet in enumerate(
            database_subnets,
            start=1,
        ):
            aws.ec2.RouteTableAssociation(
                f"{name}-database-route-table-association-{index}",
                subnet_id=database_subnet.id,
                route_table_id=database_route_table.id,
                opts=child_options,
            )

        self.vpc_id = vpc.id
        self.public_subnet_id = public_subnet.id
        self.database_subnet_ids = [subnet.id for subnet in database_subnets]

        self.register_outputs(
            {
                "vpcId": self.vpc_id,
                "publicSubnetId": self.public_subnet_id,
                "databaseSubnetIds": self.database_subnet_ids,
            }
        )
