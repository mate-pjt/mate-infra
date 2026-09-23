import pulumi
import pulumi_cloudflare as cloudflare

from mate_infra.config.edge import EdgeConfig
from mate_infra.context import DeploymentContext


def tunnel_ingress(config: EdgeConfig) -> list[dict[str, str]]:
    """공개하도록 선택한 API만 VM의 HAProxy로 전달한다."""
    rules = []
    if config.publish_prod_api:
        rules.append(
            {
                "hostname": f"api.{config.domain}",
                "service": "http://127.0.0.1:18080",
            }
        )
    if config.publish_test_api:
        rules.append(
            {
                "hostname": f"api-test.{config.domain}",
                "service": "http://127.0.0.1:18081",
            }
        )
    rules.append({"service": "http_status:404"})
    return rules


class Edge(pulumi.ComponentResource):
    def __init__(
        self,
        name: str,
        *,
        context: DeploymentContext,
        config: EdgeConfig,
        opts: pulumi.ResourceOptions | None = None,
    ) -> None:
        if context.stack != "shared":
            raise ValueError("공통 API Tunnel은 shared에서만 관리합니다.")

        super().__init__("mate:components:Edge", name, None, opts)
        options = pulumi.ResourceOptions(parent=self)

        # 기존 선언과 이름·타입·부모 관계를 유지한다. 실제 상태 대응은 적용 전에 확인한다.
        tunnel = cloudflare.ZeroTrustTunnelCloudflared(
            f"{name}-tunnel",
            account_id=config.account_id,
            name=context.resource_name("backend-tunnel"),
            config_src="cloudflare",
            opts=options,
        )

        rules = tunnel_ingress(config)
        cloudflare.ZeroTrustTunnelCloudflaredConfig(
            f"{name}-tunnel-config",
            account_id=config.account_id,
            tunnel_id=tunnel.id,
            config={"ingresses": rules},
            opts=options,
        )

        for rule in rules:
            if "hostname" not in rule:
                continue
            cloudflare.DnsRecord(
                f"{name}-{rule['hostname'].split('.')[0]}",
                zone_id=config.zone_id,
                name=rule["hostname"],
                type="CNAME",
                content=tunnel.id.apply(lambda identifier: f"{identifier}.cfargotunnel.com"),
                proxied=True,
                ttl=1,
                opts=options,
            )

        token = cloudflare.get_zero_trust_tunnel_cloudflared_token_output(
            account_id=config.account_id,
            tunnel_id=tunnel.id,
            opts=pulumi.InvokeOptions(parent=self),
        )
        self.tunnel_id = tunnel.id
        self.tunnel_token = pulumi.Output.secret(token.token)
        self.register_outputs(
            {
                "tunnelId": self.tunnel_id,
                "tunnelToken": self.tunnel_token,
            }
        )


def create_mail_from_dns(
    *,
    name: str,
    edge_config: EdgeConfig,
    email_domain: str,
    records: pulumi.Output[list[dict]],
) -> None:
    if email_domain != edge_config.domain:
        raise ValueError("메일 도메인과 Cloudflare 도메인이 일치해야 합니다.")

    for index, record_type in enumerate(("MX", "TXT")):
        record = records.apply(lambda values, i=index: values[i])

        cloudflare.DnsRecord(
            f"{name}-{record_type.lower()}",
            zone_id=edge_config.zone_id,
            name=record.apply(lambda item: item["name"]),
            type=record_type,
            content=record.apply(lambda item: item["content"]),
            priority=record.apply(lambda item: item.get("priority")),
            proxied=False,
            ttl=300,
        )


def create_dkim_dns(
    *,
    name: str,
    edge_config: EdgeConfig,
    email_domain: str,
    records: pulumi.Output[list[dict]],
) -> None:
    if email_domain != edge_config.domain:
        raise ValueError("메일 도메인과 Cloudflare 도메인이 일치해야 합니다.")

    for index in range(3):
        record = records.apply(lambda values, i=index: values[i])

        cloudflare.DnsRecord(
            f"{name}-{index}",
            zone_id=edge_config.zone_id,
            name=record.apply(lambda item: item["name"]),
            type="CNAME",
            content=record.apply(lambda item: item["content"]),
            proxied=False,
            ttl=300,
        )
