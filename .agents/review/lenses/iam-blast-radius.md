---
# 렌즈 형식 v1(A11이 읽는다). 앞머리는 risk.yml과 같은 YAML 부분집합(agent_review/risk.py parse_yaml)이다.
# 문자열은 그대로 쓰인다(YAML 이스케이프 없음). 본문 절: "## 고르는 기준"(렌즈 고르기 호출), "## 2차 점검"(상세 리뷰), "## 근거"(사람용).
name: 권한·영향 범위
version: 1
category: security
triggers:
  paths: ["__main__.py", "mate_infra/**", "ops/database/**", "ops/haproxy/**", "ops/compose/**", "ops/deploy*.py",
          "ops/backend_maintenance.py", "ops/backend_test_cutover.py", "ops/airflow_runtime/**", "ops/prepare_*.py"]
  added_lines: ['aws\.iam\.', "Policy", '"Action"', '"Resource"', '"\*"', '0\.0\.0\.0/0', "ingress", "egress",
                "protect=", "aliases=", "parent=", "delete_before_replace", "retain_on_delete", "GRANT ", "ROLE ",
                "except RuntimeError", "except Exception", "while ", 'time\.sleep']
---
## 고르는 기준

Pulumi 리소스(이름·parent·속성), 권한(IAM, 보안 그룹, DB 역할, Access), 배포 스크립트의 대기·재시도·되돌리기를 바꾸면 고른다.
- 규칙이 못 잡는 예:
  - config 모듈(`mate_infra/config/*.py`)의 기본값만 바꿨는데 여러 stack의 리소스 입력이 달라지는 변경.
  - 함수 이름·반복 구조를 바꿔 Pulumi 논리 이름이 간접적으로 바뀌는 변경(문자열 조합).
  - 배포 스크립트에서 예외를 잡는 범위만 넓힌 변경(`except RuntimeError` 등).
- 고르지 않는다: 문서(`docs/`)만, 테스트만 바뀐 변경.

## 2차 점검

- 이 변경으로 Pulumi가 교체(삭제 후 생성)하는 리소스가 있는가. 논리 이름·parent 변경에 `aliases`가 있는가. 교체되면 데이터·IP·DNS가 어떻게 되는가.
- `protect=True`·삭제 방지를 지우거나 우회하지 않는가.
- 영향 stack을 적는다(shared·test·prod). test만 바뀌어도 운영 자원을 공유하는 것(DNS, 메일, VPN)이 있는가.
- IAM·보안 그룹·DB 역할: 새로 허용되는 주체·동작·자원·네트워크 범위를 한 줄씩 적는다. 와일드카드·넓은 CIDR이면 이유가 있는가. 테스트 자격증명이 운영 자원에 닿는가.
- 비밀값이 평문 설정·명령행·로그·테스트 fixture에 없는가.
- 배포 스크립트의 대기·재시도: 재시도하는 오류가 다시 시도하면 풀리는 것뿐인가. 상태를 바꾼 뒤의 실패는 즉시 멈추고 원인을 보여 주는가.
  안전하게 되돌릴 수 있는 단계(gate 닫힘, 새 작업 받기 전)면 원래 상태로 되돌리고, 새 작업이 들어왔을 수 있는 단계(admission 재개 뒤)면 자동 복구 대신 운영자 확인을 안내하는가.
- 중간 실패 뒤 다시 실행해도 안전한가. 되돌리는 명령·순서가 PR 본문에 있는가.
- 근거: 실제 Pulumi 리소스 입력이 바뀌는 변경(`__main__.py`, `mate_infra/**`)이면 `pulumi preview --diff` 결과가 증거에 있는가. 없으면 "preview 없음"을 사람에게 넘긴다. 배포 스크립트(`ops/`)만 바뀐 변경은 preview를 요구하지 않는다.

## 근거

- 지난 지적: #19 G1(concurrency, drain 루프가 gate가 닫힌 뒤 실패를 잡고 10분 재시도), #19 G2(error_handling, 시간 초과 문구로 원인을 덮음). 둘 다 고침.
- 규칙: AGENTS.md "승인"(리소스 변경·보안 설정은 사용자 승인, test stack은 적용 차단 없음), "변경 증거"(preview --diff),
  "프로젝트 규칙"(aliases, protect, 비밀값, Python 3.10), "반복 실수" 표 "리소스 교체·삭제 위험, 비밀값 노출 — 없음(판단 필요) — AI 리뷰".
- 코드: `aws.iam` 2개 파일, `protect=True` 4개 파일, `aliases=` 0개 파일(origin/main 64913e5).
