#!/usr/bin/python3 -I
"""root 소유 mate-deploy-prod 명령: 검토된 immutable 이미지 하나만 prod로 배포한다."""

import os
import re
import sys

PYTHON = "/usr/bin/python3"
ENGINE = "/opt/mate/ops/deploy.py"
WORKING_DIRECTORY = "/"
ENVIRONMENT = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C"}
IMAGE_PATTERN = r"ghcr\.io/mate-pjt/mate-backend@sha256:[0-9a-f]{64}"


def main() -> None:
    if os.geteuid() != 0:
        raise SystemExit("Run the reviewed prod deployment command through sudo.")
    if len(sys.argv) != 2 or re.fullmatch(IMAGE_PATTERN, sys.argv[1]) is None:
        raise SystemExit("Supply exactly one immutable Mate backend SHA256 image digest.")
    try:
        # runner의 cwd, Python 설정, Docker/AWS 환경과 인자에서 실행 대상을 선택하지 않는다.
        os.chdir(WORKING_DIRECTORY)
        os.execve(PYTHON, [PYTHON, "-I", ENGINE, "prod", sys.argv[1]], ENVIRONMENT.copy())
    except OSError:
        raise SystemExit(
            "Cannot start the reviewed prod deployment engine; details suppressed."
        ) from None


if __name__ == "__main__":
    main()
