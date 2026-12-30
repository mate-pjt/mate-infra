# Backend VM 초기화와 이미지 준비

검토한 checkout을 Linux VM으로 전달하고 root로 `python3 ops/install.py`를 실행한다.
기존 설치 갱신에는 `--update`가 필요하다. 설치는 서비스를 시작하거나 신원을 생성하지 않는다.
GID 10001의 runtime 그룹과 앱 UID 10001이 읽을 수 있는 환경별 Roles Anywhere 신원,
공개 RDS CA 파일, 테스트 DB 관리자 암호 파일을 별도로 준비한다.
배포 runner의 sudo 권한과 GHCR 읽기 인증도 사전에 검토·설정해야 한다.

설치 경로의 모든 기존 부모·중간 디렉터리와 대상 파일은 root 소유이며 group/other
쓰기 권한이 없어야 한다. symlink와 대상 파일의 hard link도 거절한다. 위험한 기존 경로는
자동 chown으로 복구하지 않고 설치 전에 중단한다. 관리자가 소유권·내용을 확인하고
신뢰할 경로를 별도 준비한 뒤 다시 실행한다. 새 파일은 제한된 임시 파일로 작성하고
root 소유와 최종 권한을 지정한 뒤 교체한다.

```bash
sudo docker compose -p mate-test-db -f /opt/mate/ops/compose/test-database.yaml up -d
sudo docker compose -p mate-test-mail -f /opt/mate/ops/compose/test-mailpit.yaml up -d
sudo docker compose -p mate-edge -f /opt/mate/ops/compose/proxy.yaml up -d proxy
```

HTTPS 진입점과 Tunnel token은 외부 선행 조건이다. 선택적 `edge` profile은 해당 준비가
끝난 뒤 사용한다. Pulumi의 선택적 `edge` 구성은 Tunnel과 API DNS를 정의하지만,
VM 설치·배포 명령은 Cloudflare 리소스나 DNS를 생성하지 않는다.
설정과 공개 기본값은 [인프라 설정](configuration.md)을 따른다.

빈 `mate_test` DB에 `ops/database/test-roles.sql`을 관리자로 실행한다.
`mate_test_app` 하나로 API와 Flyway를 실행하며 암호는 `psql`의 `\password`로 지정한다.
기존 테이블 소유권은 자동 이전하지 않는다. 운영도 `prod-roles.sql`의 전용 앱
계정이 시작 시 Flyway를 실행한다. 새 운영 DB는 `ops/database/bootstrap-prod.py`로
SSM 비밀번호 연결과 TLS/DDL 검증을 수행한다. 빈 DB만 허용하며 기존 스키마를
자동 이전하지 않는다. 실행 조건은 [운영 준비 기록](production-readiness-2026-09-23.md)을 따른다.

Mailpit은 VM loopback 및 WireGuard 주소의 SMTP 1025와 UI 8025에만 노출하며 최대 500개 메일을 보관한다.
test Parameter Store의 `spring.mail.host=10.60.0.2`, `spring.mail.port=1025`와 배포의
허용 주소가 일치해야 한다. SMTP 인증·TLS·중계·자동 전달은 설정하지 않는다.
기본 bridge 네트워크이므로 컨테이너 외부 통신 자체를 차단하는 구성은 아니다.

Backend 저장소에서 `.agents/bin/gradle-safe`로 검증한 bootJar를 `app.jar`로 준비하고,
`ops/runtime/Dockerfile`, `.dockerignore`와 함께 별도 빌드 컨텍스트에 넣는다.
Spring Parameter Store 직접 연동을 검증한 jar만 사용한다. 이미지에 설정·비밀값을 넣지 않는다.
Java를 직접 실행하고 VM에 설치한 console Logback 설정을 읽기 전용으로 mount한다.
VM의 Python 설치·배포 도구는 계속 사용한다.

이후 배포·drain·복구 절차와 검증 한계는 [Backend 배포](backend-deployment.md)를 따른다.

## VPN을 통한 VM 관리 접속

VPN 피어 간 신규 연결은 Mac `10.60.0.3/32`에서 VM `10.60.0.2/32`의 TCP
`22,15432,1025,8025,8100`(SSH·테스트 DB·메일·공유 OCR)으로만 허용한다.
반대 방향은 해당 연결의 응답만 허용한다.
SSH 22번은 터널 내부의 VM 관리 경로이며, EC2의 공개 보안 그룹에 TCP 22번을 열지 않는다.
VM의 SSH 키 인증과 관리자 권한은 별도로 확인하며 runner 자동 배포 자체는 SSH를 사용하지 않는다.

규칙 원본은 `mate_infra/scripts/wireguard_bootstrap.sh`의 `PostUp`/`PostDown`이다.
새 EC2의 user data가 `/etc/wireguard/wg0.conf`를 생성하고 WireGuard 서비스를 자동 시작하도록
설정한다. 기존 EC2를 재부팅하거나 중지 후 시작하면 저장된 설정으로 규칙을 다시 적용하고,
인스턴스를 재생성하면 코드에 기록된 user data가 설정을 다시 만든다.
코드만 수정하고 아직 적용하지 않은 기존 EC2는 재부팅해도 새 SSH 규칙을 받지 않는다.

이미 만든 VPN EC2에는 스크립트 변경이 적용되지 않는다(`ignore_changes=["user_data"]`).
mate-dev와 Cartify의 VPN 연결·전달 규칙은 서버에만 있어서, 서버가 교체되면 사라지기 때문이다.
- 연결을 끊거나 키를 바꿀 때는 코드의 `vpn:peers`만 고치면 안 된다. 서버의 실행 중인 WireGuard와
  `/etc/wireguard/wg0.conf`에서도 그 키를 지우고, `wg show wg0 peers`에 없는지 확인한다.
  Mac mini 연결은 `cartify-mini-mate.service`가 따로 넣으므로 이 서비스도 함께 끈다.
- `vpn:listenPort`는 서버와 보안 그룹을 함께 바꾸는 별도 작업으로만 바꾼다.

교체가 필요하면 서버에만 있는 규칙을 먼저 옮길 준비를 하고 이 설정을 잠시 뺀다.
그때는 먼저 `AWS_PROFILE=mate-admin pulumi preview --stack shared --diff`로 EC2 및 EIP 연결 변경을
확인한다. 기존 EIP와 서버 키가 유지되는지, 다른 자원의 변경이 섞이지 않았는지 검토하고
VPN 중단 승인을 받은 뒤에만 적용한다. 새 EC2의 부팅·패키지 설치·SSM 키 조회 실패로 중단이
길어질 수 있으며, SSH 규칙만 갱신하려고 전체 user data를 기존 서버에서 수동 재실행하지 않는다.
preview는 실제 규칙이나 서버를 변경하지 않으며, 적용 후 VPN 재연결과 SSH 접속을 별도 검증한다.

## MAT-269 maintenance 작업본 인수 제한

새 maintenance 코드의 최초 설치·legacy epoch 채택·운영 전환은 아직 승인/검증되지 않았다.
보완 전 unpaused/due DAG와 full gate가 scheduler exit 1을 일으켰으며, 이 실패 기록은 보존한다.
사용자 승인으로 scheduler 하나의 정상 종료 receipt와 같은 ID 재기동·새 heartbeat 검증을 추가했다.
shipping 실이미지의 기능 경로와 Backend JVM/init·probe, HAProxy 격리 검증은 통과했다.
amd64 이미지의 arm64 실행 및 2-worker fixture라는 한계와 독립 TEST·REVIEW 결과는 계획서 §18–20에 기록했다.
최종 Backend JAR의 후속 검증도 통과했지만 최초 설치·epoch 채택·운영 전환 승인과 실제 환경 확인을 대신하지 않는다.

향후 승인된 버전에서도 incomplete `prod-maintenance.json`, `prod-release.json` 또는
`ops-installation.json`과 Pipelines non-ready 기록이 있으면 자동 재실행하지 않는다.
정확한 operation, 남은 probe/old/candidate 컨테이너 ID, 실제 gate identity, route와 epoch
floor, scheduler의 원래/현재 restart 정책과 StartedAt/RestartCount, 정상 종료 receipt를 읽고
구체적인 forward fix를 별도 검토한다. `restoring-admission`은 이미 open일 수
있으므로 다시 close/stop/old rollback하지 않는다. secret/env/업무 payload나 전체 로그를
인수 기록에 복사하지 않고 필요한 상태 marker만 남긴다.

`owned_pauses`가 비어 있지 않으면 배포가 멈춘 수집 DAG가 아직 꺼져 있을 수 있다. gate가 열리고
scheduler가 정상인 것을 확인한 뒤 그 목록의 DAG만 다시 켠다. 목록에 없는 DAG는 원래 꺼져 있던 것이다.

`scheduler-term-intent` 이후에도 exit 1/137·OOM·실행 변경·미확정 결과는 정상 종료가 아니다.
`scheduler-start-intent` 이후에는 수집이 재개됐을 수 있다. scheduler나 old Backend를 자동으로
다시 시작하거나 gate를 다시 닫지 않는다. `scheduler-restart-restored`도 ledger/Pipelines 기록과
최종 journal이 모두 완료되기 전에는 운영 성공을 뜻하지 않는다.

## MAT-276 테스트 Backend 전환 실패

테스트 배포는 HTTP를 빈 슬롯으로 닫고, 전역 source Job pending 0을 확인한 뒤 exact old를
TERM한다. old 정상 종료 → app DB session 0 → 새 snapshot의 pending 0 이후에만 candidate를
시작한다. `test --finish-drain`과 incomplete journal의 자동 재실행은 거절한다.

관리자는 `/opt/mate/state/test-cutover.json`의 operation/phase/identity/receipt와
`test-cutover-installation.json`의 pair hash를 보호된 환경에서 확인한다. 원문·credential은
기록하지 않는다. route-close 뒤 실패하면 old가 아직 쓰고 있을 수 있다.
`candidate-start-intent` 이후 실패하면 migration/새 쓰기 또는 HTTP 재개가 이미 있었을 수 있다.
이때 이전 이미지 시작/route rollback/강제 종료/자동 재처리를 하지 않는다.

journal 삭제·수동 complete·과거 Actions run 재실행은 복구가 아니다. 총괄과 독립 검토자가
실행 identity, DB 완료 증거, route, schema 경계를 확인한 forward 복구만 검토한다.
DB probe는 고정 앱 역할/local socket으로만 접속한다. 인증이나 catalog가 UNKNOWN이면
비밀번호 탐색·admin fallback·pg_hba/role 수정을 하지 않고 멈춘다.

두 파일 전달·lock 수명·백업·설치 인수는 [최소 전달 절차](backend-deployment.md#mat-276-test-전용-두-파일-최소-전달-관리자-실행-이-pr에서는-미실행)를 따른다.
운영 maintenance/Pipelines 복구 절차는 이 test journal의 영향을 받지 않는다.
