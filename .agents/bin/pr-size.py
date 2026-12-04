#!/usr/bin/env python3
"""PR 하나의 변경량(추가한 줄)이 pr_type별 상한을 넘는지 검사한다. 삭제 줄은 읽기 부담이 작아 세지 않는다."""
import argparse
import re
import subprocess
import sys

LIMITS = {"feature": 1000, "fix": 1000, "refactor": 400, "harness": 400, "docs": 400}
# 사람이 읽지 않는 생성물·lock 파일과 외부 원본(.agents/pstack, UPSTREAM.md 참고)은 리뷰 분량에서 뺀다.
EXCLUDED = re.compile(r"(^|/)(swagger-readonly/[^/]+\.json|pnpm-lock\.yaml|package-lock\.json|[^/]+\.lock)$|^\.agents/pstack/")


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True)


def changed_lines(root, base):
    """base 대비 working tree 변경(staged 포함)의 추가 줄과 untracked 파일의 줄 수를 센다. 삭제 줄과 통째로 삭제한 파일은 세지 않는다."""
    deleted = {line.split("\t", 1)[1] for line in git(root, "diff", "--name-status", "--no-renames", base).splitlines()
               if line.startswith("D\t")}
    total, counted = 0, []
    for line in git(root, "diff", "--numstat", "--no-renames", base).splitlines():
        added, removed, path = line.split("\t", 2)
        if path in deleted or EXCLUDED.search(path) or added == "-":
            continue
        n = int(added)
        total += n
        counted.append((path, n))
    for path in filter(None, git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")):
        if EXCLUDED.search(path):
            continue
        try:
            with open(f"{root}/{path}", "rb") as f:
                data = f.read()
        except OSError:
            continue
        if b"\0" in data:
            continue
        n = data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)
        total += n
        counted.append((path, n))
    return total, counted


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", required=True)
    p.add_argument("--base", required=True)
    p.add_argument("--type", required=True)
    p.add_argument("--exception", default="")
    a = p.parse_args()
    if a.type not in LIMITS:
        print(f"PR size FAIL: pr_type must be one of {', '.join(LIMITS)}", file=sys.stderr)
        return 1
    total, counted = changed_lines(a.root, a.base)
    limit = LIMITS[a.type]
    if total <= limit:
        print(f"PR size PASS: {total} lines (limit {limit}, {a.type})")
        return 0
    top = ", ".join(f"{path} {n}" for path, n in sorted(counted, key=lambda x: -x[1])[:5])
    if a.exception.strip():
        print(f"PR size EXCEPTION: {total} lines > {limit} ({a.type}). Reason: {a.exception.strip()}. Largest: {top}")
        return 0
    print(f"PR size FAIL: {total} lines > {limit} ({a.type}). Split the PR or set size_exception. Largest: {top}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
