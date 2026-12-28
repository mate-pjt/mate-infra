# Backend 테스트·운영 배포

## 책임과 실행 순서

Backend 저장소의 dev push는 GitHub-hosted 검증 → GHCR 이미지 게시 → VM의
`sudo -n /usr/local/sbin/mate-deploy test <image@sha256:digest>` 순서로 실행한다.
운영 CI/CD는 main push의 검증·이미지 게시 뒤 별도 prod runner에서
`sudo -n /usr/local/sbin/mate-deploy-prod <image@sha256:digest>`를 실행한다.
운영 배포는 저장소 범위 Actions variable `MATE_PROD_DEPLOY_ENABLED=true`일 때만
활성화한다. 준비 도구는 이 변수를 생성하거나 켜지 않는다. PR은 검증만 수행한다.

VM 설치 파일은 root가 소유한다. test/prod runner는 별도 Unix 계정으로 각자의 환경
배포 명령만 사용하며 Docker socket 권한이나 임의 root 실행 권한을 받지 않는다.
test label은 `mate-deploy`, prod label은 `mate-deploy-prod`다. runner label 자체는 접근 통제가
아니므로 저장소와 workflow 쓰기 권한을 신뢰된 팀원으로 제한해야 한다.

앱 설정은 Backend가 Parameter Store에서 직접 읽는다. Python 설정 변환기는 사용하지 않는다.
테스트 서버는 Spring dev 프로필이며 자동화 테스트의 test 프로필과 구분한다.
운영 서버는 Spring prod 프로필과 `/etc/mate/prod/identity`를 사용한다.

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
MAT-276 test 전환의 두 파일은 아래 전용 최소 수동 전달 순서로 함께 게시한다.
개별 `sudo install`로 교체하거나 전체 installer와 혼용하지 않는다.
설정 설치 자체는 앱을 재시작하지 않는다.

## prod runner의 반복 가능한 로컬 준비

prod는 root 소유의 전용 명령 `/usr/local/sbin/mate-deploy-prod`를 사용한다.
sudoers에는 이 명령 경로만 허용하고 인자 검증은 명령 내부에서 수행한다. C sudo와
sudo-rs 0.2.13에서 경로 뒤에 인자를 지정하지 않으면 그 명령의 모든 인자가 허용되므로,
sudo 정책 검사만으로 digest 형식을 검증했다고 판단하지 않는다.
[sudo-rs 0.2.13 계약](https://github.com/trifectatechfoundation/sudo-rs/blob/v0.2.13/docs/man/sudoers.5.md#L121-L132)과
[C sudo 계약](https://github.com/sudo-project/sudo/blob/main/docs/sudoers.mdoc.in#L1054-L1079)을 따른다.
준비 도구는 C sudo와 확인한 `sudo-rs 0.2.13`/Ubuntu `0.2.13-0ubuntu1.2`를 허용하고,
확인되지 않은 구현은 변경 전에 중단한다.

`ops/prepare_prod_runner.py`는 검토한 ops 디렉터리를 별도로 전달한 뒤 Linux root로 실행한다.
설치된 wrapper·배포 엔진·Compose·로그 설정의 소유권과 경로를 확인하고, 배포 파일이
옆에 있는 검토된 원본과 byte 단위로 일치하는지 검사한다. runner 준비를 위해 배포 코드를
자동 교체하지 않는다. `deploy.py`, `deploy_prod.py`, `compose/backend.yaml`,
`compose/backend-test.yaml`, `runtime/logback-spring.xml`을 준비 도구와 함께 전달해야 한다.
새 prod 전용 명령은 검토한 `deploy_prod.py`를 그대로 root:root 0755로 설치한다.

```bash
# 경로는 전달한 검토본의 실제 경로로 바꾼다. 기본 실행은 읽기 전용 점검이다.
sudo python3 -I /path/to/reviewed/ops/prepare_prod_runner.py
# 점검 후 계정·디렉터리·서비스 정의·prod 명령·sudoers만 준비한다.
sudo python3 -I /path/to/reviewed/ops/prepare_prod_runner.py --apply
```

고정 계정과 private group은 `mate-runner-prod`다. 로그인 암호를 잠그고 nologin shell을
사용한다. 홈 `/var/lib/mate-actions-prod`와 하위 `runner`는 해당 계정 소유의 0700이며,
UID/GID 0·10001, 다른 계정과의 UID/GID 공유, supplementary group을 허용하지 않는다.
기존 test 계정·서비스·label을 수정하거나 재시작하지 않는다. 기존 계정, 디렉터리,
파일 권한이나 내용이 정책과 다르면 자동 복구·덮어쓰기 없이 중단한다.

`/etc/systemd/system/mate-actions-runner-prod.service`는 root 소유의 0644이며 runner의
`runsvc.sh`를 `mate-runner-prod`로 실행한다. 기존 등록·credential 파일은 읽거나 수정하지
않는다. 같은 설정의 재실행은 기존 서비스를 재시작하지 않으며, 실행 중 서비스에서
준비 변경이 필요하거나 service override가 발견되면 중단한다. 이 도구는 서비스를
시작·enable·daemon-reload하지 않으므로 최초 준비 뒤에는 아직 실행할 runner가 없다.

`/etc/sudoers.d/mate-deploy-prod`는 root 소유의 0440이다. 정책은 다음 한 명령만 허용한다.

```sudoers
mate-runner-prod ALL=(root:root) NOPASSWD:NOSETENV: /usr/local/sbin/mate-deploy-prod
```

전용 명령은 root 실행과 정확히 한 개의 인자를 요구하며,
`ghcr.io/mate-pjt/mate-backend@sha256:` 뒤 소문자 16진수 64자리만 허용한다.
추가 인자·test 환경 선택·tag·`--finish-drain`은 배포 엔진 실행 전에 거절한다.
절대 경로 Python의 `-I`로 시작하고, cwd `/`, 고정 PATH·HOME `/root`·LC_ALL `C`에서
`/usr/bin/python3 -I /opt/mate/ops/deploy.py prod <digest>`를 `execve`한다.
runner의 Python·Docker·AWS 환경을 전달하거나 shell로 명령을 조합하지 않는다.
`NOSETENV`만으로 모든 환경이 지워지는 것은 아니므로 이 고정 실행 환경도 유지한다.
[sudo 태그 계약](https://github.com/sudo-project/sudo/blob/main/docs/sudoers.mdoc.in#L1958-L2037).

기존 sudoers와 새 정책을 `visudo`로 먼저 검사한 뒤 계정과 파일을 생성한다.
전용 명령을 먼저 설치하고 sudo 권한 파일은 마지막에 게시한다.
VM sudo/visudo 구현이 이 문법이나 stdin 검증을 지원하지 않으면 아무것도 생성하지 않고
중단한다. 기존 전역 sudo 정책에서 생기는 권한은 별도로 확인해야 한다.

준비 도구는 runner를 다운로드하거나 GitHub에 등록하지 않는다. 관리자가 검증한 runner
배포본을 해당 계정으로 설치하고 `mate-pjt/mate-backend`의 `mate-deploy-prod` label로
등록한 뒤 이 고정 서비스만 reload/enable/start한다. root가 runner 소유 `svc.sh`를 실행하지
않는다. 등록 토큰을 명령 기록이나 출력에 남기지 않고, root GHCR 인증과 RolesAnywhere
신원을 runner 디렉터리로 복사하지 않는다. `docker`나 runtime identity 그룹을 추가하지 않는다.

공식 runner archive는 GitHub가 게시한 SHA256으로 검증하고 전용 prod 계정으로만
압축 해제·등록한다. `config.sh` 등록 토큰은 `ACTIONS_RUNNER_INPUT_TOKEN` 환경변수로
해당 자식 프로세스에만 전달하며 `--token` 인자나 터미널 출력에 넣지 않는다.
등록 실패·timeout·기존 `.runner` 발견 시 자동 `--replace`나 credential 삭제를 하지 않는다.
별도 프로세스 그룹으로 시작한 등록 명령이 timeout되면 그 그룹만 종료하고 상태를 확인한다.

고정 systemd unit을 사용하므로 prod 계정으로 `bin/runsvc.sh`를 runner 루트에 복사하고,
`.service`에는 `mate-actions-runner-prod.service`를 기록한다. 서비스 관리에는 이 고정
unit의 `systemctl`을 사용하며 runner가 생성한 `svc.sh install/uninstall`을 root로 실행하지 않는다.
서버 실행 라이브러리 확인은 `Runner.Listener --version`, 번들 Node 실행, native library의
`ldd` 및 ICU 존재 점검으로 먼저 수행한다. 의존성 설치 스크립트나 OS upgrade는 자동 실행하지 않는다.
root 실행 helper는 실행 **전** 고정 hash를 확인한 root 전용 복사본이어야 한다.

서비스 시작 전 양쪽 runner의 실제 `sudo -l` 권한, prod runner의 identity 읽기·Docker
socket 접근 거절을 확인한다. 실제 운영 앱 배포 전에는 root의 private image pull과 운영
SSM·DB/Flyway 준비를 확인하고, 배포 완료 판단에는 앱 readiness 검증까지 필요하다.
권한 점검에서는 배포 명령을 실행하지 않고 `sudo -n -l -U mate-runner-prod`의 명령 조회를
사용한다. 잘못된 인자도 이 조회에서는 허용될 수 있으며 전용 명령이 거절한다.
로컬 `tests/test_deploy_prod.py`는 잘못된 인자에서 엔진 호출이 없는지 검증한다.
준비 성공과 runner online, GitHub 검증·게시, 실제 운영 배포 성공은 각각 기록한다.
승인된 첫 main 배포와 이 선행 조건을 확인한 뒤에만 운영 활성화 변수를 켠다.

기존 `deploy.py`와 검토본이 다르면 차이를 먼저 검토한다. 승인된 정합화 작업은 기존
공용 `state/deploy.lock`을 유지한 채 잠금을 잡고, 검증한 root 전용 복사본과 백업을 만든 뒤
root 소유 임시 파일을 원자적으로 교체한다. 배포가 실행 중이면 중단하며 잠금 파일을
삭제하거나 재생성하지 않는다. 준비 도구 자체는 공통 엔진이나 test 명령을 교체하지 않는다.
관리자 sudo가 대화형 인증을 요구하면 사용자 터미널에서 실행하며 Docker group을 통한
host root 우회를 사용하지 않는다. `PREPARED`는 계정·파일·권한 준비만 완료됐다는 뜻이다.
실제 sudo 허용·입력 거절 확인, runner 등록·서비스 시작·운영 배포 성공은 각각 별도 확인한다.

## 배포와 완료 판단

운영의 maintenance 프로토콜은 기존대로 유지한다. test는 다음 순서로만 교체한다.

1. 설치 pair hash, 승인된 old/candidate artifact, DB identity, test 전용 topology를 확인한다.
2. 새 슬롯이 비어 있음을 확인하고 test route를 그 슬롯으로 닫는다(일시 503).
3. 기존 HTTP 연결 0 → 모든 source Job pending 0을 기다린다.
4. exact old ID에 restart=no → TERM 한 번 → 동일 실행의 정상 종료를 확인한다.
5. DB app session 0을 확인한 뒤 **별도 연결의 새 snapshot**에서 pending/session 0을 확인한다.
6. candidate-start-intent를 기록하고 검증한 이미지로 `--pull never` 시작한다.
7. readiness 3회와 HAProxy UP 뒤 test.json, complete journal을 영속화한다.

`DEPLOYED`와 종료 코드 0만 성공이다. test는 `DRAIN_PENDING`, `--finish-drain`, 자동
rollback을 지원하지 않는다. incomplete journal이 있으면 Actions 재실행도 거절한다.
route-close 이후 old가 실행 중일 수 있고 candidate-start-intent 이후에는 migration과
새 쓰기가 이미 실행됐을 수 있다. journal 삭제/수동 complete/이전 digest 재실행으로
복구하지 않는다. 총괄이 exact identity·route·완료 증거를 읽고 forward 절차를 검토한다.


## 읽기 전용 확인

### 운영 수집 API 경계 (MAT-251)

Pipelines는 기존 운영 공개 HTTPS API를 사용한다. HAProxy의 prod frontend는
`/internal/v1/nara/` 아래에서도 [수집 호출 목록](pipelines-deployment.md#운영-backend-수집-경로-mat-251)에
있는 정확한 경로와 GET/POST 조합만 Backend로 전달한다. 전체 prefix를 공개하지 않으며,
수집과 무관한 내부 관리 경로와 Actuator, `/api/internal`, `/api/v1/internal` 차단을 유지한다.
test frontend는 수집 경로까지 계속 404로 차단한다. `/api/v1/admin`의 기존 앱 인증 계약은 변경하지 않는다.

허용 목록은 원문 경로를 대소문자 구분하여 비교한다. 끝의 slash, 추가 suffix, dot segment,
percent-encoded 경로를 허용 경로로 정규화하지 않는다. 차단 판정에서는 URL decode한
내부 prefix와 중복 slash도 검사한다. query는 경로 허용 판단에 사용하지 않고 본문과 함께 전달한다.
Authorization header는 생성하거나 대체하지 않는다. `backend.yaml`의
`--mate.internal-api.token-required=true`와 기존 `InternalApiTokenFilter`가 정확한 서비스
Bearer token을 검사하며, 인증 누락·불일치 시 Backend가 401로 거절한다.

허용된 요청도 기존 `routes.map`의 prod 활성 슬롯으로 전달한다. map 전환과 연결 drain은
기존 배포 계약을 따르며, 이번 변경은 프록시 재시작이나 VM 설정 적용을 수행하지 않는다.

2026-09-30 KST 독립 테스트 결과는 다음 경계로 구분한다.

- Infra 설정·배포 회귀 **75 PASS**, 실제 HAProxy 검사 **9 PASS**다. 고정 HAProxy 이미지의
  설정 parser와 합성 backend로 GET 12개/POST 49개 대표 URL, 메서드·query·본문·인증 header 전달,
  합성 인증의 정상 200/누락·불일치·non-Bearer 401, 기존 차단 matrix와 진행 요청 보존을 확인했다.
  PostgreSQL 역할 검사 1개는 명시적으로 제외했다. 이 합성 인증은 실제 Spring 인증 검증이 아니다.
- Backend 대상 main은 `323058b5d57a17fefed50caa740eb832c12fb030`이다. 실제 검사한 로컬 HEAD
  `44e48aafcad050b0dc816fe4954d78ebfcc79837`와 전체 Git tree
  `ece70a41aa80300f92b388adccc0f4a85876534b`가 같고, 실행 전후 working tree는 깨끗했다.
  독립 테스트 대화에서 `.agents/bin/gradle-safe test`로 아래 **Spring MVC 7클래스 55 PASS**를
  확인했다(실패·오류·skip 모두 0). `test`는 이전 결과 재사용 없이 실제 실행됐다.
  `SecurityConfig`·`InternalApiTokenFilter`·MockMvc 경계에서 정상 token 통과, 누락·불일치·
  필수 token 미설정 시 401/C004와 대표 거절 요청의 use case 미호출, 사용자 JWT·health 회귀를 검사했다.

| Spring MVC 테스트 클래스 | PASS |
| --- | ---: |
| `HealthEndpointRequiredTokenSecurityTest` | 3 |
| `HealthEndpointOptionalTokenSecurityTest` | 1 |
| `UserAccessTokenSecurityTest` | 10 |
| `BidNoticeBaseAmountOperationsSecurityTest` | 4 |
| `BidNoticeListSourcePayloadControllerSecurityTest` | 5 |
| `BidNoticeListSourcePayloadControllerRequiredTokenMissingSecurityTest` | 1 |
| `BidNoticeListSourcePayloadControllerTest` | 31 |

별도 probe에서는 `/./actuator/health`, `/x/../actuator/health`, `/%2e/actuator/health`,
`/./internal/v1/nara/a-value-component-definitions/41/approval`처럼 **prefix 앞 dot segment**가
변경 전후 모두 prod/test 프록시를 통과하는 기존 공백을 재현했다. 이는 합성 backend 도달 근거이며,
이번 변경의 신규 회귀나 실제 Spring 인증 우회를 확인한 것은 아니다. 기존 matrix의 dot segment 검사는
`/nara/` 뒤에 삽입한 경우다. 따라서 비정규 URI를 포함한 전체 내부 관리 경로 차단 완료를 주장하지 않는다.

HAProxy와 실제 Spring을 연결한 end-to-end 검사, 비정규 URI의 실제 servlet/firewall 처리,
VM·Cloudflare·TLS 경유 연결, 운영 token 일치·SSM 준비, production profile 기동, DB 적재·실수집은
미검증이다. 전체 Backend suite나 61개 endpoint 각각의 업무 처리를 검증한 것도 아니다.
이 결과만으로 운영 수집 완료를 선언하지 않으며, Backend → Airflow JWT 발급·만료 문제도 별도 미해결이다.

최초 1회 공식 registry(Docker Hub)에서 아래 고정 digest 이미지를 준비한다. 이 준비 단계만
외부 registry에 접속한다. Python 값은 `tests/test_haproxy_routing.py`, HAProxy 값은
`ops/compose/proxy.yaml` 기준이다. fixture는 `--pull=never`이므로 두 이미지가 로컬 캐시에 있어야 한다.
이후 검사 컨테이너는 외부 네트워크·호스트 포트·운영 volume 없이 격리해 실행한다.

```bash
docker pull python:3.14-alpine@sha256:c6ead215bfd31f1e433d968853b7a769989117115b728874824e6c0a27cb96fc
docker pull haproxy:3.2-alpine@sha256:6343ce34a132a5dceaa24767d739df2bd519f8f7c1079ae39e4821334e8eb42e
```

로컬 focused 검증:

```bash
.venv/bin/ruff check tests/test_haproxy_routing.py
.venv/bin/pytest -q tests/test_ops_contract.py tests/test_pipelines_compose.py tests/test_deploy.py tests/test_deploy_prod.py
MATE_DOCKER_TESTS=1 .venv/bin/pytest -q tests/test_haproxy_routing.py tests/test_docker_integration.py -k 'not postgres'
```

### 업종 sync-run 경로와 proxy-only 적용 (MAT-237)

이 변경은 prod에 POST `/internal/v1/nara/industry-master/sync-runs`,
GET `/internal/v1/nara/industry-master/sync-runs/{id}`,
POST `/internal/v1/nara/industry-master/sync-runs/{id}/completion`만 추가한다.
`{id}`는 `[1-9][0-9]*`이며 test에서는 모두 차단한다. 허용 경로는 원문 그대로 비교하고,
차단 판정에서만 두 번 URL decode한 업종 sync-run 경로도 검사한다. 이 거절 규칙은
정확한 세 허용 경로를 제외한 `/industry-master/…sync-runs` 계열에 적용된다.
다른 내부 경로의 기존 비정규 URI 공백 전체를 해결한 변경은 아니다.
Authorization 전달, Backend의 필수 token 검사, Compose 이미지·권한·포트와 route map은 유지한다.
MAT-264의 보류된 배포 엔진·migration·admission helper는 필요하지 않다.

설정은 단일 파일 bind mount이고 기존 installer는 `os.replace`로 파일을 교체한다.
호스트 파일만 교체하면 실행 중 컨테이너가 이전 파일을 계속 볼 수 있다. 새 설정의 parser 검사와
컨테이너 재생성 후 내용 확인을 구분한다. **단일 proxy 재생성은 연결 중단을 일으킬 수 있다.**
고정 HAProxy 이미지의 StopSignal은 `SIGUSR1`이고 Compose의 `stop_grace_period`는 20분이다.
종료 중에는 신규 연결을 받지 않고 기존 연결 종료를 기다리므로, prod/test의 중단이
**20분에 새 proxy 기동 시간을 더한 길이까지 이어질 수 있다.** 기동·복구 실패 시에는 더 길어질 수
있으므로 이를 전체 중단의 상한이나 짧은 중단으로 보장하지 않는다.
기존 map 전환의 진행 요청 보존 테스트를 proxy 재생성의 무중단 근거로 사용하지 않는다.

총괄의 운영 적용 단계에서 아래 순서를 따른다. 이 문서 작성·로컬 검사 자체는 VM 적용이 아니다.

1. 검토된 commit의 `haproxy.cfg`만 root 관리 경로에 준비하고 전달 전후 SHA-256을 대조한다.
   기존 대상과 부모가 root 소유·비특권 쓰기 불가·symlink/hard link가 아닌지 확인한다.
   전체 `install.py --update`로 다른 배포 파일을 함께 교체하지 않는다.
2. 기존 `/opt/mate/state/deploy.lock`의 같은 inode에 배포와 동일한 배타 잠금을 잡고,
   적용 또는 복구 확인이 끝날 때까지 유지한다. 사용 중이면 기다리며 파일/owner를 삭제하지 않는다.
   설치된 proxy Compose가 검토본과 같고 프로젝트가 `mate-edge`인지 확인한다.
   현재 설정과 `/opt/mate/proxy/maps/routes.map`을 root 전용 위치에 보존한다.
   관리자 소켓 `/opt/mate/proxy/run/admin.sock`의
   `show map /usr/local/etc/haproxy/maps/routes.map`과 디스크 map의 prod/test 선택이 같아야 한다.
   불일치나 진행 중 복구가 있으면 적용하지 않는다. 저장소 기본 map으로 덮어쓰지 않는다.
   prod/test의 실제 frontend/backend 연결 수와 장기 연결 현황, 기존 재생성 작업의 종료 여부,
   운영에서 허용한 중단 시간을 확인한다. 진행 중 재생성이나 장기 연결이 있거나 허용 중단 시간이
   불명확하면 적용을 보류한다. 강제 종료나 `stop_grace_period` 축소로 우회하지 않는다.
3. 새 설정을 임시 컨테이너에 읽기 전용 mount하고, 현재 map 디렉터리도
   `/usr/local/etc/haproxy/maps`에 읽기 전용 mount한다. 기존 고정 HAProxy 이미지와
   `--pull=never --network=none`으로 `haproxy -c -f /usr/local/etc/haproxy/haproxy.cfg`를
   실행해 parser 성공을 확인한다. 실행 중 proxy 안에서 이전 mount만 검사한 결과로 대신하지 않는다.
4. 검토한 새 설정만 `/opt/mate/ops/haproxy/haproxy.cfg`에 root:root 0644로 원자 교체한다.
   Backend·tunnel·Pipelines와 map은 유지한 채, 잠금을 가진 동일 작업 세션에서 proxy만 재생성한다.

   ```bash
   sudo docker compose --env-file /dev/null --project-directory /opt/mate \
     -p mate-edge -f /opt/mate/ops/compose/proxy.yaml \
     up -d --no-deps --force-recreate --pull never proxy
   ```

5. `mate-proxy`가 실행 중이고 컨테이너 내부 설정의 SHA-256이 설치 파일과 일치하는지 확인한다.
   실제 요청으로 새 규칙 적용을 확인하고, 디스크/관리자 소켓의 map이 보존값과 같은지 대조한다.
   공개 사용자 API 및 기존 수집 경로 회귀도 확인한다. 아래 검증이 끝나기 전 Pipelines의
   후속 배포·자동 수집이 성공했다고 보고하지 않는다.
6. timeout이나 SSH 접속 단절은 재생성 실패·종료를 뜻하지 않는다. 기존 명령과 Docker 재생성
   작업이 끝났는지, 이전/새 컨테이너의 상태와 실제 적용 설정은 무엇인지 먼저 확인한다.
   잠금이 풀렸다는 사실만으로 종료를 판단하지 않는다. 작업 종료와 컨테이너 상태 확인 전에는
   설정 재교체·재시도·복구 재생성을 하지 않는다. 진행 중 작업을 강제 종료하지 않는다.
   기존 작업 종료를 확인한 뒤 기동·내용·요청 검증 실패가 확정된 경우에만, 배타 잠금을
   유지하거나 안전하게 다시 확보하고 map을 대조한다. 백업한 설정을 parser로 검사하고
   설정 파일만 복원한 뒤 같은 proxy-only 명령으로 재생성한다. 이전 내용·map·공개 API 복구를
   확인한다. 복구에서도 실패하면 현재 상태를 보존하고 총괄에게 보고한다. Backend 재배포나
   DB 복원으로 우회하지 않는다. 복구된 이전 설정에서는 신규 세 경로가 다시 차단된다.

검증은 다음 범위로 나눈다.

- 로컬: 위 `MATE_DOCKER_TESTS=1` 명령으로 고정 HAProxy parser, 합성 Bearer 전달/200·401,
  신규 세 경로의 잘못된 메서드·ID·suffix·encoding·dot segment 차단, test 404,
  기존 경로와 map 전환·진행 요청 보존을 검사한다. skip은 실행 통과가 아니다.
- VM 연결: 서비스 token 없이 정확한 GET/POST 경로가 Backend 인증 거절 401에 도달하는지
  localhost prod와 공개 HTTPS에서 각각 확인한다. query/본문·응답 내용을 확인하되 token은
  명령·로그에 넣지 않는다. 잘못된 메서드/경로, test 내부 경로와 Actuator는 404를 확인한다.
- 실제 인증·업무: 401은 프록시 통과의 근거일 뿐 DB나 수집 성공이 아니다. 정상 token의 읽기와
  생성·완료·자동 수집은 총괄의 승인된 Pipelines 작업으로 확인한다. 실제 데이터에 영향을 주는
  정상 token POST를 단순 연결 probe로 호출하지 않는다.

2026-10-12 KST 구현 담당 focused 결과: 관련 설정·배포 회귀 75 PASS, 실제 HAProxy 10 PASS,
PostgreSQL 1개 명시 제외, 실패·skip 0. 고정 이미지의 Linux arm64 합성 검사이며
VM amd64 적용, 실제 Spring 인증·DB·수집 검증은 포함하지 않는다.
총괄이 전달한 독립 테스트도 75+10 PASS이며, 추가 matrix 508건은 예상 결과와 일치했다.
CONNECT 6건은 400 차단·Backend 미도달로 별도 판정했다. 독립 리뷰의 제품 코드 finding은 없고,
중단 시간·중복 재생성 위험에 대한 P2 문서 finding 1건은 위 절차에 반영했고,
독립 리뷰어의 재확인에서 해소·잔여 finding 0건을 확인했다. 실제 운영 적용은 별도 단계다.
[명령·작업 범위와 인계 기록](plans/mat-237-industry-sync-proxy.md)을 참조한다.

### VM 상태 조회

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

현재 test는 [MAT-276 최소 전달 및 복구 계약](#mat-276-test-전용-두-파일-최소-전달-관리자-실행-이-pr에서는-미실행)을 따른다.
최초 DB exec 전부터 durable intent가 남는다. UNKNOWN/timeout/취소 이후에는 DB child 종료를
추정해 재실행하지 않는다. 정상 exit·ROLLBACK을 확인했지만 계약을 거절한 조회도 별도
`initial-probe-rejected`로 남기며 자동 재개하지 않는다. pull/config 등 DB child 생성 전
실패만 안전 재시도 경계다. old 없는 초기 기동은 정상 교체 계약 밖이므로 사전 거절한다.
`test --finish-drain`, 이전 digest 재배포, 자동 map 복원은 현재 test 복구 방법이 아니다.
운영 maintenance의 동작과 복구 계약은 아래 MAT-269 절을 유지한다.

아래 목록은 **MAT-276 이전 rolling 구현의 당시 동작 기록**이다. 현재 test의 실행 지침이나
운영 maintenance 복구 절차로 사용하지 않는다. 이전 검증 근거 보존을 위해 남긴다.

### 과거 rolling 배포의 실패·복구 동작 (당시 기록)

- 컨테이너 부재: 첫 배포에서는 정상이다. Docker 연결·권한 오류와 구분한다.
- Docker 실행 오류: 현재 배포 도구는 상세 출력을 숨기며 별도 보호 로그 파일을 저장하지 않는다.
  root의 이미지 pull과 필수 bind 파일 존재를 먼저 확인한다.
- readiness 실패: 새 슬롯 로그를 확인한다. 현재 라우팅은 유지되지만 migration은 이미
  적용됐을 수 있으므로 DB를 임의 초기화하거나 자동 rollback하지 않는다.
- 미완료 drain/중단: map, 양쪽 슬롯, 실제 실행 프로세스를 확인한다. 실행 중 슬롯이나
  lock 파일을 삭제해서 우회하지 않는다. 당시에는 검토 후 `mate-deploy test --finish-drain`을 사용했다. 현재 test에서는 거절한다.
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

## Maintenance 자동화 작업본 (MAT-269, 운영 미승인)

이미지의 `io.mate.deploy.schema=1`, `mode`, `writer-epoch`, `run-id`,
`verify-attempt`와 OCI source/revision을 검사한다. mode는 `rolling|maintenance`이고
label 누락을 rolling으로 해석하지 않는다. prod wrapper와 sudoers는 여전히 고정 digest
한 인자만 받는다. MAT-269 작성 당시 test는 rolling 경로였다. 현재 test는 MAT-276
전용 전환을 사용하며 prod ledger/probe/admission을 읽지 않는다.

maintenance는 이미지 pull/Compose 검증과 read-only probe를 먼저 완료한 뒤, 켜져 있던 DAG를
실행이 끝나는 대로 하나씩 pause하며 최대 1200초(`IDLE_SECONDS`) 동안 모두 멈추기를 기다린다.
실행 중인 DAG는 pause하지 않는다. pause하면 그 실행이 '진행 중'으로 남아 idle이 되지 않기 때문이다.
멈출 DAG 목록은 pause하기 전에 `prod-maintenance.json`의 `owned_pauses`에 기록한다.
시간 안에 못 멈추면 기존 서버·HTTP route·gate를 유지하고 그 DAG를 다시 켠 뒤
`DEFERRED_BUSY`/exit 2로 보류한다. 기다리는 중 오류가 나도 gate가 처음 그대로면 DAG를 다시 켠다.
기다리는 동안 운영자가 목록의 DAG를 손으로 pause해도 배포가 다시 켜므로, 배포가 끝난 뒤에 pause한다.
배포에 성공하면 새 scheduler의 heartbeat를 확인한 뒤 그 DAG만 다시 켜고 `owned_pauses`를 비운다.
원래 pause돼 있던 DAG는 건드리지 않는다. gate를 닫은 뒤 실패하면 DAG를 자동으로 켜지 않는다
(아래 HTTP drain 시간 초과만 예외). gate가 열리고 scheduler가 정상인 것을 확인한 다음
`owned_pauses`의 DAG만 켠다.

모두 멈추면 원자 full gate를 설치하고, 기존 scheduler의 정확한
ID/image/StartedAt/PID/RestartCount를 재확인하고 restart를 끈 뒤 TERM한다. 90초 안에
exit 0·OOM=false·PID 0을 확인하고 durable 정상 종료 receipt를 남겨야 HTTP를 바꿀 수 있다.
먼저 crash/restart한 scheduler는 배포자가 정상 종료한 것으로 인정하지 않는다.
그 다음 빈 후보 슬롯으로 HTTP를 전환해 새 요청은 503을 받으며 기존 일반 요청은 완료하게 한다.
알림 WebSocket은 화면을 닫기 전에는 끝나지 않으므로(HAProxy `timeout tunnel 1h`), 이전 슬롯에
그것만 남으면 끊는다. 화면은 스스로 다시 연결한다.
HTTP drain은 60초다. 시간 안에 끝나지 않으면 이전 서버를 끄기 전이므로 HTTP route를 되돌리고,
이전 서버의 readiness를 확인한 뒤 소유한 gate와 scheduler, 멈춘 DAG를 배포 전으로 돌리고
`DEFERRED_BUSY`/exit 2로 보류한다. readiness를 확인하지 못하면 수집을 켜지 않고 멈춘다.
pending drain은 300초, old TERM 관찰은 900초다. old의 restart를 끄고 정확한 컨테이너/PID/exit 및
writer inventory를 확인한 뒤 마지막 probe가 safe여야 후보를 `--pull never`로 시작한다.
maintenance는 rolling의 old route rollback 경로를 호출하지 않는다. 후보가 정상화되면
소유한 gate만 열고 동일 scheduler ID를 restart=no 상태로 기동한다. 명시적 start로 초기화된
RestartCount=0과 새 StartedAt/PID를 이후 실행 비교 기준으로 기록한다. 새 StartedAt 이후의
DB heartbeat가 생성되고 다시 진전하며 전체 readiness가 통과해야 원래 restart 정책
`unless-stopped`를 복원한다. 기동·새 heartbeat 검증 예산은 120초다.

probe는 동일 candidate digest/image ID의 `--mate-cutover-probe` 단일 인자다. root가
최대 256 bytes JSON 한 줄과 EOF를 보내고 60초 안의 정상 종료·빈 stderr·정확한 stdout을
검산한다. 0→1/V128과 1→1/V129만 지원한다. safe/count=0은 전역 legacy/v2 업종
nonterminal Job 부재만 뜻한다. current/run/deleted/retry 시점으로 제외하지 않으며,
v3 또는 다른 업무 완료와 전체 old 프로세스 부재는 이 count로 증명하지 않는다.
Infra는 업무 SQL이나 credential 조회를 구현하지 않는다.

root 상태는 `/opt/mate/state/prod-maintenance.json`, `prod-release.json`이다.
Backend deploy lock → Pipelines deployment lock 순서로 취득하고, 자식 효과 전에
Backend intent와 Pipelines non-ready fence를 저장한다. preflight probe도 이전 호출이
살아남을 수 있으므로 이 fence 안에서 실행한다. gate는 트랜잭션에서 받은 trigger/function
OID·xmin·정의로 식별한다. 닫을 때는 같은 table lock 안에서 최초 identity가 그대로인지 DDL 전에
재검사하고, 열 때도 같은 table lock 안에서 소유권을 다시 비교한다. 중간에 다른 gate가 설치되면
덮어쓰거나 자신의 gate로 채택하지 않는다.
처음 closed였던 gate와 모든 DAG pause는 보존한다. 원래 closed인 경우 모든 DAG가 paused여야
시작·복원이 가능하다. scheduler 정지 중에는 소유한 정상 종료 receipt, 같은 API/processor/metadata의
정상 상태, closed+idle gate를 함께 검사한다. 기존 readiness 검사에 scheduler 생략 옵션을 넣지 않는다.
그 밖의 timeout·취소·기록 실패에서 자동 복구·재시도·강제 종료는 하지 않는다.
writer inventory만 예외로, 임시 컨테이너가 사라져 docker 명령이 실패하면 처음부터 최대 두 번 다시 센다.
같은 서버의 운영 DB 컨테이너(`mate-prod-postgres`)는 이름·Compose project·이미지·설정 폴더가 모두 맞을 때만 Backend가 아닌 것으로 인정한다.
이미 open이 가능해진 `restoring-admission` 이후에는 새 작업을 다시 중단하지 않는다.

최초 설치는 별도 관리자 승인 대상이다. 도구 설치는 두 lock 아래 파일별 fsync 게시와
`ops-installation.json`을 사용하며 중간 실패는 배포를 차단한다. 원래 route와 lock inode는
교체하지 않는다. `prepare_prod_runner.py`는 모든 새 의존성의 설치본 byte 일치를 검사한다.
기존 writer의 epoch/이미지/컨테이너와 `compose-slots-only` topology는 실제 최초 설치에서
명시 채택해야 한다. ledger가 없다고 epoch 0으로 자동 채택하지 않는다. topology 검사는
허용된 슬롯, prod identity mount, host UID/JVM process의 drift 검사이며 임의 root 프로그램을
알아내는 범용 검사가 아니다. 기존 MAT-270 JAR을 동일 application Dockerfile 단계로 패키징한
격리 fixture에서 readiness 후 init/TERM의 exit 143·PID 0·OOM=false와 프로세스 부재를 확인했다.
운영 writer topology와 최초 legacy epoch 채택은 이 검증과 별도의 관리자 확인이다.

**검증 상태:** 보완 전 실제 Airflow 3.2.1에서 unpaused scheduled DAG가 full gate 동안 due가 되면
scheduler가 `PendingRollbackError`와 함께 exit 1로 종료했다. 이 실패는 계획서 §11과 음성 회귀에
보존한다. 승인된 수명주기는 shipping 이미지에서 실제 spawn 작업 완료·scheduler exit 0·동일 ID 재기동·
새 heartbeat 진전·pause 보존을 통과했다. closed+paused 및 선행 crash/restart 거절도 검증했다.
독립 Python 회귀 839개와 실제 격리 fixture 14개가 통과했고 독립 리뷰를 마쳤다.
최종 Backend JAR로 JVM/init·probe 2개도 다시 통과했다. 상세 증거와 검증 범위는 계획서 §18–20에 있다.
shipping amd64 이미지는 arm64 호스트에서 실행했고, 로컬 용량 제한으로 정상 spawn fixture는 worker 2개를 사용했다.
native amd64의 기본 32-worker 운영 용량을 증명한 것은 아니다. 최초 운영 설치·epoch 채택·운영 전환은 별도 승인과 확인이 필요하다.

## 기본 Infra CI와 별도 Backend 실물 검사

기본 CI는 전체 pytest를 `MATE_DOCKER_TESTS=1 MATE_BACKEND_RUNTIME_TESTS=0`으로 실행한다.
일반 Docker 검사는 계속 수행하지만 **Backend 산출물을 사용하는 실물 검사 두 건은 제외**한다.
CI step 이름과 pytest `-rs`의 skip 사유에 이 범위를 표시한다. 기본 CI green은 이 두 건의 성공을 뜻하지 않는다.
Infra만 checkout하는 hosted CI에서는 다른 저장소의 JAR·test config를 자동으로 내려받거나 빌드하지 않는다.

실물 검사는 별도 Backend 검증에서 인수한 checkout·commit SHA·승인 JAR SHA256과 사전에 로컬에
준비한 runtime-base를 명시해 실행한다. 아래 자리표시는 해당 인수 값으로 교체해야 하며,
JAR에서 방금 계산한 값을 승인 SHA 대신 넣으면 산출물 검산이 되지 않는다.

```sh
PYTHONDONTWRITEBYTECODE=1 MATE_DOCKER_TESTS=1 MATE_BACKEND_RUNTIME_TESTS=1 \
MATE_PIPELINES_PG_QC=0 \
MATE_BACKEND_CHECKOUT='/absolute/path/to/prepared-backend-checkout' \
MATE_BACKEND_SOURCE_SHA='<approved-full-40-character-lowercase-commit-sha>' \
MATE_BACKEND_JAR_SHA256='<approved-64-character-lowercase-jar-sha256>' \
MATE_BACKEND_RUNTIME_BASE='<prepared-local-runtime-base-reference>' \
.venv/bin/pytest -vv -rP \
tests/test_backend_cutover.py::test_real_backend_probe_stdin_eof_and_process_deadline \
tests/test_backend_cutover.py::test_real_backend_jvm_init_normal_term_has_no_remaining_process
```

checkout 안의 `mate-api/build/libs/mate-api-0.0.1-SNAPSHOT.jar`, `ops/runtime/Dockerfile`,
`mate-api/src/test/resources/application-test.yml`을 고정 경로로 사용한다. 파일은 checkout 안에 있어야 하고,
HEAD는 지정한 source SHA와 같아야 한다. 원본 JAR와 임시 복사본은 승인 SHA와 비교하며 실행 후 원본도 확인한다.
source SHA는 checkout의 기준 commit 확인이다. dirty 작업본도 허용하지만 별도 인수·manifest 확인이 필요하며,
모든 JAR 소스가 그 commit에 들어 있다는 증거로 사용하지 않는다. 실행 출력에는 HEAD/dirty 여부,
JAR·Dockerfile·test config 해시, 실제 base/생성 이미지 ID와 플랫폼을 남긴다.

`MATE_BACKEND_RUNTIME_TESTS`가 미설정 또는 정확히 `0`일 때만 두 건을 skip하며 Backend 입력을 조회하지 않는다.
정확히 `1`이면 Docker 플래그도 `1`이어야 한다. 요청했는데 필수 입력이 없거나 형식·revision·checksum·파일·
application stage·로컬 base의 linux/amd64 조건이 맞지 않으면 실패한다. 빈 값이나 다른 opt-in 값도 실패한다.
sibling checkout이나 기존 로컬 태그로 대신하지 않는다.

fixture는 UUID 임시 태그와 JAR/application-stage 최소 컨텍스트로 `--pull=false --network=none` 빌드만 한다.
base ID의 빌드 전후 일치를 확인하고, 생성 이미지의 플랫폼·Java entrypoint를 검사한다.
실제 컨테이너는 기존 `--pull never`, 격리 네트워크, read-only·UID·init·자원 제한을 유지한다.
JVM 검사용 `postgres:16-alpine`도 로컬에 준비돼 있어야 한다. Gradle·이미지 pull·runtime-base 빌드는 이 fixture가 수행하지 않는다.

별도 TEST는 **2 passed / 0 skipped / 0 setup error**, 실제 입력과 원본 JAR 불변, UUID 컨테이너·임시 이미지 잔여 0을
기록해야 한다. §18–20의 기존 실물 성공은 이전 fixture 실행의 증거이며, 이번 명시 입력 방식의 독립 재검증 결과는
후속 계획 기록으로 구분한다. 이 검사는 probe의 stdin/EOF·시간 제한과 실제 JVM/init 종료를 확인하며,
운영 SSM/DB의 safe/busy 집계나 전체 운영 배포를 검증하지 않는다.

## MAT-276 test 전용 두 파일 최소 전달 (관리자 실행, 이 PR에서는 미실행)

전체 `install.py --update` / `prepare_prod_runner`를 실행하지 않는다. 게시 대상은
`/opt/mate/ops/backend_test_cutover.py`, `/opt/mate/ops/deploy.py` 두 개다. 공용 lock,
wrapper/Compose/identity/production/Pipelines 파일을 교체하지 않는다. 향후 전체 installer가
이 pair를 덮으면 test hash 검사가 배포를 거절한다. 새 모듈이 없을 때 rolling fallback은 없다.

관리자는 먼저 test runner 접수를 중지하고, 진행/대기 test 배포 및 예전 코드를 이미 읽은
Python caller가 없음을 확인한다. 실제 service 이름을 확인해서 기존 운영 절차로 처리한다.
prod runner를 멈추지 않는다. 기존 lock이 사용 중이면 아래 명령은 즉시 실패한다.

설치 인수에는 다음이 필요하다. 단순히 JSON의 true 값을 채우는 것으로 검증을 대체하지 않는다.

- 최초 old digest·image ID에 대해 실제 artifact의 accepted Job 저장, finalizer 동일 TX,
  terminal 재선점 불가, scheduler=false, JVM/init 정상 종료 코드 0/143의 독립 증거.
- DB exact identity와 고정 postgres16 이미지·`mate-test-db`/`postgres` Compose 정보.
- test 앱이 `mate_test`/`mate_test_app`만 사용하고 직접 slot 유입·Mac/외부 writer·독립 worker가 없음.
- 고정 app-role local socket SQL의 인증/catalog/rollback 성공. 비밀번호/pgpass/SSM 조회,
  admin fallback, pg_hba/role 변경은 하지 않는다. 실패하면 기존 배포를 보존한다.

검토 commit의 두 파일과 승인 manifest를 root 전용 `/root/mat-276-reviewed`에 준비한다.
이 디렉터리는 관리자가 확인한 별도 전달 위치이며 runner 소유 경로에서 root Python을
실행하지 않는다. SHA256은 해당 **최종 승인 commit**에서 각각 산출하여 리뷰 기록과
대조한다. 이 문서에 아직 존재하지 않는 commit의 hash를 미리 넣지 않는다.

`approved.json`은 다음 구조다. `old_hashes`는 실제 설치본의 승인 SHA256(첫 설치의 module만
null 가능), `hashes`는 전달한 두 파일의 승인 SHA256이다. 소스 manifest, 이전 파일 백업은
root staging에만 보관하며 runtime에는 설치 기록과 두 파일만 전달한다.

```json
{
  "old_hashes": {"deploy.py": "<approved installed SHA256>", "backend_test_cutover.py": null},
  "installation": {
    "schema": 1, "phase": "complete",
    "hashes": {"deploy.py": "<approved new SHA256>", "backend_test_cutover.py": "<approved new SHA256>"},
    "database": {"<all exact identity fields from INSPECT>": "<administrator verified values>"},
    "initial_old": {"image": "ghcr.io/mate-pjt/mate-backend@sha256:<old digest>", "image_id": "sha256:<old image ID>", "contract": "test-source-job-drain/v1", "artifact_verified": true, "normal_exit_codes": [0, 143]},
    "release_contract": {"contract": "test-source-job-drain/v1", "backend_ci_preserves_job_contract": true},
    "topology": {"http_only_haproxy": true, "no_external_writers": true, "scheduler_disabled": true, "runner_quiesced_for_install": true}
  }
}
```

`database`의 exact 필드는 `backend_test_cutover.py`의 `INSPECT`/`IDENTITY_KEYS`와 같다.
전체 inspect/Config.Env를 출력하지 않는다. root 검토본 hash를 확인한 후, 아래 명령은
모듈을 실행하지 않고 AST에서 고정 INSPECT 문자열만 읽어 좁은 DB identity를 반환한다.
결과를 관리자 인수와 대조해 manifest에 넣는다(운영 컨테이너는 조회하지 않는다).

```bash
sudo /usr/bin/python3 -I - <<'PY'
import ast, subprocess
from pathlib import Path
source = Path('/root/mat-276-reviewed/backend_test_cutover.py').read_text()
tree = ast.parse(source)
formats = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
           and any(isinstance(t, ast.Name) and t.id == 'INSPECT' for t in n.targets)]
assert len(formats) == 1
subprocess.run(['/usr/bin/docker', '--host', 'unix:///var/run/docker.sock', 'inspect',
                '--format', formats[0], 'mate-test-postgres'], check=True, timeout=10,
               env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/root'})
PY
```

다음은 **기존 lock을 열어 NB 취득한 한 관리자 작업**이다. 새 설치 harness 파일을 만들지
않는 일회성 명령이며 별도 root shell에서 검토 후 실행한다. root 전용 전달본과 manifest
준비/검토를 마친 뒤에만 실행한다. placeholders·hash 불일치·기존 백업 디렉터리·unsafe
path·incomplete cutover를 발견하면 쓰기 전에 중단한다. 코드 게시 중 취소/오류가 생기면
접수를 재개하지 않는다. 같은 검토 pair로 forward 복구를 별도로 검토한다.

```bash
sudo /usr/bin/python3 -I - <<'PY'
import fcntl, hashlib, json, os, re, stat, tempfile
from pathlib import Path
root = Path('/opt/mate')
stage = Path('/root/mat-276-reviewed')
names = ('backend_test_cutover.py', 'deploy.py')  # deploy entrypoint LAST

def safe(path, directory=False, mode=None):
    for item in (*reversed(path.parents), path):
        st = item.lstat()
        assert (stat.S_ISDIR(st.st_mode) if item != path or directory else stat.S_ISREG(st.st_mode))
        assert st.st_uid == st.st_gid == 0 and not st.st_mode & 0o022
        if item == path and not directory:
            assert st.st_nlink == 1
        if item == path and mode is not None:
            assert stat.S_IMODE(st.st_mode) == mode

def unique(pairs):
    result = {}
    for key, value in pairs:
        assert key not in result
        result[key] = value
    return result

def read(path):
    return json.loads(path.read_text(), object_pairs_hook=unique)

def digest(content):
    return hashlib.sha256(content).hexdigest()

def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)

def publish(path, content, mode):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_dir(path.parent)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)

safe(stage, directory=True, mode=0o700)
safe(stage / 'approved.json', mode=0o600)
safe(root / 'state', directory=True)
safe(root / 'ops', directory=True)
lockpath = root / 'state/deploy.lock'
safe(lockpath, mode=0o600)
lock = os.open(lockpath, os.O_RDWR | os.O_NOFOLLOW)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert os.fstat(lock).st_ino == lockpath.stat().st_ino
    approved = read(stage / 'approved.json')
    assert set(approved) == {'old_hashes', 'installation'}
    record = approved['installation']
    assert set(record) == {'schema','phase','hashes','database','initial_old','release_contract','topology'}
    assert type(record['schema']) is int and record['schema'] == 1 and record['phase'] == 'complete'
    assert set(approved['old_hashes']) == set(record['hashes']) == set(names)
    assert record['topology'] == {'http_only_haproxy': True, 'no_external_writers': True,
        'scheduler_disabled': True, 'runner_quiesced_for_install': True}
    journal = root / 'state/test-cutover.json'
    if journal.exists() or journal.is_symlink():
        safe(journal, mode=0o600)
        prior = read(journal)
        assert type(prior.get('schema')) is int and prior['schema'] == 1 and prior.get('phase') == 'complete'
    marker = root / 'state/test-cutover-installation.json'
    if marker.exists() or marker.is_symlink():
        safe(marker, mode=0o600)
        assert read(marker).get('phase') == 'complete'  # failed install needs reviewed recovery
    content, old = {}, {}
    for name in names:
        safe(stage / name, mode=0o644)
        content[name] = (stage / name).read_bytes()
        assert re.fullmatch('[0-9a-f]{64}', record['hashes'][name])
        assert digest(content[name]) == record['hashes'][name]
        destination = root / 'ops' / name
        expected = approved['old_hashes'][name]
        if expected is None:
            assert name == 'backend_test_cutover.py'
            assert not destination.exists() and not destination.is_symlink()
        else:
            assert re.fullmatch('[0-9a-f]{64}', expected)
            safe(destination, mode=0o644)
            old[name] = destination.read_bytes()
            assert digest(old[name]) == expected
    backup = stage / 'backup'
    backup.mkdir(mode=0o700)  # exclusive; never overwrite a previous reviewed backup
    sync_dir(stage)
    for name, data in old.items(): publish(backup / name, data, 0o600)
    if marker.exists(): publish(backup / 'installation.json', marker.read_bytes(), 0o600)
    publish(marker, (json.dumps(dict(record, phase='installing'))+'\n').encode(), 0o600)
    for name in names: publish(root / 'ops' / name, content[name], 0o644)
    for name in names:
        safe(root / 'ops' / name, mode=0o644)
        assert digest((root / 'ops' / name).read_bytes()) == record['hashes'][name]
    publish(marker, (json.dumps(record)+'\n').encode(), 0o600)
    assert os.fstat(lock).st_ino == lockpath.stat().st_ino
finally:
    os.close(lock)
PY
```

공통 `ops-installation.json`·Pipelines checkpoint를 위 명령은 읽거나 쓰지 않는다.
기존 `deploy.main`의 공통 installation 검사는 유지한다. 두 파일 hash·private 설치 기록·
app-role probe와 topology 인수를 최종 확인한 관리자만 test runner를 재개한다.
후속 candidate는 기존 Backend verify→publish→digest CLI 신뢰 경계를 따른다. 매 release
root digest 등록은 없다. 초기 설치 인수의 `release_contract`는 Backend release workflow가
accepted/finalizer/terminal 재선점/scheduler/정상 종료 계약을 계속 검증한다는 책임의 인수다.
Infra가 digest만으로 이 의미를 증명하지는 않는다. Backend가 계약을 변경하거나 해당 검증을
유지하지 못하면 자동 배포를 중단하고 전환 계약을 다시 검토해야 한다.
이후 old는 직전 complete journal의 candidate 실행 identity와 exact digest/image ID가
일치해야 한다. 최초 old만 `initial_old` 인수를 사용하며 과거 journal을 삭제해 우회하지 않는다.
장부와 무관한 migration 때문에 Infra 코드/설치 기록을 갱신할 필요는 없다.

**실제 설치 인수 전 Backend PR #123 dev 병합을 보류한다.** source 코드와 로컬 fixture 통과만으로
VM 설치 성공, 실제 인증·topology·artifact 완료를 주장하지 않는다.
