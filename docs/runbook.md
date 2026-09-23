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
