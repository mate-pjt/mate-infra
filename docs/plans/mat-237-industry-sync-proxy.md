---
status: implemented
readiness: local-validation-complete-production-pending
linear_issue: MAT-237
repository: mate-infra
---

# MAT-237 업종 sync-run 프록시 연결 분리

2026-10-12 KST. 사용자는 총괄에서 “프록시 수정·PR·적용부터 Pipelines 배포하고 자동 수집
잘 되는 것까지 그 순서대로 쭉 진행해줘.”라고 승인했다. 총괄이 이 대화에 위임한 범위는
아래 다섯 파일의 구현과 focused validation이다. commit/push/PR/Linear/서버 적용과
Pipelines 작업은 총괄 소유이며, 독립 테스트·리뷰도 별도 대화에서 수행한다.

## 작업 기반과 범위

- checkout: `/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-infra-industry-sync-proxy`
- branch: `codex/MAT-237-industry-sync-proxy`
- 시작 HEAD: `4ce3a4c20dcbc814f85074eab26c287725894fe3`, 시작 시 clean 확인.
- 원본 MAT-264 WIP의 `mate-infra-airflow-auth`는 보존한다. 그 checkout의 제품 파일과
  계획서를 편집하지 않는다. 기존 venv 실행 파일만 재사용하며 CWD/PYTHONPATH는 새 checkout이다.
- 과거 `implementation_plan.md`는 수정하지 않는다. 전용 workflow runner/AGENTS가 없는
  Infra 저장소에 다른 repository의 harness를 복사하지 않는다.

| 파일 | 변경 |
| --- | --- |
| `ops/haproxy/haproxy.cfg` | 정확한 GET 1/POST 2 및 신규 family의 비정규 URI 거절 |
| `tests/test_haproxy_routing.py` | 기존 인증/메서드/map matrix에 세 경로와 부정 사례 추가 |
| `docs/pipelines-deployment.md` | 허용 경로 표에 세 경로 추가 |
| `docs/backend-deployment.md` | proxy-only 적용·실제 내용 확인·검증·복구 경계 |
| `docs/plans/mat-237-industry-sync-proxy.md` | 이 slice의 범위·검증·인계 기록 |

공통 prefix `/internal/v1/nara/industry-master/` 아래 POST `sync-runs`, GET `sync-runs/{id}`,
POST `sync-runs/{id}/completion`만 허용한다. ID는 `[1-9][0-9]*`다. prefix 전체 허용,
메서드 확장, URI 허용 정규화는 하지 않는다. decode는 deny에만 사용한다.
Authorization 원문 전달/Backend 필수 token 검사, test 내부 경로404, 기존 Actuator 차단,
prod/test route map과 사용자 API 경로를 유지한다. 다른 내부 경로의 기존 비정규 URI 공백을
전체 해결했다고 주장하지 않는다.

제외: 새 무중단 엔진, Flyway/migration/admission, Compose 권한/이미지 변경,
실제 API secret/런타임 입력/SSH 자격증명 읽기, 운영/사용자 DB 또는 컨테이너 접속.
고정 이미지 StopSignal `SIGUSR1`과 Compose의 20분 종료 유예 때문에 단일 proxy 재생성은
신규 연결을 막은 채 기존 연결 종료를 기다릴 수 있다. prod/test 중단이 20분에 기동 시간을
더한 길이까지 이어질 수 있고 실패 시 더 길어질 수 있다. 짧은 중단이나 무중단 적용을 보장하지 않는다.

## 구현·검증 순서

1. main의 두 파일에 승인된 MAT-264 경로 diff만 분리한다. 새 helper 의존성을 추가하지 않는다.
2. 최소 문서와 이 계획서를 작성한다. VM 전체 installer 사용을 지시하지 않는다.
3. 변경 테스트 lint/format과 관련 main 설정·배포 회귀를 실행한다.
4. 고정 HAProxy/Python 이미지와 UUID 소유·network-none fixture로 실제 parser/HTTP를 확인한다.
   PostgreSQL 검사는 제외한다. fixture가 만든 컨테이너만 정리한다.
5. 파일 범위·hash·원본 WIP 보존을 확인하고 총괄의 독립 테스트/리뷰에 인계한다.

## 검증 기록

2026-10-12 KST. 위 다섯 파일만 변경했다. 설정과 테스트는 보존된 MAT-264의 해당 두 파일과
내용이 같고, main의 배포 코드·Compose·route map·패키지·기존 계획서는 변경하지 않았다.
`readiness`는 독립 테스트와 리뷰 재확인이 완료된 로컬 전달 상태이며 운영 적용 완료를 뜻하지 않는다.

실행 CWD와 PYTHONPATH는 모두 위 새 checkout이다. 사용한 실행 파일은
`/Users/sanghoon/Desktop/shoon/project/mate/.worktrees/mate-infra-airflow-auth/.venv/bin/python`
및 같은 venv의 `ruff`다. 새 checkout의 pytest 설정과 테스트·제품 모듈을 사용했다.

| 실행 | 실제 결과 |
| --- | --- |
| `python -m pytest -q tests/test_ops_contract.py tests/test_pipelines_compose.py tests/test_deploy.py tests/test_deploy_prod.py` | 75 passed, 실패/skip 0, 1.44초 |
| `MATE_DOCKER_TESTS=1 python -m pytest -q tests/test_haproxy_routing.py tests/test_docker_integration.py -k 'not postgres'` | 10 passed, 1 deselected, 실패/skip 0, 26.44초 |
| `ruff check tests/test_haproxy_routing.py` | PASS |
| `ruff format --check tests/test_haproxy_routing.py` | PASS, 1 file already formatted |
| `git diff --check` | PASS |
| main 대비 제외 파일 내용 대조 | 기존 `implementation_plan.md`, deploy/prod/install, proxy/backend/test Compose, routes.map, pyproject.toml, uv.lock 동일 |

Docker 검사는 캐시된 고정 digest의 HAProxy와 Python 이미지를 사용했다. 실제 실행 플랫폼은
Linux arm64이며 VM의 amd64 실배포 검증과 구분한다. 외부 네트워크·호스트 공개 포트·운영
volume 없이 UUID 소유 컨테이너만 실행·정리했다. HAProxy parser와 합성 HTTP 검사는 실제
실행했고 PostgreSQL 역할 검사는 명시적으로 제외했다. 기존 9월 검사 결과를 재사용하지 않았다.

총괄 전달 기준 독립 테스트: 75+10 PASS. 추가 matrix 508건 예상 일치이며 CONNECT 6건은
400 차단·Backend 미도달로 별도 판정했다. 독립 리뷰에서 제품 코드 finding은 없었다.
P2 문서 finding 1건은 SIGUSR1/20분 종료 유예에 따른 중단과 timeout/SSH 단절 후 중복 재생성
위험이다. 이번 수정은 이 계획서와 `docs/backend-deployment.md`에만 적용했다. 중단 시간,
prod/test 연결 현황·허용 중단 확인, 기존 작업 종료·컨테이너 상태 확인 전 재시도/복구 금지,
강제 종료·종료 유예 축소 금지를 반영했다. 2026-10-12 독립 리뷰어가 수정 문서를 재확인하여
P2 해소 및 잔여 finding 0건을 보고했다. 총괄은 최종 diff·변경 범위·제품 파일 해시 불변을 확인했다.
문서만 수정했으므로 제품 테스트는 재실행하지 않고 diff 검사와 파일 hash를 확인한다.

미실행: 실제 Spring/token/HTTPS 연동, VM 설치·proxy 재생성·복구, DB 변경/조회,
Pipelines 배포·자동 수집. commit/push/PR 및 실제 운영 확인은 총괄의 후속 전달 단계다.

## 운영 인계

독립 리뷰 재확인·PR 뒤 총괄이 검토된 설정 하나 전달 → 배포 lock과 현재 map 대조/보존 →
prod/test 연결 현황·기존 재생성 종료·허용 중단 시간 확인 →
새 mount의 parser 검사 → 설정 원자 교체 → proxy-only 재생성 → 내용/map/API/인증 경계
확인 순서로 진행한다. 진행 중 재생성/장기 연결 또는 불명확한 중단 허용 상태에서는 적용을 보류한다.
timeout/접속 단절 시 기존 작업 종료와 컨테이너 상태 확인 전 설정 재교체·재시도·복구 재생성은
금지한다. 종료 확인 후 실패가 확정된 경우에만 잠금·map을 다시 확인하고 설정 복원 절차를 따른다.
강제 종료나 `stop_grace_period` 축소로 우회하지 않는다.
상세 절차는 `docs/backend-deployment.md`의 MAT-237 절이다. 여기서는 실행하지 않는다.
장기 MAT-264 재설계와 운영 Flyway history 조회는 이 slice에 포함하지 않는다.
