# MAT-253 — Backend 전용 Airflow 인증 준비

- 실행 계약: [Linear MAT-253](https://linear.app/mate-pjt/issue/MAT-253), 2026-10-06 확인.
- 작업: `codex/MAT-253-backend-airflow-auth`, base `6865ba8`.
- 승인: 전용 계정·최소 DAG 권한·SSM 준비 설계를 설명받은 사용자의 “그렇게 수정해”, “승인할테니 쭉 진행해줘”를 인계받았다. 이 계획의 코드·격리 검증은 연속 수행한다.
- 상태: 독립 리뷰에서 발견한 timeout 이후 배포 경합 보완과 구현자 focused 재검증 완료.
  영구 회귀 테스트 보강과 독립 test/review 재판정은 해당 작업 대화가 담당한다.
  실제 VM 설치/계정·SSM 변경/서비스 재시작/Pulumi apply는 수행하지 않았다.

## 이슈 계약

goal: 검토된 root 관리 도구와 준비 절차로 Backend 전용 FAB 계정, 지정 DAG 역할,
기존 SSM 모델의 설정을 재현 가능하게 준비한다.

done_when: Airflow 3.2.1/FAB 3.6.1 실제 패키지의 허용·거절을 격리 metadata DB에서 검증한다.
재실행은 정확히 일치하는 역할/사용자/비밀번호를 보존하고 불일치를 거절한다.
비밀번호는 stdin만 사용하며 자식 출력/예외를 노출하지 않는다.
SSM String/SecureString와 write-only 계약을 합성 값으로 검증하고 코드 완료와 운영 적용을 구분한다.

non_goals: generic SSM 재설계, IAM/runner 권한 확대, entrypoint/DAG 수정, 자동 관리자 생성,
공개 endpoint, JWT 수명/서명 키 공유, 반대 방향 Bearer 변경, tmpfs 복구 두 파일 변경,
업무 DB, Pulumi apply, admission 개방·unpause·실수집.

allowed_files:

- `implementation_plan.md`
- `ops/prepare_backend_airflow_auth.py`
- `ops/airflow_runtime/backend_auth.py`
- `tests/test_backend_airflow_auth.py`
- `tests/test_backend_parameters.py` — 합성 Airflow 설정 검증만
- `docs/pipelines-deployment.md` — 계정·권한·설정 준비/검증·교체 절차만

dependency: 기존 Airflow runtime/metadata 준비. Backend MAT-252와 독립 코드 검증 가능.
새 Backend의 운영 배포 전 실제 계정·SSM 준비가 필요하다. tmpfs 복구는 별도 변경이다.

## 구현 순서와 위험 검사

1. 고정 패키지와 공식 소스에서 FAB 생성/인증/권한 API를 확인한다.
2. root 소유 고정 스크립트, Docker socket·컨테이너·digest, 기존 deployment lock/state를
   검증하는 관리 도구를 작성한다. `--apply`만 새 계정을 생성하며 기본은 읽기 전용 검증이다.
   paused/admission closed를 검사·보존하고 임의 명령/대상 옵션과 암묵적 교체를 제공하지 않는다.
3. FAB 관리 코드에서 전용 역할의 정확한 8개 permission, 단일 사용자 역할, 계정 속성,
   비밀번호 해시 일치를 확인한다. 불일치·부분 실패는 안전한 단계 결과만 남기고 자동 복구하지 않는다.
4. 합성 SSM 테스트 및 운영 준비/실패/교체 절차를 작성한다.
5. focused 단위 검증과 network-none UUID fixture의 실제 Airflow 권한 검증을 수행한다.

risk_checks: Admin/User/Op/Viewer나 글로벌 DAG 권한 유입, 다른 DAG 접근, 기존 역할 덮어쓰기,
stdin 외 secret 전달, 자식 출력/SDK 예외 노출, 임의 container/image/script 실행,
부분 실패와 SSM 불일치, 배포 경합과 gate 변화. DAG Run POST에 필요한 `can_edit`는
동일 DAG pause/unpause도 허용함을 실제 FAB 판정으로 확인하고 문서에 명시한다.

## 검증

이 worktree에는 `.venv`가 없어 기존 `mate-infra/.venv`의 Python 3.14.7,
pytest 9.1.1, ruff 0.16.6을 읽기 전용으로 사용한다. 추가 설치는 하지 않는다.
아래 `.venv/bin/`는 `/Users/sanghoon/Desktop/shoon/project/mate/mate-infra/.venv/bin/`로 실행한다.

```bash
.venv/bin/pytest -q tests/test_backend_airflow_auth.py tests/test_backend_parameters.py
.venv/bin/ruff check ops/prepare_backend_airflow_auth.py ops/airflow_runtime/backend_auth.py tests/test_backend_airflow_auth.py tests/test_backend_parameters.py
.venv/bin/ruff format --check ops/prepare_backend_airflow_auth.py ops/airflow_runtime/backend_auth.py tests/test_backend_airflow_auth.py tests/test_backend_parameters.py
MATE_PIPELINES_PG_QC=1 .venv/bin/pytest -q tests/test_backend_airflow_auth.py -k real_airflow
.venv/bin/pytest -q
git diff --check
```

격리 fixture는 기존 로컬 이미지 ID를 고정하고 새 UUID 컨테이너·tmpfs metadata만 사용한다.
기존 컨테이너/DB/사용자 프로세스를 종료하지 않는다. Mac Linux arm64 결과와 운영 amd64 검증을 구분한다.
독립 test/review, 총괄 inspect·commit·push·PR 및 운영 적용은 이 구현 대화의 완료와 별도다.

## 구현 결과와 검증 증거

- 관리 도구: 고정 root 설치 경로, Docker socket/Compose 신원/배포 digest·실제 image ID,
  Linux amd64, 코드 경로를 덮는 mount 거절, shared deployment lock, incomplete checkpoint를 검사한다.
  비밀번호는 stdin이며 자식 출력/예외는 고정 상태로 치환한다. SSM 호출은 없다.
- FAB: 자동 schema/전역 role sync 없이 전용 계정과 8개 permission만 준비한다.
  역할 생성은 FAB ORM의 unique 제약 아래 insert하여 concurrent upsert를 피한다.
  기존 계정의 암호·속성·단일 역할과 정확한 role permission이 다르면 거절한다.
- focused pytest: **34 passed, 1 skipped** (실제 이미지 검증 opt-in은 별도 실행).
- 실제 이미지 pytest: **1 passed, 27 deselected**, 74.02초. 로컬 Linux arm64,
  runtime image `sha256:74c4f69435a327f091695da1ef5586571a5a7565b42110cc7b495318c31d5474`.
  Airflow 3.2.1/FAB 3.6.1, 실제 FAB token route의 201/401, 8개 권한 각각 제거 시 필요한
  요청 거절, 지정 DAG 밖/설정·연결·변수 접근 거절, 동일 DAG pause/unpause 허용을 확인했다.
  재실행·암호/사용자/역할 drift 거절과 paused 유지, DagRun 0, closed trigger 2개를 확인했다.
  새 UUID network-none namespace와 tmpfs metadata DB만 사용하고 fixture 컨테이너만 정리했다.
- 전체 pytest: **631 passed, 14 skipped**, 6.47초. 기존 provider deprecation warning 94개.
- ruff check/format 및 `git diff --check`: 통과.
- SSM: 합성 config에서 String 2개, versioned write-only SecureString 1개와 secret 표지를 검증했다.
- 남은 운영 증거: 실제 VM의 root 설치/실행, amd64, 운영 HTTP 연결, 실제 계정·SSM 게시,
  새 Backend 기동. 이번 구현에서 commit/push/PR·운영 변경을 하지 않았다.

고정 공식 소스와 실제 이미지 근거는 `docs/pipelines-deployment.md`의 MAT-253 절차에 링크했다.

## 독립 리뷰 후 timeout 경합 보완

- 재현: Docker CLI timeout/host 종료 뒤 flock은 풀리지만 container exec가 남을 수 있다.
  auth journal만으로는 기존 `Deployment.run()`의 `phase=ready` 검사 뒤 pull 진입을 막지 못했다.
- 수정 범위: `ops/prepare_backend_airflow_auth.py`, 이 계획과 준비 문서만 수정한다.
  `ops/deploy_pipelines.py`는 수정하지 않는다. 테스트 파일은 별도 test 대화의 편집을 보존한다.
- 계약 검산: 기존 배포는 `deployment.json`의 non-ready phase를 컨테이너 조회·pull·backup·migration
  이전에 거절한다. auth 도구가 같은 lock 아래 복구용 원본 전체를 journal에 보존하고,
  자식 실행 전에 `backend-auth-preparing` phase/operation ID를 배포 기록에도 fsync한다.
- 정상 종료: attached exec의 종료 코드 0, 알려진 완료 결과, 원래 컨테이너 ID/이미지,
  준비 checkpoint 전체 일치를 확인한다. auth 완료 기록 후 원래 배포 기록 전체를 마지막에 복원한다.
  변경 없이 끝난 `missing`/`refused`도 완료 결과이며 `incomplete`는 복원하지 않는다.
- 실패: timeout/host 종료/불명확한 출력/완료 기록 실패/배포 상태 변경에는 non-ready를 보존한다.
  finally에서 ready로 돌리지 않는다. 실제 admission/paused/서비스는 변경하지 않는다.
- 필요한 독립 회귀: 자식이 살아 있는 host timeout/종료 뒤 lock 재획득이 가능해도 기존
  `Deployment.run()`이 containers/pull 전에 거절할 것. 정상 완료의 원본 전체 복원,
  malformed/nonzero/incomplete, write 실패, checkpoint 변경 거절도 확인할 것.
- 구현자 재현: 임시 디렉터리와 합성 Docker 응답만 사용한 10개 시나리오 통과.
  timeout/host 강제 종료 후 별도 fixture 프로세스가 살아 있고 lock을 재획득할 수 있어도,
  수정하지 않은 `Deployment.run()`이 containers/pull 전 거절함을 확인했다.
  malformed/nonzero/incomplete, checkpoint drift, 완료 journal 쓰기 실패는 non-ready를 유지했다.
  verified/missing/refused는 backup/admission을 포함한 원본 전체를 복원했다.
  실제 Docker/VM/SSM에는 접근하지 않았으며 직접 만든 fixture 프로세스만 종료했다.
- 재검증: 당시 test 대화가 보강한 focused suite **66 passed, 2 skipped**(5.57초),
  wrapper ruff check/format 및 diff check 통과. 실제 FAB runtime 코드는 이 보완에서 변경하지 않았다.
- 최종 focused 재검증(인증·SSM·기존 배포 테스트): **100 passed, 5 skipped**, 2.34초.
  `ops/deploy_pipelines.py`와 tmpfs 두 파일의 diff가 없음을 확인했다.
