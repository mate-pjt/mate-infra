import json
import re
from importlib.resources import files

import pulumi
import pulumi_aws as aws

from mate_infra.config.vpn import VpnConfig
from mate_infra.context import DeploymentContext


def _build_peer_configuration(config: VpnConfig) -> str:
    peer_blocks = []

    for peer in config.peers:
        block = "\n".join(
            [
                f"# {peer.name}",
                "[Peer]",
                f"PublicKey = {peer.public_key}",
                f"AllowedIPs = {peer.address}",
            ]
        )
        peer_blocks.append(block)

    # 기존 배포의 userData와 공백까지 맞춰 불필요한 EC2 교체를 피한다.
    return "\n".join(peer_blocks)


def _build_user_data(
    *,
    config: VpnConfig,
    region: str,
    private_key_parameter_name: str,
    vpc_cidr: str,
) -> str:
    """개인키 원본을 포함하지 않고 EC2 부팅 스크립트를 조립한다."""
    scripts = files("mate_infra.scripts")
    template = scripts.joinpath("wireguard_bootstrap.sh").read_text(encoding="utf-8")
    cli_installer = scripts.joinpath("install_aws_cli.sh").read_text(encoding="utf-8")
    cli_public_key = scripts.joinpath("aws_cli_public_key.asc").read_text(encoding="utf-8")

    cli_installer = cli_installer.replace(
        "__AWS_CLI_PUBLIC_KEY__",
        cli_public_key.rstrip(),
    )

    replacements = {
        "__AWS_CLI_INSTALLER__": cli_installer.rstrip(),
        "__AWS_REGION__": region,
        "__LISTEN_PORT__": str(config.listen_port),
        "__PEER_CONFIGURATION__": _build_peer_configuration(config),
        "__SERVER_ADDRESS__": config.server_address,
        "__SERVER_PRIVATE_KEY_PARAMETER_NAME__": private_key_parameter_name,
        "__VPC_CIDR__": vpc_cidr,
        "__WIREGUARD_CIDR__": config.wireguard_cidr,
    }

    for placeholder, value in replacements.items():
        template = template.replace(placeholder, value)

    remaining = sorted(set(re.findall(r"__[A-Z][A-Z0-9_]*__", template)))
    if remaining:
        raise ValueError("부팅 스크립트에 치환되지 않은 항목이 있습니다: " + ", ".join(remaining))

    return template


class WireGuardGateway(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: VpnConfig,
        vpc_cidr: str,
        vpc_id: pulumi.Input[str],
        public_subnet_id: pulumi.Input[str],
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        super().__init__(
            "mate:components:WireGuardGateway",
            name,
            None,
            opts,
        )

        role = aws.iam.Role(
            f"{name}-role",
            name=context.resource_name("vpn-role"),
            assume_role_policy=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Principal": {
                                "Service": "ec2.amazonaws.com",
                            },
                            "Action": "sts:AssumeRole",
                        }
                    ],
                }
            ),
            tags=context.resource_tags("vpn-role"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        private_key_parameter = aws.ssm.Parameter(
            f"{name}-server-private-key",
            name=f"/mate/{context.stack}/vpn/server-private-key",
            description="WireGuard gateway server private key",
            type="SecureString",
            tier="Standard",
            allowed_pattern=r"^[A-Za-z0-9+/]{43}=$",
            value_wo=config.server_private_key,
            value_wo_version=1,
            tags=context.resource_tags("vpn-server-private-key"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        instance_policy = aws.iam.RolePolicy(
            f"{name}-instance-policy",
            name=context.resource_name("vpn-instance-policy"),
            role=role.name,
            policy=private_key_parameter.arn.apply(
                lambda parameter_arn: json.dumps(
                    {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Sid": "ReadWireGuardServerPrivateKey",
                                "Effect": "Allow",
                                "Action": "ssm:GetParameter",
                                "Resource": parameter_arn,
                            },
                            {
                                "Sid": "ManageInstanceWithSystemsManager",
                                "Effect": "Allow",
                                "Action": [
                                    "ssm:DescribeAssociation",
                                    "ssm:GetDeployablePatchSnapshotForInstance",
                                    "ssm:GetDocument",
                                    "ssm:DescribeDocument",
                                    "ssm:GetManifest",
                                    "ssm:ListAssociations",
                                    "ssm:ListInstanceAssociations",
                                    "ssm:PutInventory",
                                    "ssm:PutComplianceItems",
                                    "ssm:PutConfigurePackageResult",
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
                        ],
                    }
                )
            ),
            opts=pulumi.ResourceOptions(parent=self),
        )

        instance_profile = aws.iam.InstanceProfile(
            f"{name}-instance-profile",
            name=context.resource_name("vpn-instance-profile"),
            role=role.name,
            tags=context.resource_tags("vpn-instance-profile"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        security_group = aws.ec2.SecurityGroup(
            f"{name}-security-group",
            name=context.resource_name("vpn-security-group"),
            description="Allow WireGuard and explicitly required outbound traffic",
            vpc_id=vpc_id,
            revoke_rules_on_delete=True,
            tags=context.resource_tags("vpn-security-group"),
            opts=pulumi.ResourceOptions(parent=self),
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
            opts=pulumi.ResourceOptions(parent=self),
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
            opts=pulumi.ResourceOptions(parent=self),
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
            opts=pulumi.ResourceOptions(parent=self),
        )

        instance = aws.ec2.Instance(
            f"{name}-instance",
            ami=config.ami_id,
            instance_type=config.instance_type,
            subnet_id=public_subnet_id,
            associate_public_ip_address=True,
            vpc_security_group_ids=[security_group.id],
            iam_instance_profile=instance_profile.name,
            source_dest_check=False,
            monitoring=False,
            credit_specification=aws.ec2.InstanceCreditSpecificationArgs(
                cpu_credits="standard",
            ),
            metadata_options=aws.ec2.InstanceMetadataOptionsArgs(
                http_endpoint="enabled",
                http_tokens="required",
                http_put_response_hop_limit=1,
            ),
            root_block_device=aws.ec2.InstanceRootBlockDeviceArgs(
                volume_size=8,
                volume_type="gp3",
                encrypted=True,
                delete_on_termination=True,
                tags=context.resource_tags("vpn-root-volume"),
            ),
            user_data=private_key_parameter.name.apply(
                lambda parameter_name: _build_user_data(
                    config=config,
                    region=context.region,
                    private_key_parameter_name=parameter_name,
                    vpc_cidr=vpc_cidr,
                )
            ),
            user_data_replace_on_change=True,
            tags=context.resource_tags("vpn"),
            opts=pulumi.ResourceOptions(
                parent=self,
                # 부팅 스크립트가 바뀌면 서버가 교체되어, 서버에 직접 넣은 VPN 연결과
                # 전달 규칙이 사라진다. 스크립트는 새로 만들 때만 쓴다.
                ignore_changes=["user_data"],
                depends_on=[
                    instance_policy,
                    wireguard_ingress,
                    http_egress,
                    https_egress,
                ],
            ),
        )

        elastic_ip = aws.ec2.Eip(
            f"{name}-elastic-ip",
            domain="vpc",
            tags=context.resource_tags("vpn-elastic-ip"),
            opts=pulumi.ResourceOptions(parent=self),
        )

        aws.ec2.EipAssociation(
            f"{name}-elastic-ip-association",
            allocation_id=elastic_ip.id,
            instance_id=instance.id,
            opts=pulumi.ResourceOptions(parent=self),
        )

        self.instance_id = instance.id
        self.public_ip = elastic_ip.public_ip
        self.security_group_id = security_group.id
        self.private_key_parameter_name = private_key_parameter.name
        self.private_key_parameter_arn = private_key_parameter.arn

        self.register_outputs(
            {
                "instanceId": self.instance_id,
                "publicIp": self.public_ip,
                "securityGroupId": self.security_group_id,
                "privateKeyParameterName": self.private_key_parameter_name,
                "privateKeyParameterArn": self.private_key_parameter_arn,
            }
        )
