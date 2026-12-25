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
수집 코드는 배포가 승인된 이미지에서 꺼내 `/var/lib/mate-pipelines/releases/<릴리스>`(root 소유)에 두고, 컨테이너는
읽기 전용으로만 연결한다. checkout이나 개발 소스 bind mount는 없다. 자세한 구조는
[코드만 바뀐 배포](#코드만-바뀐-배포)에 있다.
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
MAT-237 운영 연결 변경은 아래 업종 sync-run 생성·조회·완료의 세 경로만 추가한다.

모든 경로의 공통 prefix는 `/internal/v1/nara/`다. `{id}`는 양의 십진수이고,
`{operation}`은 `BID_NOTICE_LIST`, `LICENSE_LIMIT`, `PARTICIPATION_REGION`, `BASE_AMOUNT`,
`PURCHASE_ITEM`, `BID_RESULT` 중 하나다. 표의 `a|b`는 나열된 선택지만 뜻하며 임의 하위 경로를 허용하지 않는다.

| 메서드 | prefix 이후 경로 | 목적 |
| --- | --- | --- |
| POST | `source-payloads`, `bid-notice-license-limits/source-payloads/ingest`, `bid-notice-participation-regions/source-payloads`, `bid-notice-base-amounts/source-payloads`, `bid-notice-purchase-items/source-payloads`, `bid-result-source-payloads`, `industry-master/source-payloads/ingest` | 원문 수락 |
| POST | `collection-runs`, `base-amount-recheck-runs`, `bid-result-recheck-runs` | 수집 실행 생성 |
| POST | `industry-master/sync-runs` | 업종 동기화 실행 생성 |
| GET | `industry-master/sync-runs/{id}` | 업종 동기화 실행 조회 |
| POST | `industry-master/sync-runs/{id}/completion` | 업종 동기화 실행 완료 |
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
업종 sync-run의 `{id}`는 `[1-9][0-9]*`만 허용한다. prod에서 위 메서드·경로 조합 외의
변형은 차단하며 test에서는 세 경로 모두 계속 404다. 인증 header를 프록시가 생성하거나 바꾸지 않는다.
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

## 실행 중 task를 자르지 않는 drain 배포

DagRun이 끝나길 기다리지 않는다. 10분짜리 DAG가 5분마다 이어서 도는 운영에서는
"끝나지 않은 DagRun 0개" 순간이 오지 않아 배포가 영원히 거절되었다(2026-12-04, 12회 연속 거절).
DAG를 pause하면 DagRun과 task 기록은 DB에 멈춘 채 남고, unpause하면 멈춘 지점부터 이어진다.
따라서 배포가 기다리는 것은 **지금 실행 중인 task가 끝나는 것**뿐이다. 대기 시간은 DAG 길이가 아니라 task 하나 길이다.

1. root-owned 경로, 파일 권한, 단일 배포 lock, 배포 상태와 현재 컨테이너 신원을 검사한다.
2. 후보 digest를 pull하고 Linux amd64 및 Airflow **정확히 3.2.1**인지 검사한다. Airflow upgrade는 별도 계획을 요구한다.
   같은 버전만 허용하므로 멈춘 DagRun을 schema 변경 없이 그대로 이어갈 수 있다.
3. 기존 metadata DB가 healthy가 아니면 재시작하지 않고 중단한다. 최초 빈 DB만 새로 만든다. gate가 일부만 있어도 거절한다.
   수집 코드를 뺀 이미지의 파일 layer와 실행 설정이 지금 도는 이미지와 같고(라벨은 비교하지 않는다), Compose 파일과
   비밀값으로 계산한 `config --hash`가 떠 있는 컨테이너의 hash와 같고, runtime이 정상이면 서비스를 멈추지 않는다.
   수집 코드까지 같으면 **아무것도 하지 않고 성공으로 끝낸다.** 수집 코드만 다르면 아래
   [코드만 바뀐 배포](#코드만-바뀐-배포)로 끝낸다. 문서·CI만 바뀐 commit은 코드까지 같은 경우다. 이때 `deployment.json`과 떠 있는 이미지는 이전 digest 그대로이므로
   운영 이미지의 revision 라벨은 main HEAD가 아니라 "실행 내용이 마지막으로 바뀐 commit"일 수 있다.
   마지막으로 배포한 digest(`deployment.json`의 `code_image`)를 다시 배포하면 재기동 요청으로 보고 항상 아래 절차를 모두 실행한다.
   코드만 바뀐 배포 뒤에는 `image`(떠 있는 컨테이너의 digest)가 이와 다르다. `image`를 배포하면 재기동이 아니라 **코드가 그 버전으로 되돌아간다.**
   그 밖의 변경이면 새 코드를 릴리스 폴더로 꺼내 읽히는지 먼저 검사한다. 이어서 수집이 도는 동안 새 이미지로 `db check-migrations`를 실행한다. schema가 이미 맞으면 9번의 backup을
   **여기서 미리 끝낸다.** Airflow가 "적용하지 않은 migration이 있다"고 답했을 때만 schema가 다른 것으로 본다.
   접속 오류·시간 초과처럼 답을 얻지 못했거나 확인용 컨테이너가 남거나 backup이 실패하면 멈춘 것 없이 거절한다.
4. admission이 열려 있으면 켜진 DAG id를 검증해 `deployment.json`에 `phase=draining`, `paused_dags`로 **먼저 기록**하고
   그 DAG만 pause한다. 이후 끊기면 non-ready 기록이 다음 배포를 막고, 다시 켤 DAG 목록이 남는다.
5. 켜진 DAG가 0개이고 실행 중 task가 0개가 될 때까지 최대 600초 기다린다. 멈춰 있어도 되는 task 상태는
   terminal, NULL, `scheduled`, `up_for_retry`, `up_for_reschedule`뿐이다. `queued`, `running`, `restarting`,
   `deferred`와 알 수 없는 상태는 실행 중으로 본다. 끝나지 않은 DagRun은 남아 있어도 된다.
6. scheduler와 같은 순서로 `dag`에 SHARE lock, `dag_run`/`task_instance`에 짧은 ACCESS EXCLUSIVE lock을 잡고
   같은 drain 검사를 한 트랜잭션 안에서 다시 한 뒤 두 테이블 INSERT/UPDATE/DELETE admission trigger를 설치한다.
   재시도는 "실행 중 task가 남음"과 "설치 트랜잭션이 rollback되어 gate가 열린 채임"일 때만 한다.
   gate가 닫혔거나 알 수 없는 상태에서 난 오류, SQL 불일치는 기다리지 않고 바로 7번 복구로 간다.
   trigger 설치부는 검토한 `close_admission.sql` 그대로이고 재검사 조건만 바꾼다. 원본 SQL이 바뀌면 배포를 거절한다.
   API/manual trigger, scheduler 생성, CLI task clear도 metadata 쓰기 경계에서 거절된다. 3초 lock timeout은 fail-closed다.
   이는 승인된 코드/운영자가 gate를 임의 해제하지 않는다는 신뢰 경계이며 악의적인 DB owner 방어 도구는 아니다.
7. 600초 안에 drain되지 않으면 원래 admission을 먼저 복원하고 pause한 DAG만 다시 켠 뒤, 이전 기록으로 되돌리고
   `Deployment deferred`로 거절한다. 서비스 종료·migration은 하지 않는다. 3번에서 미리 만든 backup 파일은 남는다.
8. 실행 중 task가 없는 API/processor/scheduler에 TERM만 보내고 종료를 확인한다. 제한 시간 90초 후에도 남아 있으면
   Docker stop/SIGKILL/강제 recreate를 실행하지 않는다.
9. 3번에서 schema가 맞지 않았을 때만 실행한다. 복구 지점이 migration 직전이 되도록 서비스를 멈춘
   지금 root 전용 backup을 만들고 pg_restore 목록 검증 후 명시적 `airflow db migrate` exit code와
   `db check-migrations`를 확인한다. 공식 `_AIRFLOW_DB_MIGRATE` 자동 경로는 사용하지 않는다.
10. gate를 재확인하고 `nara_api` pool이 4슬롯이 아니면 설정한 뒤, `releases/current`를 새 릴리스로 바꾸고 모든 새 서비스를 기동한다.
    모든 DAG가 paused이므로 닫힌 gate 아래 due DAG가 scheduler를 종료시키는 문제가 생기지 않는다.
11. 새 릴리스의 모든 DAG를 서비스를 켠 뒤 새로 읽고 빠진 DAG는 꺼졌는지(최대 240초)와 이미지 일치, API 응답의 metadata/scheduler/processor heartbeat, import 오류 0, DAG 등록과 pool을 확인한다.
    기존에 열려 있었던 admission만 복원하고, **gate를 연 뒤에** 배포가 pause한 DAG만 다시 켠다.
    gate를 여는 순간 scheduler의 조회와 교착되면 트랜잭션이 rollback된다. gate가 닫힌 채일 때만 최대 5번 시도한다.
    운영자가 원래 pause해 둔 DAG는 건드리지 않는다. 멈췄던 DagRun은 이 시점부터 이어서 실행된다.

거절·실패 사유는 이 도구가 고정 문구로 만든 `RuntimeError`만 출력한다(`Reason: ...`).
그 밖의 예외는 `Details suppressed.`로 숨긴다. 고정 문구가 아닌 메시지는 테스트가 막는다.

첫 설치는 모든 DAG가 paused이고 admission도 **닫힌 상태를 유지**한다. root 도구에서 DAG를 unpause하거나
실제 수집을 시작하지 않는다. 따라서 초기 runtime readiness 성공은 자동 수집 허가가 아니다.

### 코드만 바뀐 배포

`dags/`나 `components/`만 바뀌면 scheduler와 API를 재시작하지 않는다. 수집은 배포 중에도 계속된다.
`mate-pipelines` 이미지는 수집 코드를 항상 **마지막 layer 하나**에 두므로, 그 layer만 다르면 코드만 바뀐 것이다.
CI build cache가 사라지면 다른 layer도 달라져 위의 drain 배포로 처리된다. 멈추는 시간이 생길 뿐 결과는 같다.

1. 이미지의 `dags`와 `components`를 `releases/<layer ID 앞 12자>`로 꺼낸다. 다 꺼낸 폴더만 이 이름을 갖는다.
2. 새 이미지의 일회성 컨테이너에서 그 폴더를 읽어 본다. import 오류가 있거나 DAG가 10개보다 적으면
   `New DAG code does not load`로 거절한다. 이때까지 바뀐 것은 없다.
3. `deployment.json`에 `phase=code-switching`을 기록하고 DAG 파일을 읽는 processor만 TERM으로 끈다.
4. `releases/current` 링크를 새 릴리스로 바꾸고 processor를 다시 켠다. 멈춘 채 바꿔야 옛 파일을 읽던 결과가
   새 릴리스로 기록되지 않는다.
5. 2번에서 읽은 DAG가 새로 추가된 것까지 **모두, processor를 다시 켠 뒤에** 새 릴리스로 읽히고, 빠진 DAG는 꺼지고, runtime이 정상이면 끝낸다. 240초 안에 되지 않으면 이전 릴리스로 되돌리고 거절한다.

알아둘 점:

- **고친 코드는 새로 시작하는 DagRun부터 적용된다.** Airflow가 DagRun마다 시작할 때의 릴리스를 기록하므로,
  도는 중이던 DagRun은 남은 task와 재시도까지 처음 릴리스로 끝난다. 몇 시간짜리 DagRun도 같다.
  급히 고친 코드를 바로 적용해야 하면 그 DagRun을 끝내고 새로 시작해야 한다.
- 이 방식을 처음 적용하기 전에 시작한 DagRun은 릴리스 기록이 없어 끝날 때까지 `current`를 따라간다. 기존 배포와 같은 동작이다.
- 릴리스 폴더는 지우지 않는다. 도는 DagRun과 재시도가 옛 폴더를 쓰며, 폴더 하나는 약 1MB다.
- Airflow의 자동 정리(`stale_bundle_cleanup_interval`)는 0으로 끈다. 켜면 이 폴더 구조에서 scheduler가 종료된다.
- `deployment.json`의 `image`는 떠 있는 컨테이너의 이미지, `code_image`는 마지막으로 코드를 배포한 이미지다.
  코드만 바뀐 배포 뒤에는 둘이 다르다. 지금 도는 수집 코드는 `release`와 `code_image`로 확인한다.
- 코드를 되돌릴 때는 이전 코드의 digest를 배포한다. 서비스를 멈추지 않는다.

## 장애·복구 경계

`/var/lib/mate-pipelines/deployment.json`은 root 0600이며 phase/image/이전 image/코드 image/릴리스/DAG 목록/backup 경로와 SHA256만 기록한다.
진행 중 기록이 남아 있으면 다음 자동 배포는 거절한다. 파일을 삭제해 검사를 우회하지 않는다.

- drain 제한 시간 초과/lock 경쟁: admission과 pause를 원래대로 되돌리고 기존 run을 이어서 실행한다.
  재시도 시점은 운영자가 정한다.
- `phase=draining` 또는 migration 전후 실패 기록에 `paused_dags`가 남아 있으면, 그 DAG는 배포가 pause한 것이다.
  gate가 열린 것을 확인한 뒤에만 그 목록을 unpause한다. 닫힌 gate 아래에서 unpause하지 않는다.
- migration 이전 실패: 기존 container ID가 그대로이고 기존 runtime readiness를 다시 증명한 때만 기존 admission을 복원한다.
  복원 검증 실패 시 새 이미지로 바꾸거나 task를 강제 종료하지 않는다.
- `phase=runtime-starting`: migration 없이 컨테이너 교체를 시작한 뒤 실패했다. schema는 바뀌지 않았고 gate는 닫혀 있다.
  자동 rollback은 하지 않는다. 실제 컨테이너·gate를 확인하고 `paused_dags`를 위 규칙대로 되돌린다.
- `phase=code-switching`: 코드만 바꾸다 실패했고 이전 릴리스로 되돌리는 것도 확인하지 못했다. scheduler는 계속 돌고
  이미 시작한 DagRun은 영향이 없다. 그동안 다음 배포는 거절된다.
  어느 쪽이든 끝내려면 아래 **완료 조건**이 모두 맞아야 한다. 하나라도 다르면 `ready`로 바꾸지 않는다.
  - 기준 목록의 DAG가 **하나도 빠짐없이** 기준 릴리스의 `bundle_version`으로 등록됐고, `last_parsed_time`이 processor 시작 이후다.
  - 목록에 없는 DAG 중 `is_stale=false`인 것이 없다. import 오류가 0이고 API·scheduler·processor가 정상이다.

  새 릴리스 유지: `releases/current`가 기록의 `release`이고, 기록의 `dags`를 기준으로 완료 조건이 맞으면 링크를 바꾸지 않는다.
  기록의 `phase`를 `ready`로 고치고 `restore`를 지운다.

  되돌리기: **processor를 TERM으로 끄고 종료 확인 → 링크를 `previous_release`로 변경 → processor 시작 → `restore.dags`와
  `restore.release`를 기준으로 완료 조건 확인** 순서를 지킨다. 켜 둔 채 링크를 바꾸면 새 코드를 읽은 결과가 이전 릴리스로
  기록될 수 있다. 확인이 끝나면 `deployment.json` 전체를 `restore` 내용으로 바꾼다. 두 경우 모두 파일은 root 0600을 유지한다.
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

### Backend → Airflow 전용 계정 준비 (MAT-253)

이 절차의 코드 완료는 VM 설치·계정 생성·SSM 게시·Backend 배포 완료를 뜻하지 않는다.
각 운영 단계는 별도 적용 승인 후 수행한다. 신규 Backend(MAT-252)가 자동 배포되는 경우
**실제 계정과 세 SSM 설정 준비를 Backend main 병합보다 먼저 완료**해야 한다.
Airflow의 JWT 서명 키는 Backend에 전달하지 않는다.

계정은 `mate-backend-dispatch`, 단일 전용 역할은 `MateBackendDispatcher`다.
FAB 계정 속성은 first name `Mate`, last name `Backend Dispatcher`, 이메일
`mate-backend-dispatch@localhost.invalid`, active 상태로 고정한다. 이메일은 알림 수신 주소가 아니다.
Admin/User/Op/Viewer 및 글로벌 `DAGs`/`DAG Runs` 권한을 함께 부여하지 않는다.

| DAG | 정확한 resource/action |
| --- | --- |
| `mate-base-amount-manual` | `DAG:<id>` / `can_edit`, `DAG Run:<id>` / `can_create` |
| `nara_bid_notice_purchase_item_manual` | `DAG:<id>` / `can_edit`, `DAG Run:<id>` / `can_create` |
| `nara_bid_backfill_sync` | `DAG:<id>` / `can_read`, `can_edit`; `DAG Run:<id>` / `can_read`, `can_create` |

이 8개 권한은 FAB 3.6.1의 DagRun POST/범위 GET 검사에 필요하다.
`DAG can_edit`는 **동일 DAG의 pause/unpause도 허용**하며 범위 DAG의 읽기 권한은 해당 DAG/run
읽기·목록에도 적용된다. 특정 두 API 경로만 허용하는 역할이라고 해석하지 않는다.
역할 준비 도구는 pause/unpause, DagRun 생성, admission 개방을 실행하지 않는다.
실제 수집 활성화에는 별도 운영 승인이 필요하다.

#### 검토본 설치와 실행

1. 운영자는 승인된 commit의 두 파일 `ops/prepare_backend_airflow_auth.py`,
   `ops/airflow_runtime/backend_auth.py`를 별도 root 소유 snapshot에서 검토하고 checksum을 기록한다.
   고정 목적지 `/opt/mate/ops/prepare_backend_airflow_auth.py`(root:root, 0755),
   `/opt/mate/ops/airflow_runtime/backend_auth.py`(root:root, 0644)에 설치한다.
   기존 파일이 다르면 별도 업그레이드 검토 없이 덮어쓰지 않는다.
   모든 조상은 root 소유이며 group/other 쓰기·symlink를 금지한다.
   runner sudoers나 Docker 권한은 추가하지 않고 기존 installer/entrypoint도 변경하지 않는다.
2. root의 보호된 입력 경로에서 비밀번호 하나를 준비한다. 32~1024바이트의 출력 가능한 ASCII이며
   공백도 비밀번호 일부로 보존한다. 마지막 LF 하나만 입력 프레이밍으로 허용한다.
   argv, 환경변수, shell history, 로그, 티켓에 값을 넣지 않는다.
   아래 명령의 FD 3은 승인된 비밀 저장소가 **미리 제공한 입력 스트림**을 뜻한다.
   일반 terminal 입력과 비밀번호 인자는 받지 않는다. 체크/적용마다 같은 값을 새 스트림으로 제공한다.

   ```bash
   /usr/bin/python3 -I /opt/mate/ops/prepare_backend_airflow_auth.py --check <&3
   /usr/bin/python3 -I /opt/mate/ops/prepare_backend_airflow_auth.py --apply <&3
   ```

3. 도구는 `/var/lib/mate-pipelines/deployment.lock`을 nonblocking으로 획득한다.
   점유 중이면 현재 배포가 끝난 후 다시 시도하며 lock inode/프로세스를 제거하지 않는다.
   `deployment.json`의 `phase=ready`, `admission_closed=true`와 네 고정 Compose 컨테이너,
   승인 repository digest 및 실제 Linux amd64 image ID를 확인한다.
   API 컨테이너의 고정 Python으로 검토된 관리 코드만 실행하며 경로·명령·이미지 인자는 받지 않는다.
   Docker 환경/secret을 조회하지 않으며 자식 stdout/stderr도 그대로 출력하지 않는다.
4. 실제 패키지 버전이 Airflow 3.2.1/FAB 3.6.1인지, 필수 DAG가 존재하고 모든 DAG가 paused인지,
   metadata가 idle이고 admission trigger 두 개가 closed인지 확인한다.
   FAB schema 생성/전역 역할 동기화는 비활성화한다. `--check`(인자 생략도 동일)는
   계정을 생성하지 않고 기존 해시를 비교한다. `--apply`만 없는 역할/계정을 생성한다.
   기존 사용자의 추가 역할·속성·암호 불일치, 역할의 누락/추가 권한, 다른 사용자가 공유하는 역할은 거절한다.

고정 결과 `missing`/`refused`는 종료 코드 1, `created`/`verified`는 0이다.
`verified`는 계정·권한·저장된 비밀번호 일치이며 실제 HTTP 토큰 발급 증거와는 구분한다.
비밀번호 재설정이나 기존 역할의 자동 수정 옵션은 없다.

#### 실패 경계와 SSM 게시 순서

`backend-auth.json`에는 image/container ID, operation ID, 비밀 없는 단계와 원래의
`deployment.json` 전체(`deployment_before`, backup/admission 정보 포함)를 보존한다.
자식 실행 전에 이 복구 기록을 먼저 fsync하고, `deployment.json`에도 동일 operation ID와
`phase=backend-auth-preparing`을 원자적으로 기록·fsync한다. 이는 배포와의 동시 실행을 막는
상태이며 서비스나 실제 admission을 변경하지 않는다. 기존 배포 도구는 `ready` 외 phase를
컨테이너 조회/pull 전에 거절하므로, host가 종료되어 flock이 풀려도 새 배포는 시작할 수 없다.

attached `docker exec`가 자식 종료와 함께 정상 반환하고, 허용된 결과와 원래 컨테이너 ID,
이미지 및 준비 중 배포 기록의 전체 일치를 확인한 경우에만 완료 checkpoint 후 원래 배포 기록을
마지막으로 복원한다. `created`/`verified` 외에 변경 없이 끝난 `missing`/`refused`도 이 경로를
따르므로 기본 `--check`의 계정 누락 후 `--apply`가 가능하다. 이 경우에도 계정 준비가 실패한
상태를 성공으로 보고하지는 않는다. `incomplete`, timeout, 비정상 종료, 잘못된 응답,
checkpoint 실패 또는 배포 기록/컨테이너 변경에는 자동 복원하지 않는다.

`started`는 자식 실행 결과가 불명확한 상태이고 `incomplete`는 FAB의 단계별 commit 중 실패했을
가능성이 있는 상태다. Docker client timeout은 컨테이너 안의 관리 프로세스 종료를 보장하지 않는다.
auth checkpoint가 `complete`여도 원래 배포 기록 복원 전에 host가 종료될 수 있으므로 두 파일을
함께 확인한다. 자식 실행 전 기록된 non-ready phase는 auth 재실행과 배포를 계속 차단한다.
첫 auth journal 기록과 배포 phase 기록 사이에 중단되었다면 자식은 아직 시작하지 않은 상태이며,
auth 재실행은 차단하지만 원래 ready 배포 상태는 보존된다.

수동 복구는 root 운영자가 **동일 deployment lock을 획득한 상태에서** 수행한다. 원문 로그·환경·비밀을
출력하지 않고 정확한 관리 프로세스의 종료와 계정/권한, 원래 컨테이너/이미지, paused/idle/closed를
확인한다. 현재 배포 기록이 복구 기록의 원본에 해당 operation의 준비 phase/ID만 추가한 상태인지
대조한다. 다르면 오래된 기록으로 덮어쓰지 않는다. 검증 증거와 두 checkpoint를 별도 보존한 후에만
`deployment_before` 전체를 원자적으로 복원하고 auth checkpoint를 보관·정리하여 새 입력 스트림으로
`--check`한다. 단순히 `phase=ready`를 설정하거나 lock을 삭제하는 방식으로 복구하지 않는다.
부분 역할이나 다른 계정 상태는 명시적인 복구 계획으로 해결한다. 도구로 덮어쓰기·재설정하지 않는다.

운영 적용 순서는 **계정 준비 → HTTP 인증/권한 확인 → SSM 게시 → Backend 배포**다.
인증 확인은 승인된 로컬 클라이언트에서 `/auth/token`의 201 응답과 실제 권한 판정/허용된 읽기만
검증하고 password/JWT/응답 본문은 출력·보관하지 않는다. admission closed 상태에서 DagRun 생성
성공이나 실제 수집 성공을 주장하지 않는다. 실패한 단계 이후의 SSM 게시/Backend 배포는 진행하지 않는다.

기존 generic Backend SSM 모델을 그대로 사용한다.

| `/mate/prod/backend/` 아래 이름 | 저장 형식·입력 |
| --- | --- |
| `mate.api.airflow.base-url` | String, `backend:plainParameters`; 현재 로컬 전달 구성 `http://127.0.0.1:18082` |
| `mate.api.airflow.username` | String, `backend:plainParameters`; 준비된 전용 계정 |
| `mate.api.airflow.password` | SecureString; `backend:secretParameterVersions`의 양의 정수 변경 번호와 동명의 Pulumi secret |

비밀번호는 계정 준비에 사용한 동일 값을 승인된 보호 입력으로 Pulumi secret에 넣는다.
기존 컴포넌트의 `value_wo`/`value_wo_version`을 사용하고 일반 `value`로 바꾸지 않는다.
값을 확인하려고 SSM 복호화 조회를 화면/로그로 출력하지 않는다. 계획에서 이 세 설정의 변경만
검토하고 별도 운영 승인을 거쳐 게시한다. 이 도구는 AWS/Pulumi를 실행하지 않는다.
SSM 게시에 실패해도 새 FAB 계정은 자동 삭제되지 않으며, SSM 준비 완료로 보고하지 않는다.

비밀번호 교체는 별도 승인된 유지보수 절차다. 현재 계정·역할 확인, 새 비밀 준비,
명시적 FAB 암호 교체, 인증 확인, SSM secret과 변경 번호 갱신, Backend 재배포/재시작을 조율한다.
Spring은 기동 시 SSM을 읽으므로 hot reload를 가정하지 않는다. 이 도구의 `--apply` 재실행은
암호 교체 수단이 아니다. 발급된 JWT의 즉시 폐기를 암호 변경만으로 보장하지 않는다.
코드 revert도 이미 준비한 FAB/SSM 상태를 되돌리지 않는다. 기존 고정-token Backend 이미지로
돌아가는 것을 정상 운영 rollback으로 약속하지 않고, 동일 인증 계약의 수정 이미지로 복구한다.

FAB 계약 근거:
[3.6.1 DAG 권한 검사](https://github.com/apache/airflow/blob/providers-fab/3.6.1/providers/fab/src/airflow/providers/fab/auth_manager/fab_auth_manager.py),
[3.6.1 security manager](https://github.com/apache/airflow/blob/providers-fab/3.6.1/providers/fab/src/airflow/providers/fab/auth_manager/security_manager/override.py),
[3.2.1 DagRun API 의존 권한](https://github.com/apache/airflow/blob/3.2.1/airflow-core/src/airflow/api_fastapi/core_api/routes/public/dag_run.py).

MAT-253 focused 검증:

```bash
.venv/bin/pytest -q tests/test_backend_airflow_auth.py tests/test_backend_parameters.py
MATE_PIPELINES_PG_QC=1 .venv/bin/pytest -q tests/test_backend_airflow_auth.py -k real_airflow
```

두 번째 명령은 아래와 동일한 로컬 캐시 이미지를 UUID별 임시 컨테이너와 `network=none`
PostgreSQL namespace에서 사용한다. 업무 DB·기존 컨테이너·host volume을 사용하지 않는다.
이 검증은 실제 FAB 역할의 8개 권한 각각의 필요성, 지정 DAG 밖 거절, 같은 DAG의 pause/unpause
권한 부수효과, 재실행/암호 불일치/역할 drift 거절 및 paused·admission closed 보존을 확인한다.
Mac Linux arm64 fixture의 성공과 실제 VM Linux amd64 배포·운영 연결 검증은 별개다.

### 기존 배포 검증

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

## Backend maintenance와의 상호 배제 (MAT-269 작업본)

Pipelines 자체 배포는 위 drain 방식이다. Backend maintenance는 실행 중 task가 아니라 **DagRun이 끝나기를** 기다린다.
검증 이미지 준비 뒤 최대 1200초 동안 실행이 끝난 DAG부터 pause하고, 끝나면 그 DAG만 다시 켠다
([Backend 문서](backend-deployment.md#maintenance-자동화-작업본-mat-269-운영-미승인)). metadata의 기존 full
gate SQL은 그대로 사용한다. Backend의 read-only probe 실행 전부터 `deployment.json`을
동일 operation의 `backend-maintenance` non-ready fence로 기록하므로 Pipelines 배포와
Backend auth 준비는 기존 non-ready 검사로 거절한다. 정상 완료/명확한 busy 보류에서만
원본 전체 기록(backup/admission 포함)을 복원한다. lock 파일이나 journal 삭제는 복구 절차가 아니다.

보완 전 full gate 아래 due DAG가 scheduler exit 1을 일으킨 실패는 계획서 §11과 음성 회귀에
보존한다. 사용자 승인 후 Backend maintenance는 원자 gate 성공 다음에 scheduler 하나의
restart를 끄고 TERM→exit 0을 확인한다. 소유한 정상 종료 receipt가 없으면 HTTP/old Backend를
바꾸지 않는다. 정지 동안 API/processor/metadata와 closed+idle gate를 계속 확인한다.

새 Backend 확인 후 소유 gate 해제→동일 scheduler ID 기동→새 StartedAt 이후 DB heartbeat
생성·진전→전체 readiness→원래 restart 정책 복원 순서다. 원래 closed+모두 paused는 gate를
닫힌 채로 보존하며 DAG pause를 바꾸지 않는다. gate가 열리면 새 실행이 들어올 수 있으므로 이후
실패에 자동 재차단/rollback을 하지 않는다. shipping 이미지의 실제 init/spawn/정상 TERM·같은 ID 복원,
fresh heartbeat, tmpfs 소실 뒤 복원과 원래 closed 상태 보존을 격리 fixture에서 확인했다.
amd64 이미지를 arm64 호스트에서 실행했으며 정상 작업 fixture의 parallelism은 2다. 기본 32-worker 실행은
로컬 자원 경합으로 준비 단계에서 실패했으므로 운영 용량까지 검증했다고 보지 않는다.
상세 실패·성공 결과는 계획서 §13 및 §18–20에 보존한다. 독립 TEST·REVIEW는 통과했으며,
최초 운영 설치·epoch 채택·운영 전환은 별도 승인과 확인이 필요하다.
