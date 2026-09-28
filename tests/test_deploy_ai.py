"""Docker/GPU/VM 없이 고정 AI 배포 권한 및 장애 복구 계약을 검증한다."""

import copy
import json
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import deploy_ai as ai

OLD = ai.REPOSITORY + "@sha256:" + "1" * 64
NEW = ai.REPOSITORY + "@sha256:" + "2" * 64
OLDER = ai.REPOSITORY + "@sha256:" + "3" * 64


def config():
    hosts = [
        f"mate-{env}-documents-bucket-example.s3.ap-northeast-2.amazonaws.com"
        for env in ("test", "prod")
    ]
    return {
        "shared_token": "synthetic-test-token-never-a-real-secret",
        "download_allowed_hosts": hosts,
        "minimum_confidence": 0.80,
        "backends": {
            env: {
                "base_url": "http://10.60.0.2:8100",
                "internal_token": "synthetic-test-token-never-a-real-secret",
                "document_host": host,
            }
            for env, host in zip(("test", "prod"), hosts)
        },
    }


def container(image, name=ai.PROJECT, running=True):
    return {
        "Name": f"/{name}",
        "Config": {
            "Image": image,
            "Labels": {
                **ai.LABEL,
                "com.docker.compose.project": ai.project_name(image),
                "com.docker.compose.service": "ai",
            },
        },
        "State": {"Running": running, "Paused": False, "Restarting": False},
    }


class FakeDeployment(ai.Deployment):
    def __init__(self, tmp_path, *, current=OLD, previous=OLDER, failure=None):
        super().__init__()
        self.state_path = tmp_path / "deployment.json"
        self.events = []
        self.failure = failure
        self.environment = ai.validate_config(config())
        self.containers = {}
        if current:
            self.containers[ai.PROJECT] = container(current)
        if previous:
            self.containers[ai.PREVIOUS] = container(previous, ai.PREVIOUS, False)
        self.initial = {"phase": "idle", "current": current, "previous": previous}
        ai.write_state(self.state_path, self.initial)

    def fail(self, point):
        if self.failure == point:
            self.failure = None
            raise RuntimeError("synthetic-secret must never escape")

    def container(self, name):
        return self.containers.get(name)

    def preflight(self, image):
        self.events.append("preflight")
        assert self.containers.get(ai.PROJECT, {}).get("State", {}).get("Running", True)
        self.fail("preflight")

    def isolated_run(self, image, code, *, gpu=False):
        self.events.append("gpu")
        assert gpu
        assert not any(item["State"]["Running"] for item in self.containers.values())
        self.fail("gpu")

    def compose(self, image, *args):
        self.events.append("compose")
        self.containers[ai.PROJECT] = container(image)
        self.fail("compose")

    def ready(self, image, timeout=360):
        self.events.append("ready:" + image)
        self.fail("ready" if image == NEW else "rollback-ready")
        assert self.containers[ai.PROJECT]["Config"]["Image"] == image
        assert self.containers[ai.PROJECT]["State"]["Running"]

    def command(self, *args, **kwargs):
        self.events.append(tuple(args))
        self.fail("command:" + args[0])
        if args[0] == "stop":
            self.containers[args[-1]]["State"]["Running"] = False
        elif args[0] == "rename":
            item = self.containers.pop(args[1])
            item["Name"] = "/" + args[2]
            self.containers[args[2]] = item
        elif args[0] == "start":
            self.containers[args[1]]["State"]["Running"] = True
        elif args[0] == "rm":
            assert not self.containers[args[1]]["State"]["Running"]
            self.containers.pop(args[1])
        else:
            raise AssertionError(args)
        return ""


@pytest.mark.parametrize(
    "bad",
    [
        "latest",
        OLD + " extra",
        OLD.upper(),
        OLD + "\n",
        OLD.replace("mate-ai", "mate-backend"),
        "--help",
        OLD[:-1],
    ],
)
def test_exact_digest_only(bad):
    with pytest.raises(RuntimeError):
        ai.validate_image(bad)
    assert ai.validate_image(OLD) == OLD


def test_runtime_contract_compares_both_backends_without_revealing_token():
    env = ai.validate_config(config())
    assert set(env) == {
        *ai.ENVIRONMENT,
        "MATE_AI_TOKEN",
        "MATE_AI_DOWNLOAD_HOSTS",
        "MATE_AI_CONFIDENCE",
    }
    assert json.loads(env["MATE_AI_DOWNLOAD_HOSTS"]) == config()["download_allowed_hosts"]


@pytest.mark.parametrize(
    "change",
    [
        lambda x: x.update(shared_token="short"),
        lambda x: x.update(extra="PYTHONPATH=/tmp"),
        lambda x: x.update(minimum_confidence=float("nan")),
        lambda x: x.update(minimum_confidence=True),
        lambda x: x.update(download_allowed_hosts=["*.amazonaws.com", "localhost"]),
        lambda x: x["backends"].pop("prod"),
        lambda x: x["backends"]["prod"].update(internal_token="other-synthetic-secret"),
        lambda x: x["backends"]["test"].update(base_url="http://0.0.0.0:8100"),
        lambda x: x["backends"]["prod"].update(
            document_host=x["backends"]["test"]["document_host"]
        ),
    ],
)
def test_bad_runtime_config_fails_closed_without_secret(change):
    value = config()
    change(value)
    with pytest.raises(RuntimeError) as error:
        ai.validate_config(value)
    assert "synthetic" not in str(error.value)


def test_duplicate_json_keys_rejected():
    with pytest.raises(RuntimeError, match="Duplicate"):
        ai.unique_json('{"shared_token":"a","shared_token":"b"}')


@pytest.mark.parametrize("problem", ["symlink", "writable", "owner", "hardlink", "public_secret"])
def test_root_paths_and_parent_trust(monkeypatch, problem):
    def metadata(path):
        leaf = path == Path("/etc/mate/ai/runtime.json")
        kind = stat.S_IFREG if leaf else stat.S_IFDIR
        mode = 0o600 if leaf else 0o755
        if problem == "symlink" and str(path) == "/etc/mate":
            kind = stat.S_IFLNK
        if problem == "writable" and str(path) == "/etc/mate":
            mode = 0o777
        if problem == "public_secret" and leaf:
            mode = 0o644
        return SimpleNamespace(
            st_mode=kind | mode,
            st_uid=901 if problem == "owner" and leaf else 0,
            st_nlink=2 if problem == "hardlink" and leaf else 1,
        )

    monkeypatch.setattr(Path, "lstat", metadata)
    with pytest.raises(RuntimeError):
        ai.trusted_path(Path("/etc/mate/ai/runtime.json"), private=True)


def test_command_cleans_environment_and_suppresses_errors(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "malicious")
    calls = []

    def execute(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 1, "synthetic-token", "synthetic-token")

    monkeypatch.setattr(ai.subprocess, "run", execute)
    with pytest.raises(RuntimeError) as failure:
        ai.Deployment().command("inspect", ai.PROJECT)
    assert "synthetic" not in str(failure.value)
    args, kwargs = calls[0]
    assert args[:3] == ai.DOCKER
    assert kwargs["env"] == ai.ENVIRONMENT
    assert kwargs["cwd"] == "/"
    assert kwargs["capture_output"]


def test_preflight_failure_does_not_stop_current(tmp_path):
    job = FakeDeployment(tmp_path, failure="preflight")
    with pytest.raises(RuntimeError):
        job.deploy(NEW, job.initial)
    assert job.events == ["preflight"]
    assert json.loads(job.state_path.read_text()) == job.initial


def test_switch_stops_one_gpu_before_warmup_and_retains_rollback(tmp_path):
    job = FakeDeployment(tmp_path)
    job.deploy(NEW, job.initial)
    assert (
        job.events.index(("stop", "--time", "45", ai.PROJECT))
        < job.events.index("gpu")
        < job.events.index("compose")
    )
    assert job.containers[ai.PREVIOUS]["Config"]["Image"] == OLD
    assert not job.containers[ai.PREVIOUS]["State"]["Running"]
    assert job.containers[ai.PROJECT]["Config"]["Image"] == NEW
    assert json.loads(job.state_path.read_text()) == {
        "phase": "idle",
        "current": NEW,
        "previous": OLD,
    }
    assert all("qwen" not in str(event) and "volume" not in str(event) for event in job.events)


@pytest.mark.parametrize(
    "failure", ["gpu", "compose", "ready", "command:stop", "command:rename", "command:rm"]
)
def test_failure_restores_old_service_and_never_leaks_output(tmp_path, failure):
    job = FakeDeployment(tmp_path, failure=failure)
    with pytest.raises(RuntimeError) as error:
        job.deploy(NEW, job.initial)
    assert "synthetic" not in str(error.value)
    assert job.containers[ai.PROJECT]["Config"]["Image"] == OLD
    assert job.containers[ai.PROJECT]["State"]["Running"]
    state = json.loads(job.state_path.read_text())
    assert state["phase"] == "idle" and state["current"] == OLD
    assert state["previous"] == (OLDER if failure == "command:rm" else None)


def test_rollback_failure_keeps_recovery_marker(tmp_path):
    job = FakeDeployment(tmp_path, failure="ready")
    original = job.command

    def fail_restore(*args, **kwargs):
        if args[0] == "start":
            raise RuntimeError("synthetic-secret")
        return original(*args, **kwargs)

    job.command = fail_restore
    with pytest.raises(RuntimeError, match="RECOVERY_REQUIRED"):
        job.deploy(NEW, job.initial)
    assert json.loads(job.state_path.read_text())["phase"] == "replacing"


def test_failed_first_deploy_cleans_only_own_candidate(tmp_path):
    job = FakeDeployment(tmp_path, current=None, previous=None, failure="ready")
    with pytest.raises(RuntimeError):
        job.deploy(NEW, job.initial)
    assert job.containers == {}
    assert json.loads(job.state_path.read_text()) == job.initial


@pytest.mark.parametrize(
    "mutation",
    [
        lambda s, j: s.update(phase="replacing"),
        lambda s, j: s.update(current=NEW),
        lambda s, j: j.containers[ai.PREVIOUS]["State"].update(Running=True),
        lambda s, j: j.containers.update({ai.WARMUP: container(NEW, ai.WARMUP)}),
    ],
)
def test_inconsistent_inventory_never_starts_preflight(tmp_path, mutation):
    job = FakeDeployment(tmp_path)
    state = copy.deepcopy(job.initial)
    mutation(state, job)
    with pytest.raises(RuntimeError):
        job.deploy(NEW, state)
    assert not job.events


def test_compose_uses_digest_project_and_fixed_file_without_ambient_environment(monkeypatch):
    job = ai.Deployment()
    job.environment = ai.validate_config(config())
    calls = []
    monkeypatch.setattr(job, "command", lambda *args, **kwargs: calls.append((args, kwargs)))
    job.compose(NEW, "up", "-d", "ai")
    args, kwargs = calls[0]
    assert args[:3] == ("compose", "--project-name", ai.project_name(NEW))
    assert args[args.index("--env-file") + 1] == "/dev/null"
    assert args[args.index("--file") + 1] == str(ai.COMPOSE)
    assert kwargs["environment"]["MATE_AI_IMAGE"] == NEW
    assert ai.project_name(NEW) != ai.project_name(OLD)


def test_offline_gpu_check_has_no_secrets_or_model_volume(monkeypatch):
    job = ai.Deployment()
    calls = []
    monkeypatch.setattr(job, "command", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(job, "container", lambda name: None)
    job.isolated_run(NEW, ai.GPU_CHECK, gpu=True)
    args, kwargs = calls[0]
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("--gpus") + 1] == "device=0"
    assert args[args.index("--entrypoint") + 1] == "python"
    assert "--volume" not in args and "--mount" not in args
    assert "MATE_AI_TOKEN" not in str(args)
    assert kwargs["timeout"] == 360


def test_gpu_timeout_cleanup_before_rollback(monkeypatch):
    job = ai.Deployment()
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        if args[0] == "run":
            raise RuntimeError("timeout")

    inventory = iter([container(NEW, ai.WARMUP), None])
    monkeypatch.setattr(job, "command", command)
    monkeypatch.setattr(job, "container", lambda _: next(inventory))
    with pytest.raises(RuntimeError):
        job.isolated_run(NEW, ai.GPU_CHECK, gpu=True)
    assert calls[-1] == ("stop", "--time", "45", ai.WARMUP)


def test_same_digest_is_readiness_only(tmp_path):
    job = FakeDeployment(tmp_path)
    env = job.environment
    job.containers[ai.PROJECT]["Config"]["Env"] = [
        "MATE_OCR_INTERNAL_TOKEN=" + env["MATE_AI_TOKEN"],
        "MATE_OCR_DOWNLOAD_ALLOWED_HOSTS=" + env["MATE_AI_DOWNLOAD_HOSTS"],
        "MATE_OCR_MINIMUM_CONFIDENCE=" + env["MATE_AI_CONFIDENCE"],
        "MATE_OCR_PROVIDER=paddle",
        "MATE_OCR_ENVIRONMENT=production",
        "MATE_OCR_ALLOW_HTTP_DOWNLOAD=false",
    ]
    job.deploy(OLD, job.initial)
    assert job.events == ["ready:" + OLD]


def test_same_digest_does_not_report_success_with_config_drift(tmp_path):
    job = FakeDeployment(tmp_path)
    with pytest.raises(RuntimeError, match="config differs"):
        job.deploy(OLD, job.initial)
    assert job.events == []


def test_leftover_warmup_never_starts_old_gpu_on_rollback(tmp_path):
    job = FakeDeployment(tmp_path)

    def leaked_warmup(*args, **kwargs):
        job.containers[ai.WARMUP] = container(NEW, ai.WARMUP)
        raise RuntimeError("warmup stop failed")

    job.isolated_run = leaked_warmup
    with pytest.raises(RuntimeError, match="RECOVERY_REQUIRED"):
        job.deploy(NEW, job.initial)
    assert not any(event == ("start", ai.PROJECT) for event in job.events)
    assert not job.containers[ai.PREVIOUS]["State"]["Running"]
    assert json.loads(job.state_path.read_text())["phase"] == "replacing"


def test_container_rejects_foreign_compose_and_never_treats_daemon_failure_as_absence(monkeypatch):
    job = ai.Deployment()
    item = container(OLD)
    item["Config"]["Labels"]["com.docker.compose.project"] = "unrelated"
    outputs = iter([ai.PROJECT, json.dumps([item])])
    monkeypatch.setattr(job, "command", lambda *a, **k: next(outputs))
    with pytest.raises(RuntimeError):
        job.container(ai.PROJECT)
    monkeypatch.setattr(
        job, "command", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("daemon unavailable"))
    )
    with pytest.raises(RuntimeError):
        job.container(ai.PROJECT)


def test_checkpoint_failure_before_replacement_does_not_stop_old(tmp_path, monkeypatch):
    job = FakeDeployment(tmp_path)
    monkeypatch.setattr(ai, "write_state", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        job.deploy(NEW, job.initial)
    assert job.events == ["preflight"]
    assert job.containers[ai.PROJECT]["State"]["Running"]


def test_candidate_stop_failure_never_starts_second_gpu(tmp_path):
    job = FakeDeployment(tmp_path, failure="ready")
    original = job.command

    def command(*args, **kwargs):
        if args[0] == "stop" and job.containers[ai.PROJECT]["Config"]["Image"] == NEW:
            raise RuntimeError("failed candidate stop")
        return original(*args, **kwargs)

    job.command = command
    with pytest.raises(RuntimeError, match="RECOVERY_REQUIRED"):
        job.deploy(NEW, job.initial)
    assert not job.containers[ai.PREVIOUS]["State"]["Running"]
    assert job.containers[ai.PROJECT]["State"]["Running"]
    assert json.loads(job.state_path.read_text())["phase"] == "replacing"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda x: x.update(Architecture="arm64"),
        lambda x: x.update(Os="windows"),
        lambda x: x.update(RepoDigests=[OLD]),
        lambda x: x["Config"].update(User="root"),
        lambda x: x["Config"].update(Volumes={"/models": {}}),
    ],
)
def test_wrong_image_metadata_never_runs_gpu_or_compose(monkeypatch, mutation):
    job = ai.Deployment()
    item = {
        "Os": "linux",
        "Architecture": "amd64",
        "RepoDigests": [NEW],
        "Config": {"User": "10001:10001", "Volumes": None},
    }
    mutation(item)
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        return "" if args[0] == "pull" else json.dumps([item])

    monkeypatch.setattr(job, "command", command)
    with pytest.raises(RuntimeError, match="runtime contract"):
        job.preflight(NEW)
    assert [args[0] for args in calls] == ["pull", "image"]


def test_concurrent_deployment_refused_before_reading_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(ai.sys, "platform", "linux")
    monkeypatch.setattr(ai.sys, "argv", ["mate-deploy-ai", NEW])
    monkeypatch.setattr(ai.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ai.os, "chdir", lambda _: None)
    monkeypatch.setattr(ai.os, "umask", lambda _: None)
    monkeypatch.setattr(ai, "STATE_DIR", tmp_path)
    monkeypatch.setattr(ai, "trusted_path", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        ai.os,
        "fstat",
        lambda _: SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0, st_nlink=1),
    )

    def locked(fd, flags):
        assert flags == ai.fcntl.LOCK_EX | ai.fcntl.LOCK_NB
        raise BlockingIOError

    monkeypatch.setattr(ai.fcntl, "flock", locked)
    monkeypatch.setattr(
        Path, "read_text", lambda *args, **kwargs: pytest.fail("must not read config while locked")
    )
    with pytest.raises(SystemExit, match="Another AI deployment"):
        ai.main()
