"""관리 경계 및 실제 고정 FAB의 허용/거절을 기존 DB와 격리해 검증한다."""

import base64
import fcntl
import io
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import deploy_pipelines as deploy
from ops import prepare_backend_airflow_auth as host
from ops.airflow_runtime import backend_auth as runtime

ROOT = Path(__file__).resolve().parents[1]
IMAGE = host.REPOSITORY + "@sha256:" + "a" * 64
PASSWORD = b"fixture-only-password-never-a-real-secret"
LOGS = {
    "Type": "bind",
    "Source": "/var/lib/mate-pipelines/logs",
    "Destination": "/opt/airflow/logs",
    "RW": True,
}
RELEASES = {
    "Type": "bind",
    "Source": "/var/lib/mate-pipelines/releases",
    "Destination": "/opt/mate/releases",
    "RW": False,
}


@pytest.fixture
def installed(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "STATE", tmp_path)
    monkeypatch.setattr(host, "RUNTIME", ROOT / "ops/airflow_runtime/backend_auth.py")
    monkeypatch.setattr(host, "root_path", lambda *a, **k: None)
    (tmp_path / "deployment.lock").touch(mode=0o600)
    (tmp_path / "deployment.json").write_text(
        json.dumps({"image": IMAGE, "phase": "ready", "admission_closed": True})
    )
    containers = {
        service: {
            "id": service + "-immutable-id",
            "name": "/mate-pipelines-" + service,
            "image": host.METADATA_IMAGE if service == "metadata" else IMAGE,
            "image_id": "sha256:fixture",
            "running": True,
            "paused": False,
            "restarting": False,
            "project": "mate-pipelines",
            "service": service,
            "user": "50000:0",
            "read_only": True,
            "mounts": [LOGS, RELEASES],
        }
        for service in ("api", "scheduler", "processor", "metadata")
    }
    calls = []

    def docker(*args, stdin=None):
        calls.append((args, stdin))
        if args[:2] == ("image", "inspect"):
            return b'["sha256:fixture","linux","amd64"]'
        if args[0] == "ps":
            return " ".join(containers).encode()
        if args[0] == "inspect":
            return json.dumps(containers[args[-1]]).encode()
        assert args[:5] == ("exec", "-i", "--user", "50000:0", "api-immutable-id")
        assert args[5:8] == ("/home/airflow/.local/bin/python", "-I", "-c")
        assert PASSWORD.decode() not in repr(args)
        assert stdin == PASSWORD
        return b'{"status":"verified"}'

    monkeypatch.setattr(host, "docker", docker)
    return tmp_path, containers, calls


def test_host_uses_stdin_fixed_identity_and_completed_checkpoint(installed):
    directory, _, calls = installed
    assert host.prepare(apply=False, password_stream=io.BytesIO(PASSWORD + b"\n")) == "verified"
    assert calls[-1][0][0] == "inspect"
    assert [call[0][-1] for call in calls if call[0][0] == "exec"] == ["--check"]
    state = (directory / "backend-auth.json").read_text()
    assert json.loads(state)["phase"] == "complete" and PASSWORD.decode() not in state
    assert (directory / "backend-auth.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "change",
    [
        {"phase": "migration-started"},
        {"admission_closed": False},
        {"image": "ghcr.io/mate-pjt/mate-pipelines:latest"},
        {"image": "untrusted@sha256:" + "a" * 64},
    ],
)
def test_incomplete_or_open_deployment_never_executes(installed, change):
    directory, _, calls = installed
    path = directory / "deployment.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | change))
    with pytest.raises(RuntimeError):
        host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD))
    assert not any(call[0][0] == "exec" for call in calls)


@pytest.mark.parametrize(
    "change",
    [
        {"name": "/wrong"},
        {"project": "other"},
        {"image_id": "other"},
        {"image": "mutable:tag"},
        {"running": False},
        {"paused": True},
        {"restarting": True},
        {"user": "0:0"},
        {"read_only": False},
        {"mounts": [{"Type": "bind", "Source": "/untrusted", "Destination": "/opt/mate/config"}]},
        {"mounts": [LOGS, RELEASES | {"RW": True}]},
        {"mounts": [LOGS, RELEASES | {"Source": "/untrusted"}]},
    ],
)
def test_container_mismatch_never_executes(installed, change):
    _, containers, calls = installed
    containers["api"].update(change)
    with pytest.raises(RuntimeError):
        host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD))
    assert not any(call[0][0] == "exec" for call in calls)


def test_lock_contention_never_reads_password_or_runs_docker(installed):
    directory, _, calls = installed
    with (directory / "deployment.lock").open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            host.prepare(apply=True, password_stream=None)
    assert calls == []


def test_unknown_exec_outcome_blocks_retry_without_exposing_output(installed, monkeypatch):
    directory, _, calls = installed
    original = host.docker

    def failed(*args, **kwargs):
        if args[0] == "exec":
            raise RuntimeError("Command outcome unknown")
        return original(*args, **kwargs)

    monkeypatch.setattr(host, "docker", failed)
    with pytest.raises(RuntimeError):
        host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD))
    assert json.loads((directory / "backend-auth.json").read_text())["phase"] == "started"
    calls.clear()
    with pytest.raises(RuntimeError, match="Previous preparation"):
        host.prepare(apply=True, password_stream=None)
    assert calls == []


@pytest.mark.parametrize("password", [b"short", PASSWORD + b"\n\n", b"x" * 1025, b"x" * 32 + b"\0"])
def test_invalid_password_never_reaches_child(installed, password):
    _, _, calls = installed
    with pytest.raises(RuntimeError):
        host.prepare(apply=True, password_stream=io.BytesIO(password))
    assert not any(call[0][0] == "exec" for call in calls)


@pytest.mark.parametrize("failure", ["nonzero", "timeout"])
def test_child_failure_and_sensitive_output_are_suppressed(monkeypatch, failure):
    def run(args, **kwargs):
        assert kwargs["env"] == host.ENV and kwargs["capture_output"] is True
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 60, output=PASSWORD, stderr=PASSWORD)
        return SimpleNamespace(returncode=1, stdout=PASSWORD, stderr=PASSWORD)

    monkeypatch.setattr(host.subprocess, "run", run)
    with pytest.raises(RuntimeError) as error:
        host.docker("exec", stdin=PASSWORD)
    assert PASSWORD.decode() not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "writable", "owner"])
def test_root_path_rejects_untrusted_script_metadata(monkeypatch, kind):
    def lstat(path):
        if path == Path("/opt/tool.py"):
            mode = 0o100644
            if kind == "symlink":
                mode = 0o120777
            elif kind == "writable":
                mode = 0o100664
            return SimpleNamespace(
                st_mode=mode,
                st_uid=1000 if kind == "owner" else 0,
                st_nlink=2 if kind == "hardlink" else 1,
            )
        return SimpleNamespace(st_mode=0o40755, st_uid=0, st_nlink=1)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(RuntimeError):
        host.root_path(Path("/opt/tool.py"))


@pytest.mark.parametrize("kind", ["ancestor-symlink", "ancestor-writable", "private-readable"])
def test_root_path_checks_ancestors_and_private_files(monkeypatch, kind):
    def lstat(path):
        mode = 0o100600 if path == Path("/safe/state.json") else 0o40755
        if path == Path("/safe") and kind == "ancestor-symlink":
            mode = 0o120777
        if path == Path("/safe") and kind == "ancestor-writable":
            mode = 0o40775
        if path == Path("/safe/state.json") and kind == "private-readable":
            mode = 0o100644
        return SimpleNamespace(st_mode=mode, st_uid=0, st_nlink=1)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(RuntimeError):
        host.root_path(Path("/safe/state.json"), private=True)


@pytest.mark.parametrize("kind", ["missing", "duplicate", "unknown", "metadata-digest", "arm64"])
def test_complete_fixed_container_set_and_platform_required(installed, monkeypatch, kind):
    _, containers, calls = installed
    original = host.docker
    if kind == "missing":
        del containers["processor"]
    elif kind in {"duplicate", "unknown"}:
        containers["extra"] = dict(containers["api"])
        if kind == "unknown":
            containers["extra"]["service"] = "other"
    elif kind == "metadata-digest":
        containers["metadata"]["image"] = "postgres:16-bookworm"
    else:

        def wrong_platform(*args, **kwargs):
            if args[:2] == ("image", "inspect"):
                return b'["sha256:fixture","linux","arm64"]'
            return original(*args, **kwargs)

        monkeypatch.setattr(host, "docker", wrong_platform)
    with pytest.raises(RuntimeError):
        host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD))
    assert not any(call[0][0] == "exec" for call in calls)


@pytest.mark.parametrize("status", ["started", "incomplete"])
def test_partial_preparation_blocks_check_and_apply(installed, status):
    directory, _, calls = installed
    (directory / "backend-auth.json").write_text(json.dumps({"phase": status}))
    for apply in (False, True):
        with pytest.raises(RuntimeError, match="Previous preparation"):
            host.prepare(apply=apply, password_stream=None)
    assert calls == []


def test_partial_child_result_records_recovery_gate(installed, monkeypatch):
    directory, _, calls = installed
    original = host.docker

    def partial(*args, **kwargs):
        result = original(*args, **kwargs)
        return b'{"status":"incomplete"}' if args[0] == "exec" else result

    monkeypatch.setattr(host, "docker", partial)
    assert host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD)) == "incomplete"
    assert json.loads((directory / "backend-auth.json").read_text())["phase"] == "incomplete"
    calls.clear()
    with pytest.raises(RuntimeError, match="Previous preparation"):
        host.prepare(apply=True, password_stream=None)
    assert calls == []


def assert_existing_deploy_fenced(directory, monkeypatch):
    """기존 배포 코드의 실제 진입점이 컨테이너 접근 전에 거절하는지 확인한다."""
    monkeypatch.setattr(deploy, "STATE", directory)
    monkeypatch.setattr(deploy, "root_path", lambda *a, **k: None)
    deployment = deploy.Deployment(IMAGE, {})

    def unexpected_containers():
        pytest.fail("Existing deploy passed its durable guard after unfinished auth preparation")

    monkeypatch.setattr(deployment, "containers", unexpected_containers)
    with pytest.raises(RuntimeError, match="incomplete"):
        deployment.run({})


@pytest.mark.parametrize("failure", ["timeout", "incomplete"])
def test_unfinished_auth_fences_existing_deployment_after_lock_release(
    installed, monkeypatch, failure
):
    directory, _, _ = installed
    original = host.docker

    def unfinished(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[0] == "exec":
            if failure == "timeout":
                raise RuntimeError("Command outcome unknown; synthetic child remains active")
            return b'{"status":"incomplete"}'
        return result

    monkeypatch.setattr(host, "docker", unfinished)
    if failure == "timeout":
        with pytest.raises(RuntimeError, match="outcome unknown"):
            host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD))
    else:
        assert host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD)) == "incomplete"
    # Releasing the process-local lock must not reopen deployment after a lost child result.
    with (directory / "deployment.lock").open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert_existing_deploy_fenced(directory, monkeypatch)


@pytest.mark.parametrize("failure", ["timeout", "host-exit"])
def test_real_host_process_exit_with_remaining_worker_keeps_deploy_fenced(
    installed, monkeypatch, failure
):
    """Docker 경계는 대체하되 host 종료·잔류 프로세스·flock 해제를 실제 OS에서 검증한다."""
    directory, containers, _ = installed
    ready, release, done = (
        directory / name for name in ("worker-ready", "worker-release", "worker-done")
    )
    worker = f"""
import os, time
from pathlib import Path
Path({str(ready)!r}).write_text(str(os.getpid()))
deadline = time.monotonic() + 20
while not Path({str(release)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
Path({str(done)!r}).touch()
"""
    script = f"""
import io, json, os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from ops import prepare_backend_airflow_auth as host
host.STATE = Path({str(directory)!r})
host.RUNTIME = Path({str(ROOT / "ops/airflow_runtime/backend_auth.py")!r})
host.root_path = lambda *args, **kwargs: None
containers = {containers!r}
def docker(*args, stdin=None):
    if args[:2] == ('image', 'inspect'):
        return b'["sha256:fixture","linux","amd64"]'
    if args[0] == 'ps':
        return ' '.join(containers).encode()
    if args[0] == 'inspect':
        return json.dumps(containers[args[-1]]).encode()
    assert args[0] == 'exec' and stdin == {PASSWORD!r}
    subprocess.Popen([sys.executable, '-I', '-c', {worker!r}],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + 5
    while not Path({str(ready)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert Path({str(ready)!r}).exists()
    if {failure!r} == 'host-exit':
        os._exit(72)
    raise RuntimeError('Synthetic Docker client timeout with remaining worker')
host.docker = docker
try:
    host.prepare(apply=True, password_stream=io.BytesIO({PASSWORD!r}))
except RuntimeError:
    sys.exit(73)
"""
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", script], capture_output=True, timeout=10
        )
        assert result.returncode == (72 if failure == "host-exit" else 73)
        assert result.stdout == result.stderr == b""
        assert ready.exists() and not done.exists()
        os.kill(int(ready.read_text()), 0)  # Read-only proof that our remaining worker is alive.
        with (directory / "deployment.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert_existing_deploy_fenced(directory, monkeypatch)
    finally:
        release.touch()
        deadline = time.monotonic() + 5
        while ready.exists() and not done.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not ready.exists() or done.exists()


@pytest.mark.parametrize("status", ["created", "verified", "missing", "refused"])
def test_completed_auth_restores_original_deployment_record(installed, monkeypatch, status):
    directory, _, _ = installed
    before = json.loads((directory / "deployment.json").read_text())
    original = host.docker

    def completed(*args, **kwargs):
        result = original(*args, **kwargs)
        return json.dumps({"status": status}).encode() if args[0] == "exec" else result

    monkeypatch.setattr(host, "docker", completed)
    assert host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD)) == status
    assert json.loads((directory / "deployment.json").read_text()) == before
    assert json.loads((directory / "backend-auth.json").read_text())["phase"] == "complete"


def test_persistent_deployment_guard_is_present_before_child_starts(installed, monkeypatch):
    directory, _, _ = installed
    original = host.docker

    def guarded(*args, **kwargs):
        if args[0] == "exec":
            assert json.loads((directory / "backend-auth.json").read_text())["phase"] == "started"
            assert_existing_deploy_fenced(directory, monkeypatch)
        return original(*args, **kwargs)

    monkeypatch.setattr(host, "docker", guarded)
    assert host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD)) == "verified"


@pytest.mark.parametrize("failed_target", ["backend-auth.json", "deployment.json"])
def test_final_state_write_failure_preserves_deployment_guard(
    installed, monkeypatch, failed_target
):
    directory, _, _ = installed
    original_replace = host.os.replace

    def fail_final_write(source, target):
        target = Path(target)
        phase = json.loads(Path(source).read_text())["phase"]
        if target.name == failed_target and phase in {"complete", "ready"}:
            raise OSError("Synthetic final state write failure")
        return original_replace(source, target)

    monkeypatch.setattr(host.os, "replace", fail_final_write)
    with pytest.raises(OSError, match="Synthetic final state"):
        host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD))
    assert_existing_deploy_fenced(directory, monkeypatch)


@pytest.mark.parametrize("output", [b"secret-fixture", b"[]", b'{"status":"unknown"}'])
def test_unrecognized_child_output_leaves_retry_closed(installed, monkeypatch, output):
    directory, _, _ = installed
    original = host.docker

    def malformed(*args, **kwargs):
        result = original(*args, **kwargs)
        return output if args[0] == "exec" else result

    monkeypatch.setattr(host, "docker", malformed)
    with pytest.raises((RuntimeError, json.JSONDecodeError)):
        host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD))
    assert json.loads((directory / "backend-auth.json").read_text())["phase"] == "started"


def test_deployment_replacement_after_exec_leaves_retry_closed(installed, monkeypatch):
    directory, containers, _ = installed
    original = host.docker

    def replaced(*args, **kwargs):
        result = original(*args, **kwargs)
        if args[0] == "exec":
            containers["api"]["id"] = "replacement-immutable-id"
        return result

    monkeypatch.setattr(host, "docker", replaced)
    with pytest.raises(RuntimeError, match="Deployment changed"):
        host.prepare(apply=True, password_stream=io.BytesIO(PASSWORD))
    assert json.loads((directory / "backend-auth.json").read_text())["phase"] == "started"


@pytest.mark.parametrize("kind", ["platform", "uid", "path", "args"])
def test_main_refuses_unapproved_invocation_before_prepare(monkeypatch, capsys, kind):
    monkeypatch.setattr(host.sys, "platform", "darwin" if kind == "platform" else "linux")
    monkeypatch.setattr(host.os, "geteuid", lambda: 1000 if kind == "uid" else 0)
    monkeypatch.setattr(host, "__file__", "/tmp/copy.py" if kind == "path" else str(host.SELF))
    monkeypatch.setattr(
        host.sys, "argv", [str(host.SELF)] + (["--reset"] if kind == "args" else [])
    )

    def unexpected(**kwargs):
        pytest.fail("Invalid invocation reached account preparation")

    monkeypatch.setattr(host, "prepare", unexpected)
    assert host.main() == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "Details suppressed" in captured.err


@pytest.mark.parametrize(
    "status,expected_code",
    [("created", 0), ("verified", 0), ("missing", 1), ("refused", 1), ("incomplete", 1)],
)
def test_public_command_exit_status(monkeypatch, capsys, status, expected_code):
    monkeypatch.setattr(host.sys, "platform", "linux")
    monkeypatch.setattr(host.os, "geteuid", lambda: 0)
    monkeypatch.setattr(host, "__file__", str(host.SELF))
    monkeypatch.setattr(host.sys, "argv", [str(host.SELF), "--apply"])
    monkeypatch.setattr(host.os, "chdir", lambda path: None)
    monkeypatch.setattr(host.os, "umask", lambda mask: None)
    monkeypatch.setattr(host.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(PASSWORD)))
    monkeypatch.setattr(host, "prepare", lambda **kwargs: status)
    assert host.main() == expected_code
    captured = capsys.readouterr()
    assert captured.out == "Backend Airflow preparation: " + status + "; SSM unchanged.\n"
    assert captured.err == ""


@pytest.mark.parametrize("mode,expected", [("--check", "refused"), ("--apply", "incomplete")])
def test_runtime_fd_output_and_exception_redaction(mode, expected):
    """실제 subprocess의 fd 출력을 검증하며 FAB 동작은 이 테스트에서 대체한다."""
    source = (ROOT / "ops/airflow_runtime/backend_auth.py").read_text()
    script = (
        f"ns={{'__name__':'fixture'}}; exec({source!r},ns)\n"
        + r"""
from contextlib import contextmanager
import os, sys
@contextmanager
def security_manager():
    yield object()
def fail(sm, password, *, apply):
    print(password)
    print(password, file=sys.stderr)
    os.write(1, password.encode())
    os.write(2, password.encode())
    raise RuntimeError(password)
ns['security_manager'] = security_manager
ns['prepare'] = fail
ns['main']()
"""
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, mode],
        input=PASSWORD,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0  # The host maps the structured status to public exit code 1.
    assert result.stderr == b"" and PASSWORD not in result.stdout
    assert json.loads(result.stdout) == {"status": expected}


@pytest.fixture
def real_airflow():
    if os.environ.get("MATE_PIPELINES_PG_QC") != "1":
        pytest.skip("Opt-in required for isolated temporary Airflow metadata")
    name = "mate-backend-auth-qc-" + uuid.uuid4().hex
    owned = []

    def command(args, *, input=None, check=True, timeout=120):
        result = subprocess.run(args, input=input, text=True, capture_output=True, timeout=timeout)
        if check and result.returncode:
            # Everything in these containers is synthetic. Keep diagnostic tails bounded.
            pytest.fail("Isolated fixture failed: " + result.stderr[-5000:] + result.stdout[-3000:])
        return result

    pg_image = command(["docker", "image", "inspect", "postgres:16-alpine", "--format", "{{.Id}}"])
    app_image = command(
        ["docker", "image", "inspect", "mate-pipelines:mat242-runtime", "--format", "{{.Id}}"]
    )
    try:
        command(
            [
                "docker",
                "run",
                "--rm",
                "--pull",
                "never",
                "-d",
                "--name",
                name,
                "--network",
                "none",
                "--tmpfs",
                "/var/lib/postgresql/data:rw,nosuid,size=256m",
                "-e",
                "POSTGRES_HOST_AUTH_METHOD=trust",
                "-e",
                "POSTGRES_USER=mate_airflow_admin",
                "-e",
                "POSTGRES_DB=mate_airflow",
                pg_image.stdout.strip(),
            ]
        )
        owned.append(name)

        def sql(query, check=True):
            return command(
                [
                    "docker",
                    "exec",
                    "-i",
                    name,
                    "psql",
                    "-X",
                    "-qAt",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-U",
                    "mate_airflow_admin",
                    "-d",
                    "mate_airflow",
                ],
                input=query,
                check=check,
                timeout=20,
            )

        for _ in range(60):
            if sql("SELECT 1", check=False).returncode == 0:
                break
            time.sleep(0.25)
        sql(
            "CREATE ROLE mate_airflow LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD 'fixture';"
            "ALTER SCHEMA public OWNER TO mate_airflow;"
            "GRANT CONNECT, TEMPORARY ON DATABASE mate_airflow TO mate_airflow;"
        )
        environment = {
            "AIRFLOW_HOME": "/tmp/airflow",
            "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN": "postgresql+psycopg2://mate_airflow:fixture@127.0.0.1/mate_airflow",
            "AIRFLOW__CORE__AUTH_MANAGER": runtime.AUTH_MANAGER,
            "AIRFLOW__CORE__FERNET_KEY": base64.urlsafe_b64encode(b"f" * 32).decode(),
            "AIRFLOW__API_AUTH__JWT_SECRET": "j" * 32,
            "AIRFLOW__API__SECRET_KEY": "s" * 32,
            "AIRFLOW__CORE__LOAD_EXAMPLES": "false",
        }

        def run(code=None, *, mode=None, password=None, cli=None):
            child = name + "-" + uuid.uuid4().hex[:8]
            owned.append(child)
            args = [
                "docker",
                "run",
                "--rm",
                "--pull",
                "never",
                "-i",
                "--name",
                child,
                "--network",
                "container:" + name,
                "--read-only",
                "--tmpfs",
                "/tmp:rw,nosuid,size=512m",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
            ]
            for key, value in environment.items():
                args.extend(["-e", key + "=" + value])
            if cli is None:
                args.extend(["--entrypoint", "/home/airflow/.local/bin/python"])
            args.append(app_image.stdout.strip())
            args.extend(cli if cli is not None else ["-I", "-c", code])
            if mode:
                args.append(mode)
            return command(args, input=password, timeout=120)

        run(cli=["db", "migrate"])
        run(
            "import sys; sys.path.extend(['/opt/mate/components','/opt/mate/config']); "
            "from airflow import settings; from airflow.models import DagModel; "
            "from airflow.models.dagbundle import DagBundleModel; "
            "s=settings.Session(); s.add(DagBundleModel(name='fixture')); s.commit(); "
            f"s.add_all([DagModel(dag_id=d,is_paused=True,bundle_name='fixture') "
            f"for d in {[*runtime.DAGS, 'other-dag']!r}]); "
            "s.commit()"
        )
        sql((ROOT / "ops/airflow_runtime/close_admission.sql").read_text())
        yield run, sql
    finally:
        # Exact UUID fixture names only; never shared volumes, DBs, or existing processes.
        for child in reversed(owned):
            subprocess.run(["docker", "rm", "-f", child], capture_output=True, timeout=20)


def test_real_airflow_role_and_credentials_preserve_closed_paused_runtime(real_airflow):
    run, sql = real_airflow
    source = (ROOT / "ops/airflow_runtime/backend_auth.py").read_text()

    def prepare(mode, password=PASSWORD.decode()):
        output = run(source, mode=mode, password=password).stdout
        assert PASSWORD.decode() not in output
        if json.loads(output)["status"] == "incomplete":
            # Read-only diagnostics against this fixture's synthetic credentials only.
            run(
                f"ns={{'__name__':'fixture'}}; exec({source!r},ns)\n"
                "with ns['security_manager']() as sm:\n"
                f"    ns['prepare'](sm, {password!r}, apply=False)\n"
            )
        return json.loads(output)

    # Default check must not initialize global roles or mutate account tables.
    before = sql("SELECT count(*) FROM ab_role; SELECT count(*) FROM ab_user;").stdout
    assert prepare("--check") == {"status": "missing"}
    assert sql("SELECT count(*) FROM ab_role; SELECT count(*) FROM ab_user;").stdout == before
    assert prepare("--apply") == {"status": "created"}
    hash_before = sql("SELECT password FROM ab_user WHERE username='mate-backend-dispatch';").stdout
    assert prepare("--apply") == {"status": "verified"}
    assert prepare("--check", "wrong-fixture-password-of-sufficient-length") == {
        "status": "refused"
    }
    assert (
        sql("SELECT password FROM ab_user WHERE username='mate-backend-dispatch';").stdout
        == hash_before
    )

    # Production role + actual FAB policy, without triggering or unpausing any DAG.
    run(
        f"ns={{'__name__':'fixture'}}; exec({source!r},ns); "
        + r"""
from airflow.providers.fab.auth_manager.fab_auth_manager import FabAuthManager
from airflow.api_fastapi.auth.managers.models.resource_details import DagAccessEntity, DagDetails
from sqlalchemy import select
with ns["security_manager"]() as sm:
    user=sm.session.scalars(select(sm.user_model).where(sm.user_model.username==ns["USERNAME"])).one()
    manager=FabAuthManager()
    def allowed(method, dag, entity=DagAccessEntity.RUN):
        user._perms=None
        return manager.is_authorized_dag(method=method, user=user, access_entity=entity, details=DagDetails(id=dag))
    for dag in ns["DAGS"]:
        assert allowed("POST",dag)
        assert allowed("PUT",dag,None)  # The same DAG pause/unpause side effect.
        assert not allowed("DELETE",dag,None)
        assert not allowed("PUT",dag) and not allowed("DELETE",dag)
        for entity in (DagAccessEntity.TASK_INSTANCE, DagAccessEntity.TASK_LOGS, DagAccessEntity.XCOM):
            assert not allowed("GET",dag,entity)
    assert allowed("GET",ns["RANGE_DAG"])
    for dag in ns["MANUAL_DAGS"]:
        assert not allowed("GET",dag)
    for dag in ("other-dag", "~", "does-not-exist"):
        for method in ("GET","POST","PUT","DELETE"):
            assert not allowed(method,dag)
            assert not allowed(method,dag,None)
    assert not manager.is_authorized_configuration(method="GET",user=user)
    assert not manager.is_authorized_connection(method="GET",user=user)
    assert not manager.is_authorized_variable(method="GET",user=user)
    role=user.roles[0]
    assert ns["permission_pairs"](role)==ns["PERMISSIONS"]
    # Real FAB authentication, with no token/response values emitted by the test.
    from airflow.api_fastapi.app import get_auth_manager
    from airflow.providers.fab.auth_manager.api_fastapi.routes.login import auth_router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    get_auth_manager().flask_app=sm.appbuilder.app
    app=FastAPI()
    app.include_router(auth_router, prefix="/auth")
    with TestClient(app) as client:
        response=client.post("/auth/token",json={"username":ns["USERNAME"],
                           "password":"fixture-only-password-never-a-real-secret"})
        assert response.status_code==201
        assert response.json()["access_token"].count(".")==2
        rejected=client.post("/auth/token",json={"username":ns["USERNAME"],"password":"wrong"})
        assert rejected.status_code==401
    # Existing user drift (including a second standard role) never gets overwritten.
    for field,value in (("active",False),("first_name","Other"),("email","other@localhost.invalid")):
        previous=getattr(user,field)
        setattr(user,field,value)
        sm.session.commit()
        assert ns["prepare"](sm,"fixture-only-password-never-a-real-secret",apply=True)=="refused"
        assert getattr(user,field)==value
        setattr(user,field,previous)
        sm.session.commit()
    extra=sm.add_role("Admin")
    user.roles.append(extra)
    sm.session.commit()
    assert ns["prepare"](sm,"fixture-only-password-never-a-real-secret",apply=True)=="refused"
    assert extra in user.roles
    user.roles.remove(extra)
    sm.session.commit()
    # Each of the eight grants is necessary for its intended POST or range GET.
    for permission in list(role.permissions):
        action,resource=permission.action.name,permission.resource.name
        role.permissions.remove(permission)
        sm.session.flush()
        dag=resource.split(":",1)[1]
        assert not allowed("GET" if action=="can_read" else "POST",dag)
        sm.session.rollback()
    # Existing role drift is refused, never silently repaired.
    permission=role.permissions[0]
    role.permissions.remove(permission)
    sm.session.commit()
"""
    )
    assert prepare("--apply") == {"status": "refused"}
    assert (
        sql(
            "SELECT count(*) FROM ab_permission_view_role p JOIN ab_role r ON r.id=p.role_id "
            "WHERE r.name='MateBackendDispatcher';"
        ).stdout.strip()
        == "7"
    )
    assert sql(
        "SELECT count(*) FROM dag WHERE NOT is_paused; SELECT count(*) FROM dag_run; "
        "SELECT count(*) FROM pg_trigger WHERE tgname='mate_deployment_admission' AND tgenabled='A';"
    ).stdout.strip().splitlines() == ["0", "0", "2"]


def test_real_airflow_independent_contract_partial_failures_and_metadata_preservation(real_airflow):
    """실제 FAB ORM/DB에 실패와 권한 drift를 주입하고 독립 계약과 전체 행을 대조한다."""
    run, sql = real_airflow
    source = (ROOT / "ops/airflow_runtime/backend_auth.py").read_text()
    run(
        f"ns={{'__name__':'fixture'}}; exec({source!r},ns)\n"
        + r"""
from airflow import settings
from importlib.metadata import version
from sqlalchemy import inspect, select, text

assert version("apache-airflow-core") == "3.2.1"
assert version("apache-airflow-providers-fab") == "3.6.1"
password = "fixture-only-password-never-a-real-secret"
expected = {
    ("can_edit", "DAG:mate-base-amount-manual"),
    ("can_create", "DAG Run:mate-base-amount-manual"),
    ("can_edit", "DAG:nara_bid_notice_purchase_item_manual"),
    ("can_create", "DAG Run:nara_bid_notice_purchase_item_manual"),
    ("can_edit", "DAG:nara_bid_backfill_sync"),
    ("can_create", "DAG Run:nara_bid_backfill_sync"),
    ("can_read", "DAG:nara_bid_backfill_sync"),
    ("can_read", "DAG Run:nara_bid_backfill_sync"),
}
session = settings.Session()
tables = sorted(inspect(session.get_bind()).get_table_names(schema="public"))
def rows(auth):
    return {
        table: tuple(session.execute(text('SELECT to_jsonb(t)::text FROM public."' + table +
                                         '" t ORDER BY 1')).scalars())
        for table in tables if table.startswith("ab_") is auth
    }
before_auth, before_metadata = rows(True), rows(False)
with ns["security_manager"]() as sm:
    session = sm.session
    assert rows(True) == before_auth
    assert ns["prepare"](sm, password, apply=False) == "missing"
    assert rows(True) == before_auth and rows(False) == before_metadata

    # Role creation commits, then account creation fails: actual partial state, no repair.
    original_add_user = sm.add_user
    sm.add_user = lambda *args, **kwargs: None
    assert ns["prepare"](sm, password, apply=True) == "incomplete"
    sm.add_user = original_add_user
    role = session.scalars(select(sm.role_model).where(
        sm.role_model.name == "MateBackendDispatcher")).unique().one()
    assert ns["permission_pairs"](role) == expected
    assert session.scalar(select(text("count(*)")).select_from(sm.user_model)) == 0
    partial = rows(True)
    assert ns["prepare"](sm, password, apply=False) == "missing"
    assert rows(True) == partial and rows(False) == before_metadata

    # A host-level incomplete checkpoint blocks retries (separate host test).
    # Call the helper directly only to model an explicitly inspected recovery.
    def committed_then_failed(*args, **kwargs):
        original_add_user(*args, **kwargs)
        raise RuntimeError(password)
    sm.add_user = committed_then_failed
    assert ns["prepare"](sm, password, apply=True) == "incomplete"
    sm.add_user = original_add_user
    user = session.scalars(select(sm.user_model).where(
        sm.user_model.username == "mate-backend-dispatch")).unique().one()
    assert ns["permission_pairs"](user.roles[0]) == expected
    assert [r.name for r in user.roles] == ["MateBackendDispatcher"]
    complete = rows(True)
    for apply in (False, True):
        assert ns["prepare"](sm, password, apply=apply) == "verified"
        assert rows(True) == complete and rows(False) == before_metadata
        assert ns["prepare"](sm, "different-fixture-password-of-sufficient-length",
                             apply=apply) == "refused"
        assert rows(True) == complete

    # Broader permissions must be rejected and preserved, never silently narrowed.
    for action, resource in (("can_edit", "DAGs"), ("can_create", "DAG Runs"),
                             ("can_read", "DAG:other-dag")):
        extra = sm.create_permission(action, resource)
        role.permissions.append(extra)
        session.commit()
        drift = rows(True)
        for apply in (False, True):
            assert ns["prepare"](sm, password, apply=apply) == "refused"
            assert rows(True) == drift
        role.permissions.remove(extra)
        session.commit()

    for field, value in (("last_name", "Other"), ("username", "MATE-BACKEND-DISPATCH")):
        previous = getattr(user, field)
        setattr(user, field, value)
        session.commit()
        drift = rows(True)
        assert ns["prepare"](sm, password, apply=True) == "refused"
        assert rows(True) == drift
        setattr(user, field, previous)
        session.commit()

    # Another account sharing the dedicated role is refused without changing either user.
    other = sm.add_user("fixture-other", "Other", "User", "other@localhost.invalid",
                        role=role, password=password)
    assert other is not None
    session.expire_all()
    shared = rows(True)
    assert ns["prepare"](sm, password, apply=True) == "refused"
    assert rows(True) == shared
    session.delete(other)
    session.commit()
    session.expire_all()
    assert ns["prepare"](sm, password, apply=False) == "verified"
    assert rows(False) == before_metadata
"""
    )

    # Production entrypoint refuses unsafe gates before creating/updating any auth state.
    auth_snapshot = """
        SELECT to_jsonb(u)::text FROM ab_user u ORDER BY id;
        SELECT to_jsonb(r)::text FROM ab_role r ORDER BY id;
        SELECT to_jsonb(p)::text FROM ab_permission_view_role p ORDER BY id;
    """
    before = sql(auth_snapshot).stdout
    gate_cases = [
        (
            "UPDATE dag SET is_paused=false WHERE dag_id='other-dag';",
            "UPDATE dag SET is_paused=true WHERE dag_id='other-dag';",
        ),
        (
            "ALTER TABLE dag_run DISABLE TRIGGER mate_deployment_admission;",
            "ALTER TABLE dag_run ENABLE ALWAYS TRIGGER mate_deployment_admission;",
        ),
        (
            "UPDATE dag SET dag_id='missing-fixture' WHERE dag_id='mate-base-amount-manual';",
            "UPDATE dag SET dag_id='mate-base-amount-manual' WHERE dag_id='missing-fixture';",
        ),
    ]
    for change, restore in gate_cases:
        sql(change)
        try:
            result = run(source, mode="--check", password=PASSWORD.decode())
            assert result.stderr == "" and json.loads(result.stdout) == {"status": "refused"}
            assert sql(auth_snapshot).stdout == before
        finally:
            sql(restore)
    assert sql(
        "SELECT count(*) FROM dag WHERE NOT is_paused; SELECT count(*) FROM dag_run; "
        "SELECT count(*) FROM task_instance; "
        "SELECT count(*) FROM pg_trigger WHERE tgname='mate_deployment_admission' AND tgenabled='A';"
    ).stdout.strip().splitlines() == ["0", "0", "0", "2"]
