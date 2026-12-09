# Mate Infra Harness

이 저장소의 작업 단위는 다음과 같다.

```text
1 Plane issue(MATEP-n) 또는 task key = 1 branch = 1 PR
```

PR은 독립적으로 merge, test, review, revert 가능한 최소 infra 변경 단위다. 작업은 origin/main 기준 worktree에서 한다.

규칙은 이 파일에만 쓴다. `CLAUDE.md`는 Claude Code가 이 파일을 읽도록 `@AGENTS.md` 한 줄만 둔다.

## 언어

- 사람이 읽는 글은 한국어로 쓴다: commit 메시지, PR 제목·본문, 리뷰 답글, Plane 이슈·댓글, 작업 보고, 코드 주석·docstring, 문서.
- 코드 식별자, 명령어, 경로, 로그·오류 원문, 외부 고유명사, commit 접두사(`feat:`, `fix:` 등)는 원문 그대로 둔다.
- 영어로 된 플레이북(pstack 등)이나 도구 출력을 따를 때도 산출물은 한국어로 쓴다.

## 기록 위치

- API 계약(요청·응답·오류)은 백엔드 Swagger(`mate-backend`의 `swagger-readonly/app.json`)에 있다. 화면과 클라이언트는 이 계약을 따른다.
- 이슈와 진행 상황, 작업 근거(시나리오·결과·증거 링크)는 Plane에 남긴다.
- `mate-docs`는 도메인 의미, 시스템 구조, 결정 이유(ADR)처럼 오래 가는 지식만 다룬다. API가 바뀌었다는 이유만으로 고치지 않고, 변경 때문에 기존 문서·ADR의 설명이 실제와 달라질 때만 그 부분을 고친다. 고칠 문서는 `../mate-docs/llms.md`에서 찾고, `mate-docs` 저장소의 별도 PR로 고친다.
- PR 리뷰 봇: mate-pjt/agent-tools. 이 저장소의 리뷰 기준·위험도·렌즈는 .agents/review/에 있고, 바꾸면 사람이 merge한다.

## PR 크기

사용자가 PR 코드를 직접 읽을 수 있도록 PR 하나의 변경량을 제한한다.

| `pr_type` | 상한(추가한 줄) |
| --- | --- |
| `feature`, `fix` | 약 1,000줄 |
| `refactor`, `harness`, `docs` | 약 400줄 |

- 삭제 줄, 생성 파일(lock 파일), 통째로 삭제한 파일, `.agents/pstack/`은 세지 않는다.
- 넘으면 각각 단독 merge 가능한 PR로 나눈다. 앞 PR이 merge된 뒤 다음 PR을 origin/main에서 시작한다.
- 나눌 수 없으면 plan에 `size_exception: <이유>`를 적고 PR 본문 첫 줄에 같은 이유를 밝힌다.
- `.agents/bin/workflow guard commit`이 이 상한을 검사한다.

## 작업 방식: pstack

작업은 pstack(`.agents/pstack/`, Claude Code용으로 수정한 원본 일부)을 따른다.

1. `.agents/pstack/skills/poteto-mode/SKILL.md`를 먼저 읽는다.
2. 작업에 맞는 플레이북을 고르고 기록한다.

```bash
.agents/bin/workflow feature            # 새 기능
.agents/bin/workflow bug-fix            # 버그 수정
.agents/bin/workflow refactoring        # 동작을 바꾸지 않는 구조 변경
.agents/bin/workflow perf-issue         # 성능
.agents/bin/workflow investigation      # 읽기 전용 조사
.agents/bin/workflow multi-phase-plan   # 여러 PR로 나눌 큰 작업의 계획
.agents/bin/workflow harness-maintenance
```

3. 플레이북 단계를 따른다. 코드 플레이북은 `.agents/local/plan.md`(git 추적 안 함)에 key와 `pr_type`을 둔다.

```text
plane_issue: MATEP-n            # 또는 task_key: TASK-YYYYMMDD-slug
pr_type: feature                # feature | fix | refactor | harness | docs (생략하면 플레이북 기준)
size_exception:                 # 상한을 넘길 때만 이유
```

4. 마지막은 pstack의 Opening a PR이다. commit 전 `.agents/bin/workflow guard commit`을 통과한다. PR 본문은 pstack의 영문 제목 대신 `.github/pull_request_template.md` 틀(왜 바꿨나요 / 무엇이 바뀌나요 / 바뀌지 않는 것 / 확인한 방법 / 화면 증거 / 조심할 점)로, 짧은 문장과 항목으로 나눠 읽기 쉽게 채운다.

루트의 `implementation_plan.md`는 MAT-269 작업 기록이다. 새 작업 계획은 `.agents/local/plan.md`에 두고, 남겨야 할 설계는 `docs/plans/`에 둔다. `implementation_plan.md`는 고치지 않는다. pstack과 이 문서가 충돌하면 이 문서를 따른다.

## 승인

- 사용자는 착수 범위(Plane 이슈·작업 지시서)와 merge를 결정한다. Plane 이슈를 새로 쓰거나 고칠 때는 `.agents/docs/user-explanation.md`의 이슈 틀을 쓴다.
- 승인된 범위 안의 설계 세부, 코드 수정, 테스트, 리뷰 반영, commit·push·PR은 단계별 승인 없이 진행한다.
- 범위·요구사항이 바뀌거나 코드로 답할 수 없는 결정이 생기면 그 결정만 모아 사용자에게 묻는다.
- 다음은 사용자 승인 없이 하지 않는다.
  - merge.
  - 실제 리소스 변경: `pulumi up`, `pulumi destroy`, `pulumi refresh`, `pulumi import`, `pulumi state` 변경, stack 설정(`pulumi config set`) 변경.
  - VM 설치·배포: `ops/` 스크립트(`deploy*.py`, `install.py`, `prepare_*.py`, cutover)를 실제 VM·운영 경로에 실행하는 일.
  - 실제 데이터 변경·삭제, 비밀정보·권한·보안 설정(IAM, 보안 그룹, Roles Anywhere, Cloudflare Access) 변경.
- `pulumi preview`도 클라우드 자격증명을 쓴다. mate-dev에는 자격증명이 없으므로 preview는 사용자가 승인한 환경에서 사용자가 실행하거나 실행을 승인한다.
- shared·prod 적용은 `MATE_INFRA_APPROVED_APPLY`가 대상 stack 이름과 같아야 한다(`__main__.py`). 이 값은 검토를 대신하지 않는다. test에는 이 차단이 없으니 더 조심한다.

## 변경 증거

infra 변경도 사용자가 확인할 수 있는 증거를 PR마다 남긴다.

- 보여 줄 화면이 없으므로 `mode: unavailable`이 기본이다. 대체 검증으로 pytest 결과(Pulumi mock, 합성 설정)를 쓰고, 실제 리소스 입력이 바뀌면 `pulumi preview --stack <stack> --diff` 결과를 더한다.
- `pulumi up`은 증거를 위해서도 실행하지 않는다.
- 로그에 비밀값·계정 ID·토큰이 있으면 지운 뒤 쓴다. 남길 파일은 공유 Google Drive 폴더에 올리고(`.agents/bin/evidence-upload`), Plane 댓글과 PR 본문에는 링크만 둔다.
- 흐름과 manifest 형식은 `.agents/docs/evidence.md`를 따른다. `guard commit`이 manifest를 검사한다.

## 프로젝트 규칙

- stack은 `shared`, `test`, `prod` 세 개다. 자원 경계는 `docs/configuration.md`, VM 절차는 `docs/runbook.md`와 `docs/backend-deployment.md`를 따른다.
- 검사는 CI(`.github/workflows/ci.yml`)와 같은 명령을 변경 범위에 맞게 돌린다. 클라우드에 접속하지 않는다.

```bash
uv sync --frozen
uv run ruff check __main__.py mate_infra ops tests
uv run ruff format --check __main__.py mate_infra ops tests
uv run pytest -q                       # Pulumi mock과 합성 설정만 쓴다
MATE_DOCKER_TESTS=1 uv run pytest -q   # 격리 Docker 검사가 필요할 때만
```

- `ops/` 스크립트는 VM에서 Python 3.10으로 돈다(ruff `per-file-target-version`). 3.11 이후 문법을 쓰지 않는다.
- 비밀번호, API 토큰, 비밀키, 평문 비밀 설정값은 Git에 저장하지 않는다. 비밀값은 `pulumi config set --secret`의 대화형 입력으로만 넣고 명령행 인수에 적지 않는다.
- 비밀값, 실제 환경값, stack 설정의 복호화 값, access token을 읽거나 출력하거나 기록하지 않는다.
- 테스트 자격증명은 운영 자원에 접근할 수 없게 분리한다. 운영 데이터와 장기 보관 자원의 `protect=True`·삭제 방지를 풀지 않는다.
- 리소스 논리 이름이나 parent를 바꾸면 Pulumi가 교체(삭제 후 생성)할 수 있다. 바꿔야 하면 `aliases`를 쓰고 PR 본문 `조심할 점`에 밝힌다.
- 신규·의미 변경 함수는 기존 코드처럼 한국어 docstring을 둔다. 이유가 코드로 드러나지 않을 때만 주석을 단다.
- Mate workspace의 다른 저장소는 배포 계약 확인에 필요한 파일만 읽는다. 제품 cross-repo 변경은 그 저장소의 별도 이슈·PR로 한다. `mate-frontend`는 수정하지 않는다.
- `.github/workflows/`는 mate-dev의 push 계정이 바꿀 수 없다. CI 변경이 필요하면 PR 본문에 사용자(Mac) 후속 작업으로 적는다.
- 현재 작업 밖의 사용자 변경을 되돌리거나 삭제하거나 일괄 포맷하지 않는다.
- branch와 PR 제목에는 Plane key(`MATEP-n`) 또는 task key를 넣는다. PR 본문에는 Plane 이슈 링크를 넣는다.
- 사용자에게 하는 설명은 결과와 전후 변화를 먼저, 실제 리소스 영향과 근거를 그다음에 쓴다(`.agents/docs/user-explanation.md`).

## 반복 실수는 검사로 막는다

- 같은 지적(사용자·리뷰)이 두 번 나오면 `.agents/pstack/skills/correct/SKILL.md`대로 가장 높은 단계에서 막는다: 구조 → 타입 → 테스트(오류 메시지에 고치는 방법) → 문서. 새 검사는 실제 과거 실수에서 실패하는지 확인한다.
- 이미 흔한 패턴은 지금 있는 위반을 얼려 두고 새로 늘어나는 것만 실패시킨다. 얼린 목록을 늘리거나 검사를 끄는 변경은 사용자 확인이 필요하다.

| 규칙 | 강제 수단 |
| --- | --- |
| PR 크기 상한, branch·key 일치, 변경 증거 manifest | `.agents/bin/workflow guard commit` |
| 하네스 스크립트 문법·회귀 | `.agents/bin/harness-check` (로컬, CI는 아직 없음) |
| lint, format, 리소스·ops 계약 테스트 | `.github/workflows/ci.yml` (Infra checks) |
| shared·prod 무단 적용 차단 | `__main__.py`의 `MATE_INFRA_APPROVED_APPLY` 검사 |
| 리소스 교체·삭제 위험, 비밀값 노출 | 없음(판단 필요) — preview 검토와 AI 리뷰 |
