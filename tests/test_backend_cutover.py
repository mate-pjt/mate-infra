"""Fixed cutover process protocol; no AWS/SSM/production database calls."""

import hashlib
import json
import os
import re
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
    """Package an explicitly supplied, independently approved Backend artifact."""
    requested = os.environ.get("MATE_BACKEND_RUNTIME_TESTS")
    if requested in (None, "0"):
        pytest.skip(
            "Backend artifact integration excluded: set MATE_BACKEND_RUNTIME_TESTS=1, "
            "MATE_DOCKER_TESTS=1 and explicit checkout/source/JAR/base inputs for these two tests"
        )
    assert requested == "1", "MATE_BACKEND_RUNTIME_TESTS must be exactly 0 or 1 (or unset)"
    assert os.environ.get("MATE_DOCKER_TESTS") == "1", "Backend runtime tests require Docker=1"
    inputs = {}
    for key in ("CHECKOUT", "SOURCE_SHA", "JAR_SHA256", "RUNTIME_BASE"):
        value = os.environ.get("MATE_BACKEND_" + key)
        assert value and value.strip(), "Missing MATE_BACKEND_" + key
        inputs[key] = value
    assert re.fullmatch(r"[0-9a-f]{40}", inputs["SOURCE_SHA"]), "Invalid Backend source SHA"
    checksum = inputs["JAR_SHA256"]
    assert re.fullmatch(r"[0-9a-f]{64}", checksum), "Invalid approved JAR SHA256"
    base = inputs["RUNTIME_BASE"]
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*", base), "Invalid runtime base reference"
    backend = Path(inputs["CHECKOUT"])
    assert backend.is_absolute() and backend.is_dir(), (
        "Backend checkout must be an absolute directory"
    )
    backend = backend.resolve(strict=True)
    files = [
        backend / relative
        for relative in (
            "mate-api/build/libs/mate-api-0.0.1-SNAPSHOT.jar",
            "ops/runtime/Dockerfile",
            "mate-api/src/test/resources/application-test.yml",
        )
    ]
    for path in files:
        assert path.is_file() and path.resolve(strict=True).is_relative_to(backend), (
            "Backend input must be a regular file inside the explicit checkout: "
            + str(path.relative_to(backend))
        )
    jar, dockerfile, test_config = files

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(backend), *args], stderr=subprocess.PIPE, text=True, timeout=10
        ).strip()

    assert Path(git("rev-parse", "--show-toplevel")).resolve() == backend, "Not a checkout root"
    source = git("rev-parse", "HEAD")
    assert source == inputs["SOURCE_SHA"], "Backend checkout revision differs from approved source"
    dirty = bool(git("status", "--porcelain", "--untracked-files=normal"))
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == checksum, (
        "Approved JAR checksum mismatch"
    )
    dockerfile_bytes, config_bytes = dockerfile.read_bytes(), test_config.read_bytes()
    dockerfile_text = dockerfile_bytes.decode().replace("\r\n", "\n")
    stages = list(re.finditer(r"(?im)^FROM[^\n]*\bAS[ \t]+application[ \t]*$", dockerfile_text))
    assert len(stages) == 1 and stages[0].group().strip() == "FROM runtime-base AS application", (
        "Expected exactly one unchanged application stage"
    )
    stage = dockerfile_text[stages[0].end() :]
    assert not re.search(r"(?im)^[ \t]*FROM\b", stage), "Application must be the final stage"

    def image_info(reference):
        return json.loads(
            subprocess.check_output(
                ["docker", "image", "inspect", reference], stderr=subprocess.PIPE, timeout=30
            )
        )[0]

    base_info = image_info(base)
    assert (base_info["Os"], base_info["Architecture"]) == ("linux", "amd64")
    directory = tmp_path_factory.mktemp("mat269-backend-runtime")
    shutil.copyfile(jar, directory / "app.jar")
    assert hashlib.sha256((directory / "app.jar").read_bytes()).hexdigest() == checksum, (
        "Copied JAR checksum mismatch"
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
        assert image_info(base)["Id"] == base_info["Id"], "Runtime base changed during build"
        info = image_info(tag)
        assert (info["Os"], info["Architecture"]) == ("linux", "amd64")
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
                "source_sha": source,
                "source_dirty": dirty,
                "jar_sha256": checksum,
                "dockerfile_sha256": hashlib.sha256(dockerfile_bytes).hexdigest(),
                "test_config_sha256": hashlib.sha256(config_bytes).hexdigest(),
                "image": info["Id"],
                "base": base_info["Id"],
                "platform": "linux/amd64",
            },
        )
        config = directory / "application-test.yml"
        config.write_bytes(config_bytes)
        yield SimpleNamespace(
            image=tag, backend=backend, directory=directory, info=info, config=config
        )
    finally:
        try:
            subprocess.run(["docker", "image", "rm", tag], capture_output=True, timeout=30)
        finally:
            assert hashlib.sha256(jar.read_bytes()).hexdigest() == checksum, (
                "Original approved JAR changed during runtime tests"
            )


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
    config = runtime.config
    # The fixture never downloads images, including this synthetic database.
    subprocess.check_output(
        ["docker", "image", "inspect", "postgres:16-alpine"], stderr=subprocess.PIPE, timeout=30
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


@pytest.fixture
def runtime_fixture_inputs(tmp_path, tmp_path_factory, monkeypatch):
    """Exercise the actual fixture with synthetic files and Git/Docker command seams."""
    backend = tmp_path / "explicit-backend"
    files = {
        "jar": backend / "mate-api/build/libs/mate-api-0.0.1-SNAPSHOT.jar",
        "dockerfile": backend / "ops/runtime/Dockerfile",
        "config": backend / "mate-api/src/test/resources/application-test.yml",
    }
    contents = {
        "jar": b"abc",
        "dockerfile": (
            b"FROM unused AS runtime-base\nFROM runtime-base AS application\n"
            b"COPY app.jar /app/app.jar\nUSER 10001:10001\n"
        ),
        "config": b"fixture: explicit-test-config\n",
    }
    for key, path in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents[key])
    inputs = {
        "MATE_BACKEND_RUNTIME_TESTS": "1",
        "MATE_DOCKER_TESTS": "1",
        "MATE_BACKEND_CHECKOUT": str(backend),
        "MATE_BACKEND_SOURCE_SHA": "a" * 40,
        # Independently fixed digest for the synthetic b"abc" fixture, not read from its file.
        "MATE_BACKEND_JAR_SHA256": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        "MATE_BACKEND_RUNTIME_BASE": "fixture.example/backend/base:approved-unit",
    }
    for key, value in inputs.items():
        monkeypatch.setenv(key, value)
    base = {"Id": "sha256:" + "c" * 64, "Os": "linux", "Architecture": "amd64"}
    image = {
        "Id": IMAGE_ID,
        "Os": "linux",
        "Architecture": "amd64",
        "Config": {
            "Entrypoint": [
                "java",
                "-XX:MaxRAMPercentage=65.0",
                "-XX:+ExitOnOutOfMemoryError",
                "-jar",
                "/app/app.jar",
            ]
        },
    }
    state = {
        "head": inputs["MATE_BACKEND_SOURCE_SHA"],
        "top": str(backend),
        "dirty": "",
        "base_reads": 0,
        "base_drift": False,
        "failure": None,
    }
    calls, contexts = [], []

    def output(args, **kwargs):
        calls.append(args)
        if args[0] == "git":
            assert args[1:3] == ["-C", str(backend)]
            if state["failure"] == "git":
                raise subprocess.CalledProcessError(128, args)
            return {
                ("rev-parse", "--show-toplevel"): state["top"] + "\n",
                ("rev-parse", "HEAD"): state["head"] + "\n",
                ("status", "--porcelain", "--untracked-files=normal"): state["dirty"],
            }[tuple(args[3:])]
        assert args[:3] == ["docker", "image", "inspect"]
        if state["failure"] == "docker-missing":
            raise FileNotFoundError("synthetic missing Docker")
        if state["failure"] == "inspect":
            raise subprocess.CalledProcessError(1, args)
        if args[3] == inputs["MATE_BACKEND_RUNTIME_BASE"]:
            state["base_reads"] += 1
            value = base.copy()
            if state["base_drift"] and state["base_reads"] > 1:
                value["Id"] = "sha256:" + "d" * 64
        else:
            assert args[3].startswith("mate269-backend-fixture:")
            value = image
        return json.dumps([value]).encode()

    def run(args, **kwargs):
        calls.append(args)
        if args[:2] == ["docker", "build"]:
            assert args[2:5] == ["--platform=linux/amd64", "--pull=false", "--network=none"]
            assert args[5] == "-t" and args[6].startswith("mate269-backend-fixture:")
            context = Path(args[-1])
            contexts.append({path.name: path.read_bytes() for path in context.iterdir()})
            return SimpleNamespace(
                returncode=1 if state["failure"] == "build" else 0, stderr="synthetic build failure"
            )
        assert args[:3] == ["docker", "image", "rm"]
        assert args[3].startswith("mate269-backend-fixture:")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "check_output", output)
    monkeypatch.setattr(subprocess, "run", run)
    return SimpleNamespace(
        prepare=lambda: backend_runtime_image.__wrapped__(tmp_path_factory),
        files=files,
        contents=contents,
        inputs=inputs,
        base=base,
        image=image,
        state=state,
        calls=calls,
        contexts=contexts,
    )


@pytest.mark.parametrize("requested", [None, "0"])
def test_backend_runtime_opt_out_does_not_access_backend_or_commands(
    tmp_path_factory, monkeypatch, requested
):
    monkeypatch.setenv("MATE_DOCKER_TESTS", "1")
    if requested is None:
        monkeypatch.delenv("MATE_BACKEND_RUNTIME_TESTS", raising=False)
    else:
        monkeypatch.setenv("MATE_BACKEND_RUNTIME_TESTS", requested)
    with monkeypatch.context() as guard:
        for target, name in ((subprocess, "run"), (subprocess, "check_output"), (Path, "is_dir")):
            guard.setattr(
                target, name, lambda *a, **k: pytest.fail("Opt-out must not inspect inputs")
            )
        with pytest.raises(pytest.skip.Exception, match="Backend artifact integration excluded"):
            next(backend_runtime_image.__wrapped__(tmp_path_factory))


@pytest.mark.parametrize("requested", ["", " ", "true", "2"])
def test_backend_runtime_invalid_opt_in_fails(runtime_fixture_inputs, monkeypatch, requested):
    model = runtime_fixture_inputs
    monkeypatch.setenv("MATE_BACKEND_RUNTIME_TESTS", requested)
    with pytest.raises(AssertionError, match="must be exactly"):
        next(model.prepare())
    assert not model.calls


@pytest.mark.parametrize("flag", [None, "0", "", "true"])
def test_backend_runtime_request_cannot_hide_behind_docker_skip(
    runtime_fixture_inputs, monkeypatch, flag
):
    model = runtime_fixture_inputs
    if flag is None:
        monkeypatch.delenv("MATE_DOCKER_TESTS")
    else:
        monkeypatch.setenv("MATE_DOCKER_TESTS", flag)
    with pytest.raises(AssertionError, match="require Docker=1"):
        next(model.prepare())
    assert not model.calls


@pytest.mark.parametrize("key", ["CHECKOUT", "SOURCE_SHA", "JAR_SHA256", "RUNTIME_BASE"])
@pytest.mark.parametrize("value", [None, "", " "])
def test_backend_runtime_missing_inputs_fail_before_commands(
    runtime_fixture_inputs, monkeypatch, key, value
):
    model = runtime_fixture_inputs
    if value is None:
        monkeypatch.delenv("MATE_BACKEND_" + key)
    else:
        monkeypatch.setenv("MATE_BACKEND_" + key, value)
    with pytest.raises(AssertionError, match="Missing MATE_BACKEND_" + key):
        next(model.prepare())
    assert not model.calls


@pytest.mark.parametrize(
    "key,value",
    [
        ("CHECKOUT", "relative/backend"),
        ("SOURCE_SHA", "a" * 39),
        ("SOURCE_SHA", "A" * 40),
        ("JAR_SHA256", "b" * 63),
        ("JAR_SHA256", "B" * 64),
        ("RUNTIME_BASE", "base AS other"),
        ("RUNTIME_BASE", "base\nRUN false"),
        ("RUNTIME_BASE", "--pull=true"),
    ],
)
def test_backend_runtime_invalid_inputs_fail_before_commands(
    runtime_fixture_inputs, monkeypatch, key, value
):
    model = runtime_fixture_inputs
    monkeypatch.setenv("MATE_BACKEND_" + key, value)
    with pytest.raises(AssertionError):
        next(model.prepare())
    assert not model.calls


@pytest.mark.parametrize("file", ["jar", "dockerfile", "config"])
@pytest.mark.parametrize("fault", ["missing", "directory", "outside-symlink"])
def test_backend_runtime_files_must_stay_inside_checkout(
    runtime_fixture_inputs, tmp_path, file, fault
):
    model = runtime_fixture_inputs
    path = model.files[file]
    path.unlink()
    if fault == "directory":
        path.mkdir()
    elif fault == "outside-symlink":
        outside = tmp_path / "outside-input"
        outside.write_bytes(model.contents[file])
        path.symlink_to(outside)
    with pytest.raises(AssertionError, match="regular file inside"):
        next(model.prepare())
    assert not model.calls


@pytest.mark.parametrize(
    "fault",
    ["head", "checkout-root", "git", "jar", "stage-missing", "stage-duplicate", "stage-not-final"],
)
def test_backend_runtime_invalid_source_never_builds(runtime_fixture_inputs, fault):
    model = runtime_fixture_inputs
    if fault == "head":
        model.state["head"] = "b" * 40
    elif fault == "checkout-root":
        model.state["top"] = str(model.files["jar"].parent)
    elif fault == "git":
        model.state["failure"] = fault
    elif fault == "jar":
        model.files["jar"].write_bytes(b"unapproved")
    else:
        content = model.contents["dockerfile"].decode()
        if fault == "stage-missing":
            content = content.replace("AS application", "AS other")
        elif fault == "stage-duplicate":
            content += "FROM runtime-base AS application\n"
        else:
            content += "FROM other AS final\n"
        model.files["dockerfile"].write_text(content)
    with pytest.raises((AssertionError, subprocess.CalledProcessError)):
        next(model.prepare())
    assert not any(call[0] == "docker" for call in model.calls)


@pytest.mark.parametrize("fault", ["docker-missing", "inspect", "os", "architecture", "copy"])
def test_backend_runtime_unavailable_base_or_bad_copy_never_builds(
    runtime_fixture_inputs, monkeypatch, fault
):
    model = runtime_fixture_inputs
    if fault == "os":
        model.base["Os"] = "windows"
    elif fault == "architecture":
        model.base["Architecture"] = "arm64"
    elif fault == "copy":
        monkeypatch.setattr(shutil, "copyfile", lambda src, dst: dst.write_bytes(b"corrupted"))
    else:
        model.state["failure"] = fault
    with pytest.raises((AssertionError, FileNotFoundError, subprocess.CalledProcessError)):
        next(model.prepare())
    assert not any(call[:2] == ["docker", "build"] for call in model.calls)


@pytest.mark.parametrize("fault", ["build", "base-drift", "image-platform", "entrypoint"])
def test_backend_runtime_failed_packaging_cleans_only_temporary_image(
    runtime_fixture_inputs, fault
):
    model = runtime_fixture_inputs
    if fault == "base-drift":
        model.state["base_drift"] = True
    elif fault == "image-platform":
        model.image["Architecture"] = "arm64"
    elif fault == "entrypoint":
        model.image["Config"]["Entrypoint"] = ["sh"]
    else:
        model.state["failure"] = fault
    with pytest.raises(AssertionError):
        next(model.prepare())
    builds = [call for call in model.calls if call[:2] == ["docker", "build"]]
    assert len(builds) == 1
    assert model.calls[-1] == ["docker", "image", "rm", builds[0][6]]
    assert model.files["jar"].read_bytes() == b"abc"


@pytest.mark.parametrize("dirty", [False, True])
def test_backend_runtime_uses_explicit_artifacts_and_records_source(
    runtime_fixture_inputs, capsys, dirty
):
    model = runtime_fixture_inputs
    model.state["dirty"] = " M synthetic-source\n" if dirty else ""
    preparation = model.prepare()
    runtime = next(preparation)
    try:
        assert runtime.backend == Path(model.inputs["MATE_BACKEND_CHECKOUT"])
        assert runtime.config.read_bytes() == model.contents["config"]
        assert model.contexts == [
            {
                "app.jar": b"abc",
                "Dockerfile": (
                    "FROM "
                    + model.inputs["MATE_BACKEND_RUNTIME_BASE"]
                    + " AS application\n\nCOPY app.jar /app/app.jar\nUSER 10001:10001\n"
                ).encode(),
            }
        ]
        output = capsys.readouterr().out
        assert model.inputs["MATE_BACKEND_SOURCE_SHA"] in output
        assert model.inputs["MATE_BACKEND_JAR_SHA256"] in output
        assert model.base["Id"] in output and runtime.info["Id"] in output
        assert "'source_dirty': " + str(dirty) in output
        assert "dockerfile_sha256" in output and "test_config_sha256" in output
        assert "explicit-test-config" not in output and "synthetic-source" not in output
    finally:
        preparation.close()
    assert model.calls[-1] == ["docker", "image", "rm", runtime.image]
    assert all(path.read_bytes() == model.contents[key] for key, path in model.files.items())


@pytest.mark.parametrize("jar_changed", [False, True])
def test_backend_runtime_rechecks_original_jar_even_after_test_failure(
    runtime_fixture_inputs, jar_changed
):
    model = runtime_fixture_inputs
    preparation = model.prepare()
    runtime = next(preparation)
    if jar_changed:
        model.files["jar"].write_bytes(b"changed during test")
    error = AssertionError if jar_changed else RuntimeError
    message = "Original approved JAR changed" if jar_changed else "synthetic consumer failure"
    with pytest.raises(error, match=message):
        preparation.throw(RuntimeError("synthetic consumer failure"))
    assert model.calls[-1] == ["docker", "image", "rm", runtime.image]


def test_backend_runtime_missing_postgres_fails_before_container_creation(tmp_path, monkeypatch):
    runtime = SimpleNamespace(config=tmp_path / "test-config", image="synthetic-backend")

    def missing(args, **kwargs):
        assert args == ["docker", "image", "inspect", "postgres:16-alpine"]
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(subprocess, "check_output", missing)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: pytest.fail("Missing PostgreSQL must not create containers"),
    )
    with pytest.raises(subprocess.CalledProcessError):
        test_real_backend_jvm_init_normal_term_has_no_remaining_process(runtime)


@pytest.mark.parametrize("fault", ["build-timeout", "config-write"])
def test_backend_runtime_setup_exception_cleans_its_image(
    runtime_fixture_inputs, monkeypatch, fault
):
    model = runtime_fixture_inputs
    original_run = subprocess.run
    original_write = Path.write_bytes

    def run(args, **kwargs):
        result = original_run(args, **kwargs)
        if fault == "build-timeout" and args[:2] == ["docker", "build"]:
            raise subprocess.TimeoutExpired(args, 120)
        return result

    def write(path, content):
        if fault == "config-write" and path.name == "application-test.yml":
            raise OSError("synthetic config write failure")
        return original_write(path, content)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(Path, "write_bytes", write)
    error = subprocess.TimeoutExpired if fault == "build-timeout" else OSError
    with pytest.raises(error):
        next(model.prepare())
    builds = [call for call in model.calls if call[:2] == ["docker", "build"]]
    assert len(builds) == 1
    assert model.calls[-1] == ["docker", "image", "rm", builds[0][6]]
    assert all(path.read_bytes() == model.contents[key] for key, path in model.files.items())


@pytest.mark.parametrize("jar_changed", [False, True])
def test_backend_runtime_cleanup_exception_still_checks_original_jar(
    runtime_fixture_inputs, monkeypatch, jar_changed
):
    model = runtime_fixture_inputs
    preparation = model.prepare()
    runtime = next(preparation)
    original_run = subprocess.run

    def run(args, **kwargs):
        original_run(args, **kwargs)
        assert args == ["docker", "image", "rm", runtime.image]
        raise subprocess.TimeoutExpired(args, 30)

    monkeypatch.setattr(subprocess, "run", run)
    if jar_changed:
        model.files["jar"].write_bytes(b"changed while cleanup fails")
    error = AssertionError if jar_changed else subprocess.TimeoutExpired
    with pytest.raises(error) as caught:
        preparation.close()
    if jar_changed:
        assert "Original approved JAR changed" in str(caught.value)
    assert model.calls[-1] == ["docker", "image", "rm", runtime.image]


def test_ci_keeps_full_docker_suite_and_explicit_backend_artifact_exclusion():
    import yaml

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text())
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["verify"]["steps"]
    tests = [step for step in steps if "pytest" in step.get("run", "")]
    assert len(tests) == 1
    step = tests[0]
    assert step["run"] == "uv run pytest -q -rs"
    assert step["env"]["MATE_DOCKER_TESTS"] == "1"
    assert step["env"]["MATE_BACKEND_RUNTIME_TESTS"] == "0"
    assert "excludes 2 Backend artifact integration tests" in step["name"]
    assert any("docker build --target runtime-base" in s.get("run", "") for s in steps)
