#!/usr/bin/python3 -I
"""root 검토본으로 Backend FAB 계정을 준비한다. SSM/서비스는 변경하지 않는다."""

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path("/opt/mate/ops")
SELF = ROOT / "prepare_backend_airflow_auth.py"
RUNTIME = ROOT / "airflow_runtime/backend_auth.py"
STATE = Path("/var/lib/mate-pipelines")
DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C"}
REPOSITORY = "ghcr.io/mate-pjt/mate-pipelines"
METADATA_IMAGE = (
    "postgres:16-bookworm@sha256:bb3e1a57e5407e0a5280b4211980a5e537f4abd234a87014ac979849a78dd825"
)
# Explicit projection: never read container environment/secret values into this process.
INSPECT = """{"id":{{json .Id}},"name":{{json .Name}},"image":{{json .Config.Image}},
"image_id":{{json .Image}},"running":{{json .State.Running}},
"paused":{{json .State.Paused}},"restarting":{{json .State.Restarting}},
"project":{{json (index .Config.Labels "com.docker.compose.project")}},
"service":{{json (index .Config.Labels "com.docker.compose.service")}},
"user":{{json .Config.User}},"read_only":{{json .HostConfig.ReadonlyRootfs}},
"mounts":{{json .Mounts}}}"""
RESULTS = {"verified", "created", "missing", "refused", "incomplete"}
PREPARING_PHASE = "backend-auth-preparing"


def root_path(path, *, directory=False, private=False):
    """symlink/hardlink와 root 외 쓰기 가능한 조상을 거절한다."""
    for current in (*reversed(path.parents), path):
        info = current.lstat()
        expected = stat.S_ISDIR if current != path or directory else stat.S_ISREG
        if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("Unsafe root-owned path.")
        if current == path and not directory and info.st_nlink != 1:
            raise RuntimeError("Hard-linked input refused.")
        if current == path and private and info.st_mode & 0o077:
            raise RuntimeError("Private file permissions refused.")


def docker(*args, stdin=None):
    """고정 socket/환경만 사용하고 Docker 및 자식 출력은 호출자에게 노출하지 않는다."""
    try:
        result = subprocess.run(
            [*DOCKER, *args], input=stdin, capture_output=True, env=ENV, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("Command outcome unknown; inspect preparation state.") from None
    if result.returncode:
        raise RuntimeError("Command failed; output suppressed.") from None
    return result.stdout


def atomic_state(path, value):
    """root 상태 파일과 그 디렉터리를 fsync한 뒤에만 다음 단계로 진행한다."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def checkpoint(value):
    """관리 도구 재시도와 수동 복구에 필요한 비밀 없는 단계를 보존한다."""
    atomic_state(STATE / "backend-auth.json", value)


def deployment_state():
    record = STATE / "deployment.json"
    root_path(record, private=True)
    return json.loads(record.read_text())


def deployment(*, expected_state=None):
    """완료된 배포 기록과 네 개 고정 컨테이너의 실제 image ID를 대조한다."""
    state = deployment_state()
    if expected_state is not None and state != expected_state:
        raise RuntimeError("Deployment checkpoint changed during preparation.")
    image = state.get("image", "")
    if (
        state.get("phase") != (PREPARING_PHASE if expected_state is not None else "ready")
        or state.get("admission_closed") is not True
        or not isinstance(image, str)
        or re.fullmatch(re.escape(REPOSITORY) + r"@sha256:[0-9a-f]{64}", image) is None
    ):
        raise RuntimeError("Completed deployment with closed admission required.")
    image_info = json.loads(
        docker(
            "image",
            "inspect",
            "--format",
            "[{{json .Id}},{{json .Os}},{{json .Architecture}}]",
            image,
        )
    )
    if image_info[1:] != ["linux", "amd64"]:
        raise RuntimeError("Verified Linux amd64 deployment required.")
    identifiers = (
        docker("ps", "-aq", "--filter", "label=com.docker.compose.project=mate-pipelines")
        .decode()
        .split()
    )
    containers = {}
    for identifier in identifiers:
        info = json.loads(docker("inspect", "--format", INSPECT, identifier))
        service = info["service"]
        if (
            service not in {"api", "scheduler", "processor", "metadata"}
            or service in containers
            or info["name"] != "/mate-pipelines-" + service
            or info["project"] != "mate-pipelines"
            or not info["running"]
            or info["paused"]
            or info["restarting"]
        ):
            raise RuntimeError("Container identity/state mismatch.")
        if service == "metadata":
            if info["image"] != METADATA_IMAGE:
                raise RuntimeError("Metadata image mismatch.")
        elif (
            info["image"] != image
            or info["image_id"] != image_info[0]
            or info["user"] != "50000:0"
            or info["read_only"] is not True
            or not safe_runtime_mounts(info["mounts"])
        ):
            raise RuntimeError("Runtime image/security mismatch.")
        containers[service] = info["id"]
    if set(containers) != {"api", "scheduler", "processor", "metadata"}:
        raise RuntimeError("Complete runtime required.")
    return image, containers


def safe_runtime_mounts(mounts):
    """실행 코드/패키지 위에 volume을 씌운 컨테이너를 승인 이미지로 오인하지 않는다."""
    logs = False
    for mount in mounts:
        destination = mount["Destination"]
        if destination == "/opt/airflow/logs":
            if mount["Type"] != "bind" or mount["Source"] != "/var/lib/mate-pipelines/logs":
                return False
            logs = True
        elif destination == "/opt/mate/releases":
            # 배포가 승인된 이미지에서 꺼낸 수집 코드다. 이 도구는 이미지 안의 코드만 실행한다.
            if (
                mount["Type"] != "bind"
                or mount["Source"] != "/var/lib/mate-pipelines/releases"
                or mount["RW"]
            ):
                return False
        elif destination not in {"/tmp", "/opt/airflow"} or mount["Type"] != "tmpfs":
            return False
    return logs


def prepare(*, apply, password_stream):
    """배포 lock 아래 검증된 코드만 고정 API 컨테이너 ID에 실행한다."""
    for path in (SELF, RUNTIME):
        root_path(path)
    root_path(STATE, directory=True)
    lock = STATE / "deployment.lock"
    # A completed deployment already owns this inode. Never replace/unlink it.
    root_path(lock, private=True)
    descriptor = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "r+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = STATE / "backend-auth.json"
        if journal.exists() or journal.is_symlink():
            root_path(journal, private=True)
            if json.loads(journal.read_text()).get("phase") != "complete":
                raise RuntimeError("Previous preparation requires operator inspection.")
        image, containers = deployment()
        previous = deployment_state()
        if (
            previous.get("phase") != "ready"
            or previous.get("image") != image
            or previous.get("admission_closed") is not True
        ):
            raise RuntimeError("Deployment changed before preparation.")
        source = RUNTIME.read_text()
        if password_stream.isatty():
            raise RuntimeError("Provide the password through a protected input stream.")
        password = password_stream.read(1026)
        value = password.removesuffix(b"\n")
        if not 32 <= len(value) <= 1024 or any(c < 32 or c > 126 for c in value):
            raise RuntimeError("Invalid password input; value suppressed.")
        operation = uuid.uuid4().hex
        record = {
            "phase": "started",
            "image": image,
            "container": containers["api"],
            "operation": operation,
            "deployment_before": previous,
        }
        guarded = previous | {"phase": PREPARING_PHASE, "backend_auth_operation": operation}
        # Persist the recovery copy before blocking deployments. No child can start until
        # both files are durable. A lost host/CLI lock must never make deployment safe.
        checkpoint(record)
        if deployment_state() != previous:
            raise RuntimeError("Deployment changed before preparation checkpoint.")
        atomic_state(STATE / "deployment.json", guarded)
        result = json.loads(
            docker(
                "exec",
                "-i",
                "--user",
                "50000:0",
                containers["api"],
                "/home/airflow/.local/bin/python",
                "-I",
                "-c",
                source,
                "--apply" if apply else "--check",
                stdin=value,
            )
        )
        if not isinstance(result, dict) or set(result) != {"status"}:
            raise RuntimeError("Unknown preparation result.")
        status = result["status"]
        if status not in RESULTS:
            raise RuntimeError("Unknown preparation status.")
        # Attached docker exec returns zero only after the child exits. Output alone,
        # timeout, nonzero exit, or an unknown payload never permits restoration.
        if deployment(expected_state=guarded) != (image, containers):
            raise RuntimeError("Deployment changed during preparation.")
        checkpoint(
            record
            | {"phase": "incomplete" if status == "incomplete" else "complete", "status": status}
        )
        if status != "incomplete":
            if deployment_state() != guarded:
                raise RuntimeError("Deployment checkpoint changed before restoration.")
            # Restore last, including original backup/admission metadata. If interrupted
            # before this durable write, the existing deploy engine still fails closed.
            atomic_state(STATE / "deployment.json", previous)
        return status


def main():
    """임의 옵션/경로를 받지 않고 실패 원문을 출력하지 않는다."""
    try:
        if (
            sys.platform != "linux"
            or os.geteuid() != 0
            or Path(__file__).absolute() != SELF
            or sys.argv[1:] not in ([], ["--check"], ["--apply"])
        ):
            raise RuntimeError("Use the reviewed installed Linux root command.")
        os.chdir("/")
        os.umask(0o077)
        status = prepare(apply=sys.argv[1:] == ["--apply"], password_stream=sys.stdin.buffer)
        print("Backend Airflow preparation: " + status + "; SSM unchanged.")
        return 0 if status in {"created", "verified"} else 1
    except Exception:
        print(
            "Backend Airflow preparation refused or incomplete; inspect root-owned state. "
            "Details suppressed; SSM unchanged.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
