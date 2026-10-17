#!/usr/bin/env python3
"""prod runner의 로컬 계정·디렉터리·제한 권한만 준비한다. 기본값은 읽기 전용이다.

검토한 ops 디렉터리에서 Linux root로 실행한다. runner 다운로드·등록·서비스 시작·
배포는 수행하지 않으며 기존 test runner와 신원/registry 자격증명은 건드리지 않는다.
"""

import argparse
import grp
import os
import pwd
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

USER = "mate-runner-prod"
HOME = Path("/var/lib/mate-actions-prod")
RUNNER = HOME / "runner"
SERVICE = "mate-actions-runner-prod.service"
UNIT = Path("/etc/systemd/system") / SERVICE
SUDOERS = Path("/etc/sudoers.d/mate-deploy-prod")
WRAPPER = Path("/usr/local/sbin/mate-deploy")
PROD_WRAPPER = Path("/usr/local/sbin/mate-deploy-prod")
INSTALLED_OPS = Path("/opt/mate/ops")
SOURCE_OPS = Path(__file__).resolve().parent
DEPENDENCIES = (
    "deploy.py",
    "backend_maintenance.py",
    "deploy_pipelines.py",
    "airflow_runtime/close_admission.sql",
    "airflow_runtime/open_admission.sql",
    "airflow_runtime/readiness.py",
    "compose/backend.yaml",
    "compose/backend-test.yaml",
    "runtime/logback-spring.xml",
)
WRAPPER_CONTENT = b'#!/bin/sh\nexec /usr/bin/python3 -I /opt/mate/ops/deploy.py "$@"\n'
COMMAND_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"}


def sudoers_content() -> bytes:
    # 인자 없는 sudoers 명령은 모든 argv를 허용한다. root 소유 wrapper가 인자를 검증한다.
    # sudo-rs와 C sudo의 인자 패턴 해석 차이에 의존하지 않는다.
    return (
        "# Managed by Mate ops/prepare_prod_runner.py; reviewed prod deployment only.\n"
        f"{USER} ALL=(root:root) NOPASSWD:NOSETENV: {PROD_WRAPPER}\n"
    ).encode("ascii")


def prod_wrapper_content() -> bytes:
    source = SOURCE_OPS / "deploy_prod.py"
    info = metadata(source)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RuntimeError("Reviewed deploy_prod.py must be a regular file.")
    content = source.read_bytes()
    if not content.startswith(b"#!/usr/bin/python3 -I\n"):
        raise RuntimeError(
            "Reviewed prod wrapper must use the absolute isolated Python interpreter."
        )
    return content


def unit_content() -> bytes:
    # NoNewPrivileges/ProtectHome는 자식 sudo와 root registry 인증도 제한하므로 사용하지 않는다.
    # root가 runner 소유 svc.sh를 실행하지 않고 systemd가 아래 명령을 비특권 계정으로 실행한다.
    return (
        "[Unit]\n"
        "Description=Mate backend production deployment runner\n"
        "Wants=network-online.target\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        f"User={USER}\nGroup={USER}\n"
        f"WorkingDirectory={RUNNER}\nEnvironment=HOME={HOME}\n"
        "UMask=0077\n"
        f"ExecStart={RUNNER}/runsvc.sh\n"
        "KillMode=process\nKillSignal=SIGTERM\nTimeoutStopSec=30min\n"
        "Restart=on-failure\nRestartSec=5s\n\n"
        "[Install]\nWantedBy=multi-user.target\n"
    ).encode("ascii")


def command(*args: str, input_text: str | None = None) -> str:
    """하위 프로세스 출력에 민감한 기존 설정이 섞여도 그대로 노출하지 않는다."""
    try:
        result = subprocess.run(
            list(args),
            input=input_text,
            capture_output=True,
            text=True,
            env=COMMAND_ENV,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError(f"Required command could not run: {args[0]}") from None
    if result.returncode:
        raise RuntimeError(f"Required command failed: {args[0]}; details suppressed.")
    return result.stdout


def metadata(path: Path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def validate_sudo_implementation() -> None:
    # 확인한 sudo-rs와 C sudo에서 인자 없는 고정 명령 경로만 허용한다.
    # 검증하지 않은 구현은 문법 검사 성공만으로 지원한다고 판단하지 않는다.
    version = command("/usr/bin/sudo", "--version")
    first_line = version.splitlines()[0] if version.splitlines() else ""
    is_c_sudo = re.fullmatch(r"Sudo version [0-9]+\.[0-9]+\.[0-9]+(?:p[0-9]+)?", first_line)
    if first_line not in {"sudo-rs 0.2.13", "sudo-rs 0.2.13-0ubuntu1.2"} and is_c_sudo is None:
        raise RuntimeError(
            "Unsupported sudo implementation: verify fixed-command policy support before use. "
            "No preparation changes were made."
        )


def validate_root_path(path: Path, *, directory: bool, required: bool = True) -> bool:
    """누락 가능한 마지막 대상 외에는 root만 쓸 수 있는 실재 경로여야 한다."""
    for entry in (*reversed(path.parents), path):
        info = metadata(entry)
        if info is None:
            if entry == path and not required:
                return False
            raise RuntimeError(f"Required root path is missing: {entry}")
        is_directory = entry != path or directory
        valid_type = stat.S_ISDIR if is_directory else stat.S_ISREG
        if (
            not valid_type(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o022
            or (not is_directory and info.st_nlink != 1)
        ):
            raise RuntimeError(f"Unsafe root path: {entry}")
    return True


def account():
    users = pwd.getpwall()
    groups = grp.getgrall()
    matches = [entry for entry in users if entry.pw_name == USER]
    private_groups = [entry for entry in groups if entry.gr_name == USER]
    if not matches and not private_groups:
        return None
    if len(matches) != 1 or len(private_groups) != 1:
        raise RuntimeError("Existing prod runner account/private group is incomplete.")
    user, group = matches[0], private_groups[0]
    if (
        user.pw_uid in {0, 10001}
        or group.gr_gid in {0, 10001}
        or user.pw_gid != group.gr_gid
        or user.pw_dir != str(HOME)
        or user.pw_shell != "/usr/sbin/nologin"
        or any(entry.pw_name != USER and entry.pw_uid == user.pw_uid for entry in users)
        or any(entry.pw_name != USER and entry.pw_gid == user.pw_gid for entry in users)
        or any(entry.gr_name != USER and entry.gr_gid == user.pw_gid for entry in groups)
        or set(group.gr_mem) - {USER}
        or any(entry.gr_name != USER and USER in entry.gr_mem for entry in groups)
        or set(os.getgrouplist(USER, user.pw_gid)) != {user.pw_gid}
    ):
        raise RuntimeError(
            "Existing prod runner account or groups do not match the private policy."
        )
    password_status = command("/usr/bin/passwd", "--status", USER).split()
    if len(password_status) < 2 or password_status[:2] != [USER, "L"]:
        raise RuntimeError("Existing prod runner account must have a locked password.")
    return user


def validate_runner_home(user) -> bool:
    validate_root_path(HOME.parent, directory=True)
    info = metadata(HOME)
    if info is None:
        return False
    if user is None:
        raise RuntimeError("Runner home exists without the expected account; inspect it manually.")
    for path in (HOME, RUNNER):
        info = metadata(path)
        if (
            info is None
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != user.pw_uid
            or info.st_gid != user.pw_gid
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise RuntimeError(
                f"Unexpected runner directory; no ownership repair attempted: {path}"
            )
    # 내부 등록·credential 파일은 읽거나 수정하지 않는다.
    return True


def validate_deployment() -> None:
    validate_root_path(WRAPPER, directory=False)
    if WRAPPER.read_bytes() != WRAPPER_CONTENT or not WRAPPER.stat().st_mode & stat.S_IXUSR:
        raise RuntimeError("Installed deployment wrapper does not match the reviewed wrapper.")
    if SOURCE_OPS == INSTALLED_OPS:
        raise RuntimeError(
            "Run from the reviewed ops copy, not the installed deployment directory."
        )
    for relative in DEPENDENCIES:
        source, installed = SOURCE_OPS / relative, INSTALLED_OPS / relative
        source_info = metadata(source)
        if (
            source_info is None
            or not stat.S_ISREG(source_info.st_mode)
            or source_info.st_nlink != 1
        ):
            raise RuntimeError(f"Reviewed deployment input must be a regular file: {relative}")
        validate_root_path(installed, directory=False)
        if source.read_bytes() != installed.read_bytes():
            raise RuntimeError(f"Installed deployment file differs from reviewed ops: {relative}")
    for relative in ("state", "proxy/maps", "proxy/run"):
        validate_root_path(INSTALLED_OPS.parent / relative, directory=True)
    validate_root_path(INSTALLED_OPS.parent / "proxy/maps/routes.map", directory=False)


def validate_managed_file(path: Path, expected: bytes, mode: int) -> bool:
    if not validate_root_path(path, directory=False, required=False):
        return False
    info = path.lstat()
    if info.st_gid != 0 or stat.S_IMODE(info.st_mode) != mode or path.read_bytes() != expected:
        raise RuntimeError(f"Existing managed file differs; inspect it before changing it: {path}")
    return True


def service_active() -> bool:
    output = command(
        "/usr/bin/systemctl",
        "show",
        SERVICE,
        "--no-pager",
        "--property=LoadState,ActiveState,FragmentPath,DropInPaths",
    )
    properties = {}
    for line in output.splitlines():
        name, separator, value = line.partition("=")
        if not separator or name in properties:
            raise RuntimeError("Cannot verify the existing prod runner service.")
        properties[name] = value
    if (
        set(properties) != {"LoadState", "ActiveState", "FragmentPath", "DropInPaths"}
        or properties["LoadState"] not in {"loaded", "not-found"}
        or properties["ActiveState"]
        not in {"active", "activating", "deactivating", "reloading", "inactive", "failed"}
        or properties["DropInPaths"]
        or (properties["LoadState"] == "loaded" and properties["FragmentPath"] != str(UNIT))
        or (
            properties["LoadState"] == "not-found"
            and (properties["FragmentPath"] or properties["ActiveState"] != "inactive")
        )
    ):
        raise RuntimeError(
            "Existing prod runner service has unexpected state, location or overrides."
        )
    return properties["ActiveState"] not in {"inactive", "failed"}


def publish_file(path: Path, content: bytes, mode: int) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            os.fchown(stream.fileno(), 0, 0)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def create_home(user) -> None:
    # 부모 /var/lib는 root 소유다. runner가 접근하기 전에 트리를 만든 뒤 마지막에 HOME을 양도한다.
    # 기존 runner 소유 경로 아래에서는 root로 파일 생성/chown을 하지 않는다.
    HOME.mkdir(mode=0o700)
    os.chmod(HOME, 0o700)
    RUNNER.mkdir(mode=0o700)
    os.chmod(RUNNER, 0o700)
    os.chown(RUNNER, user.pw_uid, user.pw_gid)
    os.chown(HOME, user.pw_uid, user.pw_gid)


def prepare(*, apply: bool) -> None:
    if sys.platform != "linux" or os.geteuid() != 0:
        raise RuntimeError("Run with sudo on the Linux VM; default execution is read-only.")
    validate_sudo_implementation()
    policy, unit, prod_wrapper = sudoers_content(), unit_content(), prod_wrapper_content()
    validate_deployment()
    user = account()
    home_exists = validate_runner_home(user)
    unit_exists = validate_managed_file(UNIT, unit, 0o644)
    prod_wrapper_exists = validate_managed_file(PROD_WRAPPER, prod_wrapper, 0o755)
    policy_exists = validate_managed_file(SUDOERS, policy, 0o440)
    if user is None and (unit_exists or prod_wrapper_exists or policy_exists):
        raise RuntimeError(
            "Managed files exist without the expected account; inspect them manually."
        )
    active = service_active()
    if active and not (
        user is not None and home_exists and unit_exists and prod_wrapper_exists and policy_exists
    ):
        raise RuntimeError(
            "Prod runner is active; preparation changes require a reviewed stop first."
        )
    # stdin 검증은 임시 파일/계정 생성보다 먼저 끝난다. 기존 sudoers 구문도 먼저 검사한다.
    command("/usr/sbin/visudo", "--check")
    command("/usr/sbin/visudo", "--check", "--file=-", input_text=policy.decode("ascii"))
    if not apply:
        print("CHECKED: prod runner preparation only; no account, file or service changes.")
        return
    if user is None:
        command(
            "/usr/sbin/useradd",
            "--system",
            "--user-group",
            "--no-create-home",
            "--home-dir",
            str(HOME),
            "--shell",
            "/usr/sbin/nologin",
            "--password",
            "!",
            USER,
        )
        user = account()
        if user is None:
            raise RuntimeError(
                "Created account could not be verified; no deployment grant installed."
            )
    if not home_exists:
        create_home(user)
    if not unit_exists:
        publish_file(UNIT, unit, 0o644)
    if not prod_wrapper_exists:
        publish_file(PROD_WRAPPER, prod_wrapper, 0o755)
    # root 권한은 모든 준비가 끝난 후 마지막에 게시한다.
    if not policy_exists:
        publish_file(SUDOERS, policy, 0o440)
    print(
        "PREPARED: dedicated prod account, directories, service definition and digest-only sudo. "
        "No runner download, registration, service start/restart, credentials or deployment."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="검증 후 로컬 준비 파일/계정만 생성")
    args = parser.parse_args()
    try:
        prepare(apply=args.apply)
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    except (OSError, KeyError, ValueError):
        raise SystemExit("Prod runner preparation failed; sensitive details suppressed.") from None


if __name__ == "__main__":
    main()
