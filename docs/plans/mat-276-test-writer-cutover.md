# MAT-276 — 테스트 Backend writer 안전 전환 설계

- 작성: 2026-10-26, 테스트 전용 Infra DESIGN 대화.
- 저장소: `/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-infra-test-writer-cutover`
- branch: `codex/MAT-276-test-writer-cutover`
- base/확인 HEAD: `1871c01d9b36c7435b23c569f522eb0de076d83c`, 시작 시 clean.
- 추적: [MAT-276](https://linear.app/mate-pjt/issue/MAT-276). child 생성 한도로 parent에서 추적. Backend와 별도 Infra PR.
- 승인 인수: 테스트 전용 보완에 대한 사용자 “진행해줘”, 범위 내 단계별 재승인 없음. 이 채팅은 설계·이 계획만 작성한다.
- **판정: DESIGN READY — 총괄의 후속 조사 범위에 따라 고정 test DB/app role의 읽기 전용 전역 Job 검증을 채택했다. 구현·독립 검증으로 인계 가능하다. 실제 설치/배포 READY는 별개이며 §7의 인증·topology 인수 전에는 활성화하지 않는다.**
- 설치·배포·권한 변경·SSH·root host 파일 조회·제품 코드 변경·테스트 실행·commit/push/merge를 하지 않았다. 새 harness도 만들지 않는다.
- 기존 `implementation_plan.md`는 MAT-269 증거이므로 덮어쓰지 않는다. 본 이슈의 근거는 이 문서와 필요한 코드만 인계한다.

## 1. 목표와 범위

Backend PR #123의 grade/raw 추가와 grade→LIMITED CHECK 이후에 구버전이 쓰면 GENERAL 저장이 거절되거나 최신 ungraded LIMITED에 오래된 grade/raw가 남을 수 있다. 이는 새 schema와 구버전 writer 혼재 위험이며 실제 운영 장애를 확인했다는 뜻이 아니다.

테스트 배포는 새 JVM 시작 전에 기존 HTTP 요청과 비동기 작업 완료를 확인하고 구버전 JVM을 정상 종료한다. 새 JVM 시작은 Flyway 및 새 worker 쓰기 가능성이 생기는 경계다. write 격리를 위해 테스트 API는 전환 중 일시적으로 503을 반환한다. 정상 경로에서도 중단 시간이 있으며, 실패하면 중단이 길어질 수 있다.

운영 maintenance, Pipelines, Pulumi, SQL role/IAM/sudoers, token/API gate, 과거 회차 재처리, 강제 종료, 자동 이전 이미지 rollback은 제외한다. test/prod DB와 role이 분리돼 있다는 인계를 전제로 하되 실제 설치 때 환경 연결을 별도 확인한다. 실제 환경을 조사하지 않았다.

## 2. 직접 확인한 근거

| 근거 | 확인 내용 |
| --- | --- |
| `ops/deploy.py`의 `deploy/rolling_deploy` | test는 start→health→switch→retire. prod는 `backend_maintenance.Production.run`으로 분기 |
| `ops/deploy.py`의 `retire` | HTTP 세션 0, restart=no, TERM, Running=false만 검사. 작업 완료·정상 exit·실행 identity 증명 없음 |
| `ops/deploy.py`의 `main` | 공통 deploy.lock과 ops-installation 검사를 사용. test `--finish-drain`은 현재 별도 journal 검사 없음 |
| `ops/compose/backend-test.yaml` | test VM에서 Flyway 활성화. candidate start보다 늦게 migration 경계를 잡을 수 없음 |
| `ops/compose/backend.yaml` | init=true, JVM 직접 실행, HTTP graceful, phase timeout 5m. Docker stop grace 20m이나 배포는 TERM만 사용 |
| `ops/haproxy/haproxy.cfg` | test/prod 각각 map 항목, HTTP server-close. 빈 test 슬롯으로 route를 바꾸면 신규 요청 503. 직접 slot 접근까지 막지는 않음 |
| `ops/install.py` | 전체 목록, identity 경로 권한, prod/Pipelines checkpoint와 lock에 접근. 이번 전달에 실행 불가 |
| `docs/backend-deployment.md`, `docs/runbook.md` | digest 명령 유지, 기존 설치 절차·실물 검증 한계 확인. 부분 `sudo install` 안내만으로 다중 파일 게시·동시 실행 보호가 충분하지 않음 |
| `implementation_plan.md` §1–9 및 기존 검증 기록/후속 CI 계약 | prod는 pending probe와 별도 fence가 있는 다른 프로토콜. test에 그대로 호출/복사하지 않음 |
| Backend read-only checkout HEAD `98314a1ba31c0086a31b2cf44ddf2148b070afdd` | source-payload executor와 AFTER_COMMIT dispatch를 확인. working tree에 별도 `plans/`가 있어 변경하지 않음 |

Backend 참조 경로: `/Users/sanghoon/.codex/worktrees/mat-276-ingestion-design/mate-backend`.
필요 소스: `global/config/AsyncConfig.kt`, `application/service/bid/licenselimit/event/BidNoticeLicenseLimitSourcePayloadReceivedEventListener.kt`, `application/service/nara/sourcepayloadjob/NaraSourcePayloadJobDispatcher.kt`, `NaraSourcePayloadJobCoordinator.kt`, `adapter/input/cli/deployment/CutoverProbeCommand.kt`, `application-dev.yml`, `ops/runtime/Dockerfile`, `.github/workflows/ci.yml` (모두 mate-api/src/main 아래 또는 명시한 저장소 상대 경로).
Backend build는 Boot 4.0.6. 현재 테스트 배포 job timeout은 45분이다. 실제 VM의 old digest/프레임워크 resolved version/종료 동작은 이 checkout으로 증명되지 않는다.

## 3. 작업 완료 선행 조건 — 정상 exit만으로 통과 금지

`AsyncConfig`의 sourcePayloadTaskExecutor와 airflowTriggerTaskExecutor는 모두 waitForTasksToCompleteOnShutdown=true, awaitTerminationSeconds=30이다. dev scheduling=false는 scheduler 등록을 막지만 AFTER_COMMIT listener는 활성이다. listener는 DB commit 뒤 executor에 제출하고 제출 거절을 catch한다. 따라서 HTTP 응답 완료는 비동기 저장 완료가 아니며, 제출 실패로 DB에 남은 작업도 있을 수 있다.

Spring executor 구현의 await timeout은 경고 후 반환한다. waitForTasksToCompleteOnShutdown=true는 그 자체로 무기한 대기를 뜻하지 않는다. Infra가 SIGKILL을 보내지 않아도 JVM shutdown hook 종료 후 실행 중 작업이 끝까지 완료된다는 보장은 없다. HTTP graceful 5m, Docker stop grace 20m, Infra 관찰 900초로 이 30초 제한을 늘릴 수 없다.

참고한 공식 소스: https://raw.githubusercontent.com/spring-projects/spring-framework/v7.0.7/spring-context/src/main/java/org/springframework/scheduling/concurrent/ExecutorConfigurationSupport.java (`shutdown`, `awaitTerminationIfNecessary`). 이는 API 의미의 확인이며, 배포 JAR의 정확한 resolved version과 일치했다는 증거가 아니다. 독립 검증은 인수한 실제 JAR의 의존성을 확인해야 한다.

**필수 의미:** 새 입력이 old로 들어오지 않는 조건에서 기존 accepted 작업이 장부에서 terminal로 확정됐고 해당 쓰기 transaction이 commit됐음을 확인한 뒤 TERM한다. terminal Job의 중복 runnable은 처리권을 다시 얻지 못하는 계약을 검증한다. TERM 이후에도 잔여 미완료/새 제출이 없다는 증거가 있어야 candidate를 시작한다. “완료”는 업무 처리 결과가 확정됐다는 뜻이며 성공하지 않은 데이터를 임의 성공 처리하거나 과거 pending을 재처리하는 것이 아니다. count/status의 정확한 업무 정의는 Backend가 소유한다.

현재 HTTP 통계, `Running=false`, PID=0, exit 0/143, 일정 시간 sleep, 몇 번 연속 idle, readiness, source code의 설정 존재는 이 증거를 대신하지 못한다. 기존 prod cutover probe의 legacy/v2 한정 결과도 모든 test accepted 작업 완료 증거가 아니므로 재사용하지 않는다. shutdown 경과시간 <30초 같은 간접 추정이나 로그에 경고가 없다는 추정도 채택하지 않는다.

### 3.1 후속 결정: test 전용 읽기 전용 DB 관찰을 추가한다

총괄의 후속 인계와 소스를 추가 확인했다. `ops/compose/test-database.yaml`의 DB container는 `mate-test-postgres`, DB는 `mate_test`, `ops/database/test-roles.sql`의 앱 역할은 `mate_test_app`이다. `mate_test_admin`은 initializer/admin이며 조회에 사용하지 않는다. 기존 helper는 없지만 권한을 늘리지 않는 고정 조회를 새 test 모듈 내부에 둘 수 있다. Backend 제품 코드/API 변경을 필수로 요구했던 최초 판단은 이 경로로 해소한다.

조회는 승인된 공통 source-payload 처리의 완료를 증명한다. 메일 발송·외부 Airflow 실행 등 모든 비동기 부수효과의 업무 성공까지 뜻하지 않는다. 해당 코드 밖의 test DB writer가 있다면 topology 조건을 만족하지 못하므로 배포를 거절한다.

**고정 실행 계약** (명령 배열로 생성, shell 금지): 신원을 확인한 `mate-test-postgres`의 exact container ID에 `/usr/bin/docker --host unix:///var/run/docker.sock exec --interactive --user postgres <ID> /usr/bin/env -i PATH=/usr/bin:/bin HOME=/nonexistent LC_ALL=C PGCONNECT_TIMEOUT=3 PGPASSFILE=/dev/null/mate-test-cutover.pgpass /usr/bin/psql -X -w -q -A -t -v ON_ERROR_STOP=1 -h /var/run/postgresql -p 5432 -U mate_test_app -d mate_test -f -`를 실행한다. SQL은 모듈의 고정 literal을 stdin으로 보내고 EOF를 닫는다. host Docker 실행 환경도 기존 고정 환경만 사용한다. container/user/socket/실행 파일은 격리 fixture와 관리자 사전 점검으로 확인하며 실패 시 다른 user/socket/host로 fallback하지 않는다.

- `-X`로 psqlrc 제외, `-w`로 password prompt 금지, env 초기화와 빈 passfile로 ambient 인증정보 배제. DB password 파일/SSM/AWS/config/pgpass/컨테이너 전체 env를 읽거나 복사하지 않는다. 기존 local 인증 방식 그대로 접속을 시도한다. trust/peer/SCRAM을 추정하거나 pg_hba를 수정하지 않는다. 연결 실패는 UNKNOWN이며 관리자 역할 접속 후 SET ROLE로 우회하지 않는다.
- DB container의 name, image ID/승인된 PostgreSQL 16 이미지, StartedAt/RestartCount, running 상태와 고정 Compose DB topology를 최초와 각 조회 전후 비교한다. DB 교체/재시작/실행 변화는 이번 operation 실패다. 초기 이미지 drift는 관리자가 승인한 실제 설치 정보 없이는 자동 채택하지 않는다.
- 연결 즉시 `BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;`, `SET LOCAL statement_timeout='5s';`, `SET LOCAL lock_timeout='1s';`, `SET LOCAL idle_in_transaction_session_timeout='5s';`, `SET LOCAL search_path=pg_catalog;`, `SET LOCAL row_security=off;`. 현재 DB/session_user/current_user, read-only와 isolation, PostgreSQL major=16, 앱 역할의 NOSUPERUSER/NOCREATEDB/NOCREATEROLE/NOREPLICATION/NOBYPASSRLS를 검증한다.
- 고정 `public.nara_source_payload_processing_jobs`에 한정해 실제 table(relkind=r, 비임시/비외부/비partition), owner, RLS 비활성, inheritance 없음, 필요한 column의 정규 type/not-null, PK 및 status/처리권/terminal count CHECK의 검증 여부와 정의를 catalog에서 검사한다. 아래 `test-source-job-drain/v1`의 필요한 구조와 CHECK fingerprint로 비교한다. 이는 Flyway version이 아니라 조회 의미의 독립 contract version이다. view/function 또는 search_path 대체 객체를 실행하지 않는다. 조회 SQL은 pg_catalog builtin 외 임의 DB 함수를 호출하지 않는다.
- **전체 Flyway version/checksum 검사를 제거한다.** probe는 `public.flyway_schema_history`를 읽지 않는다. max(version), 전체 이력 집합, V129/V130 allowlist 모두 사용하지 않는다. 관련 Job 계약의 실제 catalog를 직접 확인하며, 해당 계약에 영향 없는 migration 추가만으로 Infra 코드 갱신을 요구하지 않는다. 앱의 Flyway 자체 검증/실행은 기존대로 candidate 시작 때 수행하고, 실패 시 old rollback 금지 경계도 그대로 유지한다.
- 출력은 schema/identity_valid/catalog_valid/unknown_count/pending_count/other_app_sessions/prepared_transactions의 작은 고정 JSON 한 줄과, ROLLBACK 뒤 고정 SELECT로 반환한 `ROLLED_BACK` 한 줄의 정확한 두 record만 허용한다. stdout 상한 4 KiB, 빈 stderr, psql exit 0, **ROLLBACK 완료 marker**까지 모두 검사한다. 오류 상세/SQL/row/원문은 출력하지 않는다. JSON key 추가/중복·NULL·음수·overflow·정해진 두 줄 밖 추가 출력·중간 성공 출력 뒤 nonzero를 거절한다. phase receipt에는 집계값과 계약 version/hash만 기록한다.
- 한 호출의 전체 상한 10초. 정상은 명시 `ROLLBACK;` 후 종료하며 오류는 ON_ERROR_STOP 종료/연결 해제로 rollback된다. timeout은 Docker exec client 종료가 DB child 종료를 보장하지 않으므로 UNKNOWN으로 중단한다. 서버 statement/idle timeout으로 수명이 제한돼도 종료 확인 없이 즉시 재시도하지 않는다. 새 writer 기동 없음.

[psql 옵션](https://www.postgresql.org/docs/16/app-psql.html), [READ ONLY 및 snapshot 의미](https://www.postgresql.org/docs/16/sql-set-transaction.html)를 확인했다. READ ONLY는 임의 코드를 안전하게 실행하는 sandbox가 아니므로 위 고정 SQL·대상 catalog 검증을 함께 적용한다.

### 3.1.1 필요한 catalog fingerprint: `test-source-job-drain/v1`

전체 migration 이력은 이 집계의 필요조건이 아니다. 성공 이력이 같아도 수동 DDL로 CHECK/RLS가 달라질 수 있고, 이력이 달라도 다른 테이블의 변경은 이 Job 집계를 바꾸지 않는다. 따라서 실제 읽는 장부의 구조·허용 값·terminal 의미를 검사한다. V130은 직접 확인한 결과 `bid_notices`만 변경한다. V131/V132는 총괄이 전달한 장부와 무관한 변경이라는 인계를 따르며, 실제 migration diff의 관련성 확인은 각 Backend 검증에서 수행한다. 버전 번호만으로 무관하다고 간주하지 않는다.

`test-source-job-drain/v1`은 다음 좁은 관찰 계약을 뜻한다. 새로운 전체 schema version을 뜻하지 않는다.

| 대상 | 필수 보증과 근거 |
| --- | --- |
| relation | 정확한 public namespace의 영속 ordinary table, owner=mate_test_app, RLS/force-RLS=false, inheritance/partition 없음. 이름만 같은 view/foreign table/별도 schema를 거절 |
| key | id는 pg_catalog.int8 NOT NULL, id 단독의 유효한 PK. 승인된 old artifact가 이 장부에 Job을 기록하는 계약과 대응 |
| 상태/종류 | status=pg_catalog.varchar(30) NOT NULL, payload_type=pg_catalog.varchar(50) NOT NULL. native type/typmod와 승인된 기본 deterministic collation을 검증하며 domain/custom collation으로의 대체는 UNKNOWN |
| 처리권/재시도 | processing_token=uuid nullable, processing_started_at/next_retry_at=timestamptz nullable. 아래 owner/retry CHECK가 같은 열을 참조하는지 확인 |
| 결과 수 | item_count/succeeded_item_count/failed_item_count/excluded_item_count=int4 NOT NULL. 음수 금지와 terminal 합계/결과 CHECK 확인 |

필수 CHECK 이름은 `chk_nara_source_payload_jobs_` 접두사의 아래 **12개만** fingerprint 대상이다. constraint 이름 존재만으로 통과시키지 않는다.

- `status`: V16의 정확한 6개 상태. 별도 count의 unknown-status 검사와 함께 적용한다.
- `payload_type`: V127의 정확한 7개 종류. BID_NOTICE_LIST와 INDUSTRY_MASTER 포함. 업종 parser version으로 범위를 줄이지 않는다.
- `processing_owner`: V16. PROCESSING만 token·started_at을 가지고 다른 상태에는 둘 다 없음.
- `retry_time`: V16. RETRY_WAIT만 next_retry_at을 가짐.
- `terminal_counts`: V16. PROCESSED/PARTIALLY_PROCESSED의 item_count가 성공+실패+제외 합과 같음.
- `processed_counts`, `failed_counts`: V16. 각각 실패 0, 성공 0이라는 terminal 의미를 유지.
- `partial_counts`: V127. PURCHASE_ITEM/INDUSTRY_MASTER는 failed>0, 그 외 종류는 succeeded>0 및 failed>0. V31의 이전 정의를 잘못 채택하지 않는다.
- `item_count_non_negative`, `succeeded_count_non_negative`, `failed_count_non_negative`, `excluded_count_non_negative`: V16. 집계 결과 수의 음수 금지.

구현은 검토한 V16의 위 정의와 V127의 최종 두 정의를 고정 fixture DDL로 만들고 PostgreSQL 16의 `pg_catalog.pg_get_constraintdef(oid, false)` 결과를 정렬된 `(constraint_name, definition)` tuple로 인수한다. 이 tuple 및 위 열/type/typmod/nullability 계약의 canonical JSON SHA256을 contract fingerprint로 고정한다. 실제 DB 값에서 실행 중 새 expected hash를 만들거나 동적으로 등록하지 않는다. hash 값은 fixture를 실행한 IMPLEMENT/TEST가 이 문서에 증거와 함께 기록하며 DESIGN에서 가짜 값을 작성하지 않는다.

각 CHECK는 같은 relation의 contype=c, convalidated=true, conislocal=true, coninhcount=0, connoinherit=false여야 한다. 정의 비교는 고정 PG16/search_path에서 나온 표현을 그대로 사용하고, 의미를 넓히는 문자열 치환·부분 문자열 검사를 하지 않는다. legitimate deparser 차이도 검증되지 않았으면 UNKNOWN이며, 필요한 경우 동일 의미의 표현만 격리 검증 후 명시 지원한다. PK도 실제 column 번호/유효성을 대조한다. constraint 삭제/약화/NOT VALID/이름만 재사용은 fail closed다.

request_key, collection/run/query type, 사업종류, 인덱스 이름, 다른 테이블의 FK/트리거, 원문/업종 link/parser version 전체 schema는 fingerprint에 넣지 않는다. 집계에는 이들에 의한 WHERE/JOIN이 없으므로 무관한 열·인덱스·CHECK 추가만으로 불일치시키지 않는다. 다만 필수 열/타입/필수 CHECK나 relation의 owner/RLS/상속 등 위 계약에 영향을 주면 항상 거절한다. DB count만으로 앱이 terminal 기록 이후 추가 쓰기를 하지 않는다는 사실을 증명하지 못하므로 아래 artifact 검증을 유지한다.

**old artifact 확인은 별도 유지:** 최초 관리자가 인수한 exact digest/image ID와 source/JAR 증거, accepted Job 저장·finalizer의 동일 TX terminal 기록·terminal 재선점 불가·scheduler=false를 독립 테스트로 확인한다. 이후는 직전 성공 journal의 exact candidate digest/image ID가 다음 old와 일치해야 하며, 해당 release의 Backend 검증이 같은 Job 계약을 유지했음을 인계한다. 불명확한 old를 schema 번호로 추정해 지원하지 않는다. 승인 digest 교체 자체는 새 배포 도구 코드를 요구하지 않는다. 신뢰된 release 검증/관리자 topology 전제는 전체 Flyway 이력 검사 유무와 무관하게 필요하다.

이 좁은 검증은 privileged 관리자에 의한 임의 데이터 조작이나 검증되지 않은 앱의 장부 우회 쓰기를 탐지하는 범용 장치가 아니다. 전체 Flyway checksum 검사도 그 행위를 증명/차단하지 못한다. 해당 계약을 깨는 Job 변경이 있으면 `v1`을 자동 확대하지 않고 관련 배포 계약을 다시 검토한다. 장부와 무관한 V130/131/132 적용은 그 이유만으로 Infra 갱신을 요구하지 않는다.

### 3.2 count와 terminal 계약

추가 확인한 소스는 `NaraSourcePayloadJobStatus`, `NaraSourcePayloadType`, `NaraSourcePayloadProcessingJobPersistenceAdapter`, V16/V17/V19/V20/V127–130, `BidNoticeListSourcePayloadIngestionFinalizer`, `BidNoticeListSourcePayloadJobFinalizer`, `BidNoticeLicenseLimitSourcePayloadJobFinalizer`다. 접수와 Job 생성은 같은 TX, 결과 쓰기와 terminal 상태도 finalizer의 같은 TX에 있다. 실제 old artifact가 이 계약을 구현하는지 TEST에서 대조한다.

고정 집계의 의미는 다음과 같다. 이는 설계 SQL이며 이번에 DB에서 실행하지 않았다.

```sql
SELECT
  count(*) FILTER (WHERE status IS NULL OR status NOT IN
    ('RECEIVED','PROCESSING','RETRY_WAIT','PROCESSED','PARTIALLY_PROCESSED','FAILED')
    OR payload_type IS NULL OR payload_type NOT IN
    ('PARTICIPATION_REGION','BID_NOTICE_LIST','LICENSE_LIMIT','BASE_AMOUNT',
     'PURCHASE_ITEM','BID_RESULT','INDUSTRY_MASTER')) AS unknown_count,
  count(*) FILTER (WHERE status IS NULL OR status NOT IN
    ('PROCESSED','PARTIALLY_PROCESSED','FAILED')) AS pending_count
FROM public.nara_source_payload_processing_jobs;
```

current job pointer/run/기간/deleted_at/next_retry_at/parser version으로 제외하지 않는다. 따라서 legacy/v2/v3 업종과 BID_NOTICE_LIST 모두 포함되며 soft-delete pending, 미래 retry, lease 만료도 막는다. 원문 JSON/text, payload, 에러 메시지, 업무 식별자는 읽거나 반환하지 않는다. catalog·terminal count/owner 불변식이 깨졌으면 UNKNOWN이다. terminal인 FAILED/PARTIALLY_PROCESSED는 성공으로 바꾸지 않으며 기존 업무 결과가 확정됐다는 의미만 인정한다. 기존 18개 업종 보류 같은 업무 정책은 변경하지 않는다.

preflight에서는 인증/catalog 유효 여부만 요구하고 pending>0은 허용한다. HTTP drain 뒤에는 새 snapshot의 호출을 최대 300초 반복해 unknown=0/pending=0을 기다린다. 기존 세션은 작업 완료를 위해 살아 있어도 된다. 0 관찰 뒤 old restart=no/TERM/정상 종료를 거쳐 **새 연결·새 snapshot**으로 다시 검사한다. 마지막에는 `pg_catalog.pg_stat_activity`에서 datname=mate_test/usename=mate_test_app이고 pid<>pg_backend_pid()인 연결이 0이어야 한다. query text는 읽지 않는다. 고정 DB의 `pg_prepared_xacts`도 count=0이어야 한다. 다른 role로 작동하는 writer가 없다는 topology 인수가 별도로 필요하다.

old PID 0만으로 서버 측 미완료 transaction이 사라졌다고 추정하지 않는다. 종료 후 연결 소멸은 최대 30초 관찰하고 그 다음 final count를 새 snapshot으로 확인한다. count 조회 직전/직후에도 app session 부재 및 DB identity를 재검사한다. 통계 snapshot cache를 재사용하지 않도록 `pg_catalog.pg_stat_clear_snapshot()` 뒤 session count를 다시 얻으며, old session 0을 확인한 호출과 final 업무 count 호출은 별도 connection/transaction으로 수행한다. HTTP drain→사전 count→old 종료→DB session 소멸→최종 count의 조합이 장벽이며, 사전 count=0 한 번만으로 start하지 않는다. final count가 busy면 실패로 남기고 자동 재처리/worker 재시작을 하지 않는다.

전제는 모든 관련 입력이 기존 HAProxy 경유 HTTP에서 끝나고 자동 scheduler=false이며, 외부 Mac/관리자/독립 worker가 test DB에 쓰지 않는 것이다. 이 전제를 확보할 수 없으면 read-only 관찰만으로 신규 쓰기 경쟁을 막을 수 없어 사전 거절한다. 새 DB gate/권한/접근 차단 장치를 추가하는 것으로 조용히 범위를 넓히지 않는다.

30초 shutdown 제한은 여전히 존재한다. 이 설계는 TERM 전에 DB의 accepted 미완료를 비우고 TERM 뒤에도 0인지 확인하므로 단순 정상 exit에 의존하지 않는다. 이미 제출된 중복 runnable이 남아 있더라도 terminal Job 처리권을 다시 얻지 못하는 계약을 실제 old artifact로 확인한다. 그 계약 밖 쓰기가 발견되면 DESIGN의 가정 위반으로 보고한다.

## 4. 최소 구현 allowlist

이번 DESIGN 편집: 이 문서 하나.

후속 Infra IMPLEMENT 후보는 다음으로 고정한다. §3의 고정 SQL/catalog fingerprint를 구현·검증하며, 실제 설치 인수 전에는 배포 가능으로 표시하지 않는다.

- `ops/backend_test_cutover.py` 신규: test 고정 전환 조정기, test journal, identity/종료/완료 계약 검증. prod 모듈 import 없음.
- `ops/deploy.py`: test `deploy` 분기, test `--finish-drain` 거절/미완료 검사, 고정 sibling 허용명 추가만. prod branch와 공통 동작 본문 변경 금지.
- `tests/test_test_writer_cutover.py` 신규: 상태 머신·고정 DB probe·최소 게시 계약 검사.
- `tests/test_deploy.py`: test dispatch 기대값과 test finish-drain 경계에 필요한 변경만. rolling 자체 단위 검사는 유지.
- `tests/test_backend_cutover.py`: 기존 격리 실제 fixture 참조만. prod fixture와 skip 의미 변경 금지.
- `tests/test_test_writer_cutover_runtime.py`: 총괄이 분리한 독립 TEST 채팅 소유. explicit 실제 old/new artifact + 합성 DB/HAProxy/JVM/init 검증 전용이며 기능 범위 추가 없음. IMPLEMENT는 이 파일을 수정하지 않는다.
- `docs/backend-deployment.md`, `docs/runbook.md`: test 경로/부분 전달/실패 복구 안내만 변경.
- 이 계획 문서: 구현·독립 TEST·REVIEW 인수 결과.

변경 금지: `ops/backend_maintenance.py`, `ops/deploy_prod.py`, `ops/deploy_pipelines.py`, prod runner 준비/identity/SQL/Compose/HAProxy 설정, 기존 install.py, Pulumi 및 다른 repo 제품 파일. 새 전용 모듈이 기존 공통 `switch(recover=False)`, `start(prepared=True)`를 읽어 재사용할 수 있으나 기존 메서드 의미를 바꾸지 않는다.

신규 module이 없는 설치본은 test 배포 실패이며 rolling fallback 없음. 기존 전체 installer와 혼용하지 않는다. 향후 전체 installer 지원은 별도 변경이며, 그 도구가 test 모듈 없는 설치를 만들면 test가 fail closed하는 사실을 문서화한다.

## 5. 정확한 전환 순서와 durable 상태

기존 digest 한 개의 외부 인터페이스를 유지한다. CLI/env로 임의 timeout/path/environment/skip/force 옵션을 받지 않는다. 공통 Backend deploy.lock을 그대로 사용하며 신규 lock inode를 만들거나 교체하지 않는다. Pipelines lock은 접근하지 않는다.

test 전용 `/opt/mate/state/test-cutover.json` (root:root 0600), schema/version, operation UUID, 후보 digest/image ID, old slot/container ID/image ID/StartedAt/PID/RestartCount/restart policy, 원래 test route, 완료 관찰 receipt, phase를 기록한다. 비밀/업무 payload/원문/전체 로그는 저장하지 않는다. unknown schema, 중복 key, 필수 값 누락, symlink/hardlink/부적절 권한은 거절한다. 상태마다 file 및 parent fsync, 부작용 전에 intent 저장이 필수다.

| 단계 | 선행 조건과 정확한 효과 |
| --- | --- |
| preflight | root 경로·기존 공통 installation complete·test installation complete·cutover complete/없음 검사. 불완전 journal이면 자동 재개 금지. digest 검증, 10 GiB 여유, pull≤900초, exact image ID, Compose config 검증. 후보 실행·DB 접속 없음 |
| prepared | disk/runtime 전체 route 일치. active old 정상 실행, inactive 미실행. test slot 밖 test writer/직접 slot 유입 가능성이 없다는 배포 topology 인수 및 검증. §3 완료 관찰 기능·artifact 지원 확인. 모호하면 아직 HTTP 변경 전 거절 |
| route-close-intent | candidate 미실행 재확인 후 test route를 빈 candidate slot으로 `switch(recover=False)` 전환. prod route 값은 유지. route 결과 불명확 시 다음 단계 금지 |
| http-draining | 양쪽 route 일치/old identity 고정. old HAProxy 세션 0까지 최대 300초. timeout 또는 통계 unknown이면 old를 TERM하지 않고 new도 시작하지 않음 |
| work-draining | old를 살려둔 채 §3의 확정된 완료 관찰로 accepted 작업/queue/쓰기 종료 대기 최대 300초. pending/unknown은 new 시작 금지. 추가 작업을 제출하거나 과거 회차를 복구하지 않음 |
| old-disable-restart-intent | old identity 재검증, exact ID만 restart=no로 변경·확인. 다른 이름/새 container ID로 대체 탐색 금지 |
| old-term-intent | 같은 ID/StartedAt/PID/RestartCount가 계속 정상 실행 중임을 확인 후 TERM 1회. `docker stop`, SIGKILL, rm -f, recreate old 금지 |
| old-stopped | TERM/명령/관찰 합쳐 최대 900초. 같은 container/image/execution, exited, PID 0, Running/Restarting/Paused=false, OOM=false, State.Error 없음. 정상 exit는 실제 old JVM/init fixture로 확정(현재 기대 0/143). 선행 crash/종료는 소유한 정상 종료 아님. test writer 잔류 없음 확인 |
| completion-confirmed | §3 post-stop 완료 증거와 topology 재확인. 프로세스 부재와 작업 완료 모두 필요. 시간초과 후 늦게 종료됐어도 자동 승격 없음 |
| candidate-start-intent | **이 기록부터 migration이 실행됐을 수 있음.** 같은 검증 digest/image ID와 슬롯, old 부재, 완료 receipt, route 일치를 재확인. `--pull never` 기동. 명령 timeout을 “시작하지 않음”으로 해석하지 않음 |
| candidate-ready | exact candidate identity, readiness 3회 연속 + HAProxy UP, old 부재, test/prod route 보존 확인. health 최대 180초. 빈 슬롯 route는 이미 candidate를 가리키므로 HAProxy UP 때 트래픽이 재개될 수 있음 |
| complete | 기존 test.json 형식으로 성공 image/active/previous 기록 후 journal complete. 어느 기록이든 실패하면 성공 아님. old는 stopped/restart=no로 보존. 다음 배포가 완료 journal만 수용 |

처음 설치처럼 old가 없거나 두 슬롯 모두 실행, active가 죽어 있거나 기존 DRAIN_PENDING이면 자동 cold-start/retire로 대체하지 않고 사전 거절한다. 초기 기동은 이번 정상 교체 계약 밖이다. runtime topology 확인은 test runtime 식별 정보와 허용 슬롯에 한정하며 prod credential/전체 Docker env/log를 덤프하지 않는다. 신뢰된 관리자 또는 별도 Mac writer가 test DB에 직접 쓰는 것까지 HAProxy로 봉쇄했다고 주장하지 않는다. 해당 유입이 없음을 인수하지 못하면 진행 불가다.

총 budget은 45분 job 안에 명령 timeout과 마지막 기록 시간을 포함해 맞춘다. 모든 subprocess는 현재 단계의 남은 monotonic deadline으로 제한한다. 상한 합만 보고 부모 취소가 없다고 가정하지 않는다.

## 6. 실패·취소·재개·rollback 경계

- preflight 거절: 기존 route/writer 유지. pull 캐시 외 runtime 변경 없음.
- route-close 이후 HTTP/work drain timeout: old는 실행될 수 있고 test route는 빈 슬롯일 수 있다. **new 시작에 대해 fail closed**이며 모든 DB 쓰기가 차단됐다는 뜻은 아니다. 자동 route 복귀/old 재시작/TERM 없음.
- TERM timeout: new 시작 없음. old가 아직 처리 중이면 그대로 둔다. owner process/worker/container를 임의 종료하지 않는다. 30초 executor timeout 후 old가 정상 code로 종료돼도 완료 증거 없으면 실패다.
- Docker inspect/TERM 결과 unknown, OOM/137/비정상 exit, identity 변경, writer 재등장, receipt/state/fsync 실패: 다음 부작용 없음. incomplete 보존.
- candidate-start-intent 이후 readiness/migration/route/기록 실패: schema 또는 새 쓰기가 이미 변했을 수 있다. old start/route rollback, 새 candidate 자동 kill/recreate, 이전 digest 자동 배포 없음. 후보가 HTTP를 받고 있을 수도 있으므로 완전 outage라고 단정하지 않는다.
- controller 취소/host 재시작: journal intent가 남는다. 명령 child가 살아 있거나 이미 효과가 있었을 수 있으므로 phase만 보고 재시도하지 않는다. journal 삭제·complete 수동 덮어쓰기는 복구 절차가 아니다.
- `test --finish-drain`: 새 프로토콜에서는 legacy retire 우회로 사용할 수 없다. 명시적으로 거절하며 incomplete를 검사한다. prod finish-drain의 기존 동작은 유지한다.
- 재개는 자동 CLI가 아니라 총괄이 exact operation/identity/완료 증거/route/schema 경계를 읽고 검토한 forward 절차로 한다. runtime 시작 전임이 증명되는 중단은 old가 아직 살아 있고 호환성이 유지된 경우에 한해 route 복원 검토 가능. 시작 가능 경계 이후는 호환 후보의 forward 배포만 검토한다.
- runtime 도구의 rollback도 완료/진행 중 journal과 새 schema를 무시하고 예전 rolling을 복원하면 안 된다. 관리자 파일 복구와 앱 rollback은 다르다.

## 7. 기존 최소 수동 전달 경로와 사용자 실행 경계

`docs/backend-deployment.md:129–134`에 이미 공용 deploy.lock inode 유지, 검증 root 전용 복사본/백업, 원자 교체 절차가 있다. 이를 이번 두 파일에 좁혀 사용하며 신규 installer/harness를 만들지 않는다. `ops/install.py --update`와 `prepare_prod_runner`는 실행하지 않는다.

전달 대상은 승인 commit의 다음 두 파일과 이전/신규 SHA256 manifest뿐이다. SQL은 test 모듈 내부 literal이므로 세 번째 runtime 파일이 없다.

- `/opt/mate/ops/backend_test_cutover.py` root:root 0644
- `/opt/mate/ops/deploy.py` root:root 0644

기존 wrapper/Compose/route/identity/lock inode 및 prod/Pipelines 파일·권한을 바꾸지 않는다. 관리자 권한으로 수행할 고정 부분 전달 명령은 IMPLEMENT가 `docs/backend-deployment.md`에 재현 가능한 순서로 작성하고 독립 REVIEW가 대상 경로·정확한 hash·lock 수명·원자 게시·백업을 검사한다. 임의 glob/전체 ops 복사/출처 미확인 root Python 실행은 금지한다.

사용자/관리자의 최소 선행 확인은 다음 네 가지다. 이 채팅은 확인하지 않았으며 SSH나 root 파일 우회 조회도 하지 않았다.

1. 승인된 test old digest와 DB container/Compose identity를 확인한다. test 앱은 이 DB/role을 사용하고 HAProxy 밖 직접 API·Mac DB writer·별도 worker·scheduler 유입이 없어야 한다. 불명확하면 전환하지 않는다.
2. §3의 **그대로인 app-role local-socket read-only 조회**를 먼저 검증한다. 인증/카탈로그 실패면 현재 배포를 보존하고 중단한다. 비밀번호 조회·저장, admin fallback, pg_hba/role 변경은 없다. 필요한 새 권한/인증 변경은 총괄의 별도 범위 판단 대상이다.
3. test runner 배포 접수를 잠시 중지하고 진행/대기 deploy가 없음을 확인한다. 실제 service 이름과 사용자 실행 방식은 관리자가 확인하며 임의 unit을 만들지 않는다. old Python 코드가 이미 메모리에 로드된 채 lock 뒤에서 실행되는 경쟁까지 배제해야 한다. prod runner/service는 멈추지 않는다.
4. 기존 deploy.lock을 NB 취득한 같은 관리자 작업 안에서 안전한 모든 경로·승인 old hash를 검사하고 root 전용 검증 복사본/백업을 만든다. 배포 중이면 즉시 중단하며 lock을 제거하지 않는다. 아래 게시와 재검산까지 lock을 유지한다.

게시 순서: `test-cutover-installation.json`(0600)에 installing intent와 승인 pair hash를 fsync → 새 test module atomic replace/fsync → deploy.py 마지막 atomic replace/fsync → 두 hash 재검산 → installation complete fsync. 기존 root 디렉터리 권한을 고치지 않는다. 새 test 진입점은 설치 기록과 pair hash를 확인하고 prod 경로는 이 기록/모듈에 접근하지 않는다. 공통 ops-installation/Pipelines checkpoint는 쓰거나 읽지 않는다(기존 deploy.main의 공통 installation 검사 자체는 유지).

중간 실패면 runner를 재개하지 않고 검토한 정확한 pair로 forward 복구한다. 첫 활성화 전이며 candidate 시작이 없음을 증명할 때만 검증 백업 복원도 검토 가능하다. 새 schema 전환 후 예전 rolling deploy.py를 복원하는 일반 rollback은 금지다. 대상 파일 hash 일치와 test probe 유효함을 확인한 후 관리자만 test runner를 재개한다. 대화형 sudo가 필요하면 사용자 터미널에서 수행하며 Docker group 등으로 우회하지 않는다.

반복 배포 명령은 기존 `sudo -n /usr/local/sbin/mate-deploy test <approved-digest>` 그대로다. 새 sudoers/계정/group/서비스 정의가 없다. 이 최소 실제 설치 인수를 받기 전 Backend dev 병합으로 첫 자동 배포를 유발하지 않는다. 전체 installer가 나중에 pair를 덮으면 hash 검증으로 test를 차단하며 rolling fallback을 하지 않는다.

## 8. 독립 검증 행렬

| 사례 | 필수 관찰 |
| --- | --- |
| 정상 전환 | HTTP 마지막 응답·비동기 마지막 commit·old 종료가 모두 candidate 최초 start/migration보다 앞섬 |
| HTTP 0, async 실행/queue 존재 | 완료 전 TERM/start 없음. busy timeout에서 new start 0 |
| AFTER_COMMIT 제출 경쟁·제출 거절·future retry | 완료 수단이 누락/미확정 작업을 safe로 내보내지 않음 |
| 30초 초과 작업, 다수 queued 작업 | 실제 old JAR와 격리 DB에서 TERM 전 pending 소진까지 대기함을 확인. timeout이면 TERM/start 0. 종료 중 잔여가 생기면 post-stop count로 차단 |
| 실제 JVM/init 종료 | exact ID, PID 0, 정상 code/OOM=false와 별개로 accepted 작업 최종 상태·commit 검증 |
| 선행 crash/restart/TERM unknown | owned shutdown으로 채택하지 않음; candidate 0 |
| HTTP/work/TERM/health timeout | 각 phase 정지, 자동 KILL/rollback/restart/재처리 0 |
| 각 intent/fsync 전후 중단 | incomplete 재실행 거절; surviving child 효과를 없었다고 추정하지 않음 |
| candidate start 응답 유실/health 실패 | migration 위험 상태 유지; old restart 0 |
| map mismatch/반쪽 영속화 | 다음 단계 차단. 실제 HAProxy에서 신규 503·기존 연결 완료·prod route 불변 |
| unknown writer/직접 유입·두 active·old 없음 | 변경 전 거절. active name만 검사해 넘어가지 않음 |
| concurrent test/prod deploy | 기존 공유 lock 유지, loser 비성공. inode 불변 |
| install 실패·drift·symlink/hardlink·권한 오류 | 대상 2개 외 쓰기 0, prod/Pipelines state 조회 0, test complete 금지 |
| 설치 중 old caller/runner race | 접수 정지·진행 없음 인수 전 적용 거절. 게시 순서/해시 일치 확인 |
| prod 회귀 | prod module/동작 byte 또는 AST 비교, 기존 prod/maintenance/Pipelines tests 통과, test module import·journal 접근 0 |
| test finish-drain/잘못된 인자 | 우회 종료/rolling 없음; prod 기존 동작 유지 |

구현 자가 검증 후 독립 TEST와 REVIEW는 별도 사용자 표시 채팅에서 수행한다. mock은 순서/실패 경계 검증에만 쓴다. 실제 workload 완료의 증거는 synthetic data를 가진 격리 DB + exact old/new artifact + 실제 HAProxy/JVM/init에서 확보한다. shared test DB, 운영 DB/SSM/credential/host root 경로는 사용하지 않는다. fixture가 없는 경우 skip을 PASS로 적지 않는다. Gradle이 필요하면 Backend 검증 채팅에서 해당 checkout의 `.agents/bin/gradle-safe`만 사용한다.

후속 명령 예시: 준비된 Python 환경에서 focused pytest (`test_test_writer_cutover`, `test_deploy`, `test_deploy_prod`, `test_backend_maintenance`, `test_deploy_pipelines`, `test_install`, `test_prod_runner`), ruff check/format check, 전체 pytest, 기존 opt-in의 격리 실물 테스트. 환경 설치나 이미지 pull은 이 DESIGN이 수행/승인하지 않는다. `git diff --check`는 문서 편집 확인에만 실행했다.

### 8.1 추가 격리 DB 통합 검증과 한계

실제 PostgreSQL 16 Docker fixture에서 합성 schema/행을 만들고 app-role probe를 실행한다. 모든 7개 payload type, terminal 3종, RECEIVED/PROCESSING/RETRY_WAIT, 미래 retry, soft-deleted pending, current pointer 밖 행, 업종 legacy/v2/v3, NULL/unknown 삽입 가능한 손상 schema를 독립 확인한다. production probe와의 차이(BID_NOTICE_LIST/v3 포함)를 명시적 회귀로 둔다.

권한/계약 음성 사례: wrong DB/role, 권한 부풀린 app role, 인증 요구, RLS/뷰/foreign/partition 대체, 필수 column type·CHECK drift, 관련 Job 계약을 바꾸는 migration, 테이블 누락, malformed stdout, stderr/nonzero, SQL lock/statement timeout. 모두 safe를 반환하지 않아야 한다. role/pg_hba 수정은 fixture 초기 구성에만 하며 배포 helper 실행의 부작용으로 들어가면 FAIL이다. fixture 데이터/스키마 전후 동일, 설정/권한 write 0, 원문 sentinel 미조회·미출력을 확인한다.

migration 독립성의 양성 회귀: 동일 Job 계약 fixture에 다른 업무 테이블/column/CHECK를 추가하고 Flyway 이력을 V130/131/132에 해당하는 후속 이력으로 바꿔도 probe 판정이 같아야 한다. probe가 Flyway history를 조회하지 않는지 실행 SQL allowlist로 확인한다. 해당 세 실제 migration의 적용 fixture가 준비되면 실제 적용 후에도 같은 fingerprint임을 확인한다. 합성 무관 DDL 검증과 실제 migration 적용 검증은 결과에 구분한다. Job의 무관 column/index 추가도 허용하되 필수 status CHECK의 허용값 확대, NOT VALID 교체, terminal CHECK 약화, RLS 활성화, 필수 열 type/nullability 변경은 별도 음성 회귀로 거절한다. pending 행이 0이어도 관련 contract drift는 UNKNOWN이어야 한다.

동시성은 독립 DB connection에서 접수/최종 쓰기 transaction을 의도적으로 hold한다. terminal update가 commit되기 전 safe가 되지 않고, HTTP 완료 직후 enqueue 작업·종료 직전 commit·남은 DB session·prepared transaction을 차단하는지 확인한다. post-stop session 확인 뒤 final snapshot을 사용하는 순서를 검사한다. 새 candidate migration marker는 old의 마지막 업무 commit/종료/session 소멸보다 뒤여야 한다.

이 격리 검증은 count/transaction/종료 순서와 합성 인증 거절을 증명한다. VM의 실제 local socket 인증, 실제 old artifact/DB schema, 직접 유입 부재, root 게시 권한과 파일 상태를 증명하지 않는다. 이 네 가지는 §7의 최소 관리자 인수다. 새 Backend API/권한은 현재 설계의 의존성이 아니다.

## 9. 총괄 인계 — 후속 조사 반영

**DESIGN READY.** 전체 Flyway 이력 의존을 제거하고 `test-source-job-drain/v1`의 실제 Job 구조·필수 12 CHECK 검증으로 좁혔다. 관련 없는 migration마다 배포 도구를 갱신하지 않는다. 기존 HTTP/async graceful 설정의 한계를 유지하면서, 승인된 test DB/app role만 사용하는 고정 read-only 전역 Job 조회로 완료 장벽을 구체화했다. HTTP drain → global pending 0 → exact old 정상 종료 → DB app session 부재 → fresh global pending 0 → candidate start 순서다. 기존 prod probe의 좁은 집계를 재사용하지 않는다.

범위 내 구현·독립 TEST·REVIEW는 추가 사용자 선택 없이 진행할 수 있다. 실제 설치/배포 전에는 §7의 관리자 인증/topology/부분 게시 인수가 필요하다. 인증이 실패하면 현 범위에서는 fail closed하며 credential 탐색/권한 변경을 하지 않는다. Backend PR #123 dev 병합은 Infra 독립 검증과 실제 설치 인수 전까지 보류한다.

이번 후속도 계획 문서만 수정했다. DB/Docker/Gradle 테스트, SSH, 설치, 배포, 제품 변경, commit/push/merge를 수행하지 않았다. 다른 채팅으로 메시지를 보내지 않으며 이 채팅의 결과로 인계한다.

Linear 기능·진행 요약 후보: “테스트 배포의 읽기 전용 작업 완료 검증과 구버전 정상 종료 후 신버전 기동 순서를 설계했습니다. 구현·독립 검증으로 인계하며, 실제 적용 전 기존 인증과 테스트 전용 전달 조건을 확인합니다. 운영·권한·과거 재처리 변경은 없습니다.” 비공개 경로/명령/해시/원문/로그는 이 문서에만 둔다.


## 10. IMPLEMENT 인수 (2026-10-26)

지정 worktree/branch/base에서 구현했다. `ops/backend_test_cutover.py`가 test 전용 조정기,
고정 SQL, DB identity, private journal/설치 기록 검증을 소유한다. `deploy.py` 변경은 test dispatch,
고정 sibling allowlist, test finish-drain 거절뿐이다. prod 분기와 공통 메서드 본문은 유지했다.

### 10.1 구현 중 검증한 설계 구체화

- **PG16 CHECK fingerprint 확정**: `f11bd2cdf1e55ee89002b2190244a617d220c2427c4cf08669879587eaddaaf2`.
  `COLUMNS`의 정렬된 `(name, native_type, typmod, notnull)` 배열 및 PG16에서 추출한 정렬된
  `(constraint_name, pg_get_constraintdef(oid,false))` 12 tuple을
  `json.dumps({columns:...,checks:...}, sort_keys=True, separators=(',',':'))`로 직렬화한 SHA256이다.
  fixture DDL은 직접 읽은 V16 10 CHECK와 V127의 payload_type/partial_counts 두 최종 정의다.
  runtime에 실제 DB의 값으로 expected hash를 새로 등록하지 않는다.
- PostgreSQL fixture는 공식 `postgres:16-bookworm` digest
  `d81f7b51697014367236d07ec58b54153fc28f828b72bf247fe5c7487520bcb0`을 사용했다.
  이는 격리 검증 이미지다. 실제 설치 DB 승인 이미지는 기존 Compose의 `bb3e1a57...` 그대로다.
- **passfile 최소 수정**: 총괄의 실제 test read-only 실행에서 `/dev/null`은 libpq의
  `not a plain file` 경고를 발생시켰다. 고정 `PGPASSFILE=/dev/null/mate-test-cutover.pgpass`로
  바꿨다. character device `/dev/null` 아래에는 credential 파일을 만들 수 없고 env를
  초기화하므로 기본 HOME pgpass로 fallback하지 않는다. 격리 PG16에서 이전 경고 재현,
  수정 경로의 빈 stderr, SCRAM 요구 시 비밀번호 없는 실패를 검증했다. 경고 allowlist는 없다.
- SQL은 첫 catalog/RR snapshot 조회 **전** `LOCK TABLE ONLY ... IN ACCESS SHARE MODE`를
  취득해 검사와 집계 사이 DDL 변경을 막는다. READ ONLY에서 허용되는 lock이며 lock timeout은
  UNKNOWN이다. 같은 이름의 view는 데이터 조회 전에 catalog에서 거절한다.
- probe 전체 10초에는 DB identity 전후 확인도 포함한다. stdout은 pipe를 읽는 중 4096byte로
  제한하고 stderr 한 byte라도 나오면 UNKNOWN이다. exec client timeout 뒤 DB child 종료를
  추정하거나 재시도하지 않는다.
- **candidate의 매 release root 등록 없음**: 최초 `initial_old`만 exact digest/image ID와
  실제 artifact 증거로 인수한다. candidate는 기존 Backend verify→publish→digest CLI의 신뢰
  경계를 유지하고, 다음 old는 직전 complete journal의 candidate 실행 identity와 exact
  digest/image ID가 같아야 한다. 설치 인수 `release_contract`는 Backend release workflow가
  이 Job 계약(접수/finalizer 동일 TX/terminal 재선점 불가/scheduler=false/정상 종료)을 지속
  검증한다는 책임을 명시한다. 이 보증을 유지하지 못하는 release는 총괄이 배포를 중단하고
  계약을 재검토해야 한다. Infra는 digest 자체로 의미를 검증했다고 주장하지 않는다.
- image pull/config/old identity 등 DB child 생성 전 실패에는 새 incomplete journal을 남기지
  않는다. 최초 DB exec 전 `initial-probe-intent`를 영속화한다. UNKNOWN/timeout/취소는 이
  incomplete 기록을 보존한다. 정상 client exit·빈 stderr·유효한 두 record·ROLLBACK·DB identity
  확인 후 계약 거절은 `initial-probe-rejected`로 구분하지만 자동 재개하지 않는다. pull 캐시 외
  runtime/DB child 변경이 없는 경계에서만 안전 재시도가 가능하다.
- topology는 test 이름/Compose label 및 old/candidate image를 사용하는 runtime inventory를
  확인한다. 같은 이미지를 쓰는 고정 prod-blue/green은 이름 inventory만 보고 제외하며 prod
  inspect/config를 읽지 않는다. 다른 role/external Mac writer 부재는 여전히 관리자 인수다.
- 관리자 최소 게시 명령을 deployment 문서에 구체화했다. 기존 lock inode를 NB 취득한 작업이
  root 검토본/승인 old/new SHA를 검사하고 backup → installing fsync → module → deploy 마지막
  게시 → pair 재검산 → complete fsync까지 잠금을 유지한다. 새 설치 harness/실제 설치는 없다.

### 10.2 독립 TEST/REVIEW 인계와 미검증 경계

`tests/test_test_writer_cutover.py`는 순서/실패/intent fsync/identity/schema/인증/설치 게시
검증을 소유한다. 실제 JAR 인수 helper `admit_runtime_artifacts`는 명시 provenance 절대 경로와
그 파일의 승인 SHA256, old의 복사 전후 identity/hash 증거, 실제 각 JAR hash, new checkout HEAD,
실제 spring-context dependency를 확인한다. 다른 worktree JAR를 교체하지 않는다.
이 helper 통과는 **artifact 인수만** 의미하며 30초 초과 작업·queue·AFTER_COMMIT·최종 업무
commit·실제 init 종료의 증명이 아니다. 이들 및 실제 HAProxy 503/기존 요청 drain/candidate
migration 순서는 독립 TEST 소유 `tests/test_test_writer_cutover_runtime.py`에서 검증 중이다.
기존 prod runtime fixture와 skip 의미는 변경하지 않았다.

총괄 전달 증거: 수정 SQL을 기존 test DB의 app role로 직접 읽기 전용 실행한 결과 exit0,
빈 stderr, identity/catalog valid, unknown0/pending0/prepared0, other_app_sessions2,
ROLLBACK 확인을 받았다. 구현 채팅이 서버에서 수행한 결과가 아니며 old가 실행 중이므로
session2를 종료 완료로 간주하지 않는다. VM 외부 유입 부재·root 설치·실제 artifact 의미의
검증을 대체하지 않는다.

독립 REVIEW는 특히 release workflow의 의미 계약 인수, unknown writer 탐지 범위,
동시 DDL/catalog snapshot 경계, root 두 파일 게시의 중단/복구, complete journal과 다음
old의 identity 연계, CLI timeout 이후 남는 DB child/후보 실행 가능성을 확인한다.
실제 old/new fixture가 계약을 깨면 설치 READY로 승격하지 않는다. Backend PR123 dev 병합은
독립 검증과 관리자 실제 설치 인수 전 보류한다. commit/push/PR/merge/설치는 총괄 소유다.

### 10.3 실행한 자가 검증

- `MATE_TEST_WRITER_PG16=1` + explicit provenance 경로/SHA로
  `pytest tests/test_test_writer_cutover.py tests/test_deploy.py -q`: **184 passed, skip 0**.
  실제 PostgreSQL 16에서 7 payload × 6 status, soft-deleted/future retry,
  catalog fingerprint, 무관 schema/Flyway 이력, 필수 CHECK 삭제/확대/약화/NOT VALID,
  RLS/owner/type/nullability/view/partition/domain/collation/unknown-row, prepared TX,
  미commit terminal→commit 후 잔여 session→연결 소멸, lock timeout, 인증 요구를 검사했다.
  fixture 자체를 제외한 DB/권한 변경은 없으며 test 대상 probe는 read-only/ROLLBACK이다.
- 마지막 shared-image prod inventory 제외 수정 뒤
  `pytest tests/test_test_writer_cutover.py -q -k 'not pg16 and not explicit_actual'`:
  **82 passed, 65 deselected**. 앞선 PG16 SQL/fixture는 이 수정으로 바뀌지 않았다.
  새 production inventory 회귀를 포함하며 deselected를 PASS로 계산하지 않았다.
- 기존 저장소 전체(`--ignore`로 이번 신규 test 파일 및 독립 TEST 소유 runtime 파일 제외):
  **904 passed, 28 skipped, 94 warnings**. skip은 기존 opt-in fixture 제외이며 통과로
  계산하지 않는다. 경고는 기존 Pulumi dependency deprecation이다.
- 실제 old/new JAR 모두 SHA/source receipt 인수 성공, 실제 dependency는
  `spring-context-7.0.7.jar`다. 실제 workload/JVM/init 실행은 위 인수 테스트에 포함되지 않는다.
- 기존 prod 모듈 4개 byte와 deploy 공통 메서드 6개 AST가 base와 동일함을 회귀 테스트로 확인했다.
- `ruff check`, `ruff format --check`(소유한 Python 4파일), `git diff --check` 통과.
- fingerprint 준비용 초기 PG fixture는 정상 stop 후 이 작업 소유 exact 이름만 제거했다.
  pytest PG fixture도 자체 정상 종료/정리를 수행했다. 독립 TEST의 container/파일은 건드리지 않았다.

실제 V130/V131/V132 전체 migration 적용은 여기서 수행하지 않았다. 무관 합성 DDL/이력
독립성 검증과 실제 migration 적용 검증을 구분한다. runtime TEST, 외부 writer 부재,
VM root 게시·설치 인수는 여전히 별도 완료 조건이다.

추가 기존 Docker opt-in 회귀 완료: `MATE_DOCKER_TESTS=1 pytest -q --disable-warnings
--ignore=tests/test_test_writer_cutover.py --ignore=tests/test_test_writer_cutover_runtime.py`는
**916 passed, 16 skipped, 94 warnings (296.64s)**였다. 기존 HAProxy 등 Docker fixture를
포함한 결과다. 나머지는 기존 별도 opt-in(실제 Backend artifact/Pipelines DB/Airflow metadata)
제외이며 통과로 계산하지 않는다. production/Pipelines 제품 코드나 기존 fixture는 수정하지 않았다.

**IMPLEMENT 및 자가 검증 인계 가능.** 독립 TEST/REVIEW의 안정 diff 판정과 실제 설치 인수는
아직 미완료다. 본 채팅은 서버 접근·설치·Backend Gradle·commit/push/PR/merge를 수행하지 않았다.


## 11. 독립 REVIEW P2 후속 수정

최초 probe가 journal.begin보다 먼저 실행돼 UNKNOWN 이후 새 호출을 차단하지 못했던 경계를
수정했다. pull/Compose config는 기존 안전 재시도 경계를 유지하고, 최초 DB exec 직전에
operation 및 `initial-probe-intent`(old/image ID/routes 포함)를 fsync한다. timeout/취소/불명확한
출력/종료에는 incomplete가 남아 다음 호출이 DB exec·route·candidate 시작 전에 거절된다.
정상 client exit0·빈 stderr·정확한 record/ROLLBACK·전후 DB identity를 확인한 계약 거절은
`ObservedProbeRejection` 및 `initial-probe-rejected`로 구분한다. 이는 자동 재시도 허가가 아니며
이력 삭제나 복구 CLI를 추가하지 않았다. 실제 orphan child를 재현했다고 주장하지 않는다.

배포 문서의 이전 test finish-drain/이전 digest/map 자동 복원 안내는 당시 rolling 기록으로
명시하고 현재 test 복구 지침을 MAT-276 절로 연결했다. MAT-269의 test rolling 표현도 당시
기록임을 명시했다. prod 동작 및 과거 증거는 삭제하지 않았다. TEST 소유 runtime 파일은
수정하지 않았다.

후속 집중 회귀: `pytest tests/test_test_writer_cutover.py tests/test_deploy.py -q -k
'not pg16 and not explicit_actual'` → **128 passed, 65 deselected**. 최초 조회의
UNKNOWN/timeout/cancel/정상 완료 후 계약 거절 각각에 대해 첫 호출의 durable intent 및
두 번째 호출의 DB exec/route/start 0회를 검증했다. initial intent fsync 실패도 기존 phase
실패 행렬에 포함했다. pull/config의 DB child 생성 전 실패는 journal 없이 중단한다.
`ruff check`, `ruff format --check`, `git diff --check` 통과. SQL/DB 명령 및 fingerprint는
변경하지 않았으며 이번 집중 회귀에서 PG16/artifact/runtime 항목을 재실행한 것으로 계산하지 않는다.

## 12. 독립 REVIEW P2 R3 후속 — 기존 CI에서 PG16 실행

`tests/test_test_writer_cutover.py`의 `pg16` fixture는 이제 기존 CI의
`MATE_DOCKER_TESTS=1` **또는** 보조 `MATE_TEST_WRITER_PG16=1`에서 실행한다.
둘 다 요청되지 않은 경우만 명시적으로 제외한다. Docker 요청 시 실행 파일 부재는
assertion failure, daemon/image 실행 오류는 subprocess failure로 유지하며 skip으로
변환하지 않는다. `.github` workflow, 제품 코드, actual-JAR opt-in 및 TEST 소유 runtime
파일은 수정하지 않았다.

검증 명령: `MATE_DOCKER_TESTS=1 MATE_TEST_WRITER_PG16=0 pytest
 tests/test_test_writer_cutover.py -q -k pg16` → **64 passed, 91 deselected, skip 0 (53.00s)**.
전용 opt-in 없이 기존 generic 설정만으로 실제 격리 PG16 matrix가 실행됨을 확인했다.
이 실행은 아래 gating 단위 6건을 추가하기 전에 수집한 64건이며, 제외 항목을 PASS로
계산하지 않았다. 추가 `pytest ... -q -k opt_in` → **6 passed, 155 deselected**:
generic-only/dedicated-only/both opt-in의 Docker 필수 조건, neither의 명시 제외,
generic 요청에서 daemon/image 오류의 failure 전파를 확인했다.
`ruff check`, `ruff format`, `git diff --check` 통과. 전체 Docker 회귀는 독립 TEST가
최종 diff에서 수행하므로 이번 채팅에서 중복 실행하지 않았다.

## 13. 독립 TEST·REVIEW 최종 인수 — 도구 전달 가능

2026-10-26 총괄은 별도 TEST·REVIEW 대화의 최종 결과를 인수했다. R1(최초 probe의
durable intent), R2(이전 rolling 복구 안내), R3(CI의 실제 PostgreSQL/HAProxy 실행 누락)를
모두 수정하고 재검증했으며 잔여 review finding은 0건이다.

- 기존 CI와 같은 Docker opt-in 설정의 전체 pytest: **1077 passed, 19 skipped (109.59s)**.
  PostgreSQL 16 계약 행렬 및 비 artifact HAProxy 검증은 이 실행에 포함된다.
- 정확한 old/new JAR를 사용한 별도 workload 검증: **2 passed (195.62s)**,
  artifact provenance 검증: **1 passed**. 위 19 skips 중 이 3건은 별도로 실행했고,
  나머지 16건은 기존 별도 opt-in이므로 이번 실행에서 통과했다고 계산하지 않는다.
- 실제 accepted 작업 3건이 완료되기까지 **44.5287초** 대기했다. 업무 행 3건의 commit을
  확인한 뒤 TERM, old exit 143/PID 0/OOM=false, DB session 0, 새 pending 0 조회,
  candidate 시작 및 실제 V130 적용 순서를 확인했다.
- executor 제출 거절·future retry·drain timeout에서는 TERM과 candidate 시작이 0회였다.
  실제 HAProxy의 신규 요청 503, 기존 요청 완료, production route 보존을 별도로 확인했다.
- 최종 workload는 ARM64이며, 앞서 동일 JAR의 AMD64 JVM/init 정상 종료도 검증했다.
  공식 Java base에 정확한 JAR를 탑재한 격리 환경 증거다. 실행 중 old OCI 전체 이미지와
  새 게시 candidate OCI의 동일성을 입증한 것으로 확대하지 않는다.
- 최종 diff의 lint·format·whitespace 검사 통과. REVIEW는 원본 결과·runtime evidence와
  8개 파일 hash 및 누적 diff hash를 독립 대조했다. 이 절은 그 뒤 추가한 전달 기록이다.

**TEST PASS / REVIEW PASS — 코드 commit·PR 전달 가능. 실제 VM 설치·배포 인수는 남아 있다.**
관리자는 §7과 배포 문서에 따라 old artifact/실행 설정, 고정 DB 인증·topology, test runner
정지·기존 caller 부재, 기존 공용 lock을 유지한 두 파일 원자 게시를 확인해야 한다.
실행 설정이 격리 검증 조건과 다르면 차이에 한정한 추가 검증이 필요하다.
hosted CI 전체 20분 예산, 실제 root 게시, Backend PR #123 dev 병합 및 테스트 배포는
이 로컬 검증 결과에 포함되지 않는다. 운영 배포는 승인 범위 밖이다.

## 14. PR17 hosted CI 실패 후 IMPLEMENT 수정

대상 HEAD `968f3481a731cb841bb9a294d0d932cd5d89a7d7`, run `40321280869`,
job `121566542991`의 실패를 기존 IMPLEMENT 역할로 조사했다. 이번 수정은
`tests/test_test_writer_cutover.py`와 본 계획 문서뿐이다. §13의 로컬 인수와 hosted CI
성공은 구분하며, 이 수정은 다시 독립 TEST/REVIEW와 CI 확인을 거쳐야 한다.

### 원인 분리와 수정

1. **얕은 checkout의 승인 base 부재는 확정·재현했다.** clean depth-1 clone에서 commit
   count=1, shallow=true를 확인했고 기존 테스트의 `git show 1871c01:ops/deploy.py`가
   CI와 동일하게 exit128로 실패했다. 승인 base의 6개 공통 메서드 AST와 4개 production
   파일을 로컬의 실제 base object에서 추출해 테스트 안에 SHA256 literal로 고정했다.
   AST는 Python3.14 `ast.dump` 기본값(위치 속성 제외), 파일은 원래 byte 그대로다.
   현재 checkout에서 expected를 재생성하거나 history 부재 시 skip/fetch/fallback하지 않는다.
   기존 6 AST/4 byte 비교의 감지 범위를 유지하며 여섯 메서드 각각의 AST 변경 감지 회귀도 추가했다.
2. **PG16 임시 init 서버를 최종 readiness로 오인하는 fixture 결함은 재현했다.** CI log의
   64 setup errors는 동일 최초 CREATE ROLE/DB psql의 exit2였지만 captured stderr가 로그에
   없었다. 그러므로 당시 exit2의 상세 원인을 단정하지 않는다. 동일 digest의 공식 이미지
   entrypoint를 로컬에서 읽어 init 서버가 `listen_addresses=''`로 시작됨을 확인했다.
   새 합성 init hold fixture에서는 기존 socket `pg_isready`가 exit0인 동안 TCP psql은
   connection refused/exit2였고, init을 해제하면 기존 socket의 read-only `pg_sleep` 연결이
   administrator shutdown으로 exit2를 반환했다. 최종 TCP SELECT는 그 뒤 성공했다.
   이는 readiness 경쟁의 직접 재현이며 CI 당시 orphan/특정 SQL 실행 여부를 증명하지 않는다.
3. readiness를 고정 TCP `127.0.0.1`의 `psql -X -w ... SELECT 1` 성공·정확한 출력·빈 stderr로
   변경했다. socket-only init 서버는 이 조건을 만족하지 못한다. deadline 안에서 **SELECT만**
   반복하며 기존 CREATE ROLE/CREATE DATABASE는 readiness 이후 한 번만 실행한다. DDL 실패를
   잡아 재시도하거나 이미 실행된 DDL을 자동 반복하지 않는다. Docker 오류는 계속 failure이며
   합성 fixture의 stderr 마지막 1000자만 exception note로 남겨 후속 CI 진단 공백을 줄였다.

### self-audit

- 실제 서버·SSM·SSH·Backend Gradle 접근 없음. 다른 Backend 프로세스 중단 없음.
- workflow, TEST 소유 runtime 파일, actual artifact opt-in 및 제품 파일 변경 없음.
- 제품 SHA256 유지: deploy.py `2e1e621ba6421c322d823de2617967df141f75ca9cce28c2d042c17713e84356`,
  backend_test_cutover.py `eb8de382a9b78be0d84746056b9ffe0d72849b11fd6a2acbc8fb2c0767a16722`.
- 새 startup 재현은 임시 PG16 컨테이너에서 읽기 연결을 끊는 정상 init 종료를 관찰한다.
  fixture 자체 정상 stop/rm만 수행하며 실제 서비스나 다른 테스트의 컨테이너를 건드리지 않는다.
- 승인 baseline digest는 프로젝트의 Python3.14 AST 표현에 고정된다. 향후 Python AST/실제
  공통 production 동작 변경은 기준 갱신을 별도로 리뷰해야 하며 자동 수용하지 않는다.
- 첫 집중 실행(startup 재현 + final readiness + 기준 비교/변경 감지): **9 passed, 160 deselected**.

최종 집중 검증: clean depth-1 clone(HEAD 968f3481, commit count 1)에서 기존 실패를 먼저
재현한 뒤 **테스트 파일 한 개만** 수정본으로 적용했다. `MATE_DOCKER_TESTS=1
MATE_TEST_WRITER_PG16=0 pytest tests/test_test_writer_cutover.py -q -k
'pg16 or prod_implementation or approved_ast_baseline'` → **79 passed, 90 deselected,
skip 0 (50.25s)**. PG16 본 행렬64, startup 재현1, opt-in6, read-only readiness1,
production 기준1 및 AST 변경 감지6을 포함한다. clone에 과거 base object를 추가하지 않았다.
동일 shallow checkout의 비-PG16/비-artifact 집중 회귀(test_deploy 포함)도 **134 passed**였다.
ruff check/format check 및 git diff --check 통과. 새 hosted CI는 아직 실행하지 않았으므로
이번 결과를 PR CI 성공으로 표기하지 않는다. 총괄의 독립 TEST/REVIEW와 후속 push를 기다린다.
