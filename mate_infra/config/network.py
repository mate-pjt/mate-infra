from dataclasses import dataclass
from ipaddress import IPv4Network

import pulumi


@dataclass(frozen=True)
class NetworkConfig:
    vpc_cidr: str
    availability_zones: list[str]
    public_subnet_cidr: str
    database_subnet_cidrs: list[str]

    def __post_init__(self) -> None:
        network = IPv4Network(self.vpc_cidr)

        if not 16 <= network.prefixlen <= 28:
            raise ValueError("VPC IPv4 CIDR은 /16부터 /28 사이어야 합니다.")

        if len(self.availability_zones) < 2:
            raise ValueError("가용 영역은 두 개 이상 필요합니다.")

        if any(not isinstance(zone, str) or not zone.strip() for zone in self.availability_zones):
            raise ValueError("가용 영역 이름은 비어 있지 않은 문자열이어야 합니다.")

        if len(set(self.availability_zones)) != len(self.availability_zones):
            raise ValueError("가용 영역은 중복될 수 없습니다.")

        public_subnet = IPv4Network(self.public_subnet_cidr)

        if not 16 <= public_subnet.prefixlen <= 28:
            raise ValueError("서브넷 IPv4 CIDR은 /16부터 /28 사이여야 합니다.")

        if not public_subnet.subnet_of(network):
            raise ValueError("공개 서브넷은 VPC 주소 범위 안에 있어야 합니다.")

        if len(self.database_subnet_cidrs) != len(self.availability_zones):
            raise ValueError("DB 서브넷 수와 가용 영역 수가 같아야 합니다.")

        used_subnets = [public_subnet]

        for cidr in self.database_subnet_cidrs:
            subnet = IPv4Network(cidr)

            if not 16 <= subnet.prefixlen <= 28:
                raise ValueError("DB 서브넷 IPv4 CIDR은 /16부터 /28 사이여야 합니다.")

            if not subnet.subnet_of(network):
                raise ValueError("DB 서브넷은 VPC 주소 범위 안에 있어야 합니다.")

            if any(subnet.overlaps(existing) for existing in used_subnets):
                raise ValueError("서브넷 주소 범위가 서로 겹치면 안 됩니다.")

            used_subnets.append(subnet)

    @classmethod
    def from_pulumi(cls) -> "NetworkConfig":
        config = pulumi.Config("network")

        zones = config.require_object("availabilityZones")
        if not isinstance(zones, list):
            raise ValueError("availabilityZones는 목록이어야 합니다.")

        database_cidrs = config.require_object("databaseSubnetCidrs")

        if not isinstance(database_cidrs, list) or not all(
            isinstance(cidr, str) for cidr in database_cidrs
        ):
            raise ValueError("databaseSubnetCidrs는 문자열 목록이어야 합니다.")

        return cls(
            vpc_cidr=config.require("vpcCidr"),
            availability_zones=zones,
            public_subnet_cidr=config.require("publicSubnetCidr"),
            database_subnet_cidrs=database_cidrs,
        )
