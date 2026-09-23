# Backend 테스트 배포 운영

## 책임과 실행 순서

Backend 저장소의 dev push는 GitHub-hosted 검증 → GHCR 이미지 게시 → VM의
`sudo -n /usr/local/sbin/mate-deploy test <image@sha256:digest>` 순서로 실행한다.
PR과 main push는 검증만 하며 운영 자동 배포는 없다.

VM 설치 파일은 root가 소유한다. 배포 runner는 테스트 배포 명령만 사용하고 Docker
socket 권한이나 임의 root 실행 권한을 받지 않는다. runner label 자체는 접근 통제가
아니므로 저장소와 workflow 쓰기 권한을 신뢰된 팀원으로 제한해야 한다.

앱 설정은 Backend가 Parameter Store에서 직접 읽는다. Python 설정 변환기는 사용하지 않는다.
테스트 서버는 Spring dev 프로필이며 자동화 테스트의 test 프로필과 구분한다.

## 첫 실행 전 준비

- 테스트 PostgreSQL과 Mailpit, HAProxy가 실행되어 있어야 한다.
- RolesAnywhere identity는 `/etc/mate/test/identity`에 설치하고 앱 UID 10001의 접근을 확인한다.
- root의 GHCR 읽기 인증과 Backend의 필수 Parameter Store 설정을 준비한다. 비밀값을 출력하지 않는다.
- 공통 Compose가 사용하는 `/etc/mate/rds-ca-bundle.pem` 공개 인증서가 필요하다.
- `/opt/mate/ops/runtime/logback-spring.xml`을 설치한다. 앱은 읽기 전용 컨테이너에서
  콘솔로만 로그를 출력하고 Docker local 로그 드라이버가 회전·보관한다.
- Mac의 dev 실행은 Backend YAML 기본값대로 Flyway를 끈다. 테스트 VM에서는
  `backend-test.yaml`의 `SPRING_FLYWAY_ENABLED=true`로만 활성화한다.
  운영은 Backend `application-prod.yml`의 Flyway 활성화 설정을 그대로 사용한다.
  공통 Compose와 배포 스크립트는 Flyway 값을 덮어쓰지 않는다.
  운영 적용 전 앱 계정의 DDL 권한과 기존 테이블 소유권을 확인해야 한다.
  `prod-roles.sql`은 새 운영 DB에서 앱과 Flyway가 동일한 비관리자 계정을 사용하도록
  구성한다. `ops/database/bootstrap-prod.py`가 SSM 비밀번호 연결과 TLS/DDL을 검증한다.
  기존 테이블 소유권은 자동 변경하지 않는다. 실제 Flyway migration 검증은 별도다.
- migration은 앱 rollback과 함께 되돌아가지 않는다. 기존 버전과 호환되는 schema 변경을 사용한다.

검토한 ops 디렉터리를 VM으로 전달한 후 `sudo python3 <전달 경로>/install.py --update`로
설치한다. 이 명령은 여러 운영 파일을 갱신하므로 전체 변경을 검토한 경우에만 사용한다.
두 파일만 수정했다면 해당 파일만 `sudo install -o root -g root -m 644`로 교체한다.
설정 설치 자체는 앱을 재시작하지 않는다.

## 배포와 완료 판단

1. 현재 HAProxy map에서 test의 활성 슬롯을 읽는다.
2. 반대 슬롯이 실행 중이면 덮어쓰지 않고 중단한다.
3. 지정한 이미지 digest로 새 슬롯을 시작한다.
4. Backend readiness와 HAProxy backend health가 통과하면 test 경로만 전환한다.
5. 기존 슬롯의 연결이 끝나길 기다린 뒤 SIGTERM을 보내고 종료를 확인한다.

성공은 `DEPLOYED`와 종료 코드 0이다. `DRAIN_PENDING`은 이미 새 버전으로 전환됐지만
이전 슬롯 종료가 완료되지 않은 상태이며 성공으로 취급하지 않는다.
배포 실패만 재실행할 때는 GitHub Actions의 실패 job 재실행을 사용한다. 이전 성공 실행을
재실행하면 이전 이미지가 배포될 수 있으므로 commit과 digest를 먼저 확인한다.

## 읽기 전용 확인

VM에서 실행한다. green/blue 중 실제 활성 슬롯을 확인해서 조회한다.

```bash
sudo cat /opt/mate/proxy/maps/routes.map
sudo docker ps --filter name=mate-test
curl --fail http://127.0.0.1:18210/actuator/health/readiness
curl --fail http://127.0.0.1:18211/actuator/health/readiness
```

비활성 슬롯의 응답 실패는 정상일 수 있다. test 프록시는 `127.0.0.1:18081`이며
인증 없는 요청의 401 응답은 앱 연결 확인일 뿐 기능 검증을 대신하지 않는다.
로그는 `sudo docker logs --tail 100 mate-test-green` 등으로 VM에서 확인한다.
로그를 외부에 공유하기 전 token, URL query, 개인정보가 없는지 확인한다.

## 실패와 복구

- 컨테이너 부재: 첫 배포에서는 정상이다. Docker 연결·권한 오류와 구분한다.
- Docker 실행 오류: 현재 배포 도구는 상세 출력을 숨기며 별도 보호 로그 파일을 저장하지 않는다.
  root의 이미지 pull과 필수 bind 파일 존재를 먼저 확인한다.
- readiness 실패: 새 슬롯 로그를 확인한다. 현재 라우팅은 유지되지만 migration은 이미
  적용됐을 수 있으므로 DB를 임의 초기화하거나 자동 rollback하지 않는다.
- 미완료 drain/중단: map, 양쪽 슬롯, 실제 실행 프로세스를 확인한다. 실행 중 슬롯이나
  lock 파일을 삭제해서 우회하지 않는다. 필요 시 검토 후 `mate-deploy test --finish-drain`을 사용한다.
- 앱 rollback: 이전에 승인된 이미지 digest를 동일 배포 명령에 전달한다. schema 호환성을
  먼저 확인하며, 운영 DB 복원은 별도 승인·절차로 수행한다.
- 라우팅 파일 쓰기 실패: 원본 map 복원을 시도한 뒤 현재 디스크 map에 HAProxy를 맞춰
  전체 map 일치를 검증한다. 복원이 실패하면 새 경로가 유지될 수도 있다.
  `RECOVERY_REQUIRED`는 영속화 또는 일치 검증 실패를 뜻하며 배포 성공이 아니다.
  두 컨테이너를 유지한 채 관리자 소켓의 `show map`과 디스크 map을 확인하고, 디스크 오류를
  해결한 뒤 검토한 map을 영속화하고 HAProxy와 일치시킨다. 확인 전 재배포·프록시 재시작·
  슬롯 종료를 하지 않는다. 기존 map 불일치는 다음 슬롯 전환을 차단한다.

## 완료 검증 범위

사용자 확인으로 VM 테스트 Backend HTTPS 배포와 Google 재가입이 성공했다.
최근 배포에서 blue/green 교대와 이전 컨테이너의 SIGTERM 종료를 확인했다.
이는 기존 VM 배포의 확인 기록이며, 이 분리 worktree를 다시 배포한 결과는 아니다.
지속 부하 중 무손실과 rollback 실검증은 아직 수행하지 않았다.

첫 배포 성공만으로 무중단 재배포가 검증되지는 않는다. 두 번째 배포에서는 지속 요청 중
슬롯 전환, 새 슬롯 readiness, 이전 슬롯 종료, migration 재적용 없음까지 확인해야 한다.
이미지나 설정의 rollback 실검증도 별도로 기록한다. AI/OCR·Pipeline 연동은 별도 범위다.
