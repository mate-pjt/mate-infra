import pulumi
import pulumi_aws as aws

from mate_infra.config.network import NetworkConfig
from mate_infra.context import DeploymentContext


class Network(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: NetworkConfig,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            "mate:components:Network",
            name,
            None,
            opts,
        )

        vpc = aws.ec2.Vpc(
            f"{name}-vpc",
            cidr_block=config.vpc_cidr,
            enable_dns_support=True,
            enable_dns_hostnames=True,
            tags=context.resource_tags("vpc"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        internet_gateway = aws.ec2.InternetGateway(
            f"{name}-internet-gateway",
            vpc_id=vpc.id,
            tags=context.resource_tags("internet-gateway"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        public_subnet = aws.ec2.Subnet(
            f"{name}-public-subnet",
            vpc_id=vpc.id,
            cidr_block=config.public_subnet_cidr,
            availability_zone=config.availability_zones[0],
            map_public_ip_on_launch=False,
            tags=context.resource_tags("public-subnet"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        public_route_table = aws.ec2.RouteTable(
            f"{name}-public-route-table",
            vpc_id=vpc.id,
            routes=[
                aws.ec2.RouteTableRouteArgs(cidr_block="0.0.0.0/0", gateway_id=internet_gateway.id),
            ],
            tags=context.resource_tags("public-route-table"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        aws.ec2.RouteTableAssociation(
            f"{name}-public-route-table-association",
            subnet_id=public_subnet.id,
            route_table_id=public_route_table.id,
            opts=pulumi.ResourceOptions(parent=self),
        )

        database_subnets = []

        for index, (zone, cidr) in enumerate(
            zip(
                config.availability_zones,
                config.database_subnet_cidrs,
                strict=True,
            ),
            start=1,
        ):
            subnet = aws.ec2.Subnet(
                f"{name}-database-subnet-{index}",
                vpc_id=vpc.id,
                cidr_block=cidr,
                availability_zone=zone,
                map_public_ip_on_launch=False,
                tags=context.resource_tags(f"database-subnet-{index}"),
                opts=pulumi.ResourceOptions(parent=self),
            )

            database_subnets.append(subnet)

        database_route_table = aws.ec2.RouteTable(
            f"{name}-database-route-table",
            vpc_id=vpc.id,
            routes=[],
            tags=context.resource_tags("database-route-table"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        for index, subnet in enumerate(database_subnets, start=1):
            aws.ec2.RouteTableAssociation(
                f"{name}-database-route-table-association-{index}",
                subnet_id=subnet.id,
                route_table_id=database_route_table.id,
                opts=pulumi.ResourceOptions(parent=self),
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
