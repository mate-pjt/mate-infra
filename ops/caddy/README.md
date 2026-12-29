# Mate 공개 경로

두 API는 Cartify와 공유하는 EC2의 Caddy에서 HTTPS를 처리한다.
운영은 18080, 테스트는 18081을 쓴다. Mailpit은 Cloudflare Access와 Tunnel에 남긴다.

- Caddy 호스트의 기존 Caddyfile에 `mate.caddy` 내용을 추가했다. Cartify 배포 시에도 두 블록을 보존한다. HAProxy가 읽는 `CF-Connecting-IP`는 Caddy가 직접 연결한 클라이언트 주소로 덮어쓴다.
- VPN EC2 보안 그룹은 TCP 18080~18081을 Caddy 사설 IP 10.50.0.209/32에만 허용한다. 이 규칙은 AWS에서 직접 관리한다.
- VPN EC2에서 `vpn-forward.sh`는 `/usr/local/sbin/mate-api-forward`에 둔다. `mate-api-forward.service`를 활성화하면 wg0 시작 시 전달 규칙을 추가한다.
- mate-service에서는 `mate-api@.socket`과 `mate-api@.service`를 /etc/systemd/system에 두고 두 포트의 소켓을 활성화한다. Caddy에서만 연결을 받아 기존 로컬 HAProxy로 넘긴다.
- shared의 `edge:apiProxyIpv4`가 두 DNS 전용 A 레코드의 주소다. 최초 전환은 관리 화면에서 했다. 다음 Pulumi 적용 전 Cloudflare 인증과 두 레코드의 실제 ID를 대조한다. 관리 화면에서 ID가 바뀌었으면 먼저 상태를 맞춰야 한다.

복구할 때는 두 레코드를 원래 Tunnel의 프록시 CNAME으로 돌리고 shared의 `edge:apiProxyIpv4`를 제거한다. DNS 캐시가 남아 있는 동안 Caddy 경로를 유지한다.

## 운영 화면 (`mate-bid.com`)

화면은 `mate-service`의 `mate-web` 컨테이너(127.0.0.1:18090)에서 돈다. API와 같은 길(Caddy → VPN EC2 → `mate-service`)을 쓰고 HAProxy는 거치지 않는다. 18082는 Airflow API가 쓰므로 화면에 쓰거나 전달 범위에 넣지 않는다. 테스트 화면은 아래 "테스트 화면" 절을 따른다.

처음 한 번, 이 순서로 연결한다. 앞 단계가 확인된 뒤에만 다음으로 간다.

1. mate-dev에서 `ops/web/deploy-web.sh <커밋>`을 실행한다. `mate-service`에서 `curl http://127.0.0.1:18090/qna`가 200인지 본다.
2. `mate-service`에서 `systemctl enable --now mate-api@18090.socket`을 실행한다. 이 소켓은 Caddy 주소만 받는다.
3. VPN EC2에 새 `vpn-forward.sh`를 설치하고 실행한다. 기존 규칙은 그대로 두고 18090 규칙만 더한다.
4. VPN EC2 보안 그룹에 Caddy 사설 IP(10.50.0.209/32)의 TCP 18090을 허용한다. AWS에서 직접 관리한다.
5. Cloudflare에서 `mate-bid.com`과 `www`를 DNS 전용 A 레코드로 만들어 `edge:apiProxyIpv4` 주소로 보낸다. 인증서를 발급하려면 이 레코드가 Caddy 설정보다 먼저 있어야 한다. Pulumi에는 아직 없고 관리 화면에서 관리한다.
6. Caddy 호스트에 `mate.caddy`의 `mate-bid.com`, `www.mate-bid.com` 블록을 추가하고 검증한 뒤 reload한다. Cartify 블록은 건드리지 않는다.

내릴 때는 6번 블록을 지우고 reload한다. API에는 영향이 없다.

## 테스트 화면 (`dev.mate-bid.com`)

`deploy-web.sh test <커밋>`으로 `mate-web-test` 컨테이너(127.0.0.1:18092)에 띄운다. 운영 화면과 같은 길을 쓰고 포트만 18092다. 연결하는 순서도 위와 같다.

1. `deploy-web.sh test <커밋>`을 실행하고 `mate-service`에서 `curl http://127.0.0.1:18092/qna`가 200인지 본다.
2. `mate-service`에서 `systemctl enable --now mate-api@18092.socket`을 실행한다.
3. VPN EC2에 새 `vpn-forward.sh`를 설치하고 실행한다. 18092 규칙만 더해진다.
4. VPN EC2 보안 그룹에 Caddy 사설 IP(10.50.0.209/32)의 TCP 18092를 허용한다.
5. Cloudflare에서 `dev`의 CNAME(옛 Vercel)을 지우고 `edge:apiProxyIpv4` 주소의 DNS 전용 A 레코드로 만든다.
6. Caddy 호스트에 `mate.caddy`의 `dev.mate-bid.com` 블록만 추가하고 검증한 뒤 reload한다.

내릴 때는 6번 블록만 지우고 reload한다. 운영 화면과 API에는 영향이 없다.
