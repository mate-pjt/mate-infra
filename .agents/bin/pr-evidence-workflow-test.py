#!/usr/bin/env python3
"""workflow 플레이북 기록, branch·plan key 대조, PR 크기 상한, 증거 manifest, Drive 업로드 스크립트를 격리된 임시 저장소에서 확인한다."""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("evidence", SRC / ".agents/bin/pr-evidence.py")
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    repo = tmp / "repo"
    (repo / ".agents/bin").mkdir(parents=True)
    for name in ("workflow", "pr-size.py", "pr-evidence.py", "evidence-upload"):
        shutil.copy2(SRC / ".agents/bin" / name, repo / ".agents/bin" / name)
    (repo / "src").mkdir()
    (repo / "src/App.kt").write_text("fun main() {}\n")
    (repo / "src/Legacy.kt").write_text("val old = 0\n" * 600)
    git(repo, "init", "-q", "-b", "base")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "add", ".")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "TASK-20261201-sample")

    plan = tmp / "plan.md"
    manifest = tmp / "evidence.json"
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", MATE_WORKFLOW_STATE_DIR=str(tmp / "state"),
               MATE_IMPLEMENTATION_PLAN_FILE=str(plan), MATE_WORKFLOW_BASE_REF="base", MATE_PR_EVIDENCE_FILE=str(manifest))

    def call(*args, ok=True):
        result = subprocess.run([str(repo / ".agents/bin/workflow"), *args], env=env, capture_output=True, text=True)
        if (result.returncode == 0) != ok:
            raise AssertionError((args, result.returncode, result.stdout, result.stderr))
        return result

    def write_evidence():
        log = tmp / "alt.log"
        log.write_text("focused tests PASS\n")
        head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        manifest.write_text(json.dumps(dict(
            issue="TASK-20261201-sample", head=head, subject_sha256=evidence.subject_digest(repo), mode="unavailable",
            environment="isolated test", limitations="synthetic", unavailable_reason="synthetic test",
            alternative_validation=[dict(command="unit", result="PASS", log_path=str(log),
                                         sha256=hashlib.sha256(log.read_bytes()).hexdigest())])))

    # 플레이북 없이 check하면 실패하고, 읽기 전용 플레이북은 plan 파일 없이도 시작된다.
    call("check", ok=False)
    call("investigation")
    call("check")
    call("guard", "commit", ok=False)  # commit guard는 코드 플레이북에서만 쓴다.
    call("multi-phase-plan")
    call("check")
    call("deliver", ok=False)  # 없는 플레이북 이름은 거절한다.

    # 코드 플레이북은 plan key와 branch key가 같아야 한다.
    call("feature")
    call("check", ok=False)
    plan.write_text("task_key: TASK-20261201-other\npr_type: feature\n")
    call("check", ok=False)
    plan.write_text("task_key: TASK-20261201-sample\npr_type: feature\n")
    call("check")

    # 증거가 없으면 실패, 변경과 맞는 증거가 있으면 통과, 변경 후 옛 증거는 실패.
    (repo / "src/Feature.kt").write_text("val x = 1\n" * 50)
    call("guard", "commit", ok=False)
    write_evidence()
    call("guard", "commit")
    (repo / "src/Feature.kt").write_text("val x = 2\n" * 50)
    call("guard", "commit", ok=False)

    # PR 크기: feature 1,000줄 초과는 실패, size_exception이 있으면 통과, refactor는 400줄 상한.
    (repo / "src/Feature.kt").write_text("val x = 1\n" * 1001)
    write_evidence()
    call("guard", "commit", ok=False)
    plan.write_text("task_key: TASK-20261201-sample\npr_type: feature\nsize_exception: generated mapping table\n")
    call("guard", "commit")
    plan.write_text("task_key: TASK-20261201-sample\npr_type: refactor\n")
    (repo / "src/Feature.kt").write_text("val x = 1\n" * 401)
    write_evidence()
    call("guard", "commit", ok=False)
    (repo / "src/Feature.kt").write_text("val x = 1\n" * 399)
    write_evidence()
    call("guard", "commit")
    # 삭제 줄은 세지 않는다: 600줄 중 599줄을 지워도 추가 1줄만 더해져 400줄 상한 안이다.
    (repo / "src/Legacy.kt").write_text("val old = 1\n")
    write_evidence()
    call("guard", "commit")
    git(repo, "checkout", "-q", "--", "src/Legacy.kt")
    # plan 주석: 템플릿 그대로의 size_exception('# ...')은 예외가 아니고, '#149'처럼 붙은 '#'은 사유로 보존한다.
    (repo / "src/Feature.kt").write_text("val x = 1\n" * 401)
    write_evidence()
    plan.write_text("task_key: TASK-20261201-sample\npr_type: refactor  # 주석\nsize_exception:   # 상한을 넘길 때만 이유\n")
    call("guard", "commit", ok=False)
    plan.write_text("task_key: TASK-20261201-sample\npr_type: refactor  # 주석\nsize_exception: #149와 겹치는 작업\n")
    call("guard", "commit")
    (repo / "src/Feature.kt").write_text("val x = 1\n" * 399)
    plan.write_text("task_key: TASK-20261201-sample\npr_type: refactor\n")

    # pr_type을 생략하면 플레이북 기준 상한을 쓴다(refactoring → 400줄).
    call("refactoring")
    plan.write_text("task_key: TASK-20261201-sample\n")
    (repo / "src/Feature.kt").write_text("val x = 1\n" * 401)
    write_evidence()
    call("guard", "commit", ok=False)
    call("feature")
    call("guard", "commit")

    # 외부 원본(.agents/pstack)은 세지 않는다.
    (repo / "src/Feature.kt").write_text("val x = 1\n" * 10)
    (repo / ".agents/pstack").mkdir()
    (repo / ".agents/pstack/SKILL.md").write_text("upstream\n" * 3000)
    write_evidence()
    call("guard", "commit")
    shutil.rmtree(repo / ".agents/pstack")

    # 생성 파일과 lock 파일은 세지 않는다.
    (repo / "src/swagger-readonly").mkdir()
    (repo / "src/swagger-readonly/app.json").write_text("{}\n" * 5000)
    write_evidence()
    call("guard", "commit")

    # harness-maintenance는 제품 경로 변경을 거절한다.
    call("harness-maintenance")
    call("check", ok=False)
    shutil.rmtree(repo / "src/swagger-readonly")
    (repo / "src/Feature.kt").unlink()
    (repo / ".agents/bin/note.md").write_text("harness note\n")
    call("check")
    # base가 앞서가도(다른 PR merge) 이 branch가 건드리지 않은 제품 파일 때문에 실패하지 않는다.
    git(repo, "checkout", "-q", "base")
    (repo / "src/App.kt").write_text("fun main() { println(1) }\n")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-am", "dev moved")
    git(repo, "checkout", "-q", "TASK-20261201-sample")
    call("check")

    # Plane key도 plan 식별자로 쓸 수 있다.
    call("bug-fix")
    plan.write_text("plane_issue: MATEP-290\npr_type: fix\n")
    env["MATE_WORKFLOW_BRANCH_NAME"] = "MATEP-290-import-company"
    call("check")
    env["MATE_WORKFLOW_BRANCH_NAME"] = "MATEP-291-other"
    call("check", ok=False)
    plan.write_text("plane_issue: MATEP-29\npr_type: fix\n")
    env["MATE_WORKFLOW_BRANCH_NAME"] = "MATEP-290-import-company"
    call("check", ok=False)  # MATEP-29는 MATEP-290 branch와 다르다.
    plan.write_text("plane_issue: MATEP-290   \npr_type: fix  # 주석\nsize_exception: #149와 겹치는 작업\n")
    env["MATE_WORKFLOW_BRANCH_NAME"] = "TASK-20261201-MATEP-290-import"
    call("check")
    # task key는 branch 마지막 경로와 정확히 같아야 한다.
    plan.write_text("task_key: TASK-20261201-sample\npr_type: fix\n")
    env["MATE_WORKFLOW_BRANCH_NAME"] = "TASK-20261201-sample-extra"
    call("check", ok=False)
    del env["MATE_WORKFLOW_BRANCH_NAME"]

    # evidence-upload: 가짜 rclone으로 key 폴더에 올리고 파일별 경로·sha256·Drive 링크를 출력한다.
    fake = tmp / "fake-rclone"
    store = tmp / "drive"
    fake.write_text(f'''#!/usr/bin/env python3
import json, os, shutil, sys
store = {str(store)!r}
cmd, args = sys.argv[1], sys.argv[2:]
def local(remote): return os.path.join(store, remote.split(":", 1)[1])
if cmd == "copyto":
    os.makedirs(os.path.dirname(local(args[1])), exist_ok=True); shutil.copyfile(args[0], local(args[1]))
elif cmd == "lsjson":
    print(json.dumps([dict(Name=n, ID="id-" + n) for n in sorted(os.listdir(local(args[0])))]))
''')
    fake.chmod(0o755)
    shot = tmp / "shot.png"
    shot.write_bytes(b"png-bytes")
    up_env = dict(env, MATE_EVIDENCE_RCLONE=str(fake), MATE_EVIDENCE_REMOTE="fake:mate-evidence")
    out = subprocess.run([str(repo / ".agents/bin/evidence-upload"), "MATEP-290", str(shot)], env=up_env, capture_output=True, text=True, check=True).stdout
    path, digest, url = out.strip().split("\t")
    assert path == str(shot) and digest == hashlib.sha256(b"png-bytes").hexdigest(), out
    assert url == "https://drive.google.com/file/d/id-shot.png/view", out
    assert len(list(store.glob("mate-evidence/MATEP-290/*/shot.png"))) == 1
    bad = subprocess.run([str(repo / ".agents/bin/evidence-upload"), "not-a-key", str(shot)], env=up_env, capture_output=True, text=True)
    assert bad.returncode != 0

subprocess.run([sys.executable, "-B", str(SRC / ".agents/bin/pr-evidence-test.py")], check=True)
print("Workflow regressions passed: playbooks, plan/branch key, PR size limits, evidence checks and Drive upload.")
