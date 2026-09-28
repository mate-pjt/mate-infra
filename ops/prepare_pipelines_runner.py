#!/usr/bin/python3 -I
"""root 소유 검토 snapshot에서 전용 runner 권한만 준비한다. 등록/실행/배포하지 않는다."""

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

USER = "mate-pipelines-deploy"
HOME = Path("/var/lib/mate-actions-pipelines")
RUNNER = HOME / "runner"
SOURCE = Path(__file__).resolve().parent
DESTINATION = Path("/opt/mate/ops")
STATE = Path("/var/lib/mate-pipelines")
CONFIG = Path("/etc/mate/pipelines")
SERVICE = "mate-pipelines-runner.service"
UNIT = Path("/etc/systemd/system") / SERVICE
COMMAND = Path("/usr/local/sbin/mate-deploy-pipelines")
SUDOERS = Path("/etc/sudoers.d/mate-deploy-pipelines")
FILES = (
    "deploy_pipelines.py",
    "compose/pipelines.yaml",
    "airflow_runtime/close_admission.sql",
    "airflow_runtime/open_admission.sql",
    "airflow_runtime/readiness.py",
)
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"}


def command(*args, input_text=None):
    """명령 출력/기존 credential을 노출하지 않으며 환경을 고정한다."""
    try:
        result = subprocess.run(
            list(args), input=input_text, capture_output=True, text=True, env=ENV, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("Preparation command could not complete; details suppressed.") from None
    if result.returncode:
        raise RuntimeError("Preparation command failed; details suppressed.")
    return result.stdout


def metadata(path):
    """symlink를 따라가지 않고 누락을 구분한다."""
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def safe_path(path, directory=False, optional=False):
    """root 소유·비쓰기 조상 아래 regular 파일/디렉터리만 허용한다."""
    for current in (*reversed(path.parents), path):
        info = metadata(current)
        if info is None and current == path and optional:
            return False
        expected = stat.S_ISDIR if current != path or directory else stat.S_ISREG
        if info is None or not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("Unsafe/missing root-owned preparation path.")
        if current == path and not directory and info.st_nlink != 1:
            raise RuntimeError("Hard-linked input is not supported.")
    return True


def sudoers_content():
    """고정 명령 하나만 위임하고 digest 검사는 root 소유 엔진이 수행한다."""
    return f"{USER} ALL=(root:root) NOPASSWD:NOSETENV: {COMMAND}\n".encode()


def validate_effective_sudo(*, granted):
    """보조그룹뿐 아니라 사용자/ALL 규칙에서 상속한 sudo 확장 권한도 거절한다."""
    result = subprocess.run(
        ["/usr/bin/sudo", "-l", "-U", USER],
        capture_output=True,
        text=True,
        env=ENV,
        timeout=30,
    )
    output = result.stdout + result.stderr
    # sudo-rs 0.2.13은 명시적인 '권한 없음' 조회도 exit 0을 반환한다.
    # 종료 코드만으로 성공 처리하지 않고, 다른 권한/오류가 섞이지 않은 한 줄만 인정한다.
    if (
        result.returncode in {0, 1}
        and not granted
        and (bool(result.stdout.strip()) != bool(result.stderr.strip()))
        and re.fullmatch(
            rf"(?:User|user) {re.escape(USER)} "
            r"(?:is not allowed to run sudo|may not run sudo) on [A-Za-z0-9][A-Za-z0-9_.-]*\.?",
            output.strip(),
        )
    ):
        return
    header = re.search(rf"User {re.escape(USER)} may run the following commands[^\n]*:\n", output)
    if result.returncode != 0 or header is None:
        raise RuntimeError("Cannot verify effective runner sudo policy; fail closed.")
    entries = [line.strip() for line in output[header.end() :].splitlines() if line.strip()]
    if not granted or len(entries) != 1:
        raise RuntimeError("Unexpected inherited runner sudo permission.")
    match = re.fullmatch(r"\(root\s*:\s*root\)\s+((?:[A-Z]+:\s*)+)(\S+)", entries[0])
    if (
        match is None
        or set(re.findall(r"([A-Z]+):", match[1])) != {"NOPASSWD", "NOSETENV"}
        or match[2] != str(COMMAND)
    ):
        raise RuntimeError("Runner has broader or unrecognized effective sudo permissions.")


def account():
    """중복 UID/GID, 보조그룹, docker/root 그룹, 로그인 shell을 거절한다."""
    users, groups = pwd.getpwall(), grp.getgrall()
    matches = [entry for entry in users if entry.pw_name == USER]
    private = [entry for entry in groups if entry.gr_name == USER]
    if not matches and not private:
        return None
    if len(matches) != 1 or len(private) != 1:
        raise RuntimeError("Incomplete runner account; no automatic repair.")
    user, group = matches[0], private[0]
    if (
        user.pw_uid in {0, 10001, 50000}
        or group.gr_gid in {0, 10001, 50000}
        or user.pw_gid != group.gr_gid
        or user.pw_dir != str(HOME)
        or user.pw_shell != "/usr/sbin/nologin"
        or set(group.gr_mem) - {USER}
        or any(
            x.pw_name != USER and (x.pw_uid == user.pw_uid or x.pw_gid == user.pw_gid)
            for x in users
        )
        or any(x.gr_name != USER and (x.gr_gid == user.pw_gid or USER in x.gr_mem) for x in groups)
        or set(os.getgrouplist(USER, user.pw_gid)) != {user.pw_gid}
        or command("/usr/bin/passwd", "--status", USER).split()[:2] != [USER, "L"]
    ):
        raise RuntimeError("Existing runner account does not match private policy.")
    return user


def service_active():
    """같은 이름의 다른 unit/drop-in을 기존 승인 서비스로 오인하지 않는다."""
    output = command(
        "/usr/bin/systemctl",
        "show",
        SERVICE,
        "--no-pager",
        "--property=LoadState,ActiveState,FragmentPath,DropInPaths",
    )
    pairs = [line.split("=", 1) for line in output.splitlines()]
    if any(len(pair) != 2 for pair in pairs) or len(pairs) != 4:
        raise RuntimeError("Cannot verify runner unit state.")
    values = dict(pairs)
    if set(values) != {"LoadState", "ActiveState", "FragmentPath", "DropInPaths"}:
        raise RuntimeError("Unknown runner unit properties.")
    if values["DropInPaths"] or values["ActiveState"] not in {"inactive", "failed", "active"}:
        raise RuntimeError("Runner overrides or transition state require manual inspection.")
    if values["LoadState"] == "loaded":
        if values["FragmentPath"] != str(UNIT):
            raise RuntimeError("Runner unit location differs from reviewed installation.")
    elif (
        values["LoadState"] != "not-found"
        or values["FragmentPath"]
        or values["ActiveState"] != "inactive"
    ):
        raise RuntimeError("Unexpected runner unit load state.")
    return values["ActiveState"] == "active"


def publish(path, content, mode):
    """존재하는 파일을 덮어쓰지 않고 root 소유 파일을 원자적으로 게시한다."""
    if path.exists():
        raise RuntimeError("Preparation never overwrites existing files.")
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path, follow_symlinks=False)
    finally:
        os.unlink(temporary)


def prepare(apply=False):
    """읽기 전용 preflight 후 --apply에서만 계정/검토 파일을 설치한다."""
    if sys.platform != "linux" or os.geteuid() != 0:
        raise RuntimeError("Run the reviewed root-owned snapshot on the Linux VM.")
    if SOURCE == DESTINATION:
        raise RuntimeError("Use a separate reviewed root-owned installation snapshot.")
    for relative in (*FILES, f"systemd/{SERVICE}"):
        safe_path(SOURCE / relative)
    payloads = {DESTINATION / name: (SOURCE / name).read_bytes() for name in FILES}
    payloads[COMMAND] = (SOURCE / "deploy_pipelines.py").read_bytes()
    if not payloads[COMMAND].startswith(b"#!/usr/bin/python3 -I\n"):
        raise RuntimeError("Deployment engine must use isolated absolute Python.")
    payloads[UNIT] = (SOURCE / f"systemd/{SERVICE}").read_bytes()
    payloads[SUDOERS] = sudoers_content()
    user = account()
    if user is not None:
        validate_effective_sudo(granted=metadata(SUDOERS) is not None)
    home_exists = metadata(HOME) is not None
    if home_exists:
        if user is None:
            raise RuntimeError("Runner home exists without the private account.")
        for path in (HOME, RUNNER):
            info = metadata(path)
            if (
                info is None
                or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != user.pw_uid
                or info.st_gid != user.pw_gid
                or stat.S_IMODE(info.st_mode) != 0o700
            ):
                raise RuntimeError("Unexpected runner home; no recursive ownership repair.")
    parents = [
        DESTINATION,
        DESTINATION / "compose",
        DESTINATION / "airflow_runtime",
        STATE,
        STATE / "backups",
        CONFIG,
    ]
    missing_dirs = []
    for path in parents:
        # Two new nested children may depend on a parent that is created later.
        if path.parent in missing_dirs and metadata(path) is None:
            missing_dirs.append(path)
        elif not safe_path(path, directory=True, optional=True):
            missing_dirs.append(path)
    pending = {}
    for path, content in payloads.items():
        mode = 0o440 if path == SUDOERS else 0o755 if path == COMMAND else 0o644
        if path.parent in missing_dirs and metadata(path) is None:
            pending[path] = (content, mode)
        elif not safe_path(path, optional=True):
            pending[path] = (content, mode)
        elif path.read_bytes() != content or stat.S_IMODE(path.stat().st_mode) != mode:
            raise RuntimeError("Existing managed file differs; explicit upgrade review required.")
    active = service_active()
    if active and (pending or missing_dirs or not home_exists):
        raise RuntimeError("Runner service is active/unknown; no preparation changes.")
    command("/usr/sbin/visudo", "--check")
    command("/usr/sbin/visudo", "--check", "--file=-", input_text=sudoers_content().decode())
    logs = STATE / "logs"
    info = metadata(logs)
    if info and (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 50000
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) != 0o750
    ):
        raise RuntimeError("Unexpected log directory; do not repair recursively.")
    if not apply:
        print("CHECKED: no runner, service, credentials, metadata, or deployment changes.")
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
            raise RuntimeError("Created account could not be verified.")
        validate_effective_sudo(granted=False)
    if not home_exists:
        HOME.mkdir(mode=0o700)
        RUNNER.mkdir(mode=0o700)
        os.chown(RUNNER, user.pw_uid, user.pw_gid)
        os.chown(HOME, user.pw_uid, user.pw_gid)
    for path in missing_dirs:
        path.mkdir(mode=0o700 if path in {CONFIG, STATE / "backups"} else 0o755)
    if info is None:
        logs.mkdir(mode=0o750)
        os.chown(logs, 50000, 0)
    # The permission grant is published last; failures before it cannot grant root capability.
    for path in [p for p in pending if p != SUDOERS] + ([SUDOERS] if SUDOERS in pending else []):
        publish(path, *pending[path])
    validate_effective_sudo(granted=True)
    print(
        "PREPARED: files/account only. No download, registration, service start, secrets, DB, or deployment."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    try:
        prepare(parser.parse_args().apply)
    except Exception:
        raise SystemExit(
            "Pipelines runner preparation refused; inspect reviewed root-owned inputs."
        ) from None
