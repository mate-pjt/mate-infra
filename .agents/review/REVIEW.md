<!--
근거 요약 (초안, 2026-12-08)
- 지난 지적: `pr_review.py mine-findings` 결과 2건(PR 1개: #19, 2026-12-04). 고침 2.
  범주: concurrency 1, error_handling 1. 둘 다 `ops/deploy_pipelines.py`의 drain 대기 루프(모든 RuntimeError를 10분 재시도, gate가 닫힌 뒤 실패를 숨김).
- 고친 지적이 2번 이상인 묶음: 없음(같은 PR의 2건이 한 묶음). 그래서 대부분 규칙 파일에 근거한다.
- 규칙 파일: AGENTS.md "승인"(실제 리소스 변경·VM 배포는 사용자 승인), "변경 증거"(pulumi preview --diff), "프로젝트 규칙"(Python 3.10, 비밀값, protect, aliases),
  "반복 실수" 표의 "리소스 교체·삭제 위험, 비밀값 노출 — 없음(판단 필요) — preview 검토와 AI 리뷰" 행. 이 저장소에는 .agents/rules/가 없다.
- 위험도: 모든 파일이 인프라(기본 규칙 repos 항목 `infra: ["**"]`), main = 운영 배포. 모든 PR이 High(사람 merge)다.
-->
# mate-infra 리뷰 기준

공통 체크리스트에 더해 이 저장소에서 특히 본다. Pulumi stack은 `shared`, `test`, `prod`이고, `ops/`는 VM에서 도는 설치·배포 스크립트다.
이 저장소의 모든 PR은 사람이 merge한다. 리뷰는 "merge하면 무엇이 바뀌고, 잘못되면 어떻게 되돌리나"를 사람이 판단할 수 있게 돕는다.

## 1. 영향 범위 (AGENTS.md: AI 리뷰 대상)

- 리소스 논리 이름이나 parent가 바뀌는가. 바뀌면 Pulumi가 삭제 후 생성할 수 있다. `aliases`가 있고 PR 본문 "조심할 점"에 밝혔는가.
- 운영 데이터·장기 보관 자원의 `protect=True`·삭제 방지를 풀지 않는가.
- 어느 stack에 영향이 있는가. `test`에는 `MATE_INFRA_APPROVED_APPLY` 차단이 없으니 test에만 적용되는 변경도 따로 본다(AGENTS.md "승인").
- 실제 리소스 입력이 바뀌면 `pulumi preview --stack <stack> --diff` 결과가 증거에 있는가. 없으면 사람에게 넘긴다(AGENTS.md "변경 증거").

## 2. 권한과 노출

- IAM 정책·Roles Anywhere·보안 그룹·Cloudflare Access 변경이 최소 권한인가. `*` action·resource, 넓은 CIDR, 새 공개 포트를 더하지 않는가.
- 테스트 자격증명이 운영 자원에 닿을 수 없게 분리돼 있는가.
- 비밀번호·토큰·비밀키·평문 비밀 설정값이 Git·명령행 인수·로그에 들어가지 않는가. 비밀값은 `pulumi config set --secret` 대화형 입력으로만 넣는다.

## 3. 배포 스크립트(`ops/`)

- VM에서 Python 3.10으로 돈다. 3.11 이후 문법은 ruff(`per-file-target-version` py310)가 잡으니, CI가 놓치는 3.11 이후 표준 라이브러리·런타임 동작(`datetime.UTC`, `fromisoformat('...Z')`, `tomllib` 등)을 쓰지 않는지 본다. CI pytest는 Python 3.14로 돌아 이런 차이를 못 잡는다.
- 기다리기·재시도 루프는 다시 시도해서 풀리는 오류만 재시도하는가. 상태가 이미 바뀐 뒤의 실패는 즉시 멈추는가(#19 G1·G2).
  - 안전하게 되돌릴 수 있는 단계(gate를 닫은 뒤 새 작업을 받기 전 검증 실패 등)라면 원래 상태로 되돌리는가.
  - 새 작업이 이미 들어왔을 수 있는 단계(admission을 다시 연 뒤 상태 기록 실패 등)라면 자동으로 멈추거나 되돌리지 않고, 운영자에게 실제 상태 확인을 안내하는가(`ops/deploy_pipelines.py`의 `restoring-admission` 처리).
- 실패 메시지가 실제 원인을 보여 주는가. 시간 초과 문구로 다른 오류를 덮지 않는가(#19 G2).
- 중간에 실패하면 서비스가 어떤 상태로 남는가(admission gate, 컨테이너, 잠금). 다시 실행해도 안전한가.
- compose·haproxy·systemd 변경이 기존 서비스 이름·포트·볼륨과 맞는가. 다른 서비스(backend·pipelines·ai)의 계약(환경변수 이름 등)과 대조했는가.

## 4. 되돌리기

- 잘못되면 어떻게 되돌리는가(이전 커밋 적용, 이전 이미지로 배포). 되돌릴 수 없는 변경(데이터 삭제, 자원 교체)이면 PR 본문에 분명히 있는가.

## 5. 테스트

- Pulumi mock·합성 설정 테스트가 바뀐 리소스 입력을 확인하는가. `ops/` 계약은 `tests/test_ops_contract.py` 등으로 확인하는가.
- 테스트가 클라우드에 접속하지 않는가.

## 지적하지 않는다

- `pulumi up`·VM 실행 결과가 PR에 없는 것(증거를 위해서도 실행하지 않는 것이 규칙이다).
- `.github/workflows/` 변경을 PR 본문의 사용자 후속 작업으로 남긴 것(mate-dev push 계정은 workflow를 바꿀 수 없다).
- CI가 강제하는 것: ruff check·format, pytest(mock).
  `guard commit`(PR 크기·key·증거)은 CI가 아니라 작성자가 커밋 전에 돌리는 로컬 검사다. 크기·key·증거 누락은 리뷰어가 직접 본다.
