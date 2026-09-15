"""Proxmox VM과 AWS VPC를 연결하는 WireGuard 게이트웨이를 생성"""

import json
import re
from importlib.resources import files

import pulumi
import pulumi_aws as aws

from mate_infra.config import VpnConfig
from mate_infra.context import DeploymentContext


def _build_instance_policy(server_private_key_parameter_arn: str) -> str:
    """Session Manager와 VPN 서버 키 조회에 필요한 최소 정책 생성"""
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "ManageInstanceWithSystemsManager",
                    "Effect": "Allow",
                    "Action": [
                        "ssm:DescribeAssociation",
                        "ssm:DescribeDocument",
                        "ssm:GetDeployablePatchSnapshotForInstance",
                        "ssm:GetDocument",
                        "ssm:GetManifest",
                        "ssm:ListAssociations",
                        "ssm:ListInstanceAssociations",
                        "ssm:PutComplianceItems",
                        "ssm:PutConfigurePackageResult",
                        "ssm:PutInventory",
                        "ssm:UpdateAssociationStatus",
                        "ssm:UpdateInstanceAssociationStatus",
                        "ssm:UpdateInstanceInformation",
                    ],
                    "Resource": "*",
                },
                {
                    "Sid": "UseSystemsManagerChannels",
                    "Effect": "Allow",
                    "Action": [
                        "ssmmessages:CreateControlChannel",
                        "ssmmessages:CreateDataChannel",
                        "ssmmessages:OpenControlChannel",
                        "ssmmessages:OpenDataChannel",
                        "ec2messages:AcknowledgeMessage",
                        "ec2messages:DeleteMessage",
                        "ec2messages:FailMessage",
                        "ec2messages:GetEndpoint",
                        "ec2messages:GetMessages",
                        "ec2messages:SendReply",
                    ],
                    "Resource": "*",
                },
                {
                    "Sid": "ReadWireGuardServerPrivateKey",
                    "Effect": "Allow",
                    "Action": "ssm:GetParameter",
                    "Resource": server_private_key_parameter_arn,
                },
            ],
        }
    )


def _build_user_data(
    *,
    config: VpnConfig,
    region: str,
    server_private_key_parameter_name: str,
    vpc_cidr: str,
) -> str:
    """WireGuard 설치와 최소 권한 라우팅 부팅 스크립트 생성"""
    peer_configuration = "\n".join(
        f"""\
# {peer.name}
[Peer]
PublicKey = {peer.public_key}
AllowedIPs = {peer.address}
""".rstrip()
        for peer in config.peers
    )

    scripts = files("mate_infra.scripts")
    template = scripts.joinpath("wireguard_bootstrap.sh").read_text(encoding="utf-8")
    cli_installer = (
        scripts.joinpath("install_aws_cli.sh")
        .read_text(encoding="utf-8")
        .replace(
            "__AWS_CLI_PUBLIC_KEY__",
            scripts.joinpath("aws_cli_public_key.asc").read_text(encoding="utf-8").rstrip(),
        )
    )
    replacements = {
        "__AWS_CLI_INSTALLER__": cli_installer.rstrip(),
        "__AWS_REGION__": region,
        "__LISTEN_PORT__": str(config.listen_port),
        "__PEER_CONFIGURATION__": peer_configuration,
        "__SERVER_ADDRESS__": config.server_address,
        "__SERVER_PRIVATE_KEY_PARAMETER_NAME__": (server_private_key_parameter_name),
        "__VPC_CIDR__": vpc_cidr,
        "__WIREGUARD_CIDR__": config.wireguard_cidr,
    }

    for placeholder, value in replacements.items():
        template = template.replace(placeholder, value)

    unresolved_placeholders = sorted(set(re.findall(r"__[A-Z][A-Z0-9_]*__", template)))
    if unresolved_placeholders:
        raise ValueError(
            "Unresolved WireGuard bootstrap placeholders: " + ", ".join(unresolved_placeholders)
        )

    return template


class WireGuardGateway(pulumi.ComponentResource):
    """WireGuard EC2와 접근 제어 및 관리 권한을 하나의 단위로 관리"""

    instance_id: pulumi.Output[str]
    public_ip: pulumi.Output[str]
    security_group_id: pulumi.Output[str]

    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: VpnConfig,
        vpc_cidr: str,
        vpc_id: pulumi.Input[str],
        public_subnet_id: pulumi.Input[str],
        database_security_group_id: pulumi.Input[str],
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        """SSM으로 관리하는 최소 권한 WireGuard 게이트웨이를 생성"""
        super().__init__(
            "mate:components:WireGuardGateway",
            name,
            None,
            opts,
        )

        child_options = pulumi.ResourceOptions(parent=self)

        assume_role_policy = json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"Service": "ec2.amazonaws.com"},
                        "Action": "sts:AssumeRole",
                    }
                ],
            }
        )

        role = aws.iam.Role(
            f"{name}-role",
            name=context.resource_name("vpn-role"),
            assume_role_policy=assume_role_policy,
            tags=context.resource_tags("vpn-role"),
            opts=child_options,
        )

        server_private_key_parameter_name = f"/mate/{context.stack}/vpn/server-private-key"
        server_private_key_parameter = aws.ssm.Parameter(
            f"{name}-server-private-key",
            name=server_private_key_parameter_name,
            description="WireGuard gateway server private key",
            type="SecureString",
            tier="Standard",
            allowed_pattern=r"^[A-Za-z0-9+/]{43}=$",
            value_wo=config.server_private_key,
            value_wo_version=1,
            tags=context.resource_tags("vpn-server-private-key"),
            opts=child_options,
        )

        instance_policy = aws.iam.RolePolicy(
            f"{name}-instance-policy",
            name=context.resource_name("vpn-instance-policy"),
            role=role.name,
            policy=server_private_key_parameter.arn.apply(_build_instance_policy),
            opts=child_options,
        )

        instance_profile = aws.iam.InstanceProfile(
            f"{name}-instance-profile",
            name=context.resource_name("vpn-instance-profile"),
            role=role.name,
            tags=context.resource_tags("vpn-instance-profile"),
            opts=child_options,
        )

        security_group = aws.ec2.SecurityGroup(
            f"{name}-security-group",
            name=context.resource_name("vpn-security-group"),
            description="Allow WireGuard and explicitly required outbound traffic",
            vpc_id=vpc_id,
            revoke_rules_on_delete=True,
            tags=context.resource_tags("vpn-security-group"),
            opts=child_options,
        )

        wireguard_ingress = aws.vpc.SecurityGroupIngressRule(
            f"{name}-wireguard-ingress",
            security_group_id=security_group.id,
            cidr_ipv4="0.0.0.0/0",
            from_port=config.listen_port,
            to_port=config.listen_port,
            ip_protocol="udp",
            description="Allow authenticated WireGuard handshakes",
            tags=context.resource_tags("vpn-wireguard-ingress"),
            opts=child_options,
        )

        http_egress = aws.vpc.SecurityGroupEgressRule(
            f"{name}-http-egress",
            security_group_id=security_group.id,
            cidr_ipv4="0.0.0.0/0",
            from_port=80,
            to_port=80,
            ip_protocol="tcp",
            description="Allow operating system package downloads",
            tags=context.resource_tags("vpn-http-egress"),
            opts=child_options,
        )

        https_egress = aws.vpc.SecurityGroupEgressRule(
            f"{name}-https-egress",
            security_group_id=security_group.id,
            cidr_ipv4="0.0.0.0/0",
            from_port=443,
            to_port=443,
            ip_protocol="tcp",
            description="Allow SSM and secure package downloads",
            tags=context.resource_tags("vpn-https-egress"),
            opts=child_options,
        )

        database_egress = aws.vpc.SecurityGroupEgressRule(
            f"{name}-database-egress",
            security_group_id=security_group.id,
            referenced_security_group_id=database_security_group_id,
            from_port=5432,
            to_port=5432,
            ip_protocol="tcp",
            description="Allow PostgreSQL traffic to the shared RDS",
            tags=context.resource_tags("vpn-database-egress"),
            opts=child_options,
        )

        database_ingress = aws.vpc.SecurityGroupIngressRule(
            f"{name}-database-ingress",
            security_group_id=database_security_group_id,
            referenced_security_group_id=security_group.id,
            from_port=5432,
            to_port=5432,
            ip_protocol="tcp",
            description="Allow PostgreSQL only through the VPN gateway",
            tags=context.resource_tags("database-vpn-ingress"),
            opts=child_options,
        )

        instance = aws.ec2.Instance(
            f"{name}-instance",
            ami=config.ami_id,
            instance_type=config.instance_type,
            subnet_id=public_subnet_id,
            associate_public_ip_address=True,
            source_dest_check=False,
            iam_instance_profile=instance_profile.name,
            vpc_security_group_ids=[security_group.id],
            monitoring=False,
            credit_specification=aws.ec2.InstanceCreditSpecificationArgs(cpu_credits="standard"),
            metadata_options=aws.ec2.InstanceMetadataOptionsArgs(
                http_endpoint="enabled",
                http_tokens="required",
                http_put_response_hop_limit=1,
            ),
            root_block_device=aws.ec2.InstanceRootBlockDeviceArgs(
                delete_on_termination=True,
                encrypted=True,
                volume_size=8,
                volume_type="gp3",
                tags=context.resource_tags("vpn-root-volume"),
            ),
            user_data=_build_user_data(
                config=config,
                region=context.region,
                server_private_key_parameter_name=(server_private_key_parameter_name),
                vpc_cidr=vpc_cidr,
            ),
            user_data_replace_on_change=True,
            tags=context.resource_tags("vpn"),
            opts=pulumi.ResourceOptions(
                parent=self,
                depends_on=[
                    instance_policy,
                    server_private_key_parameter,
                    wireguard_ingress,
                    http_egress,
                    https_egress,
                    database_egress,
                    database_ingress,
                ],
            ),
        )

        elastic_ip = aws.ec2.Eip(
            f"{name}-elastic-ip",
            domain="vpc",
            tags=context.resource_tags("vpn-elastic-ip"),
            opts=child_options,
        )

        aws.ec2.EipAssociation(
            f"{name}-elastic-ip-association",
            allocation_id=elastic_ip.id,
            instance_id=instance.id,
            opts=child_options,
        )

        self.instance_id = instance.id
        self.public_ip = elastic_ip.public_ip
        self.security_group_id = security_group.id

        self.register_outputs(
            {
                "instanceId": self.instance_id,
                "publicIp": self.public_ip,
                "securityGroupId": self.security_group_id,
            }
        )
