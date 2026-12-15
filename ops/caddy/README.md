# Mate API 공개 경로

두 API는 Cartify와 공유하는 EC2의 Caddy에서 HTTPS를 처리한다.
운영은 18080, 테스트는 18081을 쓴다. Mailpit은 Cloudflare Access와 Tunnel에 남긴다.

- Caddy 호스트의 기존 Caddyfile에 `mate.caddy` 내용을 추가했다. Cartify 배포 시에도 두 블록을 보존한다. HAProxy가 읽는 `CF-Connecting-IP`는 Caddy가 직접 연결한 클라이언트 주소로 덮어쓴다.
- VPN EC2 보안 그룹은 TCP 18080~18081을 Caddy 사설 IP 10.50.0.209/32에만 허용한다. 이 규칙은 AWS에서 직접 관리한다.
- VPN EC2에서 `vpn-forward.sh`는 `/usr/local/sbin/mate-api-forward`에 둔다. `mate-api-forward.service`를 활성화하면 wg0 시작 시 전달 규칙을 추가한다.
- mate-service에서는 `mate-api@.socket`과 `mate-api@.service`를 /etc/systemd/system에 두고 두 포트의 소켓을 활성화한다. Caddy에서만 연결을 받아 기존 로컬 HAProxy로 넘긴다.
- shared의 `edge:apiProxyIpv4`가 두 DNS 전용 A 레코드의 주소다. 최초 전환은 관리 화면에서 했다. 다음 Pulumi 적용 전 Cloudflare 인증과 두 레코드의 실제 ID를 대조한다. 관리 화면에서 ID가 바뀌었으면 먼저 상태를 맞춰야 한다.

복구할 때는 두 레코드를 원래 Tunnel의 프록시 CNAME으로 돌리고 shared의 `edge:apiProxyIpv4`를 제거한다. DNS 캐시가 남아 있는 동안 Caddy 경로를 유지한다.
