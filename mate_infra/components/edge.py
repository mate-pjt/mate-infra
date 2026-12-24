from typing import Any

import pulumi
import pulumi_cloudflare as cloudflare

from mate_infra.config.edge import EdgeConfig
from mate_infra.context import DeploymentContext


def tunnel_ingress(
    config: EdgeConfig, *, mailpit_aud: pulumi.Input[str] | None = None
) -> list[dict[str, Any]]:
    """API와 Access 토큰 검증이 설정된 Mailpit만 공개 경로에 포함한다."""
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
    if config.mailpit_access is not None:
        if mailpit_aud is None or (isinstance(mailpit_aud, str) and not mailpit_aud.strip()):
            raise ValueError("Mailpit은 Access application audience 없이 공개할 수 없습니다.")
        rules.append(
            {
                "hostname": f"mailpit.{config.domain}",
                "service": "http://127.0.0.1:8025",
                # API에 적용하지 않는다. Mailpit의 웹 UI/API/WebSocket 전체를 보호한다.
                "origin_request": {
                    "access": {
                        "required": True,
                        "team_name": config.mailpit_access.team_name,
                        "aud_tags": [mailpit_aud],
                    }
                },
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

        if config.mailpit_access is not None:
            identity_provider = cloudflare.get_zero_trust_access_identity_provider(
                account_id=config.account_id,
                identity_provider_id=config.mailpit_access.identity_provider_id,
                opts=pulumi.InvokeOptions(parent=self),
            )
            if identity_provider.type != "onetimepin":
                raise ValueError("Mailpit 로그인 공급자는 기존 One-time PIN이어야 합니다.")

        # 기존 선언과 이름·타입·부모 관계를 유지한다. 실제 상태 대응은 적용 전에 확인한다.
        tunnel = cloudflare.ZeroTrustTunnelCloudflared(
            f"{name}-tunnel",
            account_id=config.account_id,
            name=context.resource_name("backend-tunnel"),
            config_src="cloudflare",
            opts=options,
        )

        mailpit_app = None
        self.mailpit_url = None
        if config.mailpit_access is not None:
            access = config.mailpit_access
            # UI에서 먼저 만든 자원은 기존 Edge 부모 아래 import한 뒤 적용한다.
            # 접근 보호를 실수로 없애지 못하도록 두 자원 모두 삭제 보호한다.
            access_options = pulumi.ResourceOptions(parent=self, protect=True)
            mailpit_policy = cloudflare.ZeroTrustAccessPolicy(
                f"{name}-mailpit-policy",
                account_id=config.account_id,
                name="Mailpit Team Only",
                decision="allow",
                session_duration=access.session_duration,
                includes=[{"email": {"email": email}} for email in access.allowed_emails],
                # includes는 OR다. 인증 방식은 AND 조건에 넣어 이메일 우회를 막는다.
                requires=[{"login_method": {"id": access.identity_provider_id}}],
                opts=access_options,
            )
            mailpit_app = cloudflare.ZeroTrustAccessApplication(
                f"{name}-mailpit-access",
                account_id=config.account_id,
                name="Mate Test Mailpit",
                type="self_hosted",
                domain=f"mailpit.{config.domain}",
                destinations=[{"type": "public", "uri": f"mailpit.{config.domain}"}],
                allowed_idps=[access.identity_provider_id],
                auto_redirect_to_identity=True,
                allow_authenticate_via_warp=False,
                session_duration=access.session_duration,
                policies=[{"id": mailpit_policy.id, "precedence": 1}],
                opts=access_options,
            )
            self.mailpit_url = f"https://mailpit.{config.domain}"

        rules = tunnel_ingress(config, mailpit_aud=mailpit_app.aud if mailpit_app else None)
        tunnel_configuration = cloudflare.ZeroTrustTunnelCloudflaredConfig(
            f"{name}-tunnel-config",
            account_id=config.account_id,
            tunnel_id=tunnel.id,
            config={"ingresses": rules},
            opts=options,
        )

        # 전환 중 기존 DNS 캐시와 롤백을 위해 API Tunnel 경로는 유지한다.
        tunnel_target = tunnel.id.apply(lambda identifier: f"{identifier}.cfargotunnel.com")
        for rule in rules:
            if "hostname" not in rule:
                continue
            # Mailpit DNS는 Access 앱과 JWT 검증이 붙은 Tunnel 설정 완료 후 생성한다.
            dns_options = options
            if rule["hostname"] == f"mailpit.{config.domain}":
                dns_options = pulumi.ResourceOptions(
                    parent=self, depends_on=[mailpit_app, tunnel_configuration]
                )
            label = rule["hostname"].split(".")[0]
            proxy_ip = config.api_proxy_ipv4 if label in ("api", "api-test") else None
            cloudflare.DnsRecord(
                f"{name}-{label}",
                zone_id=config.zone_id,
                name=rule["hostname"],
                type="A" if proxy_ip else "CNAME",
                content=proxy_ip or tunnel_target,
                proxied=proxy_ip is None,
                ttl=60 if proxy_ip else 1,
                opts=dns_options,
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
                "mailpitUrl": self.mailpit_url,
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
