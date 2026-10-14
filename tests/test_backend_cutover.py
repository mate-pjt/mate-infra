"""Fixed cutover process protocol; no AWS/SSM/production database calls."""

import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import backend_maintenance as m
from ops import deploy

IMAGE = deploy.REPOSITORY + "@sha256:" + "a" * 64
IMAGE_ID = "sha256:" + "b" * 64
CONTAINER = "c" * 64
POLICY = {"image": IMAGE, "image_id": IMAGE_ID, "writer_epoch": 1}
RESULT = {
    "schema": 1,
    "from_writer_epoch": 0,
    "to_writer_epoch": 1,
    "status": "safe",
    "incompatible_nonterminal": 0,
}


@pytest.mark.parametrize(
    "change",
    [
        {"schema": True},
        {"schema": 2},
        {"from_writer_epoch": 1},
        {"to_writer_epoch": 2},
        {"from_writer_epoch": False},
        {"incompatible_nonterminal": True},
        {"incompatible_nonterminal": -1},
        {"incompatible_nonterminal": 2**63},
        {"incompatible_nonterminal": 1},
        {"incompatible_nonterminal": 0.0},
        {"status": "busy"},
        {"status": "unknown"},
        {"extra": "value"},
    ],
)
def test_probe_output_must_match_request_and_count(change):
    with pytest.raises(RuntimeError):
        m.probe_result(json.dumps(RESULT | change), 0, 1)


@pytest.mark.parametrize(
    "output",
    [
        "",
        "{}",
        "[]",
        json.dumps(RESULT) + "\nextra",
        json.dumps(RESULT) + "\n\n",
        "log\n" + json.dumps(RESULT),
        json.dumps(RESULT).replace('"schema": 1', '"schema": 1, "schema": 1'),
    ],
)
def test_missing_duplicate_or_extra_output_is_unknown(output):
    with pytest.raises((RuntimeError, ValueError)):
        m.probe_result(output, 0, 1)


def test_safe_and_busy_are_distinct_valid_results():
    assert m.probe_result(json.dumps(RESULT) + "\n", 0, 1)["status"] == "safe"
    busy = RESULT | {"status": "busy", "incompatible_nonterminal": 99}
    assert m.probe_result(json.dumps(busy), 0, 1)["status"] == "busy"


@pytest.fixture
def probe(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(deploy, "root_path", lambda *a, **k: None)
    host = m.Production(deploy.Deployment("prod", tmp_path), deploy)
    host.journal.write("preflight-intent")
    calls = []
    state = {"started": False, "output": json.dumps(RESULT) + "\n", "failure": None, "exit": 0}

    def command(*args, **kwargs):
        calls.append((args, kwargs))
        if args[0] == "create":
            assert host.journal.read()["phase"] == "probe-create-intent"
            return CONTAINER + "\n"
        if args[0] == "start":
            assert host.journal.read()["phase"] == "probe-start-intent"
            assert host.journal.read()["probe_container"] == CONTAINER
            state["started"] = True
            if state["failure"] and state["failure"] != "running":
                raise RuntimeError("unknown command outcome")
            return state["output"]
        assert args == ("rm", CONTAINER)
        return ""

    def inspect(identifier):
        assert identifier == CONTAINER
        return {
            "id": CONTAINER,
            "image_id": IMAGE_ID,
            "name": "/" + host.journal.read()["probe_name"],
            "running": state["started"] and state["failure"] == "running",
            "restarting": False,
            "pid": 0,
            "status": "exited" if state["started"] else "created",
            "exit_code": state["exit"],
            "oom": False,
            "error": "",
        }

    monkeypatch.setattr(host, "command", command)
    monkeypatch.setattr(host, "inspect", inspect)
    return host, calls, state


def test_fixed_probe_uses_same_image_stdin_eof_and_no_api_or_docker_mount(probe):
    host, calls, _ = probe
    assert host.probe(POLICY, 0)
    create, start, remove = calls
    args = create[0]
    assert args[-2:] == (IMAGE, "--mate-cutover-probe")
    assert args[args.index("--pull") + 1] == "never"
    assert args[args.index("--user") + 1] == "10001:10001"
    assert args[args.index("--network") + 1] == "host"
    assert "--read-only" in args and "--init" in args and "--cap-drop" in args
    assert "--entrypoint" not in args and "--rm" not in args and "--publish" not in args
    assert all("docker.sock" not in a and "password" not in a for a in args)
    assert start[0] == ("start", "--attach", "--interactive", CONTAINER)
    assert json.loads(start[1]["stdin"]) == {
        "schema": 1,
        "from_writer_epoch": 0,
        "to_writer_epoch": 1,
    }
    assert len(start[1]["stdin"].encode()) <= 256 and start[1]["stdin"].endswith("\n")
    assert start[1]["timeout"] == 60 and start[1]["quiet_stderr"] is True
    assert remove[0] == ("rm", CONTAINER)


@pytest.mark.parametrize("failure", ["timeout", "nonzero", "running"])
def test_unknown_probe_is_retained_and_cannot_be_replayed(probe, failure):
    host, calls, state = probe
    state["failure"] = failure
    with pytest.raises(RuntimeError):
        host.probe(POLICY, 0)
    assert not any(c[0][0] == "rm" for c in calls)
    assert host.journal.read()["phase"] == "probe-start-intent"
    with pytest.raises(RuntimeError, match="Incomplete prod"):
        host.journal.refuse_incomplete()


@pytest.mark.parametrize("failure", ["malformed", "busy", "exit"])
def test_terminated_probe_still_requires_exact_output_and_exit(probe, failure):
    host, calls, state = probe
    if failure == "malformed":
        state["output"] = "log\n" + json.dumps(RESULT)
    elif failure == "exit":
        state["exit"] = 143
    else:
        state["output"] = json.dumps(RESULT | {"status": "busy", "incompatible_nonterminal": 1})
    if failure == "busy":
        assert host.probe(POLICY, 0) is False
    else:
        with pytest.raises(RuntimeError):
            host.probe(POLICY, 0)
        assert not any(c[0][0] == "rm" for c in calls)


def test_same_epoch_is_a_real_probe_and_echo_must_match(probe):
    host, calls, state = probe
    state["output"] = json.dumps(RESULT | {"from_writer_epoch": 1})
    assert host.probe(POLICY, 1)
    assert json.loads(calls[1][1]["stdin"])["from_writer_epoch"] == 1


@pytest.mark.parametrize("old,new", [(0, 0), (1, 2), (2, 2), (2, 1)])
def test_unsupported_pair_never_creates_a_child(probe, old, new):
    host, calls, _ = probe
    with pytest.raises(RuntimeError, match="Unsupported"):
        host.probe(POLICY | {"writer_epoch": new}, old)
    assert not calls


@pytest.mark.parametrize("failure", ["timeout", "stderr", "nonzero"])
def test_command_redacts_child_errors_and_bounds_subprocess(tmp_path, monkeypatch, failure):
    host = m.Production(deploy.Deployment("prod", tmp_path), deploy)

    def run(args, **kwargs):
        assert kwargs["env"] == m.ENV and kwargs["timeout"] == 60
        assert kwargs["input"] == "fixture\n"
        if failure == "timeout":
            raise subprocess.TimeoutExpired(
                args, 60, output="fixture-secret", stderr="fixture-secret"
            )
        return SimpleNamespace(
            returncode=1 if failure == "nonzero" else 0,
            stdout="fixture-secret",
            stderr="fixture-secret",
        )

    monkeypatch.setattr(m.subprocess, "run", run)
    with pytest.raises(RuntimeError) as error:
        host.command("start", CONTAINER, stdin="fixture\n", timeout=60, quiet_stderr=True)
    assert "fixture-secret" not in str(error.value)


@pytest.fixture(scope="module")
def backend_runtime_image(tmp_path_factory):
    """Package an already-built MAT-270 JAR with its unchanged application Dockerfile stage."""
    if os.environ.get("MATE_DOCKER_TESTS") != "1":
        pytest.skip("Set MATE_DOCKER_TESTS=1 for isolated existing-JAR runtime tests")
    backend = Path(__file__).resolve().parents[2] / "mate-backend-mat270"
    jar = backend / "mate-api/build/libs/mate-api-0.0.1-SNAPSHOT.jar"
    assert jar.is_file(), "Build MAT-270 separately through its authorized Backend workflow"
    directory = tmp_path_factory.mktemp("mat269-backend-runtime")
    base = "mate-infra-runtime-base:mat216-validation"
    base_info = json.loads(subprocess.check_output(["docker", "image", "inspect", base]))[0]
    assert (base_info["Os"], base_info["Architecture"]) == ("linux", "amd64")
    shutil.copyfile(jar, directory / "app.jar")
    checksum = hashlib.sha256((directory / "app.jar").read_bytes()).hexdigest()
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == checksum
    stage = (
        (backend / "ops/runtime/Dockerfile")
        .read_text()
        .split("FROM runtime-base AS application", 1)[1]
    )
    (directory / "Dockerfile").write_text("FROM " + base + " AS application\n" + stage)
    tag = "mate269-backend-fixture:" + uuid.uuid4().hex[:12]
    try:
        built = subprocess.run(
            [
                "docker",
                "build",
                "--platform=linux/amd64",
                "--pull=false",
                "--network=none",
                "-t",
                tag,
                str(directory),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert built.returncode == 0, built.stderr[-4000:]
        info = json.loads(subprocess.check_output(["docker", "image", "inspect", tag]))[0]
        assert info["Config"]["Entrypoint"] == [
            "java",
            "-XX:MaxRAMPercentage=65.0",
            "-XX:+ExitOnOutOfMemoryError",
            "-jar",
            "/app/app.jar",
        ]
        print(
            "MAT-269 isolated Backend artifact:",
            {
                "jar_sha256": checksum,
                "image": info["Id"],
                "base": base_info["Id"],
                "platform": "linux/amd64",
            },
        )
        yield SimpleNamespace(image=tag, backend=backend, directory=directory, info=info)
    finally:
        subprocess.run(["docker", "image", "rm", tag], capture_output=True, timeout=30)


def test_real_backend_probe_stdin_eof_and_process_deadline(backend_runtime_image):
    runtime = backend_runtime_image
    name = "mate269-probe-" + uuid.uuid4().hex[:12]
    client = None
    try:
        subprocess.run(
            [
                "docker",
                "create",
                "--name",
                name,
                "--pull",
                "never",
                "--init",
                "--interactive",
                "--network",
                "none",
                "--read-only",
                "--user",
                "10001:10001",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--memory",
                "512m",
                "--cpus",
                "1",
                "--pids-limit",
                "128",
                "--tmpfs",
                "/tmp:rw,nosuid,size=64m,uid=10001,gid=10001,mode=1777",
                runtime.image,
                "--mate-cutover-probe",
            ],
            check=True,
            capture_output=True,
        )
        # A newline is not EOF. The actual JAR must keep waiting and then enforce its
        # own total deadline even while the Docker client leaves stdin open.
        started = time.monotonic()
        client = subprocess.Popen(
            ["docker", "start", "--attach", "--interactive", name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        client.stdin.write("{}\n")
        client.stdin.flush()
        time.sleep(3)
        assert client.poll() is None
        client.wait(timeout=75)
        assert 55 <= time.monotonic() - started < 80
        assert client.stdout.read() == ""
        assert client.stderr.read() == "CUTOVER_PROBE_TIMEOUT\n"
        state = json.loads(subprocess.check_output(["docker", "inspect", name]))[0]["State"]
        assert state["ExitCode"] == 20 and state["Pid"] == 0 and not state["OOMKilled"]
        client.stdin.close()
        # Same fixed actual entrypoint, fresh execution with the host's communicate/EOF path.
        completed = subprocess.run(
            ["docker", "start", "--attach", "--interactive", name],
            input="{}\n",
            text=True,
            capture_output=True,
            timeout=20,
        )
        assert completed.returncode == 20
        assert completed.stdout == "" and completed.stderr == "CUTOVER_PROBE_INVALID_INPUT\n"
    finally:
        if client and client.poll() is None:
            client.terminate()
            client.wait(timeout=10)
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)


def test_real_backend_jvm_init_normal_term_has_no_remaining_process(backend_runtime_image):
    runtime = backend_runtime_image
    prefix = "mate269-jvm-" + uuid.uuid4().hex[:12]
    database, app = prefix + "-db", prefix + "-app"
    config = runtime.directory / "application-test.yml"
    config.write_bytes(
        (runtime.backend / "mate-api/src/test/resources/application-test.yml").read_bytes()
    )

    def docker(*args):
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=True, timeout=30
        ).stdout

    try:
        docker(
            "run",
            "-d",
            "--name",
            database,
            "--pull",
            "never",
            "--network",
            "none",
            "--tmpfs",
            "/var/lib/postgresql/data:rw,nosuid,size=256m",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            "-e",
            "POSTGRES_DB=fixture",
            "postgres:16-alpine",
        )
        identifier = docker(
            "run",
            "-d",
            "--name",
            app,
            "--pull",
            "never",
            "--init",
            "--network",
            "container:" + database,
            "--read-only",
            "--user",
            "10001:10001",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "2g",
            "--cpus",
            "2",
            "--pids-limit",
            "512",
            "--tmpfs",
            "/tmp:rw,nosuid,size=256m",
            "--mount",
            f"type=bind,src={config},dst=/fixture/application-test.yml,readonly",
            "-e",
            "AWS_EC2_METADATA_DISABLED=true",
            runtime.image,
            "--spring.profiles.active=test",
            "--spring.config.additional-location=file:/fixture/",
            "--spring.datasource.url=jdbc:postgresql://127.0.0.1:5432/fixture",
            "--spring.datasource.username=postgres",
            "--spring.datasource.password=fixture",
            "--spring.flyway.enabled=false",
            "--server.shutdown=graceful",
            "--spring.lifecycle.timeout-per-shutdown-phase=20s",
        ).strip()
        deadline = time.monotonic() + 120
        while True:
            state = json.loads(docker("inspect", identifier))[0]["State"]
            assert state["Running"], docker("logs", "--tail", "30", identifier)
            ready = subprocess.run(
                [
                    "docker",
                    "exec",
                    identifier,
                    "curl",
                    "--fail",
                    "--silent",
                    "--max-time",
                    "2",
                    "http://127.0.0.1:8080/actuator/health/readiness",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if ready.returncode == 0 and json.loads(ready.stdout).get("status") == "UP":
                break
            assert time.monotonic() < deadline, docker("logs", "--tail", "30", identifier)
            time.sleep(1)
        before = json.loads(docker("inspect", identifier))[0]
        assert before["HostConfig"]["Init"] and before["Config"]["User"] == "10001:10001"
        docker("kill", "--signal=TERM", identifier)
        deadline = time.monotonic() + 30
        while True:
            after = json.loads(docker("inspect", identifier))[0]
            if not after["State"]["Running"]:
                break
            assert time.monotonic() < deadline
            time.sleep(0.2)
        state = after["State"]
        assert state["Status"] == "exited" and state["ExitCode"] in {0, 143}
        assert state["Pid"] == 0 and not state["OOMKilled"] and not state["Error"]
        assert after["Id"] == before["Id"] and after["Image"] == before["Image"]
        remaining = subprocess.run(["docker", "top", identifier], capture_output=True, text=True)
        assert remaining.returncode != 0 and "not running" in remaining.stderr.lower()
        print(
            "MAT-269 Backend init shutdown:",
            {"exit": state["ExitCode"], "pid": state["Pid"], "oom": state["OOMKilled"]},
        )
    finally:
        for name in (app, database):
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
