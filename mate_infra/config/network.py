"""VPC와 서브넷에 사용하는 Pulumi 설정을 관리"""

from dataclasses import dataclass
from itertools import combinations

import pulumi

from mate_infra.config.validation import (
    parse_ipv4_network,
    require_string_list,
)


@dataclass(frozen=True)
class NetworkConfig:
    """shared 스택의 VPC와 서브넷 설정을 보관"""

    vpc_cidr: str
    availability_zones: tuple[str, ...]
    public_subnet_cidr: str
    database_subnet_cidrs: tuple[str, ...]

    @classmethod
    def from_pulumi(cls) -> NetworkConfig:
        """Pulumi 설정에서 NetworkConfig를 생성"""
        config = pulumi.Config("network")

        return cls(
            vpc_cidr=config.require("vpcCidr"),
            availability_zones=require_string_list(
                config,
                "availabilityZones",
            ),
            public_subnet_cidr=config.require("publicSubnetCidr"),
            database_subnet_cidrs=require_string_list(
                config,
                "databaseSubnetCidrs",
            ),
        )

    def __post_init__(self) -> None:
        """객체 생성 직후 네트워크 설정 사이의 관계를 검증"""
        if len(self.availability_zones) < 2:
            raise ValueError("At least two availability zones are required.")

        if len(set(self.availability_zones)) != len(self.availability_zones):
            raise ValueError("Availability zones must not contain duplicates.")

        if len(self.database_subnet_cidrs) != len(self.availability_zones):
            raise ValueError("Each availability zone requires one database subnet CIDR.")

        vpc_network = parse_ipv4_network(
            self.vpc_cidr,
            "network:vpcCidr",
        )
        subnet_networks = [
            parse_ipv4_network(
                self.public_subnet_cidr,
                "network:publicSubnetCidr",
            ),
            *[
                parse_ipv4_network(
                    cidr,
                    "network:databaseSubnetCidrs",
                )
                for cidr in self.database_subnet_cidrs
            ],
        ]

        for subnet in subnet_networks:
            if not subnet.subnet_of(vpc_network):
                raise ValueError(f"Subnet '{subnet}' must be inside VPC '{vpc_network}'.")

        for first, second in combinations(subnet_networks, 2):
            if first.overlaps(second):
                raise ValueError(f"Subnets '{first}' and '{second}' must not overlap.")
