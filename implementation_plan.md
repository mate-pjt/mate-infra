# MAT-269 — 중단이 필요한 Backend 자동 배포 설계

- 상태: **후속 CI fixture 독립 TEST PASS — REVIEW 인계**. hosted Infra CI의 산출물 준비 오류와 승인 계약은 §21, 구현은 §22, 기본 CI 조건의 로컬 전체 검사 916 PASS/16 SKIP 및 명시 입력 실물 2 PASS는 §23에 기록한다. §15와 §18–20의 기존 실패·PASS 증거를 보존한다. 후속 REVIEW·PR 갱신 후 hosted CI 성공과 운영 설치·전환 승인을 뜻하지 않는다.
- 승인: 총괄 대화가 전달한 사용자 “이 방식으로 구현·테스트·리뷰 진행”을 2026-10-13 인수했다.
  rolling 유지, 준비 후 idle 10분 대기/계속 busy면 old 유지 보류, gate/old 정상 종료/잔존 구작업 검사,
  새 버전 확인 후 원래 수집 복구, Infra와 Backend 별도 변경이 승인 범위다. 최초 설치/운영 전환은 별도 확인한다.
- 추가 승인: 2026-10-13 총괄이 전달한 사용자 “이 방식으로 보완·검증 진행”을 인수했다.
  원자 idle/full gate 성공 후 scheduler 하나만 정상 종료하고, 새 Backend 확인 후 소유한 gate 해제 →
  동일 scheduler 재기동 → 최종 정상 확인을 추가한다. DAG별 pause 설정은 쓰지 않는다.
  scheduler가 먼저 오류로 종료되거나 재기동에 실패하면 배포 실패다. 현재 승인은 코드·격리 검증이며 운영 적용은 별도다.
- 계약: [Linear MAT-269](https://linear.app/mate-pjt/issue/MAT-269), 2026-10-13 직접 확인.
- 작업 경로: `/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-infra-mat269`
- branch: `codex/MAT-269-maintenance-deploy`
- 조사한 HEAD/base: `c9554bc2434a919781355da6fab7fb64405047c9`. 시작 시 clean.
- 이 Infra에는 workflow launcher가 없다. 상위 AGENTS의 별도 visible design/implement/test/review 및 승인 gate를 직접 적용한다.
- 최초 설계 대화는 이 계획서만 변경했다. 후속 구현 인수와 실제 검증 결과는 §11에 기록한다. 기존 MAT-253 계획은 Git 이력에 보존된다.
- primary, MAT-264~266 dirty 작업, Backend/Pipelines 제품 파일은 수정하지 않는다.
- 2026-10-14 후속 승인·현재 기준: 사용자는 현 배포 방식을 유지하고 CI 로컬 JAR 의존 수정 → 테스트·리뷰 → PR 진행을 승인했다. 운영 적용은 제외한다. 이번 DESIGN의 인수 HEAD는 `a12ab6047f6de3e02698a46cc80fdd70fbc76497`, 시작 시 clean이며 편집은 계획서뿐이다. 이번 후속 구현의 좁은 allowed_files는 §21을 적용한다.

## 1. 승인된 최소안

기존 일반 blue/green을 유지한다. 소스에서 `rolling` 또는 `maintenance`를 명시하고 검증된 산출물로 게시하는
immutable 이미지 안에 그 선택을 넣는다. VM에는 지금처럼 digest 하나만 보낸다.
maintenance만 `사전 준비 → idle 대기 → 원자 수집 차단 → scheduler 정상 종료 → old writer 종료 → 새 Backend 확인 → 소유 gate 해제 → 동일 scheduler 재기동·전체 정상 확인`을 수행한다.

**승인된 A는 선제 pause/신규 DagRun 차단 없이 최대 600초 자연 idle을 기다리는 방식이다.**
idle 관찰 뒤 기존 full gate SQL이 테이블 잠금 안에서 다시 idle을 확인해야 수집 중단이 시작된다.
600초 안에 idle이 오지 않거나 최종 잠금 경합에서 새 작업이 들어오면 `DEFERRED_BUSY`, 비성공 종료다.
기존 Backend, DAG pause, admission을 유지한다. 무한 재시도·강제 종료는 없다.

| 선택 | 진행 중 작업 | 새 실행 | 제한과 범위 |
| --- | --- | --- | --- |
| A. bounded idle 대기 **승인됨** | 기존 scheduler/API로 정상 완료 기회 제공 | 대기 중 허용, idle 원자 확인 후 차단 | 지속 유입이면 보류. 기존 full gate 재사용, Pipelines 이미지 재배포 없음 |
| B. 신규 DagRun 선제 차단 후 drain | 기존 run의 다음 Task까지 계속 진행해야 함 | 대기 시작부터 차단 | scheduler와 협력하는 별도 admission 계약·실이미지 검증 필요. A에 섞지 않음 |

A는 “새 실행부터 차단하고 기존 run을 비운다”는 보장을 제공하지 않는다.
B는 이번 승인 범위가 아니다. 필요해지면 별도 설계와 필요한 Pipelines child로 분리한다.
매 배포 수동 VM 명령은 없지만, 최초 관리자 설치와 불명확한 실패의 복구 승인은 별도다.

추가 승인은 full gate가 성공한 뒤의 **고정 scheduler 한 개**에 대한 유한 수명주기다.
idle 대기 전에 scheduler를 멈추거나 gate 실패를 무시하지 않는다. gate와 TERM 사이에 scheduler가
먼저 exit 1로 종료되면 이를 정상 shutdown으로 덮지 않고 old Backend 교체 전에 실패한다.
gate를 연 뒤 최종 readiness 전에는 API 또는 재기동한 scheduler가 새 DagRun을 받을 수 있다.
이 창의 실패는 이미 수집이 시작됐을 수 있는 incomplete 상태이며 자동 재차단·rollback을 하지 않는다.

**추가 필수 조건:** Airflow idle 및 old 프로세스 종료는 Backend v2 pending 소진과 다르다.
현재 인계된 MAT-267 동작은 잔존 v2를 자동 승계하지 않으므로, 고정된 읽기 전용 global pending 검사 계약이 필요하다.
이 Backend child 계약 없이 MAT-267 자동 운영 cutover 준비가 끝났다고 판단하지 않는다.

## 2. Linear 계약과 직접 확인한 근거

goal: 검증·게시 후 구·신 writer가 공존하지 않도록 교체하고 이 배포가 중단한 수집만 복구한다.
done_when: source/digest 결합, 정상 완료 기회, old process 부재, readiness/route 확인 후 원상 복구,
실패·취소·동시성의 durable 소유권, 최소 root 권한, 합성/격리 통합 테스트 및 독립 review를 충족한다.
non_goals: MAT-263 bridge 재개, MAT-264~266 통합, MAT-254 혼입, DB reset/업무 이력 변경/기적용 migration 수정,
강제 kill, 일괄 DAG 활성화, 일반 자동 rollback 플랫폼, 무관한 AWS/Pulumi 변경.

| 조사 근거 | 현재 동작과 영향 |
| --- | --- |
| `ops/deploy.py:270-328` | 새 슬롯 start→readiness→switch→old retire. maintenance에서 이 메서드를 그대로 호출하면 안 됨 |
| `ops/deploy.py:256-268` | HTTP session 0→restart=no→TERM→Running=false. worker/pending 완료 증거는 아님 |
| `ops/deploy.py:164-210,341-354` | disk/runtime map 검증·복구와 test/prod 공통 NB flock 재사용 |
| `ops/deploy_prod.py:15-23` | root, digest 1개, prod 고정, isolated Python/환경 고정. CLI 확장 불필요 |
| `ops/prepare_prod_runner.py:39-45,193-224,290-337` | sudoers 고정 명령 1개, byte 일치, drift/active service 변경 거절. 자동 덮어쓰기 도구 아님 |
| `ops/install.py:66-118` | 고정 파일 목록과 기존 route 보존. 설치 중 배포와의 lock 보호는 보완 필요 |
| `ops/deploy_pipelines.py:21-30,200-214,298-319,366-478,505-510` | 보수적 BUSY_SQL/full gate, non-ready journal 차단, 별도 NB flock, migration 후 rollback 금지 |
| `ops/airflow_runtime/close_admission.sql` | table lock 아래 idle 재검사, dag_run/task_instance의 INSERT/UPDATE/DELETE 모두 차단 |
| `ops/airflow_runtime/open_admission.sql` | trigger 제거만 수행. 호출자가 소유권을 증명해야 함 |
| `docs/pipelines-deployment.md:127-164` | 기존 Pipelines 배포는 busy면 pause/stop 없이 즉시 보류. 이 계약 유지 |
| `ops/prepare_backend_airflow_auth.py:175-235`, 해당 tests | 자식 실행 전 non-ready checkpoint로 lock 해제 후에도 새 배포를 막는 패턴 |
| `ops/compose/backend.yaml`, `docs/backend-deployment.md:29-37` | prod Flyway는 앱 시작 때 실행. start 자체를 migration/write 위험 경계로 판단 |
| Backend MAT-267 worktree `.github/workflows/ci.yml`, `ops/tests/test_ci_contract.py` | verify JAR/checksum manifest→artifact ID→publish digest→prod wrapper 1인자. VM checkout/빌드 없음 |
| `ops/database/bootstrap-prod.py:56-80,83-174` | TLS psql/비밀 출력 억제 예시는 있으나 관리자 bootstrap·DDL 도구. 배포 guard로 직접 재사용/호출하면 안 됨 |

Backend는 CI와 ops/tests만 cross-repo read-only로 직접 조사했다. 앱 코드를 직접 검증하지 않았다.
총괄이 추가 전달한 read-only 조사 근거는 다음과 같으며 Backend child가 독립 확인해야 한다.

- `IndustryMasterSyncRunPersistenceAdapter.kt:100-105` pendingCount와 source-payload 단건 조회는 current job만 집계한다.
- `IndustrySourcePayloadReceivedEventListener.kt:21-24`는 AFTER_COMMIT 후 별도 executor 제출,
  recovery도 재제출한다(`RecoveryService:39,81-94`). HTTP 0/Airflow idle만으로 이를 없다고 볼 수 없다.
- 새 handler는 v2 link를 자동 v3 처리하지 않고 permanent failure로 FAILED 처리한다
  (`Handler:31-32`, `FailureService:46-65`). v3는 명시 재처리에서만 부여된다(`ReprocessingService:52-88`).
- 전체 Job/worker quiescence endpoint/aggregate port는 없다는 조사다. 기존 run 단위 API를 global guard로 오용하지 않는다.

Airflow **3.2.1 공식 소스**도 확인했다:
[scheduler](https://github.com/apache/airflow/blob/3.2.1/airflow-core/src/airflow/jobs/scheduler_job_runner.py),
[DagRun](https://github.com/apache/airflow/blob/3.2.1/airflow-core/src/airflow/models/dagrun.py).
paused DAG는 기존 scheduled Task/queued DagRun 진행 대상에서 제외된다. 새 DagRun 생성은 Task scheduling보다 먼저 수행되며,
DB 오류가 난 session은 rollback 없이 계속 사용할 수 없다는 주석도 있다.
따라서 pause-all/INSERT 거절 trigger 하나만으로 B의 안전한 drain을 주장하지 않는다.
`allowed_run_types`/schedule metadata 임시 수정이나 runtime monkey patch도 1차안에 넣지 않는다.

## 3. 소스·mode·digest 계약 — Backend MAT-270 dependency

Backend 연동은 [MAT-270](https://linear.app/mate-pjt/issue/MAT-270)의 별도 design/implementation이 담당한다.
작업 경로는 `/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-backend-mat270`,
branch `codex/MAT-270-maintenance-release`, base dev `2badb92`다. 이 경로는 인계받았으며 이번 대화에서 수정하지 않는다.
총괄이 MAT-270 최종 계획 §3–6/11을 확인해 구현 대화로 전달했다. 아래 schema/labels/protocol은 확정된 연동 계약이다.

Backend `ops/runtime/deployment-policy.json`에 정확한 schema를 둔다. 예:

```json
{"schema":1,"mode":"maintenance","writer_epoch":1}
```

- mode는 `rolling|maintenance`, epoch는 범위가 제한된 음이 아닌 정수다.
  최초 설치에서 기존 APPLIED-only runtime을 epoch 0으로 명시 채택하고 MAT-267 runtime을 epoch 1로 둔다.
  epoch 증가는 maintenance 필수이며 이후 호환 변경은 같은 epoch + rolling을 명시한다.
- verify가 해당 checkout의 일반 파일만 읽어 값/schema를 검사하고 기존 manifest에 policy/checksum을 넣는다.
  publish는 source SHA/run ID/성공 verify attempt/artifact ID/checksum과 policy를 검증한다.
  publish에서 새 checkout/빌드나 mutable repo variable로 mode를 다시 고르지 않는다.
- 검증된 manifest로 이미지 config에 `io.mate.deploy.schema`, `io.mate.deploy.mode`, `io.mate.deploy.writer-epoch`,
  `io.mate.deploy.run-id`, `io.mate.deploy.verify-attempt` labels를 넣고 기존 revision/source label도 대조한다.
  image digest가 이 config를 포함하므로 mode가 이미지와 결합된다. 추가 mode CLI 인자는 없다.
- VM은 고정 GHCR digest pull 후 필요한 image inspect 필드만 읽어 labels, Linux amd64, 실제 image ID를 검증한다.
  누락/unknown schema/invalid 값은 운영 변경 전에 거절한다. label 누락을 rolling으로 처리하지 않는다.
- `MATE_PROD_DEPLOY_ENABLED`는 기존 전체 배포 on/off만 담당한다. mode 변수나 runner env override는 없다.
- 이는 기존 신뢰된 CI/publisher 권한을 전제로 한다. labels 자체를 독립적인 서명/CI 성공 attestation이라고 주장하지 않는다.
- root release ledger는 성공 source/run/digest와 `writer_epoch_floor`를 보존한다.
  낮은 epoch, 이전 성공보다 오래된 run ID, 같은 run의 다른 digest를 거절한다.
  같은 완료 digest 재실행은 실제 health/route/identity 확인 후 no-op이다.
  epoch는 호환성 하한, run ID는 오래된 Actions run 재실행 방지다. Git ancestry 증명과는 다르다.
- test 배포는 기존 경로다. maintenance label 때문에 prod 수집을 조회하거나 변경하지 않는다.

Backend CI child 후보 allowed_files: `.github/workflows/ci.yml`, `ops/runtime/deployment-policy.json`,
`ops/tests/test_ci_contract.py`, 해당 issue의 `implementation_plan.md`.
VM step은 digest 1개·고정 root 명령·permissions 없음·checkout 없음 유지. prod timeout만 총 budget에 맞춰 75분으로 제안한다.

## 4. v2 pending 안전 probe — MAT-270 계약 선행

Backend child가 **동일 verify/publish 이미지 안의 전용 read-only 실행 모드**를 제공한다.
Infra에서 업무 테이블 SQL이나 운영 credential 읽기 코드를 새로 만들지 않는다.
고정 인자 `--mate-cutover-probe`는 Spring application/Flyway/web server/Job/executor를 시작하기 전에 분기한다.
이미지의 기존 JVM 진입점에 이 인자 하나만 전달한다. stdin은 schema/from_writer_epoch/to_writer_epoch 세 키의
root 생성 최대 256 bytes UTF-8 JSON 한 줄과 EOF만 허용한다. 전체 probe 상한은 60초다. epoch는 0..65535의 정수이며 to는 이미지 policy와 일치해야 한다.
추가 키/명령/main class/shell/SQL/path/URL을 받지 않는다. 외부 prod wrapper 입력은 여전히 digest 하나다.
이는 새 Backend writer를 미리 실행하는 것이 아니라 쓰기가 없는 유한 조회 프로세스다. 이를 테스트로 입증해야 한다.

Backend child의 확정 책임:

1. MAT-267이 승계하지 못하는 **모든 v2 nonterminal job/link**를 current job pointer와 무관하게 집계한다.
   executor 대기, AFTER_COMMIT 제출, recovery 재제출, lease/진행 상태를 포함한 정확한 테이블·상태 정의가 필요하다.
   NULL/unknown schema/version은 안전으로 간주하지 않는다. 기존 terminal 이력은 변경하지 않는다.
2. 기존 prod runtime identity/SSM 접근과 JDBC 의존성을 재사용하되 Spring context를 띄우지 않는다.
   고정된 prod 설정 이름만 읽고 연결은 TLS verify-full, 명시적 READ ONLY transaction 및 짧은 statement/lock timeout을 적용한다.
   앱 관리자 bootstrap/DDL/새 DB role/Secrets Manager master credential 경로는 호출하지 않는다.
   이번 설계에서는 실제 credential 조회, DB 연결, 운영 SQL 실행을 하지 않았다.
3. stdout은 정확히 아래 schema 1 JSON 한 줄, stderr는 고정 오류 코드만이다. 값/SQL/예외/앱 로그를 출력하지 않는다.
   exit 0은 valid safe 또는 busy 응답, nonzero·timeout·unknown·추가 출력·키 누락은 모두 unknown으로 처리한다.

```json
{"schema":1,"from_writer_epoch":0,"to_writer_epoch":1,"status":"safe","incompatible_nonterminal":0}
```

`safe`는 count=0일 때만 허용한다. `busy`는 count>0이며 epoch 쌍은 wrapper가 검사한 현재 floor/후보와 일치해야 한다.
지원 pair는 0→1/V128, 1→1/V129뿐이다. from은 root ledger의 확인된 epoch이며 schema로 추측하지 않는다. pair/schema 불일치와 미래 schema는 unknown이다. 같은 epoch에서도 legacy/v2를 전역 검사한다. 업무 query는 Backend child가 소유한다.

Infra probe 실행 책임:

- `ops/backend_maintenance.py`에서 pre-pull한 **동일 digest/image ID**로 고정 probe 컨테이너를 실행한다.
  기존 prod runtime의 읽기 전용 identity/CA mount, UID 10001, cap drop/no-new-privileges/read-only,
  자원 제한, restart=no를 재사용한다. API publish/socket mount는 없고 SQL/URL/경로를 runner에서 받지 않는다.
- probe는 `--pull never`이며 작업 ID에 결합된 고정 접두사 이름을 사용한다. 컨테이너 종료/결과를 모두 확인한다.
  실행 intent/컨테이너 ID를 journal에 남기고 timeout 뒤 살아 있는 probe가 있으면 force-remove하지 않는다.
  probe의 read-only 성질과 별개로 불명확한 재실행은 중복 실행하지 않고 거절한다.
- 연결/권한/schema/probe 기능은 다운타임 전 한 번 검사한다. preflight의 busy는 관찰값이며 즉시 교체하지 않는다.
  malformed/unknown은 수집 중단 전에 실패한다. 별도 관리자 credential이나 runner 권한 추가 없이 수행한다.
- gate와 HTTP 신규 유입을 막은 뒤 old가 살아 있을 때 최대 300초 소진 기회를 준다.
  old 전체 종료 후 **같은 probe를 다시 실행**해 v2 nonterminal=0을 확인해야 candidate를 시작한다.
  살아 있을 때 본 0만으로 새 commit/recovery 경합을 닫았다고 주장하지 않는다.
- 종료 후 busy/unknown이면 candidate/migration을 시작하지 않는다. 데이터 FAILED 처리/삭제/재처리를 대신하지 않는다.
  gate와 journal을 유지하고 총괄의 구체적 복구 검토가 필요하다. 새 runtime의 자동 승계를 가정하지 않는다.

MAT-270의 source/test 정확한 경로는 해당 design에서 기존 main/JDBC/SSM 구조를 확인해 확정한다.
후보는 `.github/workflows/ci.yml`, `ops/runtime/deployment-policy.json`, `ops/tests/test_ci_contract.py`와
probe 진입 분기에 필요한 기존 main 파일, probe 클래스 및 그 전용 테스트, issue plan뿐이다.
MAT-270 최종 계획으로 global query가 확정됐다. count는 current/run/deleted/retry 시점·lease와 무관한 모든 legacy-unversioned/industry-master-v2 nonterminal(RECEIVED/PROCESSING/RETRY_WAIT) 업종 Job 수다. v3/다른 업무 완료를 뜻하지 않으며 unknown parser/status/귀속은 unknown이다. 정확한 조회와 배치는 MAT-270이 소유한다.
기존 Backend에 endpoint를 먼저 배포하는 bridge는 없다. probe가 새 컨텍스트/worker를 띄우지 않고 조회할 수 없거나
새 identity 권한이 필요하면 변경 영향과 실제 파일 목록을 먼저 총괄에 반환한다.

## 5. maintenance 순서

전용 `ops/backend_maintenance.py`에 조정기를 둔다. 일반 배포 전체를 다시 만들지 않는다.
이미지/경로 검증, fsync, HAProxy map, TERM/관찰, Airflow BUSY/gate/readiness를 가능한 그대로 재사용한다.
isolated Python의 sibling import는 검증된 고정 root 파일만 로드하고 cwd/PYTHONPATH에 의존하지 않는다.

### 사전 준비 — 운영 수집·서버 변경 전

1. lock 순서는 `/opt/mate/state/deploy.lock` → `/var/lib/mate-pipelines/deployment.lock`으로 고정한다.
   기존 NB flock 유지, 경합 시 비성공 보류. lock inode를 삭제/교체하지 않는다.
   Pipelines 작업은 자기 lock만 사용하며 Backend lock을 나중에 취득하지 않는다.
2. root 파일/조상 권한, incomplete journal, Pipelines phase=ready/backend-auth incomplete,
   실제 컨테이너 digest/ID, **scheduler를 포함한 기존 전체 readiness**, exact gate, disk/runtime map을 검사한다.
   unknown trigger/partial gate/foreign owner/비활성 슬롯 실행/관리되지 않는 prod writer는 거절한다.
   scheduler는 현재 Compose의 정확한 한 컨테이너이며 running/not-paused/not-restarting이어야 한다.
   원래 restart 정책은 고정 Compose 계약 `unless-stopped`와 일치해야 한다. drift를 자동 정상화하지 않는다.
   원래 closed인 경우 gate를 열 권한이 없으므로 unpaused DAG가 있으면 사전 거절한다.
   원래 closed + 모두 paused만 허용하고 재기동 직전에도 이를 재확인한다. pause 설정을 바꿔 통과시키지 않는다.
3. 이미지 pull(900초), labels/amd64/image ID, 10 GiB 여유, 고정 Compose/mount 입력 검사를 완료한다.
   candidate를 DB에 연결해 기동하는 행위는 preflight가 아니다. 동일 이미지의 read-only probe 기능/접근/스키마 준비도 이 단계에서 확인한다.
   probe 실행 전 별도 preflight intent를 durable 기록한다. 완료를 확인한 safe/busy 조회만 다음 단계로 넘기며
   host/CLI timeout 후 미종료 probe는 incomplete로 남긴다. 이때 운영 gate/route/서버는 아직 변경하지 않는다.
4. 최초 설치에서 prod writer topology를 확인한다. 두 Compose 슬롯 밖의 worker container/systemd job 등이 있으면
   별도 관리 계약 없이는 진행하지 않는다. HTTP 연결 0은 전체 writer 부재 증거가 아니다.

### idle 대기와 수집 중단

5. 기존 BUSY_SQL을 최대 600초 관찰한다. nonterminal/NULL DagRun·Task, deferred/retry/reschedule/unknown은 busy다.
   scheduler/API/processor를 그대로 유지한다. timeout/조회 실패는 운영 상태 무변경으로 보류/오류 종료한다.
6. idle이면 UUID, 원본 Backend/Pipelines 기록 전체, gate 상태/fingerprint, DAG pause snapshot,
   old/candidate slot·container/image ID를 root 0600 journal에 fsync한다.
   scheduler의 정확한 container ID/image ID, 원래 restart 정책 전체, StartedAt/PID/RestartCount와
   API/processor/metadata ID도 기록한다. preflight probe 전에 만든 동일 operation의
   Pipelines non-ready fence를 유지하며 양쪽 기록이 성공하기 전에는 변경 자식을 실행하지 않는다.
7. 기존 close SQL의 table lock 직후 최초 gate identity를 다시 비교하는 검사를 삽입한다.
   gate DDL 전에 trigger/function catalog가 달라졌으면 오류로 중단하며 foreign gate를 덮지 않는다.
   같은 잠금 안에서 idle을 재검사한다. 새 run 경합이면 SQL 전체가 rollback된다.
   attached psql 종료와 실제 원래 gate/checkpoint를 증명한 경우만 원본 기록 복원 후 보류한다.
   timeout/취소/불명확한 결과는 rollback으로 추정하지 않는다.
8. full gate + BUSY=0 확인부터 수집 중단이다. 기존 closed gate는 소유하지 않고 그대로 둔다.
   **dag.is_paused는 쓰지 않는다.** `owned_pauses=[]`, snapshot은 진단용이다.
   기존 paused/사용자의 pause를 복구 명목으로 되돌릴 경로가 없다.

### scheduler 하나의 정상 종료 — old Backend 교체 전 필수 장벽

9. 원자 gate 성공 receipt/정확한 gate/BUSY=0을 확인한 뒤 `scheduler-disable-restart-intent`를 fsync한다.
   snapshot과 같은 ID/image/StartedAt/RestartCount이며 여전히 running인지 다시 확인하고,
   **그 ID 하나**의 restart 정책을 `no`로 바꾼 뒤 실제 적용을 확인한다. 이미 exited/restarting이거나
   그 사이 자동 재시작한 흔적이 있으면 실패다. 새 ID를 탐색해 이어받지 않는다.
10. `scheduler-term-intent`를 fsync하고 정확한 ID가 계속 같은 실행인지 재확인한 뒤 TERM만 한 번 보낸다.
   정책 변경·TERM·관찰을 포함해 최대 90초다. Docker stop/SIGKILL/recreate/전체 Pipelines stop은 금지한다.
   동일 ID/image, Status=exited, Running=false, Restarting=false, Paused=false, PID=0,
   OOMKilled=false, State.Error 없음, 정상 종료 code를 확인하고 `scheduler-stopped-owned`를 기록한다.
   Airflow의 SIGTERM 정상 종료 기대값은 0이며 실제 shipping image/init 검증으로 입증해야 한다.
   exit 1/137을 허용하지 않으며 Backend의 0/143 기준을 scheduler에 복사하지 않는다.
   TERM 전 선행 종료, 명령 결과 unknown, restart 경합, timeout은 소유한 정상 종료 증거가 아니다.
   이 실패에서는 **HTTP route/old Backend TERM/candidate start로 진행하지 않는다**.
11. 이후 gate 해제 전까지 coordinator 전용 단계 검사를 사용한다. 정확히 기록된 scheduler만
   `scheduler-stopped-owned`/restart=no/정상 exited 상태여야 하고, API·processor·metadata는
   같은 ID로 running이며 API의 metadata/processor health도 정상이어야 한다. full gate/BUSY=0도 유지한다.
   이 검사는 전체 Airflow readiness 성공이 아니다. `ops/airflow_runtime/readiness.py`의 전역 의미는 바꾸지 않는다.
   scheduler의 임의 종료를 허용하는 일반 `skip_scheduler` 옵션이나 runner override를 추가하지 않는다.

### HTTP 중단·old 종료·새 버전 기동

12. 후보 슬롯이 비어 있음을 재확인하고 prod map을 그 **아직 중지된 슬롯**으로 전환·영속화한다.
   기존 두 HAProxy backend를 그대로 사용한다. 새 HTTP 요청은 일시적으로 503, 기존 연결은 old에서 완료한다.
   HTTP drain 상한 300초. test 항목은 보존한다. disk/runtime 불일치면 다음 단계 금지다.
13. old가 살아 있는 동안 §4 global pending guard로 최대 300초 소진을 기다린다. 실패하면 candidate를 시작하지 않는다.
14. 정확한 prod 슬롯의 restart 정책/신원을 기록하고 이전 binary의 자동 재기동을 차단한다.
   old에 TERM만 보내고 최대 900초 관찰한다. Docker stop/SIGKILL/강제 recreate 금지.
   exact old ID의 Running=false, Restarting=false, PID=0, 정상 종료 상태와 전체 writer inventory를 확인한다.
   OOM/비정상 종료/남은 외부 writer는 안전 종료로 인정하지 않는다. 정상 exit code는 실제 JVM/init 증거로 확정한다.
15. old 종료 후 §4 guard를 다시 검사한다. v2 nonterminal=0·schema known일 때만 진행한다.
16. candidate start 직전 `migration-may-have-started`와 목표 epoch floor를 fsync한다.
   prod Flyway/새 worker가 시작될 수 있으므로 이후 old 자동 rollback은 금지한다.
   후보는 pre-pull한 동일 digest/image ID, `--pull never`로 기동한다. 중단 후 재-pull하지 않는다.
17. 후보 ID/digest, Backend readiness 연속 3회, HAProxy UP, prod runtime/disk route, old 부재,
   11번의 엄격한 Pipelines 단계 상태를 검증한다. HAProxy는 후보가 자체 health를 통과하면 HTTP를 전달한다.
   여기까지 확인하기 전에는 gate를 열지 않는다. 기존 deploy()의 old 자동 rollback 분기를 호출하지 않는다.

### 원상 복구

18. `backend-ready-admission-closed` 기록 후 자신이 설치한 gate identity/operation만 복원 대상으로 인정한다.
   원래 closed이면 open SQL을 호출하지 않고 모두 paused인지 재확인한다. foreign/unknown gate는 실패다.
19. 소유 gate는 `restoring-admission`을 먼저 fsync한 뒤 기존 open SQL로 해제하고 실제 open을 확인한다.
   pause는 변경하지 않았으므로 unpause 명령은 없다. 이 시점부터 **최종 readiness 전에도 새 DagRun이
   허용될 수 있다**. scheduler가 아직 멈춰 있어도 API admission은 열려 있다.
20. `scheduler-start-intent`를 fsync하고 정상 종료 receipt와 일치하는 **동일 container ID**를 `docker start`한다.
   이때 restart=no를 유지한다. compose up/recreate/pull/다른 ID 교체/재시작 반복은 없다.
   ID/image 불변, 명시적 start로 초기화된 RestartCount=0, 새 StartedAt,
   running/not-paused/not-restarting, 새 실행 이후 scheduler heartbeat를 확인한다.
   정상 종료까지의 과거 count는 기존 receipt에 보존하고, 이후에는 새 StartedAt/PID/count=0을
   같은 실행의 기준으로 사용한다. 새 실행의 재시작/종료 감시는 계속 유지한다.
   과거 heartbeat의 healthy 잔존만으로 통과하지 않는다. 새 StartedAt 이후의 heartbeat와 그 이후의 진전을
   관찰하고 API·metadata·processor까지 기존 전체 readiness를 다시 통과해야 한다.
21. `scheduler-restore-restart-intent`를 fsync하고 기록된 원래 restart 정책 전체를 복원한 뒤 inspect로 확인한다.
   이후에도 동일한 새 StartedAt/실행을 유지하고 전체 readiness, Backend health/route/old 부재,
   실제 gate 원상태와 다른 Pipelines ID 불변을 최종 확인한다. 정책 복원 직후 자동 재시작 흔적도 실패다.
22. 이 검증 뒤 Backend 결과/ledger를 영속화한다.
   Pipelines 원본 기록 전체를 복원한 뒤 operation complete를 마지막 확정한다. 기록 사이 crash는 자동 성공이 아니다.
   마지막 fsync까지 완료한 경우만 DEPLOYED/exit 0이다.

상한 제안: pull 900 + 기타 preflight 120 + Airflow idle 600 + HTTP drain 300 + pending drain 300 +
old shutdown 900 + prepulled start 180 + Backend readiness 180 + 최종 guard/복원 120 +
scheduler 정책 차단/TERM/관찰 90 + scheduler start/새 heartbeat/전체 readiness 120 = 3810초.
원래 restart 정책 복원/마지막 health 확인은 최종 guard/복원 120초에 포함한다. 각 단계의 명령·조회·반복은
남은 monotonic budget을 공유하며 반복마다 timeout을 초기화하지 않는다. prod CI 75분 제안을 유지한다.
실제 중단시간 보장은 아니며 시간초과를 강제 종료나 자동 복구로 바꾸지 않는다.

## 6. 소유권·실패·취소·재실행

- root journal `/opt/mate/state/prod-maintenance.json`, ledger `/opt/mate/state/prod-release.json`.
  version/operation/phase/digest/labels/원본 기록/컨테이너/gate fingerprint/owned flag/pause snapshot을 저장한다.
  secret/전체 container env/업무 payload는 저장하지 않는다. 각 효과 전에 intent를 fsync한다.
- scheduler snapshot에는 정확한 ID/image/원래 restart 정책 전체/StartedAt/PID/RestartCount를 저장한다.
  restart=no intent와 검증, TERM intent와 정상 종료 receipt, start intent와 새 StartedAt/새 heartbeat 증거,
  restart 정책 복원 intent와 검증을 구분한다. `scheduler-stopped-owned`는 성공한 정상 종료 확인 뒤에만 쓴다.
  ID를 알 수 없거나 결과를 잃은 intent를 이름 조회·추정 종료·자동 재시작으로 완성하지 않는다.
- Backend journal과 Pipelines non-ready fence를 변경 자식보다 먼저 게시한다.
  기존 Pipelines/auth의 non-ready 검사를 재사용한다. prod rolling/maintenance/finish-drain도 incomplete를 먼저 거절한다.
  test는 공통 lock/map 보존만 따르며 prod metadata/runtime을 변경하지 않는다.
- 원래 closed이면 owned_gate=false. 자신이 새로 설치한 gate의 정확한 identity를 받아야 소유권을 확정한다.
  결과 수신 전 host 종료나 외부 gate 재설치/변경은 자동 open을 허용하지 않는다.
- lock은 생존 중 동시성만 보호한다. timeout 후 자식이 남아도 journal로 다음 배포를 막는다.
  signal handler/finally에서 open/unpause/old restart/scheduler start·정책 복원/ready 복원을 하지 않는다.

| 실패 지점 | 자동 행동 |
| --- | --- |
| verify/publish/pull/preflight 실패, idle timeout | 운영 상태 무변경, 비성공 보고 |
| idle race의 명확한 SQL rollback | 자식 종료/원본 gate/checkpoint 확인 후 원본 journal 복원, 보류 |
| gate 변경 가능 시점 이후 오류/취소/host 종료 | incomplete 유지. 추정 복원 금지 |
| scheduler 선행 exit 1/기타 선행 종료·restart 경합·TERM unknown/timeout | 정상 종료로 인정하지 않음. HTTP 중단/old Backend TERM/candidate 시작 금지, gate/fence 유지 |
| scheduler 정상 종료 뒤 Backend 준비 실패 | gate closed와 scheduler stopped 유지, 자동 scheduler 재기동/정책 복원 없음 |
| HTTP/pending drain, TERM timeout | 강제 종료·candidate 시작 금지 |
| old 종료 후 v2 pending/unknown | candidate/migration 금지, 실제 데이터 변경 없이 복구 검토 |
| migration 가능 시점 이후 candidate 실패 | gate 유지, old rollback 금지. candidate 종료가 필요하면 TERM/관찰만 |
| restoring-admission/최종 fsync 중단 | 이미 open일 수 있음. 다시 close/stop/rollback하지 않고 실제 상태 점검 |
| gate 해제 후 scheduler start 실패·새 heartbeat 없음·readiness/정책 복원 실패 | 성공/ready 기록 금지. open 가능성과 실제 scheduler 상태를 남기고 중단; 재차단·old rollback·자동 재시작 반복 없음 |
| 같은 완료 digest 재실행 | 현재 전체 health/route/identity/복원된 restart 정책 확인 후 no-op; gate/pause/scheduler 수명주기 재적용 없음 |
| incomplete 재실행·다른 배포 | operation 탈취/중복 자식 시작 없이 거절. 같은 digest도 자동 resume 안 함 |

실패 복구는 총괄이 실제 child/DB/gate/route/container를 읽고 구체적인 forward fix를 승인받는다.
파일 삭제로 fence 해제, epoch floor 낮추기, 범용 root 복구 명령은 제공하지 않는다.

## 7. 최소 권한·최초 설치

- sudoers는 `/usr/local/sbin/mate-deploy-prod` 한 개, digest 인자 한 개 그대로다.
  runner에 Docker socket/group, psql/shell/SQL/path/URL/mode override, root installer 권한을 주지 않는다.
- 고정 metadata gate, 이미지의 read-only probe, 기록된 scheduler 한 개의 restart 정책 변경·TERM·동일 ID start는 승인된 자동화 기능 범위다.
  root coordinator 내부의 고정 동작이며 외부 CLI/권한 범위를 늘리지 않는다. API/processor/metadata를 stop/recreate하지 않는다.
  실제 설치에서 기존 runtime identity 사용·고정 mount를 검토한다. 새로운 IAM/DB 권한이 필요하면 추가 승인 대상이다.
  이미 root라는 이유로 최초 설치를 자동 실행하지 않는다.
- 최초 관리자 설치는 Backend→Pipelines lock 아래 고정 파일/부모/incomplete 상태를 검사하고 원자 게시한다.
  기존 route, lock inode, runtime identity를 교체하지 않는다. 배포 중 구·신 설치본을 섞지 않는다.
- prepare_prod_runner는 새 의존성의 설치본 일치를 검사한다. managed wrapper drift는 관리자 승인 교체 단계로 남긴다.
  runner 등록/credential/service를 자동 재설치하지 않는다. 매 배포에는 이 설치 과정을 요구하지 않는다.
- 새 Pipelines 이미지를 배포하지 않는다. host 고정 도구만 갱신한다.
  기존 shipping image의 init·tmpfs·LocalExecutor에서 동일 ID restart가 검증되지 않으면 구현 완료로 넘기지 않는다.
  이미지/Compose 변경이 필요해질 경우 그 구체적 변경은 별도 설계 범위다.
- 현재 main `71724ed`, dev `2badb92`, old Backend 미종료, Pipelines 호환판 운영 중은 인계 상태이며 이번 대화의 VM 점검 결과가 아니다.
  임시 `/private/tmp/.../prepare-cutover.py`를 실행하거나 영구 코드로 복사하지 않는다.

## 8. allowed_files

이 설계 대화의 편집: `implementation_plan.md` 하나. 다음 목록은 승인된 전략을 별도 구현 대화로 인계할 범위다.

Infra 구현 allowed_files:

- `implementation_plan.md`
- `ops/deploy.py` — prod contract/epoch/incomplete guard, 필요한 작은 helper 분리, maintenance 진입
- `ops/backend_maintenance.py` — 신규 전용 조정기·고정 metadata 조회·journal·scheduler 수명주기/단계 검사
- `ops/install.py` — 고정 파일 목록 및 설치 lock/불완전 상태 보호
- `ops/prepare_prod_runner.py` — 의존성/신뢰 경계 검증
- `tests/test_deploy.py`
- `tests/test_deploy_prod.py` — 기존 digest 1개 wrapper 회귀
- `tests/test_backend_maintenance.py` — phase/실패/동시성/소유권·scheduler 신원/종료/재기동
- `tests/test_backend_cutover.py` — 고정 이미지 probe 실행/출력/불명확 결과 거절; 업무 query는 Backend 테스트 책임
- `tests/test_install.py`
- `tests/test_prod_runner.py`
- `tests/test_deploy_pipelines.py` — 기존 idle-only, 실제 full gate 오류 재현, 동일 scheduler stop/start 통합
- `tests/test_backend_airflow_auth.py` — shared non-ready fence 상호 배제
- `tests/test_docker_integration.py` — HAProxy 빈 슬롯/진행 연결/503/정상 복귀
- `docs/backend-deployment.md`
- `docs/pipelines-deployment.md` — 기존 즉시 보류와 Backend bounded idle의 차이·복구 인수
- `docs/runbook.md`

**이번 보완으로 allowed_files를 추가하지 않는다.** coordinator, 기존 테스트, 문서 범위에 넣는다.
`ops/deploy_prod.py`, `ops/deploy_pipelines.py`, `ops/airflow_runtime/readiness.py`, close/open SQL,
Backend/Pipelines Compose, HAProxy config는 그대로 재사용한다.
이 목록 밖 제품 변경이 필요하면 이유/구체 전략을 설명하고 승인 gate로 반환한다.
Backend child 목록은 §3/4에 분리했으며 이 대화의 편집 허용이 아니다.

## 9. 구현·검증 계획

1. 확정된 MAT-270 §3–6/11의 release policy/probe schema/pending guard를 유지한다.
2. Infra 계약/사전검증/idle 대기/test 격리를 구현하고 focused 검증한다.
3. durable 양쪽 fence/full gate 뒤 scheduler의 정상 종료 장벽을 추가하고 빈 슬롯 route,
   old 전체 종료/post-stop DB guard, no-pull 기동과 연결한다. scheduler 중지 중의 단계 검사를 분리한다.
4. 소유 gate 해제 → 동일 scheduler start → 새 heartbeat/전체 readiness → 원래 restart 정책 복원 →
   최종 확인 순서를 구현하고, 실패·재실행·설치 회귀 및 격리 실제 통합을 검증해 문서 인수한다.

2026-10-13 구현 대화 인수: Linear의 최신 일괄 승인과 총괄 전달에 따라 위 범위의 각 coding step은
전략을 설명한 뒤 이어서 수행한다. 같은 범위의 단계별 재승인은 요구하지 않는다.
독립적인 계약·journal·lock·admission·route부터 진행했고, 이후 총괄이 확정 전달한 MAT-270 §3–6/11을 직접 읽어 policy/probe 연결 작업본에 반영했다.
최초 설치/운영 전환·새 권한·계약 확대는 이 승인에 포함되지 않는다. test/review는 별도 대화에서 독립 판정한다.
총괄이 inspect/commit/push/PR 및 운영 적용을 담당한다.

필수 검증 행렬:

- rolling 순서/실패/DRAIN_PENDING/map 복구 유지; test에서 prod metadata 호출 0.
- label 누락/변조/unknown schema/epoch/source/digest, stale run, concurrent 서로 다른 mode.
- 검증·게시·preflight 실패에서 운영 변경 0; 중단 후 pull 없음, 실제 candidate image ID 일치.
- bounded idle 중 기존 작업 진행, 최종 table lock에서 새 insert 경합, NULL/deferred/retry/unknown busy.
- 원래 closed/paused 보존, foreign/부분/교체 gate 및 owner mismatch에서 open 없음.
- 원래 closed+unpaused는 변경 전에 거절, closed+모두 paused는 gate를 열지 않고 동일 ID 재기동·최종 정상 확인.
- full gate 성공 전 scheduler 변경 0; 정상 경로에서 scheduler ID/image 불변, DAG pause write 0,
  API/processor/metadata stop/start 0. 시작 전후 pause 값과 서비스 신원도 실제 fixture에서 비교한다.
- gate 직후 scheduler 선행 exit 1(OOM=false 포함), 선행 exit 0, restart policy 변경 중 자동 재시작,
  TERM 직전 종료, TERM 실패/unknown/timeout/137/OOM은 old Backend 교체를 시작하지 못한다.
- scheduler stop receipt 없는 phase health 완화 거절; 다른 서비스 비정상·ID 교체·scheduler 부활도 거절.
- 동일 ID start 실패/timeout, stale heartbeat, 새 실행의 조기 종료, heartbeat 정지,
  원래 restart 정책 복원 실패/직후 재시작은 complete/ready/성공 ledger 갱신을 하지 않는다.
- scheduler 각 intent 전후 fsync 실패·host 종료에서 임의 start/정책 복원/재시도 없이 fence 유지.
  gate 해제 후 API 신규 DagRun 허용 창의 실패에서도 자동 close/rollback하지 않는다.
- HTTP 0인데 old Job 실행 중, TERM timeout/비정상/OOM/잔여 writer에서 candidate 없음.
- current pointer 밖 v2, AFTER_COMMIT/recovery race, old 종료 직전 commit으로 생긴 pending을 post-stop guard가 거절.
- migration 위험 경계 이후 실패/재실행에서 old start/rollback/자동 resume 없음.
- 각 intent 전후 fsync/replace 실패, SQL/Compose timeout, 실제 host fixture 종료 후 잔류 child + flock 재획득.
- 복원 직후 crash는 open 가능성 기록을 보존하며 재차 stop/close하지 않음.
- 기존 Pipelines busy 즉시 보류와 auth incomplete fence 상호 배제.
- 실제 PostgreSQL + Airflow에서 기존 due/full gate exit 1 재현을 **음성 회귀**로 보존하고,
  같은 오류가 coordinator에서 old Backend 교체를 막는지 검증한다. 기존 실패 assertion을 단순 삭제/skip하거나
  전체 readiness를 완화해 통과시킨 것으로 대체하지 않는다.
- 별도의 **정상 경로 실이미지 검증**: 원래 unpaused scheduled DAG를 유지하고 원자 idle/full gate 직후
  restart=no/TERM/exit 0을 입증한다. 정지 중 schedule 시각이 지나도 작업은 시작하지 않아야 한다.
  새 Backend 준비 이후 gate open → 같은 ID start → 새 heartbeat와 전체 readiness → 원래 정책 복원을 확인하고,
  열린 뒤 scheduled/API 유입은 새 Backend만 사용함을 합성 fixture로 확인한다.
- 실제 HAProxy에서 기존 연결 완료, 신규 요청 503, old 종료 후 candidate 복귀, test route 불변.

구현/테스트 대화에서 실행할 Infra 명령(이번 설계에서는 실행하지 않음):

```bash
PYTHONDONTWRITEBYTECODE=1 /Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest -q tests/test_deploy.py tests/test_deploy_prod.py tests/test_backend_maintenance.py tests/test_backend_cutover.py tests/test_install.py tests/test_prod_runner.py tests/test_deploy_pipelines.py tests/test_backend_airflow_auth.py
/Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/ruff check ops tests
/Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/ruff format --check ops tests
MATE_PIPELINES_PG_QC=1 /Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest -q tests/test_backend_maintenance.py tests/test_backend_cutover.py tests/test_deploy_pipelines.py tests/test_backend_airflow_auth.py
MATE_DOCKER_TESTS=1 /Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest -q tests/test_docker_integration.py
PYTHONDONTWRITEBYTECODE=1 /Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest -q
git diff --check
```

Docker 검증은 UUID fixture, 합성 값, network-none 또는 그 namespace, tmpfs metadata만 사용한다.
직접 생성한 fixture만 정리한다. cached image/arm64 로컬/amd64 운영 차이를 결과에 남긴다.
§12의 실제 init/tmpfs/LocalExecutor 검증도 필수다. opt-in skip/mock만으로 해당 항목을 PASS로 적지 않는다.
Backend child는 자기 workflow에서 `python3 -m unittest discover -s ops/tests -p 'test_ci_contract.py'`와 actionlint를 수행한다.
Backend Gradle이 필요하면 해당 repo `.agents/bin/gradle-safe`만 사용한다. 이 Infra 대화는 cross-repo test/build를 실행하지 않는다.

## 10. 승인 인수·개발자 인수

이미 승인된 내용은 다시 질문하지 않는다:

- A: 10분 자연 idle 대기 + 원자 full gate, 계속 busy면 기존 서버 유지/배포 보류.
- 이미지 mode/epoch 및 read-only probe를 위한 Backend 별도 변경, Infra 자동화의 구현·테스트·리뷰 진행.
- 정상 경로에서 매 배포마다 새 수동 VM 명령을 요구하지 않음.
- full gate 성공 후 scheduler 하나의 정상 종료, 새 Backend 확인 후 소유 gate 해제와 동일 ID scheduler
  재기동·새 heartbeat·전체 readiness·원래 restart 정책 복원. 선행 오류 종료/재기동 실패는 배포 실패.
- 현재는 코드·격리 테스트만 진행하고 DAG별 pause 설정과 기존 Pipelines 이미지를 유지함.

새 확인이 필요한 경계는 최초 root 도구 설치/운영 전환, 실제 추가 IAM/DB 권한, 또는 승인 범위를 벗어나는
scheduler 이미지/Compose/전역 health 의미 변경·bridge·자동 데이터 재처리 등이다. 이 설계 대화는 제품 구현 없이 인계한다.

개발자 인수: digest 하나→검증된 image labels→prod-only coordinator가 축이다.
소유한 scheduler 정상 종료가 old Backend 교체의 장벽이며 old JVM 전체 부재와 post-stop global v2 pending=0이 candidate 시작의 장벽이다.
start 전 epoch fence, Backend health/route와 Pipelines 단계 상태/실제 gate 소유권 증명 전 open 금지를 지킨다.
gate 해제 후 scheduler 재기동과 새 heartbeat/전체 readiness/원래 정책 복원까지 끝나야 최종 성공이다.
pause는 변경하지 않으므로 owned pause가 없고, 본인이 닫은 gate만 복구한다.
Pipelines 이미지 재배포·새 DagRun-only gate·일회성 운영 스크립트 복사는 없다.

남은 것: 확정 MAT-270 계약과의 구현 연결 검증, 이번 scheduler 보완의 별도 구현·실이미지 검증,
§11의 나머지 미증명 항목, 독립 test/review, 총괄 최종 QC, 실제 설치/운영 승인.
**설계 종료 시 계획서만 작성했다. 후속 구현 상태는 §11이며 운영 수집·서버·Linear 상태·commit/push/PR은 변경하지 않았다.**

## 11. 구현 인수 — 2026-10-13, 설계 blocker로 중단

### 작업본과 승인 경계

- 지정된 worktree/branch/base에서만 변경했다. primary와 MAT264 WIP, Backend/Pipelines 제품 파일은 편집하지 않았다.
- 최신 일괄 승인에 따라 각 책임 step을 설명 후 실행했다. 새 IAM/DB 권한·VM 접속·SSM 조회·운영 DB·설치/배포·commit/push/PR은 실행하지 않았다.
- 추가된 `ops/backend_maintenance.py`는 prod policy/ledger, root journal, Backend→Pipelines lock, non-ready fence, full gate transaction identity/소유권, 빈 슬롯 HTTP 전환, old TERM/post-stop probe, 동일 prepulled start 경로를 가진 **미완료 작업본**이다. 원본 full gate SQL/Compose/HAProxy/prod wrapper/sudoers는 수정하지 않았다.
- 최초 설치 전까지 ledger 자동 생성/epoch 추측은 없다. `prod-release.json`은 schema=1, phase=complete, writer_epoch_floor, run_id, image/image_id, active/container_id, topology=compose-slots-only를 요구한다. 기존 writer 채택은 실제 설치 단계 별도 승인/확인의 책임이다.
- preflight probe도 host timeout 뒤 남을 수 있어 Backend intent와 Pipelines non-ready fence를 먼저 저장한다. busy 보류는 자식 종료와 원본 gate/route/runtime을 증명한 뒤 원본 Pipelines 기록 전체를 복원한다. pause는 쓰지 않는다.
- MAT-270 최종 전달을 직접 확인했다. 전용 subprocess 호출은 fixed Docker socket/env, stdin JSON+EOF(256 bytes 이내), 60초, empty stderr, 단일 schema/epoch/count 출력, exact container exit를 검사한다. 기존 900초/no-stdin `Deployment.docker()`를 probe에 사용하지 않는다. unknown 결과는 journal/컨테이너를 유지하고 재실행하지 않는다.
- install은 고정 의존성 추가, Backend→Pipelines lock, `ops-installation.json`/Pipelines fence, 파일/디렉터리 fsync를 구현했다. prepare runner는 새 의존성 byte 일치를 검사한다. 실제 실행하지 않았다.

### 실행한 focused validation

모든 pytest의 Python은 `/Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest`,
작업 cwd는 이 worktree다. `PYTHONDONTWRITEBYTECODE=1`을 사용했다.

- 기존 rolling/prod wrapper: 최초 63 passed.
- 기존 배포/wrapper/install/runner: 173 passed.
- 신규 maintenance/probe: 90 passed; 후속 release/TERM/ownership 검증 추가.
- 최종 focused 8개 파일: **376 passed, 8 skipped**. skipped는 실제 DB/image opt-in이다.
  `tests/test_backend_maintenance.py tests/test_backend_cutover.py tests/test_deploy.py tests/test_deploy_prod.py tests/test_install.py tests/test_prod_runner.py tests/test_backend_airflow_auth.py tests/test_deploy_pipelines.py`
- 전체 기본 `pytest -q`: **781 passed, 19 skipped, 94 existing dependency deprecation warnings**. 이것은 실이미지 opt-in을 포함하지 않는다.
- `ruff check ops tests`, `ruff format --check ops tests`, `git diff --check`: PASS(후속 기록 업데이트 뒤 재확인).
- `MATE_PIPELINES_PG_QC=1 ... pytest -q tests/test_deploy_pipelines.py -k backend_gate`: **2 passed, 34 deselected**, 실제 PostgreSQL. 정확한 gate transaction receipt, 외부 재설치 owner mismatch open 거절, 기존 closed 유지, busy SQL rollback을 검증했다.

### 실제 필수 실패: 원래 unpaused scheduled DAG + full gate

재현 명령:

```bash
MATE_PIPELINES_PG_QC=1 PYTHONDONTWRITEBYTECODE=1 /Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest -q tests/test_deploy_pipelines.py -k 'gate_accepts and True'
```

- UUID 임시 PostgreSQL + cached `mate-pipelines:mat242-runtime`(Airflow 3.2.1), `network=none`를 공유한 API/scheduler/processor, 합성 metadata·credential만 사용했다. 모든 fixture는 테스트가 생성한 정확한 이름으로 정리한다. 기존 공유 Backend/Testcontainers/운영 container는 건드리지 않았다.
- 기존 default-paused runtime을 정상화한 뒤 fixture에서 gate를 열고 scheduled DAG 하나를 unpaused/due 5초 뒤로 설정, idle 상태에서 원본 full gate를 닫았다. 40초간 BUSY=0을 확인한 후 기존 readiness.py를 그대로 실행했다.
- 두 차례 **FAIL**: 첫 135.09초, 진단 재현 157.87초. metadata=healthy, dag_processor=healthy, API process=running; scheduler=unhealthy. 두 번째 fixture에서는 scheduler가 사라져 종료 정황을 확인했다(--rm에 의한 삭제). 자동 삭제를 뺀 세 번째 fixture(211.60초)에서 **scheduler Status=exited, ExitCode=1, OOMKilled=false**를 확인했다. API와 processor는 running/exit0/OOM=false였다. scheduler 로그의 안전 marker는 `Airflow deployment admission is closed=true`, `ObjectNotInPrerequisiteState=true`, `PendingRollbackError=true`다. 단순 heartbeat 지연이 아니라 gate 거절 뒤 scheduler process 종료다. 운영 Compose는 restart=unless-stopped라 자동 재시작 반복 가능성이 있으나 이 fixture는 원인 분류를 위해 restart=no로 실행했다. 운영 반복 동작을 확인했다는 뜻은 아니다.
- 정상 gate 복원 전 runtime readiness가 필수인 승인 순서와 충돌한다. `pause-all`, health 검사 생략, scheduler 재시작, 운영 전환으로 우회하지 않았다. 총괄이 원인·최소 대안을 별도 design에 인계하기로 했다.
- 전체 원문/credential/업무 payload를 인수하지 않는다. 후속 진단은 process exit/health/고정 오류 marker만 남긴다.

### 미완료 self-audit와 인수 제한

**FAIL / 설계 반환:** 실제 due/full gate 상태에서 Pipelines health를 보장할 수 없음.
이 문제를 해결하지 않은 채 구현 완료나 formal test/review 준비 완료로 표시하지 않는다.

**PASS 범위:** wrapper 한 digest/sudoers 불변, test의 prod coordinator 접근 없음,
낮은 epoch/stale run/unknown policy 거절, intent 전 저장 실패에서 후속 효과 없음,
명확한 busy 보류 상태 보존, post-stop busy에서 candidate 미시작, owner mismatch open 거절,
미확정 probe/TERM/Compose/open 결과에서 자동 rollback/resume 없음, 설치 lock/incomplete 회귀.

**아직 증명하지 않은 것:** 실제 JVM+init 0/143 정상 종료 근거, 전체 `/proc` writer inventory의
운영 topology adoption, real host fixture 종료 후 남은 child+lock 재획득, real HAProxy 빈 슬롯
503→복귀, 실이미지 stdin/EOF/timeout, 모든 fsync/replace 지점·Pipeline auth 상호배제의 확장
검증. 운영 AWS/SSM/DB 접근과 최초 설치도 수행하지 않았다. 현재 코드와 테스트는 이
미해결 항목 및 설계 변경을 이어가기 위한 작업본으로 보존한다.

최종 국소 재확인: gate identity에서 UPDATE OF/WHEN/trigger args도 거절하도록 보완한 뒤 신규 maintenance/probe **102 passed**. 기존 full gate SQL은 변경하지 않았다. 최종 원인 분류 fixture 외 공유 서비스/운영 상태는 변경하지 않았다.

최종 실환경 인수 메타데이터: 캐시 Airflow 이미지 `sha256:74c4f69435a327f091695da1ef5586571a5a7565b42110cc7b495318c31d5474`, 실제 version 출력 `3.2.1`; PostgreSQL 이미지 `sha256:c05eced0bdb41ea9b95a656472a6aa4d50cad0d8a2e33d14eb1c53fd6204f2ae`. 둘 다 **linux/arm64 로컬 fixture**이며 운영 linux/amd64에서 실행한 결과가 아니다. gate receipt 강화 후 격리 PostgreSQL 재검증은 **2 passed, 35 deselected (24.42초)**. ruff check/format 및 diff check도 통과했다. 완료된 진단 fixture는 정확한 UUID로 정리했다.

## 12. 승인된 scheduler 보완 인수 — 2026-10-13

### 승인과 기존 실패의 관계

총괄 전달 사용자 승인: “자동 배포에 수집 차단 후 Airflow scheduler 하나만 정상 종료 → 새 백엔드 확인 →
수집 차단 해제·scheduler 재기동·최종 정상 확인을 추가. DAG별 켜짐/꺼짐 설정 유지. scheduler가 먼저 오류로
종료되거나 재기동 실패하면 성공 처리하지 않고 배포 중단. 지금은 코드·격리 테스트만 진행, 운영 적용 별도”에
“이 방식으로 보완·검증 진행”. 이 승인에 따라 §1/5–10을 개정했다. 같은 동작을 다시 승인받을 필요는 없다.

§11은 **보완 전 실제 실행 결과**를 그대로 보존한다. 이번 설계 변경으로 그 FAIL을 PASS로 바꾸지 않는다.
기존의 “unpaused/due + full gate 동안 전체 scheduler health를 유지” 조건은 §5의 소유한 정상 종료 상태 검사와
복원 후 전체 readiness 검사로 대체한다. 단순 scheduler health 생략과 다르며 정상 종료 receipt가 필수다.
gate 닫기와 TERM을 원자화할 수는 없다. 그 사이 gate 거절로 scheduler가 먼저 죽으면 안전하게 실패할 수 있으며,
이 최소안이 모든 schedule 경합에서 배포 성공을 보장한다고 주장하지 않는다.

### 구현 완료 전에 추가로 입증할 실이미지 조건

1. **실제 배포 대상과 검증 이미지의 대응.** §11의 cached mat242 runtime은 Airflow 버전/arm64 진단 근거다.
   현재 호환판 shipping digest의 init/entrypoint/command, Docker 아키텍처, LocalExecutor start method,
   tmpfs와 mount 구성이 같은지 확인해 테스트 결과에 기록한다. 버전 문자열 3.2.1만으로 동등하다고 보지 않는다.
   운영 접근 없이 필요한 승인 이미지/동등 fixture를 확보하지 못하면 미검증으로 보고하고 완료 처리를 막는다.
2. **scheduler init와 정상 TERM.** 실제 `/usr/bin/dumb-init` → runtime entrypoint → Airflow 프로세스 경로와
   signal 전파 설정을 검사한다. 공식 Airflow 3.2.1 scheduler의 SIGTERM 경로는 exit 0을 의도하고
   LocalExecutor.end는 worker 종료를 기다리지만, 실제 init의 signal 전파가 자식에 주는 영향은 별도 검증한다.
   TERM 후 cgroup/컨테이너 프로세스 부재, OOM=false, exit 0을 확인한다. exit 1은 원인과 무관하게 실패다.
   signal handler가 있다는 소스 확인만으로 정상 종료 증거를 대신하지 않는다.
3. **LocalExecutor와 경합.** 실제 spawn worker가 합성 작업을 마친 뒤 자연 idle → full gate → scheduler TERM으로
   이어지는 경로를 검증한다. queued/running/deferred/retry/reschedule 작업은 idle 장벽을 통과하지 않아야 한다.
   scheduler shutdown과 LocalExecutor worker/result queue·callback 처리 경합을 관찰하고 미완료 업무가
   TERM으로 중단되는 상태를 idle로 오인하지 않는지 확인한다. 기존 BUSY_SQL로 안전성을 입증할 수 없으면
   새 pause/DB gate/강제 drain을 임의 추가하지 말고 구체적 증거와 최소 변경을 설계로 반환한다.
4. **tmpfs 소실 뒤 같은 ID 기동.** 운영 Compose와 동등한 read-only/rootless 조건, `/tmp`·`/opt/airflow`
   tmpfs 및 logs mount에서 stop/start한다. tmpfs 내용이 유지된다고 가정하지 않는다. entrypoint가 필요한
   디렉터리/설정을 다시 준비하고 DB metadata/DAG pause를 유지하며 API·processor를 재시작하지 않아도
   정상 작동하는지 확인한다. 정상 경로 시험은 mock process나 tmpfs 없는 fixture로 대체하지 않는다.
5. **새 heartbeat와 정책 복원.** 동일 ID/image에서 StartedAt이 새로 바뀌고 그 이후 scheduler heartbeat가
   생성·진전하는 것을 확인한다. 정지 전 heartbeat가 아직 healthy인 경우를 별도 음성 사례로 넣는다.
   전체 readiness 이후 원래 restart 정책을 정확히 되돌리고 최종 검사까지 같은 실행이 유지돼야 한다.
   원래 closed+모두 paused도 gate를 열지 않고 검증하며, unpaused/설정 drift는 거절한다.
6. **Backend JVM/init는 별도 증명.** scheduler의 Python/init 검증은 old Backend JVM 종료를 증명하지 않는다.
   §11에 남은 실제 Backend 이미지/init의 TERM→0 또는 143 근거, 자식 writer 부재, post-stop probe를
   별도로 검증한다. 두 runtime의 허용 exit code를 공유하지 않는다. probe의 실제 stdin/EOF/timeout 및
   HAProxy 503→새 Backend 복귀와 lock/host crash 검증도 기존 완료 조건에서 빠지지 않는다.

소스 근거:
[Airflow 3.2.1 scheduler](https://github.com/apache/airflow/blob/3.2.1/airflow-core/src/airflow/jobs/scheduler_job_runner.py),
[LocalExecutor](https://github.com/apache/airflow/blob/3.2.1/airflow-core/src/airflow/executors/local_executor.py),
[Docker entrypoint signal propagation](https://airflow.apache.org/docs/docker-stack/entrypoint.html#signal-propagation),
[Docker tmpfs lifecycle](https://docs.docker.com/engine/storage/tmpfs/).
이는 설계 근거이며 해당 shipping image의 실행 검증 결과가 아니다.

### 이번 설계 대화의 산출물

`implementation_plan.md`만 수정했다. 기존 구현 dirty 작업과 §11의 결과는 보존했다.
추가 allowed_files는 없고 제품 구현/빌드/테스트/운영 접속/설치/Linear 변경/commit/push/PR을 수행하지 않았다.
별도 구현 대화가 이 보완과 미검증 항목을 수행한 뒤, 별도 test/review 대화가 독립 판정한다.

## 13. scheduler 보완 구현 인수 — 구현·자가검증 완료

### 구현 및 자가 점검

- 동일 scheduler ID/image/StartedAt/PID/RestartCount를 확인하고 durable 정책 변경 intent →
  restart=no → durable TERM intent → 정상 exit 0 receipt를 구현했다. gate 아래 검사에는
  receipt가 필수이며 기존 `readiness.py`는 변경하지 않았다.
- 같은 ID 재기동, 새 StartedAt 이후 DB heartbeat 생성·진전, 전체 readiness 이후 restart 정책
  복원과 최종 완료 기록을 구현했다. 선행 crash/restart/TERM unknown, stale heartbeat,
  기동 실패 및 정책 복원 실패에서 성공/자동 rollback을 막는 회귀를 추가했다.
- 자가 점검에서 maintenance의 route 저장 실패가 기존 rolling 복구 경로를 사용할 수 있음을 발견했다.
  maintenance만 자동 route 복구를 금지했고 기존 rolling 실패 복구는 유지했다. 저장 전/후 실패를 검증했다.
- preflight·TERM·probe·기동/heartbeat·최종 복원의 명령은 남은 monotonic 예산을 사용한다.
  최종 정책 복원과 Backend 재확인을 같은 120초 단계에 넣었다.
  idle 만료 뒤 마지막 조회를 다시 시작하지 않도록 해 계속 busy인 경우 `DEFERRED_BUSY`를 유지한다.
- 실제 OS 부모 종료 후 살아남은 읽기 전용 합성 자식, flock 재획득 및 같은 lock inode를 검증했다.
  부모가 사라져도 Backend incomplete journal과 Pipelines non-ready fence가 재진입을 막고,
  Pipelines 배포 및 auth 준비가 Docker 효과 전에 거절됨을 확인했다.
- file fsync/replace/directory fsync 실패에서 이전 또는 새 incomplete 기록을 보존하고 재진입을 차단했다.
- 실이미지에서 healthcheck가 없는 컨테이너를 inspect할 때 Go template의 `.State.Health`가 실패함을
  발견했다. 안전한 map index로 없는 필드를 null로 처리하도록 고쳤다. 이후 실제 scheduler 수명주기가 통과했다.
- 마지막 자가 점검에서 동일 digest no-op도 closed+unpaused drift를 거절하도록 보완했다.
  open+unpaused/closed+paused 성공 및 closed+unpaused 거절을 별도로 검증했다.

### 최종 실행 증거와 한계

- 최종 전체 Python 회귀: **813 passed, 25 skipped, 94 warnings (7.13초)**. 25개는 기본 실행에서
  생략하는 opt-in 검증이다. 이를 실행 성공으로 합산하지 않는다. Ruff check/format과 diff check도 통과했다.
- `MATE_PIPELINES_PG_QC=1 ... pytest tests/test_deploy_pipelines.py -k 'not shipping_scheduler_owned'`:
  **39 passed, 1 deselected (548.33초)**. 원자 gate의 busy/NULL/deferred/retry/reschedule/unknown,
  경합 rollback, 실제 metadata/migration, gate owner 교체 거절, 아래 closed·crash 경로를 포함한다.
- shipping 정상 spawn 작업 경로는 앞선 순차 실행에서 **개별 PASS**했다. 같은 실행의 closed 검사는
  뒤늦게 등록된 packaged DAG 때문에 실패했고, 준비 조건을 11개 DAG 등록으로 고친 뒤 위 39개 실행에서
  다시 통과했다. 실패한 전체 실행을 2 PASS로 표시하지 않는다.
- shipping Pipelines digest `sha256:37d03f717abc2049580f34ea99600a11d2f3e1bfd56a9c622c454b81c88b1329`
  pull 완료. image ID `sha256:0beba7d48faceb58b3e505cf6ddfae3a900a5b822c4cf9dc76b5fef9b1364632`, linux/amd64,
  entrypoint `/usr/bin/dumb-init -- python /opt/mate/ops/runtime/entrypoint.py`를 정적으로 확인했다.
  이미지에서 실행 없이 추출한 entrypoint SHA256은
  `324ca57bb670460d8c4ff5111eb96549716bf7e3e33476a01b13fa0e5c4634d2`이며 scheduler spawn 설정과
  공식 `/entrypoint`로의 exec가 존재한다.
- 같은 shipping 이미지의 실제 dumb-init/LocalExecutor spawn/read-only/UID 50000, `/tmp`·`/opt/airflow`
  tmpfs와 logs bind에서 합성 Task/DagRun 성공 → 자연 idle/full gate → TERM exit **0** → 동일 ID/image의
  새 StartedAt → 그 이후 DB heartbeat 생성·진전 → 전체 readiness → 원래 restart 정책 복원이 통과했다.
  gate 해제 뒤 새 작업이 `new` 합성 Backend를 읽었고 pause 값은 보존됐다. 원래 closed+모두 paused도
  gate를 열지 않고 통과했으며, tmpfs 두 곳의 sentinel 소실과 stopped container의 process 부재를 확인했다.
- shipping full-gate/due 음성 회귀에서는 `PendingRollbackError`와 **RestartCount=1**을 관찰했다.
  관찰 시 새 실행의 ExitCode는 0으로 초기화돼 있었지만, coordinator가 실행 변경을 거절해 정책 update/TERM/start를
  전혀 보내지 않았고 소유 정상 종료 receipt도 만들지 않았다. §11의 cached arm64 원본 실패도 별도 음성 회귀에서
  scheduler exit **1**, OOM=false, 다른 세 서비스 정상으로 재현했다. 이를 성공적인 종료로 재분류하지 않는다.
- **플랫폼·용량 한계:** shipping linux/amd64 이미지는 이 Mac arm64 호스트에서 에뮬레이션으로 실행했다.
  초기 기본 parallelism=32 실행은 worker 준비 중 격리 psql 조회 15초 timeout으로 실패해 TERM 단계에 도달하지 못했다.
  성공 fixture는 LocalExecutor fan-out만 **2**로 제한했다. 제품 이미지/Compose/배포 예산은 바꾸지 않았다.
  native amd64의 기본 32-worker 용량·운영 부하·운영 중단시간 보장을 입증한 결과가 아니다.
- 첫 shipping fixture는 DAG `docker cp` 준비 단계에서 실패해 **Airflow/LocalExecutor가 시작되지 않았다**.
  fixture UUID 잔여 컨테이너 0개를 확인했다. 새 디렉터리에 `/opt/mate/dags/.`를 복사하는 정적 검사에서
  Python 파일 10개 복사를 확인하고 fixture를 고쳤다. 이 준비 실패와 이후 inspect 실패는 정상 실행 결과에 합산하지 않았다.
- `MATE_DOCKER_TESTS=1 ... pytest tests/test_backend_cutover.py -k real_backend`: **2 passed, 36 deselected
  (162.12초)**. 기존 MAT-270 JAR과 변경 없는 application Dockerfile stage를 캐시 amd64 runtime base 위에 패키징했다.
  첫 기본-platform 빌드는 실패했으며 linux/amd64 명시 후 성공했다. Gradle/제품 소스 변경은 없었다.
  JAR SHA256 `8551c5e6cd275a070c95603d0c8ed33cd03549fded6c83d3afb415e235134b7b`, fixture image ID
  `sha256:f83224921478af91f9376be6cc8bb3b3efc51dd7e62faef3d4da8a76b2f98bdb`, base ID
  `sha256:ce9e65409b1ad62630a5aa0604d52c6f3a4c68a623426f9bf5ef3cbcc9c23e34`.
  실제 probe는 열린 stdin/newline만으로 완료하지 않고 자체 deadline 후 exit 20·고정 timeout 코드·빈 stdout을 냈다.
  EOF 입력에서는 즉시 invalid-input exit 20/고정 코드로 종료했다. 실제 Spring 앱은 합성 test 설정·격리 PostgreSQL에서
  readiness 성공 후 Docker init을 통한 TERM에 **exit 143, PID 0, OOM=false, Error 없음**으로 종료했고 `docker top`도
  실행 중 프로세스 부재를 확인했다. 운영 SSM/DB 조회와 safe/busy 업무 집계는 이 fixture의 증명 범위가 아니며 MAT-270 책임이다.
- `MATE_DOCKER_TESTS=1 ... pytest tests/test_docker_integration.py -k 'maintenance_empty or real_haproxy_switch'`:
  **2 passed, 1 deselected (25.81초)**. 실제 HAProxy와 실제 `Deployment.switch(recover=False)`로 기존 in-flight 요청
  완료·빈 슬롯 503·old TERM 후 신규 Backend 응답·test 경로 보존·디스크/runtime map 일치를 확인했다.
- 모든 heavy fixture 종료 후 관련 UUID 컨테이너와 임시 Backend 이미지 태그 **0개**를 읽기 전용으로 확인했다.
  공유 Backend/Testcontainers 프로세스나 컨테이너는 종료·변경하지 않았다.

### 독립 TEST·REVIEW 인수 범위

base/HEAD `c9554bc2434a919781355da6fab7fb64405047c9`, branch `codex/MAT-269-maintenance-deploy`.
미커밋 diff 14개 파일이며 신규 untracked 세 파일도 반드시 포함해 검사한다.

- 구현: `ops/deploy.py`, **신규 `ops/backend_maintenance.py`**, `ops/install.py`, `ops/prepare_prod_runner.py`.
- 테스트: `tests/test_deploy.py`, `tests/test_deploy_pipelines.py`, `tests/test_docker_integration.py`,
  `tests/test_install.py`, **신규 `tests/test_backend_maintenance.py`, `tests/test_backend_cutover.py`**.
- 계약/문서: `implementation_plan.md`, `docs/backend-deployment.md`, `docs/pipelines-deployment.md`, `docs/runbook.md`.

자가 점검은 image/epoch/no-op 경계, 단계별 소유권·실행 identity, unknown 결과와 persistence 실패,
auto rollback 금지, 새 heartbeat, root 입력/lock/fence 및 위 실행 증거를 대조했다. 독립 review 판정을 대신하지 않는다.
기존 SQL·Compose·`readiness.py`·Pipelines 배포 엔진·sudoers CLI 계약은 변경하지 않았다.
최초 writer topology/legacy epoch 채택과 운영 설치·실제 부하 확인은 승인 범위 밖으로 남는다.

소스/테스트/문서/계획 편집은 apply_patch로 수행한다. formatter와 UUID fixture 생성은 테스트 절차다.
운영 VM/SSM/운영 DB/설치/배포/commit/push/PR 및 Backend Gradle은 수행하지 않았다.

## 14. 독립 TEST — 2026-10-13, 경량 검증 완료·실제 fixture 대기

### 인수 및 실행 경계

- 독립 TEST 대화 `01a134fc-5c33-7991-b35e-267853c11ec0`에서 지정 checkout/branch와
  HEAD `c9554bc2434a919781355da6fab7fb64405047c9`를 직접 확인했다. Linear MAT-269의
  최신 승인·done_when, 상위 AGENTS, 이 계획 전체, 신규 untracked 파일을 포함한 제품 코드와
  관련 회귀·실이미지 fixture를 읽었다. §13 구현자 결과를 이번 대화의 실행 PASS로 합산하지 않는다.
- 이 checkout과 primary Infra에는 `AGENTS.md`, `.agents`, TEST workflow/launcher 및 필수 skill이
  없다. 따라서 launcher TEST state ownership 취득은 **미수행(도구 부재)**이며, 다른 Backend의
  harness/state를 가져오거나 수정하지 않았다. §1의 기존 launcher 부재 인수와 상위 workflow 계약에
  따라 이 별도 대화가 TEST를 직접 수행하고 증거를 여기에 남긴다.
- 총괄의 MAT-271 자원 제한에 따라 `MATE_DOCKER_TESTS=0`, `MATE_PIPELINES_PG_QC=0`을
  명시했다. Docker 명령, Airflow/JVM/HAProxy fixture, Backend Gradle은 실행하지 않았다.
  Docker 없는 기존 합성 OS 자식/flock 검증은 기본 회귀에 포함되며 해당 자식은 테스트 절차로 종료된다.
- 이번 TEST 변경은 `tests/test_backend_maintenance.py`와 이 계획뿐이다. 제품 코드, 다른 checkout,
  Linear, VM/SSM/운영 DB/수집/권한/credential/설치/commit/push/PR은 변경하지 않았다.

### 직접 실행 결과

명령의 pytest/ruff는 모두 `/Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/`에
있는 기존 실행 파일을 사용했다. cwd는 이 worktree이며 pytest에 `PYTHONDONTWRITEBYTECODE=1`을 적용했다.

| 직접 실행 | 결과 | 의미 |
| --- | --- | --- |
| 인수 직후 `MATE_DOCKER_TESTS=0 MATE_PIPELINES_PG_QC=0 ... pytest -q` | **813 passed, 25 skipped, 94 warnings, 11.23초** | 구현자 수치와 독립적으로 재현한 기본 회귀 |
| 추가 테스트 `... pytest -q --disable-warnings tests/test_backend_maintenance.py -k 'applied_scheduler_command or completion_persistence or closed_phase_runtime'` | **11 passed, 96 deselected, 0.43초** | 아래 응답 유실·기록 실패·상태 변동 반례 검증 |
| 추가 후 `MATE_DOCKER_TESTS=0 MATE_PIPELINES_PG_QC=0 ... pytest -q --disable-warnings` | **824 passed, 25 skipped, 94 warnings, 9.57초** | 최종 경량 회귀; skip을 PASS로 계산하지 않음 |
| `ruff check ops tests` | **PASS** | 최종 정적 검사 |
| `ruff format --check ops tests` | **PASS, 46 files already formatted** | 추가 테스트의 parametrize 줄 형식 지적 1건을 apply_patch로 정리 후 재확인 |
| `git diff --check` | **PASS** | 공백 오류 없음 |

추가한 11개 반례는 실제 `Production.maintenance()` 제어 흐름과 파일 journal을 실행하며 외부 효과만
격리한 기존 scenario를 사용한다. 실제 Docker 동작·프로세스 종료를 증명하는 검증은 아니다.

- scheduler TERM/start/정책 복원이 **먼저 적용된 뒤 응답만 유실**되는 세 경우를 주입했다.
  TERM 이후 소유 종료 receipt 없이 HTTP/old Backend 교체로 진행하지 않는다. gate open 이후에는
  새 Backend를 유지하고 재차 close/자동 재시도/원본 기록 복원을 하지 않으며, 동일 호출 재진입도 거절한다.
- Backend 결과 저장, 완료 release ledger 저장, Pipelines 원본 기록 복원, scheduler started/fresh-ready
  receipt 저장의 다섯 실패에서 complete를 만들지 못하고 incomplete fence가 재진입을 막는지 확인했다.
- scheduler 정상 종료 receipt 후 metadata/processor health가 나빠지거나 scheduler가 부활하는 세 경우,
  HTTP route 변경·old Backend 종료 전에 실패하며 gate/fence를 유지하는지 확인했다.

### 판정과 남은 검증

**당시 PASS — 아래 §15 추가 반례 이전의 경량 unit/contract 검증.** 당시 실행과 코드 대조에서
제품 변경이 필요한 재현 가능한 결함을 발견하지 못했다. §15에서 새로 확인한 FAIL이 현재 판정이며,
이전 824 PASS를 수정된 fixture·추가 반례까지 통과한 결과로 해석하지 않는다.

**독립 TEST 전체 판정은 보류 — 필수 실제 fixture 미실행.** 총괄의 별도 resource release를 받으면
기존 opt-in fixture에서 원자 gate/경합, shipping scheduler 정상 spawn 및 closed/crash 경로,
실제 Backend JVM/init·stdin/EOF/timeout, HAProxy 연결 drain/503/복귀를 직접 재검증해야 한다.
§13의 39 PASS·shipping 정상 경로 별도 PASS·JVM 2 PASS·HAProxy 2 PASS는 구현자 실행 증거로만 남긴다.
native amd64/32-worker 용량, 실제 운영 topology/SSM/DB/중단시간, 최초 설치는 이번 독립 TEST의
성공 주장 범위가 아니며 운영 적용 승인은 계속 별도다.

경량 검증 완료 시 제품 SHA256(후속 검증 전 변경 여부 비교용):

| 파일 | SHA256 |
| --- | --- |
| `ops/deploy.py` | `18883364fe9f07bcdbb8eb12a91ba932a48f1551d4bb7dea84eec49e23898852` |
| `ops/backend_maintenance.py` | `a6fae1e81c8ee5148e5df3690d2d2aaa6afcfa7fdfc3ae811b184b22e3234236` |
| `ops/install.py` | `b050f142e3fda17201558bc9fc42416fd209a85758155fac9db877f50acbb4a3` |
| `ops/prepare_prod_runner.py` | `0fe3a33aa3e00d2d70ad328a54fd2414ff4ff6cba200eadc51d5f328adce6f17` |
| `tests/test_backend_maintenance.py` | `6015bb568bcd85ba9656353b71b45b185d92e308c348f538c4b286891b60768e` |

## 15. 독립 TEST — REVIEW R1/R2 인계 반례 확인, 제품 수정 전 FAIL

총괄이 별도 REVIEW의 P2 두 건을 인계했다. 이 TEST 대화는 제품 파일을 수정하지 않고
`tests/test_backend_maintenance.py`와 계획만 보완했다. Docker/PG/Airflow/JVM/HAProxy,
Backend Gradle 및 운영 접속은 계속 미실행이다.

### R1 — 과거 RestartCount가 있는 정상 scheduler 복구를 오류 처리

- 직접 읽은 Moby v28.5.1의 [ContainerStart](https://github.com/moby/moby/blob/v28.5.1/daemon/start.go#L63)는
  explicit start에 reset을 요청하고, [실제 start 경로](https://github.com/moby/moby/blob/v28.5.1/daemon/start.go#L161)는
  `ResetRestartManager(true)`를 호출한다. [reset 구현](https://github.com/moby/moby/blob/v28.5.1/container/container.go#L602)은
  재시작 횟수를 0으로 만든다. 이는 upstream 소스 확인이며 이 호스트의 Docker 실행 검증은 아니다.
- 기존 scenario의 start seam이 RestartCount를 유지하던 것을 **0으로 초기화**하도록 고쳤다.
  `test_owned_scheduler_start_accepts_moby_restart_count_reset`에 historical count 0/1 대조군을 추가했다.
- count 0은 **PASS**, count 1은 `ops/backend_maintenance.py:850`의 이전 횟수와 비교 때문에
  `:853` RuntimeError로 **FAIL**. 실패 위치는 `scheduler-start-intent`다. 테스트가 함께 확인한 상태는
  소유한 정상 stop receipt에 count=1, 새 scheduler running/count=0/restart=no,
  old Backend 종료·candidate running, gate open·Pipelines fence 유지·완료 기록 미복원이다.
- 새 start 응답 직후, 새 heartbeat 검사 중, 정책 복원 직후에 각각 crash 또는 실행 변경을 주입한
  `test_new_scheduler_execution_failure_is_rejected_after_count_reset` **6개는 PASS**했다.
  각 주입 단계에 실제 도달했음을 assertion으로 확인해, 다른 선행 거절을 성공 증거로 세지 않았다.
  새 실행 기준의 RestartCount/StartedAt/PID 검사는 교정 뒤에도 유지해야 한다.

### R2 — close의 table lock 안에서 원래 gate identity를 재검사하지 않음

- `ops/backend_maintenance.py:324`는 SQL 제출 전 identity만 비교한다. `:333`은 gate 생성 뒤의
  receipt SELECT만 추가한다. 실제 생성된 SQL의 table lock과 최초 DDL 사이에는 BUSY 확인만 있고,
  캡처했던 original identity를 현재 catalog와 비교하여 거절하는 검사가 없다.
- `test_close_rechecks_original_identity_under_lock_before_gate_mutation`은 실제 `PipelineGate.close()`가
  조립해 제출하는 SQL을 수집한다. 최초 open 상태(function 없음)와 이전 open 상태(function 잔존)
  두 경우 모두 **FAIL**. 기대 계약은 같은 table lock 아래 original identity 확인이 gate 객체의
  CREATE OR REPLACE/DROP/CREATE보다 앞서는 것이다. 테스트는 subprocess seam만 격리한다.
- 가능한 반례 순서는 `원래 open·idle → coordinator 사전 identity 확인 → 별도 세션이 close하고 commit →
  coordinator lock 취득·기존 gate 교체 → 새 receipt를 자기 소유로 채택 → 배포 후 open`이다.
  이는 제출 SQL에서 확인한 보호 누락과 가능한 경합 순서이며 **실제 PostgreSQL 동시 실행 재현은 아직 아니다**.
  자신의 close 이후 foreign reinstall을 검사하는 기존 opt-in 테스트와 경합 위치가 다르다.

### 제품 수정 전 실행 증거

모든 pytest는 기존 Infra `.venv/bin/pytest`, cwd는 지정 worktree,
`PYTHONDONTWRITEBYTECODE=1 MATE_DOCKER_TESTS=0 MATE_PIPELINES_PG_QC=0`이다.

- 최초 R1 집중 실행: **1 failed, 7 passed, 107 deselected, 13.27초**.
- R1/R2 함께 실행:
  `pytest -q --disable-warnings tests/test_backend_maintenance.py -k 'moby_restart_count_reset or new_scheduler_execution_failure or close_rechecks_original' --tb=short`
  → **3 failed, 7 passed, 107 deselected, 0.28초**.
- 전체 경량 회귀 `pytest -q --disable-warnings --tb=short`:
  **3 failed, 831 passed, 25 skipped, 94 warnings, 20.54초**. 실패는 위 R1 1개/R2 2개와 정확히 일치한다.
- 실패 세 건을 xfail/skip 또는 실패 기대 assertion으로 바꾸지 않았다. 제품 교정 전에 red 상태를 보존한다.
- Ruff check/format, diff check는 **PASS**. 제품 네 파일 SHA256은 §14와 모두 동일하다.
  원인 파일은 `ops/backend_maintenance.py`이며 이 TEST에서 제품 교정은 하지 않았다.

**현재 판정: FAIL / 총괄의 구현 교정 인계 필요.** R1은 upstream 동작을 반영한 제어 흐름 재현,
R2는 조립된 SQL의 동시성 계약 위반 확인이다. 실제 Docker/PG 재현과 전체 heavy 검증은 별도 자원 해제 후에만 수행한다.

### TEST 편집 종료 및 구현 인계 — 2026-10-13

- 최종 판정은 **FAIL: R1 실행 모델 1건, R2 SQL 계약 2건**이다. 전체 결과
  **3 failed / 831 passed / 25 skipped**와 재현 명령은 바로 위에 보존했다.
- 이번 TEST에서 편집한 파일은 `tests/test_backend_maintenance.py`, `implementation_plan.md` 두 개뿐이다.
  다른 dirty/untracked 파일은 구현 대화의 기존 작업본이다. 테스트 파일의 최종 SHA256은
  `7377fe2b56bf1a590915c5cf6886ce5171e477a89d86f6179cdb6fe81988aae2`다.
  계획 파일 자체의 최종 SHA256은 이 기록 저장 후 최종 handoff에 별도 제공한다.
- 제품 불변을 최종 재확인했다. 아래 네 파일의 SHA256은 §14의 TEST 인수 값과 모두 같다.

| 제품 파일 | 인수·인계 SHA256(동일) |
| --- | --- |
| `ops/deploy.py` | `18883364fe9f07bcdbb8eb12a91ba932a48f1551d4bb7dea84eec49e23898852` |
| `ops/backend_maintenance.py` | `a6fae1e81c8ee5148e5df3690d2d2aaa6afcfa7fdfc3ae811b184b22e3234236` |
| `ops/install.py` | `b050f142e3fda17201558bc9fc42416fd209a85758155fac9db877f50acbb4a3` |
| `ops/prepare_prod_runner.py` | `0fe3a33aa3e00d2d70ad328a54fd2414ff4ff6cba200eadc51d5f328adce6f17` |

- HEAD `c9554bc2434a919781355da6fab7fb64405047c9`, branch `codex/MAT-269-maintenance-deploy` 불변.
  진행 중인 이 TEST의 명령·fixture는 없다. Docker/heavy/Gradle/운영 작업은 추가 실행하지 않았다.
- **이 대화의 TEST 편집 소유권을 해제한다.** Infra launcher/state 파일이 없어 실제 launcher state를
  취득하거나 변경한 것은 없다. 이 인계 이후 총괄의 재지시 전에는 파일 편집·검증을 이어가지 않는다.
- 구현 대화 **`01a1340c-768c-7e51-92cf-9e7176d923e7`로 handoff 가능**하다.
  총괄이 최종 인계를 알린 뒤 구현자가 R1/R2 교정을 시작한다. 이 TEST는 직접 제품 교정을 하지 않는다.

## 16. R1/R2 구현 교정 및 경량 재검증 — 2026-10-13

TEST의 idle·편집 소유권 해제와 총괄의 명시적 state handoff 확인을 받은 뒤 교정을 시작했다.
인수한 계획 SHA256은 `b10d62edd4eb095b467f2283b942f3e2b5311ffddd2603e537d6898fd1c69d68`이다.
승인된 정상 scheduler 복구와 소유 gate 복구 계약 안의 수정이며 신규 함수/API·권한·스키마를 추가하지 않았다.

### 수정 내용과 self-audit

- **R1:** `restart_scheduler()`의 start 직후 비교를 과거 RestartCount와의 동등성에서 **0 확인**으로 교정했다.
  Moby v28.5.1 [명시적 start 경로](https://github.com/moby/moby/blob/v28.5.1/daemon/start.go#L161)와
  [RestartCount reset 구현](https://github.com/moby/moby/blob/v28.5.1/container/container.go#L602)을 직접 대조했다.
  기존 snapshot·정상 종료 receipt에는 과거 count를 보존하고, 새 StartedAt/PID/count=0을
  `scheduler_started`에 기록한다. 이후 heartbeat 및 정책 복원 전후의 exact execution 검사는 그대로다.
  따라서 과거 count=1인 정상 실행은 복구하되, 새 start 이후 crash/재시작은 계속 거절한다.
- **R2:** `PipelineGate.close()`가 제출하는 기존 SQL의 table lock 직후, 최초 trigger/function catalog
  전체 identity를 jsonb로 비교하는 DO 검사를 삽입했다. 최초 DDL과 idle 검사보다 먼저 실행하며
  달라졌으면 예외로 중단한다. 소유 receipt는 기존대로 같은 트랜잭션의 설치 이후에만 받는다.
  명시적 ownership 오류는 `DEFERRED_BUSY`로 처리하지 않으며 불명확한 실패 경로를 유지한다.
  잠금 또는 COMMIT 삽입 지점이 없거나 중복이면 SQL 제출 전에 거절한다.
  기존 SQL 파일·open 경로·시간 예산·운영 권한은 수정하지 않았다.
- 제품 변경은 `ops/backend_maintenance.py` 하나다. 운영 설명은 `docs/backend-deployment.md`에,
  승인 계약의 정확한 실행 의미는 이 계획 §6의 close/start 절차에 반영했다.
- 독립 TEST가 작성한 파일의 기존 부분은 **byte 단위 그대로 보존**했다. 추가 테스트 직전까지의
  SHA256이 인수 값 `7377fe2b56bf1a590915c5cf6886ce5171e477a89d86f6179cdb6fe81988aae2`와 일치한다.
  ownership 거절 응답을 foreign gate 채택/idle 보류로 오해하지 않는 1건과
  SQL 삽입 지점 누락·중복 시 미실행 4건만 파일 끝에 추가했다.
  전자는 subprocess 응답 모델이며 실제 PostgreSQL 동시 실행 증거가 아니다.

### 실행 증거

cwd는 지정 Infra worktree, pytest는 기존 Infra `.venv/bin/pytest`이며
`PYTHONDONTWRITEBYTECODE=1 MATE_DOCKER_TESTS=0 MATE_PIPELINES_PG_QC=0`으로 실행했다.

| 검증 | 결과 |
| --- | --- |
| 교정 전 §15 집중 명령 직접 재현 | **3 failed, 7 passed, 107 deselected, 0.58초** — 동일 R1 1건/R2 2건 |
| 제품 교정 직후 같은 집중 명령, TEST 반례 불변 | **10 passed, 107 deselected, 0.17초** — crash/새 실행 변경 대조군 6건 포함 |
| 추가 안전 계약 5건 포함 `pytest -q --disable-warnings --tb=short` | **839 passed, 25 skipped, 94 warnings, 8.12초** |
| `ruff check ops tests` | **PASS** |
| `ruff format --check ops tests` | **PASS, 46 files already formatted** |
| `git diff --check` | **PASS** |

### 독립 TEST 재인계

- **구현자 경량 판정 PASS, 독립 TEST·REVIEW 최종 판정은 대기**다. §15의 red 증거를 보존하며,
  이번 green은 제품 교정 뒤 별도 결과다. 현재 실행 모델/SQL 계약 검증을 실제 runtime 검증으로 확대 해석하지 않는다.
- 이 교정에서는 Docker/PG/Airflow/JVM/HAProxy fixture와 Backend Gradle을 실행하지 않았다.
  총괄의 resource release 후 독립 TEST가 실제 count 이력이 있는 scheduler의 명시적 start,
  사전 identity 검사 뒤 lock 취득 전 foreign close 경합, 기존 필수 opt-in fixture를 검증해야 한다.
  최초 function 없음/잔존 두 경우 모두 foreign gate를 덮거나 다시 열지 않는지 확인 대상이다.
- VM/SSM/운영 DB/설치/권한/Linear 변경 및 commit/push/PR은 없다.
  HEAD `c9554bc2434a919781355da6fab7fb64405047c9`, branch `codex/MAT-269-maintenance-deploy` 불변.
- 이번 교정의 편집 파일은 `ops/backend_maintenance.py`, `tests/test_backend_maintenance.py`,
  `docs/backend-deployment.md`, `implementation_plan.md` 네 개다. 다른 dirty/untracked 작업본을 보존했다.

| 파일 | 교정 후 SHA256 |
| --- | --- |
| `ops/deploy.py` — 인수 값과 동일 | `18883364fe9f07bcdbb8eb12a91ba932a48f1551d4bb7dea84eec49e23898852` |
| `ops/backend_maintenance.py` | `46a4984047eba703fb6a86884d36b51eb66112388c8d82e4aa67ef079bfcb230` |
| `ops/install.py` — 인수 값과 동일 | `b050f142e3fda17201558bc9fc42416fd209a85758155fac9db877f50acbb4a3` |
| `ops/prepare_prod_runner.py` — 인수 값과 동일 | `0fe3a33aa3e00d2d70ad328a54fd2414ff4ff6cba200eadc51d5f328adce6f17` |
| `tests/test_backend_maintenance.py` | `5f0b63505a65a9c73935b6b2ca25dc802d85fc3f9f30a7a143a4d20618e5793e` |

**구현 편집 소유권을 해제한다.** 실행 중인 구현 명령·fixture는 없다. launcher/state 파일은 없으므로
launcher state를 임의로 만들지 않았다. 총괄이 독립 TEST에 재인계할 수 있으며 이후 재지시 전에는 편집·검증하지 않는다.

## 17. R1/R2 교정 후 독립 TEST 재인수 — 경량 PASS·heavy 대기

총괄의 재인수 지시에 따라 TEST 대화 `01a134fc-5c33-7991-b35e-267853c11ec0`가 다시 검증을 맡았다.
launcher/state 파일 부재는 동일하다. MAT-271 자원 사용 중이므로 Docker/PG/Airflow/JVM/HAProxy 및
Backend Gradle은 실행하지 않았다. 제품 코드는 수정하지 않았다.

### 교정 diff 및 기존 반례 보존 확인

- `ops/backend_maintenance.py`의 R2 잠금 내 original identity 검사와 R1 start 후 count=0 검사만
  메모리에서 역변환한 SHA256이 교정 전 인수 값
  `a6fae1e81c8ee5148e5df3690d2d2aaa6afcfa7fdfc3ae811b184b22e3234236`와 일치했다.
  따라서 해당 제품 파일의 추가 변경이 없음을 직접 확인했다. 파일에 역변환본을 쓰지 않았다.
- `tests/test_backend_maintenance.py`의 구현자 추가 5건 이전 부분은 기존 TEST 인계 SHA256
  `7377fe2b56bf1a590915c5cf6886ce5171e477a89d86f6179cdb6fe81988aae2`와 일치한다.
  R1/R2의 실패 반례와 기존 기대 조건을 바꾸지 않고 교정 결과를 검사했다.
- R1은 정상 소유 stop까지 과거 count를 유지하고, explicit start 후 새 count=0/StartedAt/PID를
  기준으로 검사를 이어간다. R2는 정확히 하나의 table lock 직후, 최초 DDL 및 idle 검사 전에
  original catalog identity를 비교하며, 거절 응답을 성공·소유권 채택·busy 보류로 처리하지 않는다.

### 직접 실행

coworker 실행 결과를 합산하지 않고 기존 Infra `.venv/bin/pytest`로 직접 실행했다.
cwd는 지정 worktree, 환경은 `PYTHONDONTWRITEBYTECODE=1 MATE_DOCKER_TESTS=0 MATE_PIPELINES_PG_QC=0`이다.

- §15와 동일한 집중 명령: **10 passed, 112 deselected, 0.18초**.
- 전체 `pytest -q --disable-warnings --tb=short`: **839 passed, 25 skipped, 94 warnings, 13.13초**.
- Ruff check/format 및 diff check: **PASS**.
- 이후 `tests/test_deploy_pipelines.py`에 R2 실제 PG 경합 opt-in 2건을 준비했다.
  coordinator의 사전 identity 확인 직후 별도 세션에서 foreign close를 commit한 다음,
  coordinator SQL을 실행하여 소유권 거절·foreign identity 불변·유입 차단 유지·fence 유지 여부를 검사한다.
  원래 function 없음/잔존 상태를 각각 다룬다.
- 신규 opt-in 집중 실행은 플래그 0 상태에서 **2 skipped, 40 deselected, 0.07초**다.
  fixture 실행 전 skip됨을 확인했으며 PG 경합 PASS로 기록하지 않는다. 신규 2건은 위 전체 회귀
  실행 이후 추가되었으므로 위 25 skipped에 포함되지 않는다. 신규 코드의 Ruff/format/diff도 통과했다.

### 현재 범위와 대기 항목

**독립 경량 판정 PASS. 전체 TEST 판정은 보류.** 자원 해제 후 신규 R2 실제 PG 경합, 실제
RestartCount 이력이 있는 컨테이너의 owned start 및 shipping scheduler 정상/closed/crash,
Backend JVM/init/probe, HAProxy 검증을 이어간다. native amd64/32-worker 용량·운영 검증을 주장하지 않는다.

이번 재인수에서 편집한 파일은 `tests/test_deploy_pipelines.py`와 이 계획뿐이다.
검증 대상 제품 및 인수 반례 해시는 다음과 같으며 제품은 구현 인계 값과 동일하다.

| 파일 | 현재 SHA256 |
| --- | --- |
| `ops/backend_maintenance.py` | `46a4984047eba703fb6a86884d36b51eb66112388c8d82e4aa67ef079bfcb230` |
| `tests/test_backend_maintenance.py` | `5f0b63505a65a9c73935b6b2ca25dc802d85fc3f9f30a7a143a4d20618e5793e` |
| `tests/test_deploy_pipelines.py` | `9e81620db60f04f0a39855723e831cf7a95019aeca80fe540238bd3fb7b49538` |

총괄의 resource release 전 heavy 실행은 계속 보류한다. 운영/권한/Linear/설치/commit/push/PR 변경은 없다.

## 18. 독립 TEST 최종 인계 — 실제 fixture 검증 PASS, 2026-10-13

### 자원 승인 및 실행 경계

총괄이 MAT-271 최종 테스트 및 Gradle 종료·공통 lock idle을 확인하고 이 대화의 heavy 자원을
명시적으로 해제한 뒤 실행했다. PG → shipping Airflow → Backend JVM/probe → HAProxy 순서로
직렬 실행했으며, 다른 heavy fixture나 Backend Gradle을 겹쳐 시작하지 않았다.
최초 Docker read-only 상태 조회는 sandbox에서 거절되어 fixture가 시작되지 않았고,
이후 승인된 escalation으로 로컬 Docker socket을 사용했다. 운영 접근·권한 변경은 없다.

- 실제 로컬 엔진: **Docker 29.4.0, linux/arm64**.
- shipping image: `ghcr.io/mate-pjt/mate-pipelines@sha256:37d03f717abc2049580f34ea99600a11d2f3e1bfd56a9c622c454b81c88b1329`,
  image ID `sha256:0beba7d48faceb58b3e505cf6ddfae3a900a5b822c4cf9dc76b5fef9b1364632`, **linux/amd64**.
- 고정 shipping digest 및 기존 캐시 이미지/격리 namespace/tmpfs/합성 입력만 사용했다.
  shipping fixture는 기존대로 실제 dumb-init/entrypoint, UID 50000, read-only rootfs,
  `/tmp`·`/opt/airflow` tmpfs와 logs mount를 사용하며 LocalExecutor worker 수는 **2**다.
- Backend는 기존 MAT-270 JAR SHA256
  `8551c5e6cd275a070c95603d0c8ed33cd03549fded6c83d3afb415e235134b7b`를 직접 재확인하고,
  기존 amd64 runtime base에 변경 없는 application Dockerfile 단계로 임시 패키징했다.
  Backend 소스 변경·Gradle 재빌드는 하지 않았다.

### 직접 실행 결과

pytest는 `/Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest`, cwd는 지정 worktree,
모든 실행에 `PYTHONDONTWRITEBYTECODE=1`을 사용했다. 각 opt-in은 해당 실행에만 켰다.

| 명령의 주요 인자 | 직접 결과 |
| --- | --- |
| `MATE_PIPELINES_PG_QC=1 MATE_DOCKER_TESTS=0 ... -q --disable-warnings --tb=short tests/test_deploy_pipelines.py -k 'backend_gate or postgres_gate'` | **6 passed, 36 deselected, 34.06초** |
| `MATE_PIPELINES_PG_QC=1 MATE_DOCKER_TESTS=0 ... -vv --disable-warnings --tb=no tests/test_deploy_pipelines.py -k shipping` | **4 passed, 39 deselected, 926.77초** |
| `MATE_DOCKER_TESTS=1 MATE_PIPELINES_PG_QC=0 ... -vv --disable-warnings --tb=no -rP tests/test_backend_cutover.py -k real_backend` | **2 passed, 36 deselected, 130.21초** |
| `MATE_DOCKER_TESTS=1 MATE_PIPELINES_PG_QC=0 ... -q --disable-warnings --tb=short tests/test_docker_integration.py -k 'maintenance_empty or real_haproxy_switch'` | **2 passed, 1 deselected, 20.82초** |
| 최종 `MATE_DOCKER_TESTS=0 MATE_PIPELINES_PG_QC=0 ... -q --disable-warnings --tb=short` | **839 passed, 28 skipped, 94 warnings, 7.97초** |
| 최종 Ruff check/format 및 `git diff --check` | **PASS, 46 files already formatted** |

**선택한 실제 fixture는 총 14 PASS**다. 기본 실행의 28 skip을 모두 실행했다고 주장하지 않는다.
이번 범위 밖 opt-in과 기존 cached arm64 Airflow 진단 전체를 다시 돌린 결과도 아니다.
§15의 교정 전 FAIL과 §13 구현자 결과는 이 직접 실행 결과와 별도로 보존한다.

### R1/R2 및 핵심 경로의 실제 확인

- **R2:** 신규 `test_backend_gate_foreign_close_between_precheck_and_lock_is_preserved` 2건이 실제
  격리 PostgreSQL에서 통과했다. coordinator의 사전 identity 확인 다음에 별도 세션이 foreign close를
  commit하고, 이후 coordinator가 lock을 취득하는 순서를 결정적으로 만들었다. 최초 function 없음/잔존
  두 경우 모두 coordinator가 소유권 오류로 거절되며 foreign catalog identity가 그대로이고,
  DagRun/Task INSERT 차단과 non-ready fence가 유지된다. SQL 문구 확인만으로 PASS한 결과가 아니다.
  기존 gate 설치 후 foreign reinstall 거절, idle/BUSY/NULL/deferred 및 insert 경합도 함께 통과했다.
- **R1:** 신규 `test_shipping_scheduler_historical_restart_count_resets_and_new_restart_is_rejected`는
  UUID fixture 내부에서만 프로세스 기원의 TERM을 보내 Docker의 실제 자동 재시작 이력을 만들었다.
  정상 readiness와 새 heartbeat 후 coordinator가 정상 stop/start를 수행했다. 실제 journal에서
  **정지 전 count=1 → 소유 정상 종료 receipt count=1/exit=0 → 소유 start count=0**을 직접 읽어 확인했다.
  같은 ID/image, 새 StartedAt, 새 heartbeat 진전, 원래 restart 정책 복원을 통과했다.
  그 뒤 fixture 내부 TERM으로 새 자동 재시작을 만들자, 같은 ID여도 새 실행 기준 검사가 거절했다.
  이 후속 실험은 실제 재시작 감시이며 비정상 exit=1을 주입한 실험이라고 바꾸어 설명하지 않는다.
- **shipping 정상 경로:** 실제 spawn Task/DagRun 완료 → 자연 idle/full gate → 정상 TERM exit 0 →
  동일 ID 재기동·fresh heartbeat·전체 readiness·원래 정책 복원·후속 작업의 새 Backend 사용이 통과했다.
  DAG pause는 전후 보존됐다. 이 fixture의 Backend 응답은 합성 서버다.
- **원래 closed/all-paused:** gate를 열지 않고 정상 stop/start와 전체 readiness를 통과했으며,
  tmpfs 두 곳의 sentinel 소실과 재기동, stopped container의 프로세스 부재, pause 보존을 확인했다.
- **선행 crash 거절:** 실제 due/full-gate 충돌의 `PendingRollbackError`와 종료/재시작을 관찰한 뒤,
  coordinator가 update/TERM/start를 보내지 않고 소유 정상 종료 receipt도 만들지 않는 검증이 통과했다.
- **실제 Backend JAR:** newline만 입력하고 EOF를 열어 두면 자체 deadline 후 고정 timeout 오류,
  EOF와 잘못된 입력에는 고정 invalid-input 오류·빈 stdout을 확인했다. 실제 Spring readiness 뒤
  Docker init을 통한 TERM의 허용 정상 코드(0 또는 143), PID 0/OOM=false/Error 없음 및 `docker top`의
  프로세스 부재 검사가 통과했다. 운영 SSM/DB나 safe/busy 업무 집계는 실행하지 않았다.
- **HAProxy:** 기존 in-flight 응답 완료, 빈 후보 슬롯의 503, old TERM 후 candidate 응답 복귀,
  test route 보존, runtime/disk map 일치가 실제 HAProxy에서 통과했다.

### 정리·한계·편집 소유권 해제

- 종료 후 관련 UUID 접두사의 컨테이너 **0개**, `mate269-backend-fixture:*` 임시 이미지 태그 **0개**를
  Docker에서 읽기 전용으로 확인했다. 정리는 각 테스트가 만든 정확한 fixture에만 수행했다.
  공유 컨테이너/lock/프로세스나 운영 자원은 종료·삭제하지 않았다.
- **판정: 승인된 Infra 독립 TEST 범위 PASS.** 제품의 R1/R2 교정은 검증됐으며 추가 제품 결함은
  재현되지 않았다. 별도 REVIEW 최종 판정을 대신하지 않는다.
- amd64 shipping/JVM 이미지는 arm64 호스트에서 실행했다. worker=2 기능 검증이며 native amd64의
  32-worker 용량·운영 부하·중단시간 보장이 아니다. 실제 writer topology/epoch adoption,
  운영 SSM/DB/권한/최초 설치·전환은 미실행이다. global pending 업무 query의 정확성은 MAT-270 책임이다.
- 이 TEST 대화가 편집한 파일은 `tests/test_backend_maintenance.py`, `tests/test_deploy_pipelines.py`,
  `implementation_plan.md`다. 재인수 뒤 제품 네 파일은 §16 구현 인계 SHA256과 모두 동일하다.
  이번 heavy 단계에서는 shipping R1 opt-in 1건과 이 계획만 추가 편집했다.

| 최종 파일 | SHA256 |
| --- | --- |
| `ops/deploy.py` | `18883364fe9f07bcdbb8eb12a91ba932a48f1551d4bb7dea84eec49e23898852` |
| `ops/backend_maintenance.py` | `46a4984047eba703fb6a86884d36b51eb66112388c8d82e4aa67ef079bfcb230` |
| `ops/install.py` | `b050f142e3fda17201558bc9fc42416fd209a85758155fac9db877f50acbb4a3` |
| `ops/prepare_prod_runner.py` | `0fe3a33aa3e00d2d70ad328a54fd2414ff4ff6cba200eadc51d5f328adce6f17` |
| `tests/test_backend_maintenance.py` | `5f0b63505a65a9c73935b6b2ca25dc802d85fc3f9f30a7a143a4d20618e5793e` |
| `tests/test_deploy_pipelines.py` | `0e038f3f356a5802f43c49ccaaade107ce0cdbc653811ec073bbde278193c9e7` |

HEAD `c9554bc2434a919781355da6fab7fb64405047c9`, branch `codex/MAT-269-maintenance-deploy` 불변.
**TEST 편집 소유권을 해제하며 REVIEW로 인계 가능하다.** 실행 중인 TEST 명령·fixture는 없다.
launcher가 없어 별도 state 파일을 만들거나 변경하지 않았다. 총괄 재지시 전 추가 편집·실행을 하지 않는다.
Linear/VM/SSM/운영 DB/수집/권한/credential/도구 설치/Backend Gradle/commit/push/PR 변경은 없다.

## 19. 독립 REVIEW 최종 판정 — PASS, 2026-10-13

### 인수 및 검토 근거

총괄이 §18의 독립 TEST PASS와 편집 소유권 해제를 확인한 뒤 정식 REVIEW를 인계했다.
이 별도 REVIEW 대화는 앞선 읽기 전용 검토·R1/R2 제보·교정 재검토에 이어 최종 판정을 수행했다.
상위 AGENTS와 실제 Linear MAT-269 계약, 승인 계획, 신규 untracked 파일을 포함한 전체 변경,
기존 배포·gate·권한 경계 및 필요한 MAT-270 probe 계약을 직접 대조했다.
이 Infra checkout과 primary에는 전용 REVIEW workflow/필수 skill/launcher가 없어 상위 계약에 따라
직접 수행했으며, 다른 저장소의 harness를 사용하거나 별도 state 파일을 만들지 않았다.

- 검토 checkout/branch/HEAD는 상단 및 §18과 같다. 제품 네 파일과 주요 테스트의 현재 SHA256을
  직접 읽어 §18의 최종 검증 대상과 동일함을 확인했다. 조정기 SHA256은
  `46a4984047eba703fb6a86884d36b51eb66112388c8d82e4aa67ef079bfcb230`이다.
- 독립 TEST 대화 `01a134fc-5c33-7991-b35e-267853c11ec0`의 완료된 실행 기록을 직접 읽었다.
  PG 6 PASS, shipping Airflow 4 PASS, JVM/probe 2 PASS, HAProxy 2 PASS의 실제 명령·종료 코드 0,
  최종 839 PASS/28 SKIP와 Ruff/format/diff PASS를 §18 및 해당 테스트 코드와 대조했다.
  fixture container count=0/temporary backend tag count=0인 정리 명령 출력도 확인했다.
  이는 독립 TEST의 실행 증거를 검토한 것이며 REVIEW가 같은 테스트를 재실행한 결과가 아니다.
- 실제 fixture와 합성 제어 흐름 검증을 함께 대조했다. rolling/test 경로 보존, source/digest/epoch 검산,
  준비 후 bounded idle·원자 gate, 소유한 scheduler 정상 종료, old writer 종료와 post-stop probe,
  새 Backend readiness 후 소유 gate 해제·같은 scheduler 기동·fresh heartbeat·정책 복원,
  마지막 기록까지의 순서와 실패 시 incomplete fence/자동 재시도·rollback 금지를 확인했다.
  DAG pause를 쓰거나 외부 CLI·권한·공개 API를 확장하는 변경은 없다.

### Finding 최종 처리

| Finding | 최종 처리 | 코드와 독립 실행 근거 |
| --- | --- | --- |
| **R1 / P2 — 과거 RestartCount를 명시적 start 뒤에도 요구** | **RESOLVED** | `ops/backend_maintenance.py:862–876`은 start 후 count=0을 새 실행 기준으로 기록한다. stop 전 historical count 검사와 이후 StartedAt/PID/count·heartbeat·정책 복원 검사는 유지된다. `tests/test_deploy_pipelines.py:1177`의 shipping fixture는 실제 과거 count=1, 정상 stop receipt=1/exit=0, owned start=0과 원래 정책 복원을 확인하고 후속 자동 재시작은 거절한다. 기존 합성 crash/실행 변경 반례도 보존됐다. |
| **R2 / P2 — close 사전 identity 검사와 잠금 사이 외부 gate를 덮어씀** | **RESOLVED** | `ops/backend_maintenance.py:330–349`는 같은 table lock을 취득한 뒤 최초 DDL 전에 original catalog identity를 비교한다. 불일치는 소유 receipt나 busy 보류로 채택되지 않는다. `tests/test_deploy_pipelines.py:777`의 실제 별도 PG 세션 경합 두 경우(function 없음/잔존)에서 foreign gate identity, DagRun/Task 유입 차단, non-ready fence가 보존됐다. |

**최종 판정: 승인된 MAT-269 Infra 변경의 독립 REVIEW PASS. 미해결 finding 0건이며 추가 finding은 없다.**
§15의 교정 전 실패를 삭제하거나 PASS로 바꾸지 않는다. R1/R2는 교정 코드와 교정 후 독립 실행
증거를 근거로 해소 처리했다. 정상·closed/all-paused·선행 crash 거절의 승인 계약을 넘어 검증 범위를
확대하거나 새로운 제품 요구를 추가하지 않았다.

### 판정 한계와 총괄 인계

- 실제 검증은 arm64 호스트에서 amd64 shipping/JVM 이미지를 실행한 결과이며 LocalExecutor worker=2다.
  native amd64/32-worker 용량, 운영 부하·중단시간 보장은 검증하지 않았다. 28 SKIP 전체를 실행한
  결과로 해석하지 않으며 실제 fixture 14 PASS와 기본 회귀 결과를 구분한다.
- Backend 실행 증거는 §18에 고정된 기존 MAT-270 JAR SHA256에 대한 init/TERM 및 probe 입력·종료 경계다.
  global pending 업무 집계와 운영 SSM/DB 접속, 실제 old writer topology/epoch adoption,
  최초 설치·운영 전환을 이번 REVIEW PASS로 대신하지 않는다. MAT-270의 별도 보완 결과가 이
  증거에 자동 포함되는 것은 아니며 최종 저장소 간 산출물·계약 정합성은 총괄이 관리한다.
- 이번 정식 REVIEW에서 편집한 파일은 **`implementation_plan.md` 하나**다. 제품·테스트·다른 문서와
  다른 checkout은 변경하지 않았다. Gradle/Docker/fixture/운영/VM/SSM/credential/Linear 쓰기,
  도구 설치·commit/push/PR을 수행하지 않았다. 무거운 실행 자원은 사용하지 않았다.
- **REVIEW 편집 소유권을 해제한다.** 실행 중인 REVIEW 명령·fixture는 없으며 별도 launcher state도 없다.
  총괄의 최종 QC와 저장소 간 정합성 확인으로 인계한다. 최초 설치·운영 전환은 기존의 별도 승인 경계를 유지한다.

## 20. 최종 MAT-270 JAR 후속 독립 TEST — PASS, 2026-10-13

### 제한된 재인수와 산출물 대조

총괄이 MAT-270 독립 TEST 완료와 Gradle/JAR/helper·Testcontainers 자원 해제를 확인한 뒤,
이 TEST 대화에 **기존 `real_backend` 2건만** 최종 JAR로 재실행하도록 승인했다.
MAT-270 REVIEW는 읽기 전용으로 진행하며 무거운 실행 자원을 사용하지 않는 조건이다.
MAT-270 TEST 대화 `01a13478-81c7-78b2-9429-908c2ce6c064`의 완료 상태와 PASS·소유권 해제를
직접 읽고, `/private/tmp/mat270-retest-evidence/handoff.json` 및 manifest 17개 항목을 직접 검산했다.
manifest 불일치는 0개다. MAT-270 전체 QC는 해당 독립 TEST의 증거이며 여기서 재실행한 결과가 아니다.

| 대조 대상 | SHA256 |
| --- | --- |
| 최종 `mate-backend-mat270/mate-api/build/libs/mate-api-0.0.1-SNAPSHOT.jar` | `b94ad0442569ef842f09a62a23be9ead0a41c029ee112ba56f8c5923e4c54c93` |
| `handoff.json` | `26506f08f6bd9672065f36eab17cd930c0d72c406589dc26f94f17c1b9e4e75d` |
| Infra `ops/backend_maintenance.py` | `46a4984047eba703fb6a86884d36b51eb66112388c8d82e4aa67ef079bfcb230` |
| 기존 `tests/test_backend_cutover.py` | `336bab78f43a86b4cf606d718014fcd7f2d5f03f6f467b944bc87cca716e2675` |

### 직접 실행 결과

실행 checkout은 `/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-infra-mat269`다.
기존 fixture가 위 JAR를 복사·SHA 대조하고 캐시된 amd64 runtime base 및 MAT-270의 기존 application
Dockerfile stage로 임시 이미지를 만들었다. JAR 빌드나 Backend Gradle 실행은 없다.

```text
PYTHONDONTWRITEBYTECODE=1 MATE_DOCKER_TESTS=1 MATE_PIPELINES_PG_QC=0 /Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest -vv --disable-warnings --tb=no -rP tests/test_backend_cutover.py -k real_backend
2 passed, 36 deselected in 110.86s (0:01:50); exit 0
```

- `test_real_backend_probe_stdin_eof_and_process_deadline` — **PASS**. newline 입력 후 EOF를
  열어 둔 실제 JAR가 자체 deadline으로 종료하며 stdout은 비고 고정 timeout 오류와 exit 20,
  PID 0/OOM=false를 확인했다. 같은 컨테이너의 새 실행에서 EOF가 전달된 잘못된 입력은
  고정 invalid-input 오류·빈 stdout·exit 20으로 종료했다.
- `test_real_backend_jvm_init_normal_term_has_no_remaining_process` — **PASS**. 격리된 합성 DB로
  실제 Spring readiness를 확인한 뒤 Docker init을 통한 TERM 종료를 수행했다. 허용 정상 코드
  0 또는 143, PID 0/OOM=false/Error 없음, 동일 ID/image 및 `docker top`의 프로세스 부재를 확인했다.

### 정리·증거 범위·소유권 해제

- 실행 전후 `mate269-probe-*`/`mate269-jvm-*` 컨테이너와 `mate269-backend-fixture:*` 임시 이미지
  태그를 읽기 전용으로 확인했으며 각각 **0개 → 0개**다. 테스트가 만든 정확한 fixture만 정리했다.
- 실행 뒤 최종 JAR, Infra 제품 네 파일 및 기존 cutover 테스트 SHA를 다시 확인해 불변임을 확인했다.
  이번 후속 TEST의 유일한 문서 편집은 이 계획의 §20 추가다. branch와 HEAD는 §18과 동일하다.
- **판정: 최종 JAR의 승인된 실제 probe/EOF/deadline 및 JVM init/TERM 경계 2건 PASS.**
  §18의 기존 JAR `8551c5e6cd275a070c95603d0c8ed33cd03549fded6c83d3afb415e235134b7b`에 대한
  2 PASS와 §19의 REVIEW 범위는 그대로 보존한다. 이번 결과는 새 JAR에 대한 별도 증거다.
- amd64 이미지를 arm64 호스트에서 실행했다. 운영 SSM/DB, safe/busy 업무 집계, 실제 writer
  topology/epoch adoption과 운영 부하·중단시간을 검증한 결과는 아니다. PG/Airflow/HAProxy 전체
  fixture 및 기본 회귀는 재실행하지 않았고, 이 두 테스트에 포함된 격리 DB만 사용했다.
- **TEST 파일·실행 소유권을 해제한다.** 실행 중인 TEST 명령·fixture는 없으며 별도 workflow state를
  만들거나 변경하지 않았다. 제품·테스트 수정, Linear/VM/SSM/운영 DB/수집/권한/credential/설치,
  Backend Gradle, commit/push/PR 작업은 없다. 최종 저장소 간 정합성 확인을 총괄로 인계한다.

## 21. hosted Infra CI의 로컬 Backend 의존 분리 — DESIGN, 2026-10-14

### 문제와 승인된 최소 변경

사용자 승인: “CodeDeploy로 바꾸지 말고 현재 방식으로 필요한 것만 마무리하자. CI의 로컬 JAR 의존부터
고치고 테스트·리뷰해서 PR까지 진행해줘. 운영 적용은 아직 하지 말고.” 총괄이 별도 DESIGN으로 인계했다.
기존 배포 순서·운영 코드는 유지하며, 현재 수정은 **검사 요청과 준비된 입력의 구분**에 한정한다.

총괄과 독립 TEST가 확인한 [GitHub run 38495094823](https://github.com/mate-pjt/mate-infra/actions/runs/38495094823/job/115628951301)은
**851 PASS / 14 SKIP / setup ERROR 2건**이다. 이번 DESIGN은 이 결과를 재실행한 것으로 기록하지 않는다.
TEST 대화 `01a134fc-5c33-7991-b35e-267853c11ec0`의 최근 읽기 전용 권고와 아래 소스를 독립 대조했다.

- `tests/test_backend_cutover.py:211`의 공통 fixture는 `MATE_DOCKER_TESTS=1`만으로 sibling
  `mate-backend-mat270`의 JAR/Dockerfile/test config와 `mate-infra-runtime-base:mat216-validation`을 요구한다.
- `.github/workflows/ci.yml`은 Infra만 checkout하고 Docker 플래그를 켠 전체 pytest를 실행한다.
  runtime-base는 **pytest 뒤** `mate-infra-runtime-base:validation`으로 빌드한다. 빌드 순서만 앞당겨도
  Backend JAR·checkout·config 누락은 해결되지 않는다.
- 현재 SHA 비교는 원본 JAR와 복사한 JAR 사이의 동일성 검사다. 별도 승인된 산출물과 일치하는지
  판단하려면 호출자가 기대 SHA256을 제공해야 한다. 일반 Infra CI가 실물 2건까지 검증한다고 표시하면 안 된다.

일반 Docker 검증은 유지하고 아래 두 테스트만 별도 Backend 연동 opt-in으로 분리한다.
새 hosted job·cross-repo 자동 빌드/다운로드·credential/권한·CodeDeploy를 추가하지 않는다.

### 명시 입력과 실패 조건

| 입력 | 확정 계약 |
| --- | --- |
| `MATE_BACKEND_RUNTIME_TESTS` | 미설정 또는 정확히 `0`일 때만 실물 2건 skip. 정확히 `1`이면 실행 요청이며 빈 값·공백·기타 값은 실패 |
| `MATE_DOCKER_TESTS` | Backend 연동 요청이 `1`이면 이것도 정확히 `1`이어야 함. Docker 미설치/daemon 불가도 실패 |
| `MATE_BACKEND_CHECKOUT` | 호출자가 준비한 Backend checkout의 절대 경로. sibling/cwd/home 경로 기본값이나 자동 탐색 없음 |
| `MATE_BACKEND_SOURCE_SHA` | 별도 Backend 인수에서 지정한 checkout의 full 40자리 소문자 commit SHA. 실제 `git rev-parse HEAD`와 대조 |
| `MATE_BACKEND_JAR_SHA256` | 승인된 JAR의 64자리 소문자 SHA256. 원본 및 임시 복사본을 모두 이 값과 대조하며 실행 후 원본도 재확인 |
| `MATE_BACKEND_RUNTIME_BASE` | 이미 로컬에 준비한 runtime-base image reference. 기존 태그 기본값 없음. inspect 성공 및 linux/amd64 확인 |

checkout 입력은 다음 세 파일을 지정하는 묶음이다. 경로는 이 checkout 기준으로 고정하고 glob/최신 파일 탐색은 없다.
config는 **같은 명시 checkout의 test 설정**을 사용하며 별도 운영 config/env/credential을 읽지 않는다.

- JAR: `mate-api/build/libs/mate-api-0.0.1-SNAPSHOT.jar`
- Dockerfile: `ops/runtime/Dockerfile`
- test config: `mate-api/src/test/resources/application-test.yml`

세 파일의 존재·일반 파일 여부와 checkout 밖으로의 우회가 없는지 먼저 확인한다. 요청된 필수값이 없거나
공백뿐인 경우, checkout/revision 오류, checksum 형식·값 불일치, application stage 누락/중복,
로컬 base 부재·inspect 실패·플랫폼 불일치는 **skip이 아닌 실패**다. 입력 실패 시 이미지 빌드/컨테이너 생성 없이 종료한다.
일반 Docker skip 조건보다 Backend 요청 여부를 먼저 판정해, 요청 `1`이 Docker 비활성 때문에 숨지 않게 한다.
요청이 없는 경우에는 Backend 경로 검사·git·Docker 호출을 하지 않는다. 이 조건은 모듈 전체가 아니라 두 실물 fixture에만 적용한다.

`SOURCE_SHA`는 checkout 기준 revision 확인이다. dirty checkout에서 만든 JAR의 모든 소스가 해당 commit에
들어 있다는 증명으로 확대하지 않는다. 이번 MAT-270 작업본은 실제로 dirty이므로, TEST는 §20의 승인된
handoff/소스 manifest를 별도로 검산하고 JAR SHA와 함께 인수한다. 자동 빌드나 새 attestation 체계를 만들지 않는다.
fixture는 checkout HEAD/dirty 여부, JAR SHA, Dockerfile/config SHA와 실제 base/image ID·플랫폼만 안전하게 기록한다.
manifest 전체·설정 내용·환경변수 전체를 출력하지 않는다. 테스트가 입력에서 기대 SHA를 새로 계산해 채워 넣으면 검산이 아니므로 금지한다.

### 기존 실물 검증과 격리 유지

application stage의 기존 실행 내용을 그대로 사용해 승인 JAR를 임시 패키징한다. base만 명시한 로컬 입력으로
바꾸며 Java entrypoint 일치 검사를 유지한다. base reference는 Dockerfile의 단일 FROM image 값이어야 하며
공백/줄바꿈/추가 지시문을 허용하지 않는다. 명령은 shell 문자열이 아닌 기존 argv 호출을 유지한다.
base의 실제 ID를 기록하고 빌드 전후 변경을 거절한다. 생성 이미지도 linux/amd64와 기존 entrypoint를 검사한다.

- `docker build --platform=linux/amd64 --pull=false --network=none`, UUID 임시 태그,
  최소 app.jar/application-stage build context를 유지한다. Infra fixture는 Gradle·runtime-base 재빌드·pull을 하지 않는다.
- 실제 실행의 `--pull never`, network-none/공유 격리 namespace, read-only·UID·init·자원 제한·tmpfs를 유지한다.
  JVM 검사의 기존 `postgres:16-alpine`도 사전에 로컬에 준비돼 있어야 한다. 없으면 실패하며 자동 다운로드하지 않는다.
- `test_real_backend_probe_stdin_eof_and_process_deadline`: newline만 입력해 EOF가 열린 동안 자체 deadline,
  빈 stdout·고정 timeout 코드·exit 20/PID 0/OOM=false, 다음 EOF 입력의 invalid-input 종료를 그대로 검사한다.
- `test_real_backend_jvm_init_normal_term_has_no_remaining_process`: 같은 test config와 합성 DB에서
  실제 Spring readiness → Docker init을 통한 TERM → exit 0/143·PID 0·OOM=false·Error 없음,
  ID/image 불변과 `docker top`의 프로세스 부재 검사를 그대로 유지한다.
- setup/실행 실패도 UUID fixture와 임시 태그 정리 대상이다. 사전 제공 base/JAR/checkout과 다른 컨테이너는
  정리하지 않는다. 성공 증거에는 전용 컨테이너·임시 이미지 잔여 0을 포함한다.

### 일반 CI와 hosted 자동 연동 검토

기존 CI의 전체 pytest, `MATE_DOCKER_TESTS=1`, 일반 Docker 검사와 후속 runtime-base 빌드를 유지한다.
같은 pytest step에 `MATE_BACKEND_RUNTIME_TESTS=0`을 명시하고 step 이름/주석 및 skip 사유로
**실물 Backend 산출물 연동 2건 제외**를 드러낸다. `-rs`로 제외 사유를 보이게 할 수 있다.
전체 pytest를 `-k 'not real_backend'`로 바꾸거나 기존 Docker 검증까지 끄지 않는다.

현재 workflow의 권한은 `contents: read`이고 다른 저장소의 artifact/checkout/config 공급 단계가 없다.
Backend workflow의 runtime artifact는 dev/main push에서만 게시되고 app.jar/Dockerfile/policy/manifest를 포함하며,
이 테스트가 쓰는 `application-test.yml`은 포함하지 않는다. 해당 artifact의 source/run/retention 준비까지 필요하다.
[GitHub의 기본 token은 해당 workflow 저장소에 한정](https://docs.github.com/en/actions/concepts/security/github_token)되고,
[다른 저장소 artifact 다운로드](https://github.com/actions/download-artifact#download-artifacts-from-other-workflow-runs-or-repositories)는
대상 저장소 접근 token과 repository/run 지정이 필요하다. 로컬 gh 인증을 hosted 권한으로 간주하지 않는다.
**현행 권한·입력 공급 경로와 자동 다운로드 금지 범위에서는 hosted 자동 연동 단계를 추가하지 않는다.**
새 권한이 필요한 방안은 root 판단 대상으로 남기며, credential 조회/추가나 승인 요청은 이번 최소 수정에 필요하지 않다.

이번 완료 조건은 “기본 Infra CI 성공”과 “명시 입력으로 독립 TEST가 실물 2건 성공”의 두 증거다.
기본 CI green을 실물 연동 PASS로 합산하지 않는다. `docs/backend-deployment.md`와 root의 PR 설명에
실물 2건이 기본 CI 밖에서 어느 JAR/checkout/base로 실행됐는지, source dirty·플랫폼 한계를 함께 적는다.
이 실행도 운영 SSM/DB·safe/busy 업무 집계·배포 순서 전체를 새로 검증한 결과는 아니다.

### 이번 후속 allowed_files와 검증 인수

이번 DESIGN은 `implementation_plan.md`만 편집한다. 별도 IMPLEMENT/TEST의 수정 범위는 다음 네 파일로 한정한다.
§8의 이전 구현 범위가 이번 후속에서 운영 코드를 다시 수정할 권한을 뜻하지 않는다.

- `tests/test_backend_cutover.py` — 두 실물 fixture의 명시 입력·사전검사와 경량 회귀. 기존 제품 protocol 테스트 유지.
- `.github/workflows/ci.yml` — 기존 pytest step의 Backend 연동 제외 명시·가시성만 변경. 새 job·권한·순서 변경 없음.
- `docs/backend-deployment.md` — 기본 CI/별도 연동의 범위, 입력, 실행 방법과 증거 한계.
- `implementation_plan.md` — 구현·TEST·REVIEW 결과를 기존 기록 뒤에 추가.

경량 회귀는 Docker mock과 임시 checkout을 사용해 다음을 확인한다. opt-in 파서만 따로 통과시키지 않고
실제 fixture 준비 흐름이 검증된 입력을 쓰는지 연결해 확인한다.

1. 일반 Docker 플래그만 켠 경우 두 실물 검사가 명시 사유로 skip하고 Backend 파일/git/Docker 접근이 없다.
   기존 protocol 단위 검사는 실행되며 workflow의 Docker=1/Backend=0과 전체 pytest 실행도 유지된다.
2. 요청 `1`에서 필수값 누락/빈 값, Docker 비활성, 잘못된 opt-in, revision/SHA 형식·불일치는 실패하며 skip하지 않는다.
3. 파일/application stage/base/플랫폼 오류는 생성 전에 실패한다. copy SHA, entrypoint, base ID drift도 거절한다.
4. 임의 명시 checkout/base가 실제 빌드·config 읽기에 쓰이고 sibling/기존 태그 fallback이 없다.
   build/run 격리 옵션, 두 테스트 assertion, 실패 중 정리와 제공 입력 불변이 유지된다.

IMPLEMENT는 전략 설명 후 위 범위의 fixture/경량 회귀/문서를 수정하고 focused + 전체 기본 pytest,
Ruff check/format 및 diff check를 수행한다. root가 이후 별도 TEST → REVIEW를 순서대로 인계한다.
TEST는 승인된 산출물 인수와 자원 사용 가능 여부를 확인한 뒤 다음 **두 node ID를 명시 선택**해 직접 실행한다.

```text
tests/test_backend_cutover.py::test_real_backend_probe_stdin_eof_and_process_deadline
tests/test_backend_cutover.py::test_real_backend_jvm_init_normal_term_has_no_remaining_process
```

실행에는 위 필수 입력, `MATE_BACKEND_RUNTIME_TESTS=1 MATE_DOCKER_TESTS=1`, 기존 Infra pytest,
`PYTHONDONTWRITEBYTECODE=1 MATE_PIPELINES_PG_QC=0`, `-vv -rP`를 사용한다.
TEST는 **2 passed / 0 skipped / 0 setup error**, 명령·시간·Infra HEAD/diff·실제 입력 해시/이미지 ID,
실행 전후 원본 JAR 불변과 잔여 fixture 0을 기록한다. 산출물이 없으면 실패/미실행으로 인계하며 자동 준비하지 않는다.
§20의 JAR SHA `b94ad0442569ef842f09a62a23be9ead0a41c029ee112ba56f8c5923e4c54c93`는 이번 read-only 조사에서도
일치했지만 향후 fixture 기본값으로 넣지 않는다. 실행 시 총괄이 인수한 기대값을 명시한다.
실물 TEST 뒤 REVIEW가 CI 제외의 투명성·입력 검산·기존 assertion과 정리 보존을 독립 판정한다.
root가 그 결과로 기존 PR16 갱신과 hosted CI 결과 확인을 진행한다. 이 DESIGN은 메시지 전달·운영·commit/push/PR을 하지 않는다.

이번 최소안은 사용자 승인 범위 안에서 확정했으며 추가 질문 없이 IMPLEMENT에 인계 가능하다.
기존 §1–20의 실행 기록은 보존한다. 이번 DESIGN은 테스트/Gradle/Docker/운영 실행 없이 코드·문서·인수 증거를 읽고
계획서만 수정했다. 후속 테스트 성공 여부는 아직 미확인이다. DESIGN 편집 소유권을 해제한다.

## 22. CI 로컬 JAR 의존 수정 — IMPLEMENT, 2026-10-14

총괄의 §21 승인·DESIGN 소유권 해제 인계를 읽고 지정 worktree에서 구현했다.
인수 HEAD `a12ab6047f6de3e02698a46cc80fdd70fbc76497`, branch `codex/MAT-269-maintenance-deploy`는 그대로다.
시작 시 dirty 파일은 DESIGN이 수정한 `implementation_plan.md`뿐이었다. launcher/state 파일은 없으며
별도 visible IMPLEMENT 대화에서 직접 수행했다. §21의 네 allowed file 안에서만 수정했다.

### 변경한 동작

- `tests/test_backend_cutover.py`: 공통 실물 fixture가 `MATE_BACKEND_RUNTIME_TESTS`를 먼저 판정한다.
  미설정/정확한 0은 Backend 파일·Git·Docker 조회 없이 명시 사유로 skip한다. 요청 1에는 Docker=1과
  checkout/source SHA/승인 JAR SHA/base가 모두 필요하다. 다른 opt-in 값·빈 입력은 실패다.
- checkout의 고정 세 파일은 일반 파일·checkout 내부 경로인지 확인하고, Git top-level/HEAD를 대조한다.
  dirty 여부는 거절 정책으로 추가하지 않고 출력에 기록한다. 원본/복사 JAR를 독립 제공 SHA와 비교하며,
  test config와 Dockerfile 해시도 기록한다. source SHA는 기준 revision이며 별도 산출물 인수 증거를 대체하지 않는다.
- application stage가 하나이며 마지막 stage인지 확인한 뒤 base만 명시 입력으로 바꾼다.
  base에는 공백/줄바꿈/추가 Dockerfile 지시문을 허용하지 않는다. 로컬 base inspect와 linux/amd64,
  빌드 전후 base ID, 생성 이미지 플랫폼과 기존 Java entrypoint를 검사한다.
- 기존 UUID 태그·`--platform=linux/amd64 --pull=false --network=none` 최소 빌드 컨텍스트를 유지한다.
  config는 빌드 후 임시 디렉터리에 저장하므로 app.jar/Dockerfile 외 파일을 컨텍스트에 넣지 않는다.
  제공 JAR는 실행 실패 중에도 teardown에서 다시 검산하고 임시 이미지를 정리한다.
  JVM 테스트는 로컬 PostgreSQL 이미지 존재를 컨테이너 생성 전에 확인한다. 자동 준비·pull은 없다.
- `.github/workflows/ci.yml`: 기존 전체 pytest/Docker=1을 유지하고 Backend 실물=0을 명시했다.
  step 이름에 실물 2건 제외를 표시하고 `-rs`로 skip 사유를 공개한다. job·권한·순서·후속 base 빌드는 그대로다.
- `docs/backend-deployment.md`: 기본 CI와 별도 실물 검사 범위, 필수 입력·실행 방법·실패 기준과
  source dirty/플랫폼/운영 검증 한계를 문서화했다. 로컬 작업 경로나 태그를 fixture 기본값으로 넣지 않았다.

### 경량 검증과 self-audit

기존 Infra `.venv`의 pytest/Ruff를 사용했다. 새 경량 61개 사례는 임시 합성 파일과 Git/Docker command mock을
사용하지만 **실제 `backend_runtime_image` fixture 본체를 실행**한다. opt-in 파서만 별도 검증한 것이 아니다.
누락·빈 입력·잘못된 opt-in, Docker 비활성, SHA 형식/값·revision·checkout root 불일치,
파일 부재/디렉터리/외부 symlink, stage 누락/중복/추가 stage, Docker/base 오류·플랫폼,
copy SHA·base ID drift·entrypoint, 실패 정리·원본 JAR 변경과 실제 명시 입력 사용을 확인했다.
dirty/clean 출력과 설정 내용 비노출도 검증했다. 실제 Git 저장소나 Docker runtime의 대체 검증은 아니다.

| 명령·조건 | 결과 |
| --- | --- |
| 초기 focused: Docker=0/Backend=0, 추가 검증 2건 전 `pytest -q -rs tests/test_backend_cutover.py --tb=short` | **95 passed, 2 skipped, 0.33초** |
| 최종 focused: `PYTHONDONTWRITEBYTECODE=1 MATE_DOCKER_TESTS=1 MATE_BACKEND_RUNTIME_TESTS=0 MATE_PIPELINES_PG_QC=0 pytest -q -rs tests/test_backend_cutover.py --tb=short` | **97 passed, 2 skipped, 0.28초**, 실물 제외 사유 표시 |
| 전체 기본: `PYTHONDONTWRITEBYTECODE=1 MATE_DOCKER_TESTS=0 MATE_BACKEND_RUNTIME_TESTS=0 MATE_PIPELINES_PG_QC=0 pytest -q -rs --disable-warnings --tb=short` | **900 passed, 28 skipped, 94 warnings, 7.09초** |
| `ruff check __main__.py mate_infra ops tests` | **PASS** |
| `ruff format --check __main__.py mate_infra ops tests` | **PASS, 65 files already formatted** |
| `git diff --check` | **PASS** |

실제 실물 두 함수의 모든 assertion AST를 HEAD와 비교해 동일함을 확인했고, diff에서 컨테이너 실행 옵션과
finally 정리를 대조했다. probe 함수는 변경하지 않았다. JVM 함수는 config 전달과 로컬 PostgreSQL inspect만
바뀌었으며 readiness·TERM·exit/PID/OOM/Error·ID/image·docker top 부재 assertion을 유지한다.
운영 코드 `ops/*`와 다른 테스트 파일은 변경하지 않았다. 전체 기본 실행에서 skip한 Docker/PG 실물 검사를
PASS에 합산하지 않는다. 이번 IMPLEMENT는 실제 Docker 호출·컨테이너/JVM 실행·Gradle을 수행하지 않았다.

### 최신 Backend 인수 사실 — 설계 시점 기록과 구분

§21의 “현재 dirty”는 DESIGN 조회 당시의 상태다. 이후 총괄이 MAT-270 commit/clean을 인계했으며,
이번 IMPLEMENT에서도 아래 checkout의 HEAD·빈 `git status --porcelain`·세 파일 SHA256을 read-only로 직접 확인했다.
기존 §20/21의 과거 실행·조회 기록은 변경하지 않는다.

| 항목 | 최신 인수 값 |
| --- | --- |
| Backend checkout | `/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-backend-mat270` |
| HEAD / 상태 | `b71380eb259b4d4f69d09a2aaf26560ef340f9d4` / **clean** |
| 승인 JAR SHA256 — 직접 재확인 | `b94ad0442569ef842f09a62a23be9ead0a41c029ee112ba56f8c5923e4c54c93` |
| Dockerfile SHA256 | `cad1374cb9958ada5f7624e84321fa73d97ec933f231589496a131132a77f50d` |
| test config SHA256 | `7ddbd04ffff65d303b231721afbdf841d9f085a01dacd9b1ed403f18b52a5a61` |
| runtime base — 총괄 인수 값, 이번 구현에서 Docker 조회 안 함 | `mate-infra-runtime-base:mat216-validation` |
| base ID / platform — 총괄 인수 값 | `sha256:ce9e65409b1ad62630a5aa0604d52c6f3a4c68a623426f9bf5ef3cbcc9c23e34` / `linux/amd64` |

총괄이 전달한 17파일 manifest 일치와 Backend PR120 게시 사실은 인수 정보이며 이 구현에서 별도 재검증하지 않았다.
위 값은 다음 TEST의 명시 입력 근거다. fixture 기본값으로 사용하지 않았으며 TEST는 실행 직전 다시 확인해야 한다.

### TEST 재인계와 소유권 해제

**구현·경량 자가검증 PASS, 독립 실물 TEST·REVIEW 및 PR16 hosted CI 확인은 미완료**다.
TEST는 총괄의 인수·자원 사용 확인 후 §21의 두 node ID를 명시 선택하고 위 source/JAR/base를 환경변수로 제공한다.
source clean과 실제 입력/이미지 ID를 재확인하고, **2 passed / 0 skipped / 0 setup error**,
원본 JAR 불변·UUID 컨테이너/임시 이미지 잔여 0을 별도 기록해야 한다. 실패하면 skip이나 자동 빌드로 대체하지 않는다.
그 뒤 별도 REVIEW와 총괄의 PR 갱신/hosted CI 확인으로 이어간다. 기본 CI 성공과 실물 2건 성공을 합치지 않는다.

수정 파일은 아래 네 개뿐이며 commit/push/PR, 다른 대화 메시지, 운영/SSM/DB/설치/권한/credential/Linear 변경은 없다.

| 파일 | 구현 인계 SHA256 |
| --- | --- |
| `tests/test_backend_cutover.py` | `a60e09c61a9eeb2e205b44283a4580d4ac5db00e9f06386d12d6c1ec8fbec69f` |
| `.github/workflows/ci.yml` | `c1df5042252761ce692ac8803a1b90da5a2cca18ae687e12e1dee4e118182003` |
| `docs/backend-deployment.md` | `24b086d26700196a430dba8108bccd05877a7247c91eb0f8f26f755b1dee2fac` |
| `implementation_plan.md` | 최종 저장 후 handoff에 별도 기록 |

**IMPLEMENT 편집·실행 소유권을 해제한다.** 실행 중인 명령·fixture는 없고 launcher state는 만들지 않았다.
총괄이 TEST로 인계할 수 있으며 이후 재지시 전까지 추가 편집·검증하지 않는다.

## 23. CI 로컬 JAR 의존 수정 — 독립 TEST PASS, 2026-10-14

### 인수와 독립 확인

총괄이 사용자 승인, §21 계약, §22 IMPLEMENT 완료·소유권 해제 및 공유 heavy 자원 사용 가능을
인계했다. 이 별도 TEST 대화 `01a134fc-5c33-7991-b35e-267853c11ec0`에서 직접 검증했다.
checkout은 `/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-infra-mat269`, branch는
`codex/MAT-269-maintenance-deploy`, HEAD는 `a12ab6047f6de3e02698a46cc80fdd70fbc76497`로 불변이다.
인수 diff는 §21의 네 파일뿐이고 제품 `ops` diff는 없다. 구현 설명을 실행 증거로 대신하지 않았다.
이 checkout에는 전용 workflow launcher/state가 없어 별도 state를 만들지 않았다.

- 요청 미설정/정확한 0의 무조회 skip과 요청 1의 실패 분기를 코드·회귀로 확인했다. 누락/공백,
  잘못된 opt-in·Docker 플래그·source/JAR SHA, checkout/file/stage/base/플랫폼 오류,
  복사본 checksum, base drift, entrypoint 및 제공 입력 사용에 관한 기존 회귀를 직접 실행했다.
- 독립 반례 **4건**을 허용 테스트 파일에 추가했다. 빌드 timeout, 이미지 준비 후 임시 config 저장 실패가
  발생해도 정확한 UUID 임시 이미지만 정리하는지 확인했다. 이미지 정리 명령 자체가 timeout인 경우에도
  원본 JAR 검산이 실행되는지, 그때 JAR가 바뀌면 변경 오류로 실패하는지 확인했다.
  합성 파일과 command mock으로 실제 fixture 본체를 실행한 결과이며 실물 Docker 결과와 구분한다.
- HEAD 대비 기존 probe/JVM 함수의 assertion AST 7개/8개가 각각 동일함을 직접 비교했다.
  컨테이너 실행 옵션과 cleanup diff도 읽었으며 제품 protocol 검사와 실제 종료 기준을 완화하지 않았다.

### 실행 전후 승인 입력 검산

아래 값은 총괄의 승인 입력과 직접 비교했다. fixture의 기본값으로 넣지 않았다.

| 입력/증거 | 검산 결과 |
| --- | --- |
| Backend checkout | `/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-backend-mat270` |
| Backend HEAD / 상태 | `b71380eb259b4d4f69d09a2aaf26560ef340f9d4` / 실행 전후 **clean** |
| 승인 JAR SHA256 | `b94ad0442569ef842f09a62a23be9ead0a41c029ee112ba56f8c5923e4c54c93`, 전후 불변 |
| Dockerfile SHA256 | `cad1374cb9958ada5f7624e84321fa73d97ec933f231589496a131132a77f50d`, 전후 불변 |
| test config SHA256 | `7ddbd04ffff65d303b231721afbdf841d9f085a01dacd9b1ed403f18b52a5a61`, 전후 불변 |
| `/private/tmp/mat270-retest-evidence/handoff-sha256.txt` SHA256 | `42d59679ccbc8f7b3ed7b2273ba12e2a01f60fb0bf391a51405bac9e47d76d2a`, 전후 불변 |
| 위 manifest 17개 항목 | 실행 전후 각각 직접 검산, 불일치 **0개** |
| 명시 base | `mate-infra-runtime-base:mat216-validation` |
| base ID / 플랫폼 | `sha256:ce9e65409b1ad62630a5aa0604d52c6f3a4c68a623426f9bf5ef3cbcc9c23e34` / `linux/amd64`, 전후 불변 |
| 실제 임시 Backend 이미지 ID / 플랫폼 | `sha256:20ceccb26f41a3291ef8cf79130557b4cbe6548feaea0b370d95a5e5ca02c4dc` / `linux/amd64` |

fixture 출력의 source clean·세 파일 해시·base/image ID를 직접 확인했고, 실행 중 probe 컨테이너의
이미지 ID/플랫폼도 Docker에서 읽어 대조했다. 제공 base, `postgres:16-alpine`, 일반 CI용 고정
Python/HAProxy/PostgreSQL 이미지의 로컬 존재를 실행 전에 확인했다. 다섯 이미지의 ID는 종료 후에도 동일하다.
자동 다운로드·Gradle 빌드·runtime-base 재빌드 없이 이미 준비된 입력만 사용했다.

### 직접 실행 명령과 결과

모든 pytest는 지정 Infra worktree에서 기존
`/Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest`로 실행했다.
아래에서 `pytest`는 이 절대 경로이며, 공통 환경은 `PYTHONDONTWRITEBYTECODE=1 MATE_PIPELINES_PG_QC=0`이다.
Docker fixture는 기본 CI 검사 종료·정리 확인 후 실물 두 건을 순차 실행했다.

| 조건/명령 | 직접 결과 |
| --- | --- |
| `MATE_DOCKER_TESTS=0 MATE_BACKEND_RUNTIME_TESTS=0 pytest -q -rs --disable-warnings --tb=short tests/test_backend_cutover.py` | **101 passed, 2 skipped, 0.52초**, exit 0 |
| `MATE_DOCKER_TESTS=1 MATE_BACKEND_RUNTIME_TESTS=0 pytest -q -rs --disable-warnings --tb=no --junitxml=/private/tmp/mat269-ci-local-20261014-01a134fc.xml` | **916 passed, 16 skipped, 94 warnings, 47.52초**, exit 0 |
| 아래 명시 입력으로 실제 두 node ID만 선택 | **2 passed / 0 skipped / 0 errors / 0 failures, 146.52초**, exit 0 |
| 기존 Infra `.venv/bin/ruff check __main__.py mate_infra ops tests` | **PASS** |
| 기존 Infra `.venv/bin/ruff format --check __main__.py mate_infra ops tests` | **PASS, 65 files already formatted** |
| `git diff --check` | **PASS** |

실물 실행의 전체 입력과 선택은 다음과 같다.

```sh
PYTHONDONTWRITEBYTECODE=1 MATE_DOCKER_TESTS=1 MATE_BACKEND_RUNTIME_TESTS=1 \
MATE_PIPELINES_PG_QC=0 \
MATE_BACKEND_CHECKOUT=/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-backend-mat270 \
MATE_BACKEND_SOURCE_SHA=b71380eb259b4d4f69d09a2aaf26560ef340f9d4 \
MATE_BACKEND_JAR_SHA256=b94ad0442569ef842f09a62a23be9ead0a41c029ee112ba56f8c5923e4c54c93 \
MATE_BACKEND_RUNTIME_BASE=mate-infra-runtime-base:mat216-validation \
/Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest \
-vv -rP --capture=tee-sys --tb=no \
--junitxml=/private/tmp/mat269-backend-explicit-20261014-01a134fc.xml \
tests/test_backend_cutover.py::test_real_backend_probe_stdin_eof_and_process_deadline \
tests/test_backend_cutover.py::test_real_backend_jvm_init_normal_term_has_no_remaining_process
```

기본 CI 조건의 JUnit에서 `tests.test_docker_integration` **3 PASS**, `tests.test_haproxy_routing`
**9 PASS**, 두 모듈 skip/failure/error **0개**를 확인했다. Backend 실물 두 건은 각각
`Backend artifact integration excluded` 사유로 제외됐고, 나머지 14 SKIP은 기존 PG/Airflow 별도 opt-in이다.
이것은 **기본 CI 조건의 로컬 실행**이며 수정 후 GitHub hosted CI 성공으로 표현하지 않는다.

별도 실물 실행에서는 probe가 newline만으로 종료하지 않고 자체 deadline/고정 timeout 오류/exit 20을
통과했으며, EOF가 있는 invalid-input 경로도 통과했다. 실제 Spring readiness 후 init/TERM 검사는
**exit 143, PID 0, OOM=false**, Error 없음, 동일 ID/image와 프로세스 부재로 통과했다.
JUnit도 정확히 tests=2, skipped=0, errors=0, failures=0이다. 두 증거를 기본 CI 성공에 합산하지 않는다.

### 정리·변경 해시·REVIEW 인계

실행 전, 기본 CI 종료 후, 실물 종료 후 전용 `mate269-*`/`mate-infra-*`/`mate-haproxy-*` 컨테이너와
`mate269-backend-fixture:*` 태그를 읽기 전용 확인했고 모두 **0개**다. 각 테스트가 만든 UUID 자원만
정리했으며 공유 lock/컨테이너/프로세스와 제공 이미지를 삭제하지 않았다.

| 파일 | TEST 후 SHA256 |
| --- | --- |
| `tests/test_backend_cutover.py` — 독립 반례 4건 추가 | `f377a1a03c29cbaaabf6a62dcc4892209118d3ec7e159b835a4218f333928187` |
| `.github/workflows/ci.yml` — 구현 인계 그대로 | `c1df5042252761ce692ac8803a1b90da5a2cca18ae687e12e1dee4e118182003` |
| `docs/backend-deployment.md` — 구현 인계 그대로 | `24b086d26700196a430dba8108bccd05877a7247c91eb0f8f26f755b1dee2fac` |
| 제품 `ops/backend_maintenance.py` — 불변 | `46a4984047eba703fb6a86884d36b51eb66112388c8d82e4aa67ef079bfcb230` |

이번 TEST 편집은 `tests/test_backend_cutover.py`와 이 계획의 상태/§23뿐이다. 인수 이후 제품·CI·배포 문서는
수정하지 않았다. 전체 diff는 승인된 네 파일 안이며 HEAD/branch와 `ops` 불변을 재확인했다.

**판정: 승인된 CI fixture 분리의 독립 TEST PASS. TEST 파일·실행 소유권을 해제하고 REVIEW로 인계한다.**
실행 중인 TEST 명령·fixture는 없다. 새 방식의 실제 JAR 검증은 이번 §23의 증거이며 §18–20의 과거 증거는 보존한다.
후속 독립 REVIEW와 총괄의 PR 갱신·hosted CI 확인은 남아 있다. amd64 Backend 이미지는 arm64 호스트에서
실행했다. 운영 safe/busy 업무 집계, 운영 SSM/DB·설치·전환, native amd64/32-worker 용량과 중단시간을
검증한 결과는 아니다. Gradle·운영·권한/credential·Linear 쓰기·commit/push/PR 작업은 수행하지 않았다.

## 24. CI 로컬 JAR 의존 수정 — 독립 REVIEW PASS, 2026-10-14

### 판정과 검토 범위

**판정: PASS. 이번 네 파일의 후속 변경에서 수정이 필요한 결함을 발견하지 못했다.**
기존 제품 §19의 PASS는 유지하고 §21 승인 계약, §22 구현 인계, §23 독립 TEST와 현재 HEAD diff를
직접 대조했다. checkout은 `/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-infra-mat269`,
branch는 `codex/MAT-269-maintenance-deploy`, HEAD는
`a12ab6047f6de3e02698a46cc80fdd70fbc76497`이다. 제품 `ops` diff는 없다.

- 기본 CI의 전체 pytest, Docker=1, 기존 후속 runtime-base 빌드를 유지한다. Backend 실물=0,
  step 이름과 `-rs` 제외 사유가 실물 2건의 미실행을 공개한다. 새 job·cross-repo 다운로드·권한은 없다.
- 공통 fixture가 Backend 요청을 먼저 판정한다. 미설정/정확한 0만 입력 조회 없이 skip하며,
  요청 1에서 Docker 비활성·필수값 누락·잘못된 입력·환경 오류는 실패한다. sibling checkout이나
  기존 로컬 태그를 찾는 fallback은 없다.
- 명시 checkout root/HEAD, 세 파일의 일반 파일·경로 포함 관계, 승인된 원본/복사 JAR SHA,
  application stage, base/image 플랫폼·base ID·Java entrypoint 검사를 확인했다.
  base 입력은 단일 FROM 값으로 제한하고 명령은 argv로 호출한다. 임시 build context는 JAR와
  application stage뿐이며 config는 빌드 후 복사한다. 실제 승인 Dockerfile의 application stage도 대조했다.
- 기존 build/run 격리, UUID 이름과 해당 자원 정리 경로를 유지한다. 새 fixture의 빌드·config 저장 예외와
  이미지 정리 예외 중 원본 JAR 재검산은 TEST가 추가한 4개 반례를 포함해 직접 확인했다.
  실제 probe/JVM 함수의 assertion AST는 HEAD와 각각 7개/8개가 동일하다. TERM·exit/PID/OOM·
  ID/image·프로세스 부재 판정과 기존 컨테이너 정리를 완화하지 않았다.
- 문서는 기본 CI와 별도 실물 성공, source revision과 JAR 승인 해시를 구분한다.
  SOURCE_SHA만으로 JAR 빌드 출처를 증명한다고 주장하지 않으며 자동 빌드·이미지 준비를 추가하지 않는다.

### 직접 확인한 검증과 증거

독립 TEST 대화 `01a134fc-5c33-7991-b35e-267853c11ec0`의 완료 turn
`01a13956-1fda-76c0-a22a-2e6e9be09e30`에서 명령·exit code·실행 출력과 최종 소유권 해제를 읽었다.
계획의 결과 숫자만 인용하지 않고 보존된 두 JUnit 파일도 직접 파싱했다.

| 구분 | 확인 결과 |
| --- | --- |
| REVIEW 직접 실행: `PYTHONDONTWRITEBYTECODE=1 MATE_DOCKER_TESTS=0 MATE_BACKEND_RUNTIME_TESTS=0 MATE_PIPELINES_PG_QC=0 /Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/pytest -q -rs -p no:cacheprovider --disable-warnings --tb=short tests/test_backend_cutover.py` | **101 passed / 2 skipped, 0.48초**, exit 0; 실물 두 건의 제외 사유 표시 |
| TEST의 기본 CI 조건 실행 출력·JUnit 대조 | **916 passed / 16 skipped**, errors/failures 0; 일반 Docker 3건·HAProxy 9건 PASS, 실물 두 건은 별도 제외 |
| TEST의 명시 입력 실물 실행 출력·JUnit 대조 | **2 passed / 0 skipped / 0 errors / 0 failures**, 146.52초; JVM exit 143/PID 0/OOM=false |
| TEST의 실행 전후 정리·이미지 검사 출력 대조 | 제공 이미지 5개 불변, 관련 UUID 컨테이너·임시 Backend 태그 0 |
| REVIEW read-only 입력 검산 | Backend HEAD `b71380eb259b4d4f69d09a2aaf26560ef340f9d4`·clean, 승인 JAR/Dockerfile/config 해시 일치, manifest 17개 모두 일치 |

JAR SHA256은 `b94ad0442569ef842f09a62a23be9ead0a41c029ee112ba56f8c5923e4c54c93`,
manifest SHA256은 `42d59679ccbc8f7b3ed7b2273ba12e2a01f60fb0bf391a51405bac9e47d76d2a`다.
TEST 출력의 실제 base ID는 `sha256:ce9e65409b1ad62630a5aa0604d52c6f3a4c68a623426f9bf5ef3cbcc9c23e34`,
생성 이미지 ID는 `sha256:20ceccb26f41a3291ef8cf79130557b4cbe6548feaea0b370d95a5e5ca02c4dc`이며
둘 다 linux/amd64다. REVIEW에서 Docker/Gradle을 다시 실행한 결과로 표현하지 않는다.

### 검토 해시·한계·소유권 해제

| 검토 대상 | SHA256 |
| --- | --- |
| `tests/test_backend_cutover.py` | `f377a1a03c29cbaaabf6a62dcc4892209118d3ec7e159b835a4218f333928187` |
| `.github/workflows/ci.yml` | `c1df5042252761ce692ac8803a1b90da5a2cca18ae687e12e1dee4e118182003` |
| `docs/backend-deployment.md` | `24b086d26700196a430dba8108bccd05877a7247c91eb0f8f26f755b1dee2fac` |
| `implementation_plan.md` — §24 추가 전 인수본 | `194d49bbc79578f9d03945f12f44267c75030514ee1f9376d1db938bb08c3854` |
| `ops/backend_maintenance.py` — 불변 | `46a4984047eba703fb6a86884d36b51eb66112388c8d82e4aa67ef079bfcb230` |

이 REVIEW는 계획의 기존 마지막 절 뒤에 §24만 추가한다. 제품·테스트·CI·배포 문서와 기존 계획 내용은
수정하지 않는다. TEST의 Ruff check/format PASS를 실제 출력으로 확인했고, 최종 저장 후
append-only·위 파일 해시·HEAD/branch·diff check를 재확인한다.

수정 후 GitHub hosted CI 성공과 PR16 갱신은 아직 총괄 단계에 남아 있다. 실물 Backend는 arm64 호스트의
amd64 이미지 실행이며 native amd64/32-worker 용량, 운영 SSM/DB·safe/busy 업무 집계·전환 및 중단시간의
검증이 아니다. REVIEW는 운영·권한/credential·설치·Linear 쓰기·commit/push/PR·다른 대화 메시지를 수행하지 않았다.
**REVIEW 파일·실행 소유권을 해제한다.** 실행 중인 REVIEW 명령·fixture는 없으며 총괄이 PR16 갱신과
hosted CI 확인을 이어갈 수 있다.
