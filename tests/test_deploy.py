"""배포 순서와 실패 경로를 Docker 없이 독립적으로 검증한다."""

from pathlib import Path

import pytest

from ops import deploy as module
from ops.deploy import Deployment, atomic_write, backend_sessions, parse_routes, validate_image

IMAGE = "ghcr.io/mate-pjt/mate-backend@sha256:" + "a" * 64


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        (1, "", "error: no such object: mate-test-green\n", False),
        (1, "", "Error: No such object: mate-test-green\n", False),
        (1, "", "Error response from daemon: No such container: mate-test-green", False),
        (0, "true\n", "", True),
        (0, "false\n", "", False),
    ],
)
def test_running_handles_missing_and_existing_containers(
    tmp_path, monkeypatch, returncode, stdout, stderr, expected
):
    instance = Deployment("test", tmp_path)
    monkeypatch.setattr(
        instance,
        "docker",
        lambda *args, **kwargs: module.subprocess.CompletedProcess(
            args, returncode, stdout, stderr
        ),
    )
    assert instance.running("green") is expected


@pytest.mark.parametrize(
    "stderr",
    [
        "Cannot connect to the Docker daemon",
        "permission denied",
        "dial unix /var/run/docker.sock: no such file or directory",
        "error: no such object: another-container",
    ],
)
def test_running_does_not_hide_docker_errors(tmp_path, monkeypatch, stderr):
    instance = Deployment("test", tmp_path)
    monkeypatch.setattr(
        instance,
        "docker",
        lambda *args, **kwargs: module.subprocess.CompletedProcess(args, 1, "", stderr),
    )
    with pytest.raises(RuntimeError, match="Cannot inspect backend container"):
        instance.running("green")


@pytest.mark.parametrize(
    ("environment", "profile", "base_port"),
    [("test", "dev", 18210), ("prod", "prod", 18200)],
)
@pytest.mark.parametrize("slot", ["blue", "green"])
def test_start_passes_only_explicit_runtime_settings(
    tmp_path, monkeypatch, environment, profile, base_port, slot
):
    # 배포 runner의 설정이나 비밀값이 그대로 컨테이너에 전달되지 않아야 한다.
    monkeypatch.setenv("SPRING_PROFILES_ACTIVE", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic-not-a-real-key")
    monkeypatch.setenv("SPRING_APPLICATION_JSON", '{"spring.flyway.enabled": true}')
    calls = []
    monkeypatch.setattr(
        module.subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs))
    )

    instance = Deployment(environment, tmp_path)
    instance.start(slot, IMAGE)

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert "compose" in args
    assert instance.container(slot) in args
    test_file = str(tmp_path / "ops/compose/backend-test.yaml")
    assert (test_file in args) is (environment == "test")
    if environment == "test":
        assert args.index(test_file) > args.index(str(tmp_path / "ops/compose/backend.yaml"))
    assert kwargs["check"] is True
    assert kwargs["env"] == {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/root",
        "MATE_ENVIRONMENT": environment,
        "SLOT": slot,
        "BACKEND_IMAGE": IMAGE,
        "BACKEND_PORT": str(base_port + (slot == "green")),
        "BACKEND_MEMORY": "2g" if environment == "prod" else "1536m",
        "BACKEND_CPUS": "2" if environment == "prod" else "1",
        "BACKEND_SPRING_PROFILE": profile,
    }


@pytest.mark.parametrize(
    "image",
    [
        "ghcr.io/mate-pjt/mate-backend:latest",
        "other/image@sha256:" + "a" * 64,
        IMAGE + ";id",
        IMAGE.upper(),
    ],
)
def test_image_is_an_immutable_allowed_artifact(image):
    with pytest.raises(ValueError):
        validate_image(image)
    assert validate_image(IMAGE) == IMAGE


def test_routing_parser_and_session_counter_fail_closed():
    assert parse_routes("# map\n0x123 prod prod_blue\n0x456 test test_green\n") == {
        "prod": "prod_blue",
        "test": "test_green",
    }
    for text in (
        "",
        "prod prod_blue\n",
        "prod other\ntest test_blue\n",
        "prod prod_blue\nprod prod_green\ntest test_blue\n",
    ):
        with pytest.raises(ValueError):
            parse_routes(text)
    assert backend_sessions("# pxname,svname,scur\nprod_blue,BACKEND,2\n", "prod_blue") == 2
    with pytest.raises(RuntimeError):
        backend_sessions("# pxname,svname,scur\n", "prod_blue")


class FakeDeployment(Deployment):
    def __init__(self, root, *, occupied=False, retire_ok=True):
        super().__init__("prod", root)
        self.calls = []
        self.occupied = occupied
        self.retire_ok = retire_ok

    def routes(self):
        return {"prod": "prod_blue", "test": "test_blue"}

    def running(self, slot):
        return slot == "blue" or self.occupied

    def start(self, slot, image):
        self.calls.append(("start", slot, image))

    def switch(self, slot):
        self.calls.append(("switch", slot))

    def retire(self, slot, *timeouts):
        self.calls.append(("retire", slot))
        return self.retire_ok


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(
        module.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 20 * 1024**3})()
    )
    monkeypatch.setattr(module, "health_ready", lambda _: True)
    monkeypatch.setattr(
        module, "proxy_command", lambda *args: "# pxname,svname,status\nprod_green,app,UP\n"
    )
    monkeypatch.setattr(
        module, "wait_until", lambda predicate, timeout: any(predicate() for _ in range(3))
    )
    return FakeDeployment(tmp_path)


def test_deploy_only_switches_after_health_then_retires(deployment):
    assert deployment.rolling_deploy(IMAGE) == "DEPLOYED"
    assert deployment.calls == [("start", "green", IMAGE), ("switch", "green"), ("retire", "blue")]
    assert IMAGE in (deployment.root / "state/prod.json").read_text()


def test_health_failure_keeps_old_route(deployment, monkeypatch):
    monkeypatch.setattr(module, "health_ready", lambda _: False)
    with pytest.raises(RuntimeError, match="readiness failed"):
        deployment.rolling_deploy(IMAGE)
    assert all(call[0] != "switch" for call in deployment.calls)


def test_never_replaces_a_draining_slot(deployment):
    deployment.occupied = True
    with pytest.raises(RuntimeError, match="still running"):
        deployment.rolling_deploy(IMAGE)
    assert not deployment.calls


def test_slow_shutdown_is_reported_without_kill(deployment):
    deployment.retire_ok = False
    assert deployment.rolling_deploy(IMAGE) == "DRAIN_PENDING"
    assert ("switch", "green") in deployment.calls


def test_retire_does_not_signal_until_requests_finish(tmp_path, monkeypatch):
    instance = Deployment("prod", tmp_path)
    monkeypatch.setattr(instance, "running", lambda _: True)
    monkeypatch.setattr(module, "wait_until", lambda *args: False)
    monkeypatch.setattr(
        instance, "docker", lambda *args: pytest.fail("Must not signal with requests still active")
    )
    assert instance.retire("blue", 1, 1) is False


def test_slow_spring_shutdown_gets_term_but_not_kill(tmp_path, monkeypatch):
    instance = Deployment("prod", tmp_path)
    calls = []
    wait_results = iter([True, False])
    monkeypatch.setattr(instance, "running", lambda _: True)
    monkeypatch.setattr(module, "wait_until", lambda *args: next(wait_results))
    monkeypatch.setattr(instance, "docker", lambda *args: calls.append(args))
    assert instance.retire("blue", 1, 1) is False
    assert calls == [
        ("update", "--restart=no", "mate-prod-blue"),
        ("kill", "--signal=TERM", "mate-prod-blue"),
    ]


@pytest.fixture
def routing(tmp_path, monkeypatch):
    path = tmp_path / "proxy/maps/routes.map"
    path.parent.mkdir(parents=True)
    path.write_text("prod prod_blue\ntest test_blue\n")
    state = {"prod": "prod_blue", "test": "test_blue"}
    instance = Deployment("prod", tmp_path)
    monkeypatch.setattr(instance, "routes", lambda: state.copy())

    def command(text, root):
        _, _, _, environment, backend = text.split()
        state[environment] = backend
        return ""

    monkeypatch.setattr(module, "proxy_command", command)
    return instance, path, state


@pytest.mark.parametrize("failure_stage", ["file-fsync", "replace", "directory-fsync"])
def test_map_persistence_failure_rolls_back_disk_and_runtime(routing, monkeypatch, failure_stage):
    instance, path, state = routing
    original_fsync, original_replace = module.os.fsync, module.os.replace
    calls = 0

    def fsync(fd):
        nonlocal calls
        calls += 1
        if calls == (1 if failure_stage == "file-fsync" else 2) and failure_stage != "replace":
            raise OSError("fsync failure")
        return original_fsync(fd)

    def replace(source, target):
        if failure_stage == "replace":
            monkeypatch.setattr(module.os, "replace", original_replace)
            raise OSError("replace failure")
        return original_replace(source, target)

    monkeypatch.setattr(module.os, "fsync", fsync)
    monkeypatch.setattr(module.os, "replace", replace)
    with pytest.raises(OSError):
        instance.switch("green")
    assert parse_routes(path.read_text()) == state == {"prod": "prod_blue", "test": "test_blue"}


@pytest.mark.parametrize("after_replace", [False, True])
def test_maintenance_route_failure_never_switches_back_to_old(routing, monkeypatch, after_replace):
    instance, path, state = routing
    writes = []
    original = module.atomic_write

    def fail(target, content):
        writes.append(content)
        if after_replace:
            original(target, content)
        raise OSError("unknown durable map outcome")

    monkeypatch.setattr(module, "atomic_write", fail)
    with pytest.raises(RuntimeError, match="no automatic route recovery"):
        instance.switch("green", recover=False)
    assert len(writes) == 1
    assert state == {"prod": "prod_green", "test": "test_blue"}
    assert parse_routes(path.read_text())["prod"] == (
        "prod_green" if after_replace else "prod_blue"
    )


@pytest.mark.parametrize("rollback_replaced", [False, True])
def test_failed_disk_rollback_aligns_runtime_to_actual_disk(
    routing, monkeypatch, rollback_replaced
):
    instance, path, state = routing
    writes = 0

    def write(target, content):
        nonlocal writes
        writes += 1
        if writes == 1 or rollback_replaced:
            atomic_write(target, content)
        raise OSError("persistence failure")

    monkeypatch.setattr(module, "atomic_write", write)
    with pytest.raises(RuntimeError, match="current disk map.*durable rollback failed"):
        instance.switch("green")
    assert parse_routes(path.read_text()) == state
    assert state["prod"] == ("prod_blue" if rollback_replaced else "prod_green")


@pytest.mark.parametrize("response", ["refused", "", None])
def test_failed_proxy_recovery_is_explicit(routing, monkeypatch, response):
    instance, path, state = routing
    commands = 0

    def command(text, root):
        nonlocal commands
        commands += 1
        if commands == 1:
            state["prod"] = "prod_green"
            return ""
        if response is None:
            raise OSError("socket unavailable")
        return response  # Empty acknowledgement without state change must also fail.

    def write(target, content):
        atomic_write(target, content)
        if "prod_green" in content:
            raise OSError("directory fsync failure")

    monkeypatch.setattr(module, "proxy_command", command)
    monkeypatch.setattr(module, "atomic_write", write)
    with pytest.raises(RuntimeError, match="consistency could not be verified"):
        instance.switch("green")
    assert parse_routes(path.read_text())["prod"] == "prod_blue"
    assert state["prod"] == "prod_green"


def test_existing_map_mismatch_blocks_switch(routing, monkeypatch):
    instance, path, state = routing
    path.write_text("prod prod_green\ntest test_blue\n")
    monkeypatch.setattr(module, "proxy_command", lambda *args: pytest.fail("must not switch"))
    with pytest.raises(RuntimeError, match="Routing map mismatch"):
        instance.switch("green")


def test_atomic_file_is_private_and_replaced(tmp_path):
    path = Path(tmp_path) / "map"
    atomic_write(path, "old")
    atomic_write(path, "new")
    assert path.read_text() == "new"
    assert path.stat().st_mode & 0o777 == 0o600


def test_test_deploy_never_loads_prod_policy_or_metadata(tmp_path, monkeypatch):
    instance = Deployment("test", tmp_path)
    from types import SimpleNamespace

    def dependency(root, name):
        assert name == "backend_test_cutover.py"
        return SimpleNamespace(TestCutover=lambda *a: SimpleNamespace(run=lambda image: "DEPLOYED"))

    monkeypatch.setattr(module, "load_sibling", dependency)
    monkeypatch.setattr(
        instance, "rolling_deploy", lambda *a, **k: pytest.fail("no rolling fallback")
    )
    assert instance.deploy(IMAGE) == "DEPLOYED"


def test_prepared_start_never_pulls_and_is_bounded(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: calls.append((a, k)))
    Deployment("prod", tmp_path).start("green", IMAGE, prepared=True)
    arguments, options = calls[0]
    assert arguments[0][arguments[0].index("--pull") + 1] == "never"
    assert options["timeout"] == 180
    assert "--env-file" in arguments[0] and "/dev/null" in arguments[0]
