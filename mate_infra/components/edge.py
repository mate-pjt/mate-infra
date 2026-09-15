"""명시적으로 공개한 Backend의 Tunnel과 DNS만 관리한다."""

import pulumi
import pulumi_cloudflare as cloudflare

from mate_infra.config.edge import EdgeConfig
from mate_infra.context import DeploymentContext


def tunnel_ingress(config: EdgeConfig) -> list[dict[str, str]]:
    """호스트 VM의 루프백 HAProxy만 원본으로 사용하고 나머지는 거절한다."""
    ingress = []
    if config.publish_prod_api:
        ingress.append({"hostname": f"api.{config.domain}", "service": "http://127.0.0.1:18080"})
    if config.publish_test_api:
        ingress.append(
            {"hostname": f"api-test.{config.domain}", "service": "http://127.0.0.1:18081"}
        )
    return ingress + [{"service": "http_status:404"}]


class Edge(pulumi.ComponentResource):
    def __init__(self, name: str, *, context: DeploymentContext, config: EdgeConfig):
        super().__init__("mate:components:Edge", name, None)
        options = pulumi.ResourceOptions(parent=self)
        tunnel = cloudflare.ZeroTrustTunnelCloudflared(
            f"{name}-tunnel",
            account_id=config.account_id,
            name=context.resource_name("backend-tunnel"),
            config_src="cloudflare",
            opts=options,
        )
        ingress = tunnel_ingress(config)
        cloudflare.ZeroTrustTunnelCloudflaredConfig(
            f"{name}-tunnel-config",
            account_id=config.account_id,
            tunnel_id=tunnel.id,
            config={"ingresses": ingress},
            opts=options,
        )
        for rule in ingress:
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

        # 조회 API의 반환값을 secret으로 감싸 preview/stack output 노출을 막는다.
        token = cloudflare.get_zero_trust_tunnel_cloudflared_token_output(
            account_id=config.account_id,
            tunnel_id=tunnel.id,
            opts=pulumi.InvokeOptions(parent=self),
        )
        self.tunnel_token = pulumi.Output.secret(token.token)
        self.tunnel_id = tunnel.id
        self.register_outputs(
            {
                "tunnelId": tunnel.id,
                "tunnelToken": self.tunnel_token,
            }
        )


def create_email_dns(
    *,
    edge_config: EdgeConfig,
    email_domain: str,
    records: pulumi.Output[list[dict]],
) -> None:
    """알고 있는 DNS 레코드 수만큼 생성하되 이름·내용은 SES 출력을 사용한다."""
    if email_domain != edge_config.domain:
        raise ValueError("SES and Cloudflare domains must match before automatic DNS creation.")
    for index in range(6):
        record = records.apply(lambda values, i=index: values[i])
        cloudflare.DnsRecord(
            f"mate-shared-email-dns-{index}",
            zone_id=edge_config.zone_id,
            name=record.apply(lambda item: item["name"]),
            type=record.apply(lambda item: item["type"]),
            content=record.apply(lambda item: item["content"]),
            priority=record.apply(lambda item: item.get("priority")),
            proxied=False,
            ttl=300,
        )
