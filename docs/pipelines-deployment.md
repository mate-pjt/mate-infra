# 운영 Airflow 전달 계약 (MAT-244)

## 범위와 현재 상태

운영 전용 Airflow 3.2.1/Python 3.13 이미지를 사용하는 VM 설치·배포 코드다. Backend 업무 DB/Flyway,
test Backend, 기존 개발 Compose를 변경하지 않는다. 실제 VM 설치·runner 등록·초기 secret provisioning·첫 배포는
아직 수행하지 않았다. CI 성공, 운영 runtime readiness, 실제 수집 활성화는 각각 다른 상태다.

- GitHub repository: `mate-pjt/mate-pipelines`, 전용 runner label/Unix 계정: `mate-pipelines-deploy`.
- 위임하는 root 명령은 `/usr/local/sbin/mate-deploy-pipelines` 하나다.
- 인자는 `ghcr.io/mate-pjt/mate-pipelines@sha256:<소문자 64자리>` 하나만 허용한다.
- runner에는 Docker 그룹, 일반 sudo, 임의 repository/tag, root 실행 checkout 권한을 주지 않는다.
- 배포 도구는 runner의 PATH/HOME/DOCKER_HOST/COMPOSE_FILE/AWS/Python 환경을 상속하지 않는다.

## 설치와 신원 경계

`ops/prepare_pipelines_runner.py`는 **검토한 root 소유 별도 snapshot**에서 Linux root로 실행한다.
기본은 읽기 전용 검사이며 `--apply`는 전용 잠금 계정, 디렉터리, 검토 파일, systemd unit, 고정 sudo 명령만 설치한다.
계정의 UID/GID/보조그룹/로그인 shell/잠금 상태와 `sudo -l -U`의 실제 권한도 검사한다.
인식하지 못하는 sudo 출력이나 확장 권한은 안전하다고 추정하지 않고 거절한다.
Ubuntu sudo-rs 0.2.13은 `sudo -l -U`의 명시적인 권한 없음 결과도 종료 코드 0으로 반환한다.
설치 전 무권한 검사는 한 출력 스트림에만 정확한 사용자에 대한 단일 거절 문구가 있고 종료 코드가 0 또는 1일 때만 통과한다.
빈 출력·인증/정책 오류·다른 사용자·권한 목록이 섞인 출력은 거절하며, 설치 후 권한 검사는 별도로 유지한다.
같은 이름의 기존 파일 내용이 다르면 덮어쓰지 않고 명시적 업그레이드 검토를 요구한다.
runner 소유 디렉터리를 root로 재귀 chown하거나 기존 credential을 읽지 않는다.

설치 원본에 필요한 파일:

- `deploy_pipelines.py`, `compose/pipelines.yaml`
- `airflow_runtime/{close_admission.sql,open_admission.sql,readiness.py}`
- `systemd/mate-pipelines-runner.service`

GitHub runner 다운로드/등록/서비스 시작/자동 업데이트 정책은 설치와 별도다. 등록 후 repository와 label을 확인하고,
전용 repository의 승인된 `main` CD에서만 사용한다. PR 작업·임의 shell을 이 runner에서 실행하지 않는다.
systemd는 runner 계정으로 `runsvc.sh`를 실행하고 배포 중 service 종료가 root 배포 자식까지 강제 종료하지 않도록
`KillMode=process`를 사용한다. 첫 서비스 시작 전 `systemctl daemon-reload`와 실제 유효 sudo 권한 재확인이 필요하다.

## runtime 비밀 입력과 보존

root 전용 `/etc/mate/pipelines/runtime.json` (root:root, 0600)에 다음 정확한 6개 문자열을 명시한다.
변수 치환·shell·추가 키·`_CMD`/`_SECRET`·Backend URL 변경은 받지 않는다.

| 키 | 용도 |
| --- | --- |
| `database_password` | 전용 `mate_airflow` metadata app role 비밀번호, 32자 이상 |
| `fernet_key` | 32 random bytes의 URL-safe Base64 Fernet key |
| `jwt_secret` | Airflow API JWT 서명 키, 32자 이상 |
| `fab_secret_key` | FAB session 서명 키 (`AIRFLOW__API__SECRET_KEY`), 32자 이상 |
| `ingestion_token` | **운영 Backend**가 허용한 수집 인증 token |
| `nara_service_key` | 운영 공공데이터 API key |

별도 `/etc/mate/pipelines/admin-password` (root:root, 0600)에 전용 metadata 관리자 비밀번호(32자 이상)를 둔다.
비밀번호를 CLI 인자·로그에 출력하지 않는다. Docker root 관리자만 환경을 조회할 수 있으므로 Docker 권한도
secret 읽기 권한으로 취급한다. registry 인증은 root의 승인된 읽기 전용 자격증명을 별도로 준비한다.

metadata DB는 외부 포트 없는 `mate_pipelines_metadata` named volume에 저장한다. application role은
NOSUPERUSER/NOCREATEDB/NOCREATEROLE이며 public schema owner다. gate 설치와 backup만 관리자 role을 사용한다.
`/var/lib/mate-pipelines/logs`는 UID 50000/GID 0, 0750이며 runtime에 유일하게 쓰기 가능한 host 로그 경로다.
코드는 이미지에서만 제공하고 checkout/DAG/component 소스 bind mount는 없다.
Fernet/JWT/FAB 키는 metadata와 함께 복구할 수 있도록 별도 암호화 backup을 운영자가 보관해야 한다.
이 도구는 secret을 백업 아카이브나 Git에 복제하지 않는다.

## 구성과 접근

고정 Compose는 API server/scheduler/dag processor/PostgreSQL을 분리하고 동일한 app image digest를 사용한다.
LocalExecutor와 scheduler 전용 spawn, example DAG 비활성화, 새 DAG paused 기본값을 유지한다.
Backend 목적지는 **`https://api.mate-bid.com`으로 고정**하며 테스트 주소·localhost fallback을 허용하지 않는다.
실제 운영 endpoint의 준비와 ingestion 인증 검증은 첫 활성화 gate다.

### 운영 Backend 수집 경로 (MAT-251)

Pipelines → Backend는 이 공개 API와 `MATE_BACKEND_INGESTION_TOKEN`의 서비스 Bearer 인증을 사용한다.
HAProxy prod만 아래 호출을 허용하며 Backend의 필수 token 검사는 유지한다. 별도 내부 네트워크나
test 경로 허용을 추가하지 않는다. 경로 기준은 `mate-pipelines`의 `0f8bb06`에 있는
`components/mate_pipelines/{nara,backend,backfill,base_amount,bid_notice_enrichment,bid_result,purchase_item,license_limit}`
호출 코드다. 신규 호출은 이 목록과 HAProxy 회귀 검증을 함께 갱신해야 한다.

모든 경로의 공통 prefix는 `/internal/v1/nara/`다. `{id}`는 양의 십진수이고,
`{operation}`은 `BID_NOTICE_LIST`, `LICENSE_LIMIT`, `PARTICIPATION_REGION`, `BASE_AMOUNT`,
`PURCHASE_ITEM`, `BID_RESULT` 중 하나다. 표의 `a|b`는 나열된 선택지만 뜻하며 임의 하위 경로를 허용하지 않는다.

| 메서드 | prefix 이후 경로 | 목적 |
| --- | --- | --- |
| POST | `source-payloads`, `bid-notice-license-limits/source-payloads/ingest`, `bid-notice-participation-regions/source-payloads`, `bid-notice-base-amounts/source-payloads`, `bid-notice-purchase-items/source-payloads`, `bid-result-source-payloads`, `industry-master/source-payloads/ingest` | 원문 수락 |
| POST | `collection-runs`, `base-amount-recheck-runs`, `bid-result-recheck-runs` | 수집 실행 생성 |
| GET | `collection-runs/{id}/operations/{operation}/readiness` | 처리 상태 조회 |
| POST | `collection-runs/{id}/operations/{operation}/{complete\|failure}` | 단계 종료 보고 |
| POST | `collection-runs/{id}/operations/PURCHASE_ITEM/targets`, `collection-runs/{id}/operations/BID_RESULT/detail-targets` | 상세 대상 확정 |
| GET | `collection-runs/{id}/operations/{PURCHASE_ITEM\|BID_RESULT}/unresolved-targets` | 미처리 대상 조회 |
| GET | `bid-notices/license-limit-collection-targets`, `base-amount-collection-requests/pending` | 수집 대상 조회 |
| POST | `base-amount-collection-requests/{id}/claim`, `purchase-item-collection-requests/{id}/{claim\|complete\|failure}` | 수동 요청 처리 |
| POST | `bid-notices/base-amount-collection-failures`, `bid-notice-purchase-items/collection-failures`, `bid-result-targets/{id}/failures` | 대상 실패 보고 |
| GET | `range-collection/attempts/{id}/{progress\|notices}` | 범위 시도 현황·동결 공고 조회 |
| POST | `range-collection/attempts/{id}/{claim\|lease-renewals\|terminal}` | 범위 시도 소유·종료 |
| POST | `range-collection/attempts/{id}/operations/{operation}/{completions\|failures}` | 범위 단계 보고 |
| POST | `range-collection/attempts/{id}/initial-targets/{BASE_AMOUNT\|A_VALUE\|BID_RESULT_SUMMARY}` | 최초 상세 대상 확정 |

정규 경로 기준으로 같은 나라장터 prefix의 A값 정의 승인·거절 등 관리 기능은 허용하지 않는다. URI를 허용 경로로
정규화하거나 대소문자를 무시하지 않으며, query와 JSON 본문은 기존 Backend 계약대로 전달한다.
합성 인증과 실제 Spring MVC 인증 검사, prefix 앞 dot-segment의 기존 차단 공백은
[검증 근거와 한계](backend-deployment.md#운영-수집-api-경계-mat-251)에 구분해 기록한다.
로컬 프록시 검증은 실제 운영 연결·수집 완료를 의미하지 않는다.

### Airflow 접근과 반대 방향 인증

UI/API는 `127.0.0.1:18082`만 publish한다. VPN을 통한 SSH forwarding 등 private 경로로 접근해야 한다.
인터넷 공개/Cloudflare 공개 route는 이 변경에 없다. FAB Auth Manager를 사용하며 기본 관리자 계정을 만들지 않는다.
운영자가 별도 승인 단계에서 `airflow users create`로 명시적 관리자를 만들고 최소 권한 API 계정을 정해야 한다.
초기 계정이 없어 UI에 로그인할 수 없더라도 metadata/runtime 기동 검증과는 구분한다.

API token 만료는 3600초로 두며 무기한 token 편법은 없다. 현재 Backend의 고정 Bearer 문자열은
이 만료 token을 자동 갱신하지 못한다. 발급/갱신/동시 갱신/실패 처리 구현과 권한 검증이 끝나기 전에는
관리자 trigger 연동 및 실제 수집이 완료되었다고 판단하지 않는다. Backend 수정은 별도 작업이다.
이 Backend → Airflow JWT 발급·만료 문제는 MAT-251의 Pipelines → Backend 수집 경로 수정으로 해결되지 않는다.

## 기존 작업을 자르지 않는 idle-only 배포

1. root-owned 경로, 파일 권한, 단일 배포 lock, 배포 상태와 현재 컨테이너 신원을 검사한다.
2. 후보 digest를 pull하고 Linux amd64 및 Airflow **정확히 3.2.1**인지 검사한다. Airflow upgrade는 별도 계획을 요구한다.
3. 기존 metadata DB가 healthy가 아니면 재시작하지 않고 중단한다. 최초 빈 DB만 새로 만든다.
4. running/queued DagRun, nonterminal/NULL task가 하나라도 있으면 **pause/stop/migration 없이 즉시 배포 보류**한다.
   deferred, up_for_retry, up_for_reschedule, unknown 상태도 busy다. 기록이 애매하면 운영자 확인을 요구한다.
5. `dag_run`/`task_instance`에 짧은 ACCESS EXCLUSIVE lock을 잡고 같은 idle 검사를 다시 한 트랜잭션 안에서 수행한다.
   경쟁 transaction이 먼저 새 run을 넣으면 idle 검사가 실패해 gate 설치도 rollback된다.
6. idle이 증명된 경우에만 두 테이블 INSERT/UPDATE/DELETE admission trigger를 설치한다. API/manual trigger,
   scheduler 생성, CLI task clear도 metadata 쓰기 경계에서 거절된다. 3초 lock timeout은 fail-closed다.
   이는 승인된 코드/운영자가 gate를 임의 해제하지 않는다는 신뢰 경계이며 악의적인 DB owner 방어 도구는 아니다.
7. 기존의 **idle** API/processor/scheduler에 TERM만 보내고 종료를 확인한다. 제한 시간 90초 후에도 남아 있으면
   Docker stop/SIGKILL/강제 recreate를 실행하지 않는다. pause-all 후 drain하지 않으므로 기존 run 교착도 만들지 않는다.
8. root 전용 backup을 만들고 pg_restore 목록 검증 후 명시적 `airflow db migrate` exit code와
   `db check-migrations`를 확인한다. 공식 `_AIRFLOW_DB_MIGRATE` 자동 경로는 사용하지 않는다.
9. gate를 재확인하고 `nara_api` pool 4슬롯을 확인/설정한 뒤 모든 새 서비스를 기동한다.
10. 이미지 일치, API 응답의 metadata/scheduler/processor heartbeat, import 오류 0, DAG 등록과 pool을 확인한다.
    기존에 열려 있었던 admission만 복원한다. 기존 DAG pause 상태는 수정하지 않는다.

첫 설치는 모든 DAG가 paused이고 admission도 **닫힌 상태를 유지**한다. root 도구에서 DAG를 unpause하거나
실제 수집을 시작하지 않는다. 따라서 초기 runtime readiness 성공은 자동 수집 허가가 아니다.

## 장애·복구 경계

`/var/lib/mate-pipelines/deployment.json`은 root 0600이며 phase/image/이전 image/backup 경로와 SHA256만 기록한다.
진행 중 기록이 남아 있으면 다음 자동 배포는 거절한다. 파일을 삭제해 검사를 우회하지 않는다.

- busy/lock 경쟁: 기존 run을 그대로 유지하며 재시도 시점을 운영자가 정한다.
- migration 이전 실패: 기존 container ID가 그대로이고 기존 runtime readiness를 다시 증명한 때만 기존 admission을 복원한다.
  복원 검증 실패 시 새 이미지로 바꾸거나 task를 강제 종료하지 않는다.
- migration 시작 이후 실패: **이전 이미지 자동 rollback을 하지 않는다.** gate·실제 schema·backup·서비스 상태를 확인하고
  필요하면 별도 DB 복구+동일 키 복구+호환 이미지 기동을 검토한다. volume 삭제나 `down -v`는 금지한다.
- admission 복원/마지막 state 기록 실패: durable `restoring-admission`은 gate가 이미 열렸을 가능성을 뜻한다.
  새 작업이 시작될 수 있으므로 다시 stop/pause/rollback하지 않고 실제 gate/runtime을 확인해야 한다.
- Docker CLI timeout은 컨테이너 안의 명령이 종료되었다는 뜻이 아니다. `mate-pipelines-version-<PID>` preflight나
  Compose `admin` one-shot이 남았는지 먼저 확인한다. 특히 migration CLI가 끊겼다면 DB 작업이 계속될 수 있으므로
  종료·재실행·gate 해제를 추측해서 수행하지 않는다. incomplete phase는 자동 재시도를 막는다.
- backup은 `pg_dump --format=custom`+목록 검증까지 자동화했다. 실제 restore rehearsal와 off-host 암호화 보관,
  보관기간/용량 관리, root/admin role 재생성·secret 동반 복구는 첫 운영 활성화 전에 추가 확인한다.

## 검증 명령과 한계

```bash
.venv/bin/pytest -q tests/test_deploy_pipelines.py tests/test_pipelines_runner.py tests/test_pipelines_compose.py
MATE_PIPELINES_PG_QC=1 .venv/bin/pytest -q tests/test_deploy_pipelines.py -k 'postgres or real_airflow'
.venv/bin/ruff check ops/deploy_pipelines.py ops/prepare_pipelines_runner.py ops/airflow_runtime tests/test_deploy_pipelines.py tests/test_pipelines_runner.py tests/test_pipelines_compose.py
```

추가 PostgreSQL 검증은 명시적 opt-in이다. 로컬에 이미 있는 PostgreSQL 16과 `mate-pipelines:mat242-runtime` 이미지만
사용하며 테스트마다 정확한 UUID 이름의 network-none 컨테이너와 tmpfs metadata DB를 만든 뒤 그 컨테이너만 정리한다.
실제 운영 DB, 사용자 PostgreSQL/Testcontainers, host source/DB volume에는 접속하지 않는다.
Mac native arm64 검증을 운영 amd64/실제 VM 배포 성공으로 보고하지 않는다.

2026-09-28 로컬 검증에서는 실제 비특권 metadata app role로 schema를 생성하고 admission gate 설치 상태의
반복 migration/check-migrations를 통과했다. 같은 network-none namespace의 실제 패키징된 Airflow API/scheduler/
processor가 모두 healthy가 되었으며 DAG 10개 모두 paused, DagRun 0개, import 오류 0개, admission closed를 확인했다.
실행 플랫폼은 Mac의 Linux arm64이며 고정 운영 Compose의 host bind 디렉터리·VM systemd·amd64 실배포는 별도 검증 대상이다.

근거: [Airflow 3.2.1 건강 검사](https://airflow.apache.org/docs/apache-airflow/3.2.1/administration-and-deployment/logging-monitoring/check-health.html),
[Airflow upgrade/backup 절차](https://airflow.apache.org/docs/apache-airflow/3.2.1/installation/upgrading.html),
[Docker restart policy](https://docs.docker.com/engine/containers/start-containers-automatically/).
