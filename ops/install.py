#!/usr/bin/env python3
"""검토된 운영 파일만 VM에 설치한다. 서비스 시작·키 생성·DB 복원은 하지 않는다."""

import argparse
import contextlib
import fcntl
import json
import os
import stat
import sys
import tempfile
from pathlib import Path


def validate_path(path: Path, *, directory: bool) -> None:
    """신뢰할 root 경로만 사용한다. 위험한 경로를 chown으로 복구하지 않는다."""
    for entry in (*reversed(path.parents), path):
        try:
            metadata = entry.lstat()
        except FileNotFoundError:
            continue
        is_directory = entry != path or directory
        valid_type = stat.S_ISDIR if is_directory else stat.S_ISREG
        if (
            not valid_type(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_mode & 0o022
            or (not is_directory and metadata.st_nlink != 1)
        ):
            raise ValueError(f"Unsafe installation path: {entry}")


def ensure_directory(path: Path) -> None:
    for entry in (*reversed(path.parents), path):
        entry.mkdir(mode=0o755, exist_ok=True)


def install_file(target: Path, content: bytes, mode: int) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            os.fchown(stream.fileno(), 0, 0)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        descriptor = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextlib.contextmanager
def installation_guard(state, pipelines):
    """Backend -> Pipelines lock order; never replace either lock inode."""
    with contextlib.ExitStack() as stack:
        for lock in (state / "deploy.lock", pipelines / "deployment.lock"):
            if lock.parent == pipelines and not pipelines.exists():
                continue  # First installation has no Pipelines runtime to fence.
            validate_path(lock, directory=False)
            descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            stream = stack.enter_context(os.fdopen(descriptor, "r+"))
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for path, phases in (
            (state / "prod-maintenance.json", {"complete", "deferred-busy"}),
            (state / "ops-installation.json", {"complete"}),
            (pipelines / "deployment.json", {"ready"}),
            (pipelines / "backend-auth.json", {"complete"}),
        ):
            if path.exists() or path.is_symlink():
                validate_path(path, directory=False)
                if json.loads(path.read_text()).get("phase") not in phases:
                    raise RuntimeError("Incomplete operation blocks installation.")
        checkpoint = state / "ops-installation.json"
        record = pipelines / "deployment.json"
        previous = json.loads(record.read_text()) if record.exists() else None
        guarded = previous | {"phase": "backend-tools-installing"} if previous else None

        def publish(path, value):
            install_file(path, (json.dumps(value, sort_keys=True) + "\n").encode(), 0o600)

        publish(checkpoint, {"phase": "installing"})
        if previous is not None:
            publish(checkpoint, {"phase": "installing", "pipelines_before": previous})
            publish(record, guarded)
        yield
        if previous is not None:
            if json.loads(record.read_text()) != guarded:
                raise RuntimeError("Installation fence changed; inspection required.")
            publish(record, previous)
        publish(checkpoint, {"phase": "complete"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--update", action="store_true", help="기존 /opt/mate/ops 코드를 명시적으로 갱신"
    )
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() != 0:
        parser.error("Run on the Linux VM with sudo after reviewing the files.")
    source = Path(__file__).resolve().parent
    destination = Path("/opt/mate/ops")
    if destination.is_symlink():
        parser.error("Refusing an installation directory symlink.")
    if destination.exists() and not args.update:
        parser.error("Installation exists. Review the diff before using --update.")
    if source == destination:
        parser.error(
            "Run the installer from the reviewed checkout, not the installation directory."
        )
    paths = [
        (Path("/opt/mate"), 0o755),
        (Path("/opt/mate/state"), 0o700),
        (Path("/opt/mate/proxy/maps"), 0o700),
        (Path("/opt/mate/proxy/run"), 0o700),
        (Path("/etc/mate"), 0o755),
        (Path("/etc/mate/test"), 0o750),
        (Path("/etc/mate/prod"), 0o750),
        (Path("/etc/mate/test/identity"), 0o750),
        (Path("/etc/mate/prod/identity"), 0o750),
    ]
    files = (
        "backend_maintenance.py",
        "deploy.py",
        "deploy_pipelines.py",
        "airflow_runtime/close_admission.sql",
        "airflow_runtime/open_admission.sql",
        "airflow_runtime/readiness.py",
        "runtime/logback-spring.xml",
        "compose/backend.yaml",
        "compose/backend-test.yaml",
        "compose/test-mailpit.yaml",
        "compose/proxy.yaml",
        "compose/test-database.yaml",
        "compose/prod-database.yaml",
        "haproxy/haproxy.cfg",
    )
    routes = Path("/opt/mate/proxy/maps/routes.map")
    wrapper = Path("/usr/local/sbin/mate-deploy")
    # 변경 전에 모든 부모·중간 디렉터리와 기존 파일을 검사한다.
    # root만 쓸 수 있는 부모를 확인하므로 비특권 사용자의 경로 교체도 차단한다.
    try:
        for path in [destination, *(path for path, _ in paths)]:
            validate_path(path, directory=True)
        for path in [*(destination / relative for relative in files), routes, wrapper]:
            validate_path(path, directory=False)
    except ValueError as error:
        parser.error(str(error))
    if wrapper.exists() and not args.update:
        parser.error("mate-deploy already exists. Review before replacing it.")
    # Only create the private state parent needed to acquire the first lock.
    ensure_directory(Path("/opt/mate/state"))
    os.chmod("/opt/mate/state", 0o700)
    with installation_guard(Path("/opt/mate/state"), Path("/var/lib/mate-pipelines")):
        publish_installation(source, destination, paths, files, routes, wrapper)
    print("Installed root-owned deployment files. No services or credentials were created.")


def publish_installation(source, destination, paths, files, routes, wrapper):
    for path, mode in paths:
        if path.is_symlink():
            raise RuntimeError("Refusing to follow an installation symlink.")
        ensure_directory(path)
        os.chmod(path, mode)
        os.chown(path, 0, 10001 if "/etc/mate/" in str(path) else 0)
    ensure_directory(destination)
    # 비밀값·빌드 산출물·__pycache__를 설치 대상에 포함하지 않는다.
    for relative in files:
        target = destination / relative
        ensure_directory(target.parent)
        if target.is_symlink():
            raise RuntimeError("Refusing to replace an installation symlink.")
        install_file(target, (source / relative).read_bytes(), 0o644)
    if not routes.exists():
        install_file(routes, (source / "haproxy/routes.map").read_bytes(), 0o600)
    ensure_directory(wrapper.parent)
    install_file(
        wrapper, b'#!/bin/sh\nexec /usr/bin/python3 -I /opt/mate/ops/deploy.py "$@"\n', 0o755
    )


if __name__ == "__main__":
    main()
