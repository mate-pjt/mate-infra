#!/usr/bin/python3 -I
"""검토된 root 스냅샷에서 AI runner 로컬 권한만 준비한다. 기본은 검사 전용이다."""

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

USER = "mate-runner-ai"
HOME = Path("/var/lib/mate-actions-ai")
RUNNER = HOME / "runner"
OPS = Path("/opt/mate/ops")
SOURCE = Path(__file__).absolute().parent
DEPLOY = Path("/usr/local/sbin/mate-deploy-ai")
UNIT = Path("/etc/systemd/system/mate-ai-runner.service")
POLICY = Path("/etc/sudoers.d/mate-deploy-ai")
STATE = Path("/var/lib/mate-ai")
CONFIG = Path("/etc/mate/ai")
ENVIRONMENT = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"}


def sudoers_content() -> bytes:
    """sudo-rs 인자 패턴 대신 root Python 진입점에서 digest만 검사한다."""
    return (
        "# Managed AI digest-only deployment; no Docker or other deployment access.\n"
        f"{USER} ALL=(root:root) NOPASSWD:NOSETENV: {DEPLOY}\n"
    ).encode()


def metadata(path):
    """심볼릭 링크를 따라가지 않고 존재 여부를 확인한다."""
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def trusted(path: Path, *, directory=False, optional=False):
    """선행 부모까지 root 전용 쓰기 경계를 유지한다."""
    for entry in (*reversed(path.parents), path):
        info = metadata(entry)
        if info is None and optional:
            return False
        is_directory = entry != path or directory
        predicate = stat.S_ISDIR if is_directory else stat.S_ISREG
        if (
            info is None
            or not predicate(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o022
            or (not is_directory and info.st_nlink != 1)
        ):
            raise RuntimeError("Unsafe root installation path; no automatic permission repair.")
    return True


def command(*args, input_text=None):
    """계정·서비스 진단 실패에 민감한 원문이 포함되어도 출력하지 않는다."""
    try:
        result = subprocess.run(
            list(args),
            input=input_text,
            text=True,
            capture_output=True,
            env=ENVIRONMENT,
            timeout=30,
            cwd="/",
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("AI runner preparation command failed; details suppressed.") from None
    if result.returncode:
        raise RuntimeError("AI runner preparation command failed; details suppressed.")
    return result.stdout


def account():
    """기존 계정의 임의 그룹·로그인·다른 UID 공유는 허용하지 않는다."""
    users, groups = pwd.getpwall(), grp.getgrall()
    matching = [item for item in users if item.pw_name == USER]
    private = [item for item in groups if item.gr_name == USER]
    if not matching and not private:
        return None
    if len(matching) != 1 or len(private) != 1:
        raise RuntimeError("Incomplete AI runner account; inspect manually.")
    user, group = matching[0], private[0]
    if (
        user.pw_uid in {0, 10001, 50000}
        or user.pw_gid in {0, 10001, 50000}
        or user.pw_gid != group.gr_gid
        or user.pw_dir != str(HOME)
        or user.pw_shell != "/usr/sbin/nologin"
        or any(
            item.pw_name != USER and (item.pw_uid == user.pw_uid or item.pw_gid == user.pw_gid)
            for item in users
        )
        or any(
            item.gr_name != USER and (item.gr_gid == user.pw_gid or USER in item.gr_mem)
            for item in groups
        )
        or set(group.gr_mem) - {USER}
        or set(os.getgrouplist(USER, user.pw_gid)) != {user.pw_gid}
        or command("/usr/bin/passwd", "--status", USER).split()[:2] != [USER, "L"]
    ):
        raise RuntimeError("AI runner account differs from the least-privilege policy.")
    return user


def runner_home(user):
    """기존 runner 소유 경로는 root로 고치거나 등록 파일을 읽지 않는다."""
    trusted(HOME.parent, directory=True)
    if metadata(HOME) is None:
        return False
    if user is None:
        raise RuntimeError("Runner home exists without the expected account.")
    for path in (HOME, RUNNER):
        info = metadata(path)
        if (
            info is None
            or not stat.S_ISDIR(info.st_mode)
            or (info.st_uid, info.st_gid) != (user.pw_uid, user.pw_gid)
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise RuntimeError("Existing AI runner home requires manual inspection.")
    return True


def managed(path, data, mode):
    """이미 설치된 파일은 동일할 때만 재사용하며 덮어쓰지 않는다."""
    if not trusted(path, optional=True):
        return False
    info = path.lstat()
    if info.st_gid != 0 or stat.S_IMODE(info.st_mode) != mode or path.read_bytes() != data:
        raise RuntimeError("Managed AI installation differs; review the upgrade separately.")
    return True


def publish(path, data, mode):
    """root 소유 부모에서만 원자적으로 파일을 게시한다."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchown(stream.fileno(), 0, 0)
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def installation_files():
    """실행 소스도 root 소유 스냅샷이어야 root TOCTOU 치환을 막을 수 있다."""
    if SOURCE == OPS:
        raise RuntimeError(
            "Run preparation from a reviewed root-owned snapshot, not installed ops."
        )
    mappings = [
        (SOURCE / "deploy_ai.py", DEPLOY, 0o755),
        (SOURCE / "compose/ai.yaml", OPS / "compose/ai.yaml", 0o644),
        (SOURCE / "systemd/mate-ai-runner.service", UNIT, 0o644),
    ]
    files = []
    for source, destination, mode in mappings:
        trusted(source)
        content = source.read_bytes()
        if source.name == "deploy_ai.py" and not content.startswith(b"#!/usr/bin/python3 -I\n"):
            raise RuntimeError("AI deploy entrypoint must use isolated system Python.")
        files.append((destination, content, mode))
    files.append((POLICY, sudoers_content(), 0o440))
    return files


def prepare(*, apply=False):
    """권한은 마지막에 부여하며 다운로드·등록·서비스 시작·배포는 하지 않는다."""
    if sys.platform != "linux" or os.geteuid() != 0:
        raise RuntimeError("Run as root on Linux; default mode is read-only.")
    trusted(Path(__file__).absolute())
    version = command("/usr/bin/sudo", "--version").splitlines()
    if not version or (
        version[0] not in {"sudo-rs 0.2.13", "sudo-rs 0.2.13-0ubuntu1.2"}
        and re.fullmatch(r"Sudo version [0-9]+\.[0-9]+\.[0-9]+(?:p[0-9]+)?", version[0]) is None
    ):
        raise RuntimeError("Unverified sudo implementation.")
    files = installation_files()
    required_parents = (
        Path("/opt"),
        Path("/etc/mate"),
        Path("/var/lib"),
        UNIT.parent,
        POLICY.parent,
        DEPLOY.parent,
    )
    for path in required_parents:
        trusted(path, directory=True)
    directories = (OPS.parent, OPS, OPS / "compose", CONFIG, STATE)
    for path in directories:
        if trusted(path, directory=True, optional=True) and path in {CONFIG, STATE}:
            if stat.S_IMODE(path.lstat().st_mode) != 0o700:
                raise RuntimeError("AI runtime config/state directories must have mode 0700.")
    existing = [managed(path, content, mode) for path, content, mode in files]
    # State is data rather than a managed template; never reset an existing deployment record.
    state_file = STATE / "deployment.json"
    state_exists = trusted(state_file, optional=True)
    if state_exists and stat.S_IMODE(state_file.lstat().st_mode) != 0o600:
        raise RuntimeError("Existing AI deployment state must have mode 0600.")
    user = account()
    home_exists = runner_home(user)
    if user is None and any(existing):
        raise RuntimeError("AI installation exists without its dedicated account.")
    service = command(
        "/usr/bin/systemctl",
        "show",
        UNIT.name,
        "--no-pager",
        "--property=LoadState,ActiveState,FragmentPath,DropInPaths",
    )
    properties = {}
    for line in service.splitlines():
        key, sep, value = line.partition("=")
        if not sep or key in properties:
            raise RuntimeError("Unknown AI runner service state.")
        properties[key] = value
    if (
        set(properties) != {"LoadState", "ActiveState", "FragmentPath", "DropInPaths"}
        or properties["LoadState"] not in {"loaded", "not-found"}
        or properties["DropInPaths"]
        or (properties["LoadState"] == "loaded" and properties["FragmentPath"] != str(UNIT))
        or (
            properties["LoadState"] == "not-found"
            and (properties["FragmentPath"] or properties["ActiveState"] != "inactive")
        )
        or properties["ActiveState"] not in {"active", "inactive", "failed"}
        or (
            properties["ActiveState"] == "active"
            and not (all(existing) and user and home_exists and state_exists)
        )
    ):
        raise RuntimeError("Existing AI runner service requires manual inspection; not modified.")
    command("/usr/sbin/visudo", "--check")
    command("/usr/sbin/visudo", "--check", "--file=-", input_text=sudoers_content().decode())
    if not apply:
        print(
            "CHECKED: AI runner preparation only; no writes, download, registration or deployment."
        )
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
                "Created account verification failed; no deployment privilege installed."
            )
    if not home_exists:
        HOME.mkdir(mode=0o700)
        RUNNER.mkdir(mode=0o700)
        os.chown(RUNNER, user.pw_uid, user.pw_gid)
        os.chown(HOME, user.pw_uid, user.pw_gid)
    for path in directories:
        if not path.exists():
            path.mkdir(mode=0o700 if path in {CONFIG, STATE} else 0o755)
    if not state_exists:
        publish(state_file, b'{"phase":"idle","current":null,"previous":null}\n', 0o600)
    # Policy is the last item. Partial failure never opens access to unfinished deployment inputs.
    for (path, content, mode), exists in zip(files, existing):
        if not exists:
            publish(path, content, mode)
    print(
        "PREPARED: AI account/files/digest-only sudo; no token, runner registration, service start or deployment."
    )


def main():
    """부작용은 명시적인 --apply 인자가 있을 때만 허용한다."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        os.umask(0o077)
        prepare(apply=args.apply)
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit(
            "AI runner preparation failed; details suppressed; preserve state for inspection."
        ) from None


if __name__ == "__main__":
    main()
