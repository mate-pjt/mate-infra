"""Maintenance failures use durable evidence, never an automatic old rollback."""

import copy
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import backend_maintenance as m
from ops import deploy

IMAGE = deploy.REPOSITORY + "@sha256:" + "a" * 64
OLD_IMAGE = deploy.REPOSITORY + "@sha256:" + "b" * 64
IMAGE_ID = "sha256:" + "c" * 64
OLD_ID = "sha256:" + "d" * 64


def policy_info():
    return {
        "id": IMAGE_ID,
        "os": "linux",
        "arch": "amd64",
        "digests": [IMAGE],
        "labels": {
            "io.mate.deploy.schema": "1",
            "io.mate.deploy.mode": "maintenance",
            "io.mate.deploy.writer-epoch": "1",
            "io.mate.deploy.run-id": "123",
            "io.mate.deploy.verify-attempt": "2",
            "org.opencontainers.image.revision": "e" * 40,
            "org.opencontainers.image.source": m.SOURCE,
        },
    }


def closed_gate():
    return {
        "function": {
            "oid": "10",
            "xmin": "20",
            "owner": "mate_airflow_admin",
            "body": m.GATE_BODY,
            "security_definer": True,
            "config": ["search_path=pg_catalog"],
            "language": "plpgsql",
            "result": "trigger",
        },
        "triggers": [
            {
                "rel": rel,
                "oid": str(i),
                "xmin": "20",
                "tgname": "mate_deployment_admission",
                "tgenabled": "A",
                "tgtype": 31,
                "tgattr": "",
                "tgnargs": 0,
                "tgqual": None,
                "argument_bytes": 0,
                "tgfoid": "10",
                "definition": "fixture",
            }
            for i, rel in enumerate(("dag_run", "task_instance"), 11)
        ],
    }


@pytest.mark.parametrize(
    "label,value",
    [
        ("io.mate.deploy.schema", "2"),
        ("io.mate.deploy.mode", "unknown"),
        ("io.mate.deploy.writer-epoch", "-1"),
        ("io.mate.deploy.writer-epoch", "65536"),
        ("io.mate.deploy.writer-epoch", "01"),
        ("io.mate.deploy.run-id", "0"),
        ("io.mate.deploy.run-id", "9223372036854775808"),
        ("io.mate.deploy.verify-attempt", "0"),
        ("org.opencontainers.image.revision", "main"),
        ("org.opencontainers.image.source", "other"),
    ],
)
def test_invalid_policy_fails_before_any_host_action(label, value):
    info = policy_info()
    info["labels"][label] = value
    with pytest.raises(RuntimeError):
        m.image_policy(info, IMAGE)


@pytest.mark.parametrize("key", list(policy_info()["labels"]))
def test_missing_policy_never_defaults_to_rolling(key):
    info = policy_info()
    del info["labels"][key]
    with pytest.raises(RuntimeError):
        m.image_policy(info, IMAGE)


@pytest.mark.parametrize(
    "field,value", [("arch", "arm64"), ("os", "windows"), ("id", "tag"), ("digests", [OLD_IMAGE])]
)
def test_prepared_image_identity_is_verified(field, value):
    info = policy_info() | {field: value}
    with pytest.raises(RuntimeError):
        m.image_policy(info, IMAGE)


@pytest.fixture
def helper(monkeypatch):
    monkeypatch.setattr(deploy, "root_path", lambda *a, **k: None)
    monkeypatch.setattr(deploy, "wait_until", lambda predicate, timeout, interval: predicate())
    return deploy


@pytest.fixture
def production(tmp_path, helper):
    (tmp_path / "state").mkdir()
    return m.Production(deploy.Deployment("prod", tmp_path), helper)


@pytest.fixture
def inventory_fixture(production, monkeypatch):
    containers = []
    processes = []
    top_output = {"other-id": "PID\n101\n102\n", "slot-id": "PID\n201\n"}
    top_calls = []

    class Process:
        def __init__(self, pid, uid, comm, cgroup="0::/system.slice/ssh.service\n"):
            self.name = str(pid)
            self.uid = uid
            self.files = {"comm": comm, "cgroup": cgroup}

        def stat(self):
            return SimpleNamespace(st_uid=self.uid)

        def __truediv__(self, name):
            def read_text():
                if isinstance(self.files[name], Exception):
                    raise self.files[name]
                return self.files[name]

            return SimpleNamespace(read_text=read_text)

    def command(*args):
        assert args[0] == "top" and args[2:] == ("-eo", "pid")
        top_calls.append(args[1])
        result = top_output[args[1]]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(production, "containers", lambda: containers)
    monkeypatch.setattr(production, "command", command)
    monkeypatch.setattr(m, "Path", lambda path: SimpleNamespace(iterdir=lambda: iter(processes)))
    return SimpleNamespace(
        production=production,
        containers=containers,
        processes=processes,
        process=Process,
        top_output=top_output,
        top_calls=top_calls,
    )


def inventory_container(**changes):
    return {
        "id": "other-id",
        "name": "/cartify-app",
        "image": "cartify:latest",
        "image_id": "other-image",
        "running": True,
        "restarting": False,
        "paused": False,
        "pid": 101,
        "user": "cartify",
        "mounts": [],
        "project": "cartify",
        "service": "app",
    } | changes


def test_writer_inventory_accepts_named_user_container_processes(inventory_fixture):
    f = inventory_fixture
    f.containers.append(inventory_container())
    f.processes.extend([f.process(101, 10001, "docker-init"), f.process(102, 10001, "java")])

    f.production.writer_inventory({})

    assert f.top_calls == ["other-id"]


def container_cgroup(container_id):
    return f"0::/system.slice/docker-{container_id}.scope\n"


def test_writer_inventory_accepts_healthcheck_started_after_top(inventory_fixture):
    """컨테이너 상태 점검은 top으로 목록을 읽은 뒤에도 잠깐 떴다 사라진다."""
    f = inventory_fixture
    f.containers.append(inventory_container(id="e" * 64))
    f.top_output["e" * 64] = "PID\n101\n"
    f.processes.append(f.process(150, 10001, "runc:[2:INIT]", container_cgroup("e" * 64)))

    f.production.writer_inventory({})


@pytest.mark.parametrize("file", ["comm", "cgroup"])
@pytest.mark.parametrize("error", [FileNotFoundError, ProcessLookupError])
def test_writer_inventory_ignores_process_that_exits_while_reading(inventory_fixture, file, error):
    f = inventory_fixture
    process = f.process(150, 10001, "curl")
    process.files[file] = error()
    f.processes.append(process)

    f.production.writer_inventory({})


@pytest.mark.parametrize(
    "cgroup",
    [
        container_cgroup("f" * 64),
        container_cgroup("d" * 64),
        "0::/user.slice/docker-" + "e" * 64 + ".scope\n",
        "0::/system.slice/docker-" + "e" * 64 + ".scope.service\n",
        "",
    ],
)
def test_writer_inventory_rejects_process_outside_checked_containers(inventory_fixture, cgroup):
    f = inventory_fixture
    f.containers.append(inventory_container(id="e" * 64))
    f.containers.append(inventory_container(id="d" * 64, running=False, pid=0))
    f.top_output["e" * 64] = "PID\n101\n"
    f.processes.append(f.process(150, 10001, "java", cgroup))
    with pytest.raises(RuntimeError, match="Unmanaged runtime process"):
        f.production.writer_inventory({})


@pytest.mark.parametrize("uid,comm", [(10001, "worker"), (1000, "java")])
def test_writer_inventory_rejects_uncontained_host_process(inventory_fixture, uid, comm):
    f = inventory_fixture
    f.containers.append(inventory_container())
    f.processes.append(f.process(999, uid, comm))
    with pytest.raises(RuntimeError, match="Unmanaged runtime process"):
        f.production.writer_inventory({})


@pytest.mark.parametrize(
    "changes",
    [
        {"image": IMAGE},
        {"name": "/mate-prod-rogue"},
        {"mounts": [{"Source": "/etc/mate/prod/identity"}]},
    ],
)
def test_writer_inventory_rejects_unmanaged_backend_container(inventory_fixture, changes):
    f = inventory_fixture
    f.containers.append(inventory_container(**changes))
    with pytest.raises(RuntimeError, match="Unmanaged Backend writer container"):
        f.production.writer_inventory({})
    assert f.top_calls == []


def prod_database(**changes):
    return (
        inventory_container(
            name="/mate-prod-postgres",
            image="mate-prod-postgres:16.15-pgbackrest2.60.2",
            project="mate-prod-db",
            service="postgres",
            mounts=[
                {"Source": "/etc/mate/prod/postgres/server.key"},
                {"Source": "/var/lib/docker/volumes/mate_prod_postgres/_data"},
            ],
        )
        | changes
    )


def test_writer_inventory_accepts_prod_database(inventory_fixture):
    """운영 DB는 이름과 설정 폴더가 운영 Backend와 비슷하지만 Backend가 아니다."""
    f = inventory_fixture
    f.containers.append(prod_database())
    f.production.writer_inventory({})
    assert f.top_calls == ["other-id"]


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "/mate-prod-postgres-2"},
        {"image": IMAGE},
        {"project": "other"},
        {"service": "backend"},
        {"mounts": [{"Source": "/etc/mate/prod/identity"}]},
        {"mounts": []},
        {"mounts": [{"Source": "/var/lib/docker/volumes/mate_prod_postgres/_data"}]},
        *(
            {"mounts": [{"Source": "/etc/mate/prod/postgres/server.key"}, {"Source": source}]}
            for source in ("/etc/mate/prod/identity", "/etc/mate/prod", "/etc/mate", "/etc", "/")
        ),
    ],
)
def test_writer_inventory_rejects_container_posing_as_prod_database(inventory_fixture, changes):
    f = inventory_fixture
    f.containers.append(prod_database(**changes))
    with pytest.raises(RuntimeError, match="Unmanaged Backend writer container"):
        f.production.writer_inventory({})


@pytest.mark.parametrize(
    "changes,message",
    [
        ({"project": "wrong"}, "ownership drift"),
        ({"paused": True}, "state is unknown"),
        ({"restarting": True}, "state is unknown"),
        ({"running": False, "pid": 201}, "state is unknown"),
        ({"mounts": [{"Source": "/etc/mate/prod/identity"}]}, "prod identity access"),
    ],
)
def test_writer_inventory_rejects_invalid_test_slot(inventory_fixture, changes, message):
    f = inventory_fixture
    slot = inventory_container(
        id="slot-id", name="/mate-test-blue", project="mate-test-blue", service="backend", pid=201
    )
    f.containers.append(slot | changes)
    with pytest.raises(RuntimeError, match=message):
        f.production.writer_inventory({})


@pytest.mark.parametrize(
    "output", ["", "not PID\n101\n", "PID\nnot-a-pid\n", RuntimeError("top failed")]
)
def test_writer_inventory_rejects_unknown_container_processes(inventory_fixture, output):
    f = inventory_fixture
    f.containers.append(inventory_container())
    f.top_output["other-id"] = output
    with pytest.raises((RuntimeError, ValueError)):
        f.production.writer_inventory({})


@pytest.mark.parametrize("failures", [1, 2, 3])
def test_writer_inventory_counts_again_when_a_temporary_container_vanishes(
    inventory_fixture, monkeypatch, failures
):
    """`docker run --rm`으로 잠깐 뜬 컨테이너가 사라져도 배포를 멈추지 않는다. 계속 실패하면 멈춘다."""
    f = inventory_fixture
    f.containers.append(inventory_container())
    command, sleeps = f.production.command, []
    monkeypatch.setattr(m.time, "sleep", sleeps.append)

    def vanishing(*args):
        if len(f.top_calls) < failures:
            f.top_calls.append("vanished")
            raise m.CommandFailed("No such container")
        return command(*args)

    monkeypatch.setattr(f.production, "command", vanishing)
    if failures == 3:
        with pytest.raises(m.CommandFailed):
            f.production.writer_inventory({})
    else:
        f.production.writer_inventory({})
        assert f.top_calls[-1] == "other-id"
    assert sleeps == [1] * min(failures, 2)


def test_writer_inventory_checks_adopted_prod_slot(inventory_fixture):
    f = inventory_fixture
    f.containers.append(
        inventory_container(
            id="slot-id",
            name="/mate-prod-blue",
            project="mate-prod-blue",
            service="backend",
            pid=201,
        )
    )
    f.processes.append(f.process(201, 10001, "java"))
    f.production.writer_inventory({"slot-id": "other-image"})
    with pytest.raises(RuntimeError, match="Active prod writer inventory"):
        f.production.writer_inventory({})


@pytest.mark.parametrize(
    "phase",
    [
        "preflight-intent",
        "probe-create-intent",
        "probe-start-intent",
        "close-admission-intent",
        "admission-closed",
        "old-term-intent",
        "migration-may-have-started",
        "restoring-admission",
    ],
)
def test_incomplete_journal_blocks_every_prod_retry_without_commands(
    production, monkeypatch, phase
):
    production.journal.write(phase)
    monkeypatch.setattr(production, "command", lambda *a, **k: pytest.fail("no retry child"))
    with pytest.raises(RuntimeError, match="Incomplete prod"):
        production.run(IMAGE)
    assert production.journal.read()["phase"] == phase


def test_pipeline_lock_is_nonblocking_and_never_replaced(tmp_path, helper):
    path = tmp_path / "deployment.lock"
    path.touch(mode=0o600)
    inode = path.stat().st_ino
    with path.open("r+") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            with m.locked(path, helper):
                pytest.fail("must not acquire occupied lock")
    with m.locked(path, helper):
        assert path.stat().st_ino == inode
    assert path.stat().st_ino == inode


def test_journal_write_failure_does_not_claim_a_later_phase(production, monkeypatch):
    production.journal.write("preflight-intent")
    original = production.journal.value.copy()
    monkeypatch.setattr(deploy, "atomic_write", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        production.journal.write("close-admission-intent")
    assert production.journal.value == original
    assert production.journal.path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("failure", ["file-fsync", "replace", "directory-fsync"])
def test_atomic_journal_failure_never_allows_retry(production, monkeypatch, failure):
    production.journal.write("preflight-intent")
    fsync, replace = deploy.os.fsync, deploy.os.replace
    calls = 0

    def failing_fsync(descriptor):
        nonlocal calls
        calls += 1
        if calls == (1 if failure == "file-fsync" else 2) and failure != "replace":
            raise OSError("synthetic persistence failure")
        return fsync(descriptor)

    def failing_replace(source, target):
        if failure == "replace":
            raise OSError("synthetic replace failure")
        return replace(source, target)

    monkeypatch.setattr(deploy.os, "fsync", failing_fsync)
    monkeypatch.setattr(deploy.os, "replace", failing_replace)
    with pytest.raises(OSError):
        production.journal.write("probe-start-intent")
    assert production.journal.value["phase"] == "preflight-intent"
    assert production.journal.read()["phase"] in {"preflight-intent", "probe-start-intent"}
    with pytest.raises(RuntimeError, match="Incomplete prod"):
        production.journal.refuse_incomplete()


def test_host_exit_with_live_child_releases_lock_but_preserves_both_fences(production, monkeypatch):
    """Real OS parent/child/flock behavior; the child performs no DB or Docker work."""
    from ops import deploy_pipelines as pipelines
    from ops import prepare_backend_airflow_auth as auth

    root = production.root
    state = root / "pipelines"
    state.mkdir()
    lock = state / "deployment.lock"
    lock.touch(mode=0o600)
    inode = lock.stat().st_ino
    pipeline_image = "ghcr.io/mate-pjt/mate-pipelines@sha256:" + "a" * 64
    (state / "deployment.json").write_text(json.dumps({"phase": "ready", "image": pipeline_image}))
    ready, release, done = (root / name for name in ("child-ready", "child-release", "child-done"))
    child = f"""
import os,time
from pathlib import Path
Path({str(ready)!r}).write_text(str(os.getpid()))
deadline=time.monotonic()+20
while not Path({str(release)!r}).exists() and time.monotonic()<deadline:
    time.sleep(0.01)
Path({str(done)!r}).touch()
"""
    parent = f"""
import os,sys,subprocess,time
from pathlib import Path
sys.path.insert(0,{str(Path(__file__).resolve().parents[1])!r})
from ops import backend_maintenance as m, deploy, deploy_pipelines as pipelines
deploy.root_path=lambda *a,**k: None
deploy.load_sibling=lambda *a: pipelines
root=Path({str(root)!r})
m.PIPELINES_STATE=Path({str(state)!r})
host=m.Production(deploy.Deployment('prod',root),deploy)
with m.locked(m.PIPELINES_STATE/'deployment.lock',deploy):
    gate=m.PipelineGate(root,deploy,host.journal)
    host.journal.write('probe-start-intent')
    gate.fence()
    subprocess.Popen([sys.executable,'-I','-c',{child!r}],stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
    deadline=time.monotonic()+5
    while not Path({str(ready)!r}).exists() and time.monotonic()<deadline:
        time.sleep(0.01)
    assert Path({str(ready)!r}).exists()
    os._exit(72)
"""
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", parent], capture_output=True, timeout=10
        )
        assert result.returncode == 72, result.stderr
        assert ready.exists() and not done.exists()
        os.kill(int(ready.read_text()), 0)
        with m.locked(lock, deploy):
            assert lock.stat().st_ino == inode
            with pytest.raises(RuntimeError, match="Incomplete prod"):
                production.run(IMAGE)
        guarded = json.loads((state / "deployment.json").read_text())
        assert guarded["backend_operation"] == production.journal.read()["operation"]
        assert guarded["phase"] == "backend-maintenance"
        monkeypatch.setattr(pipelines, "STATE", state)
        monkeypatch.setattr(pipelines, "root_path", lambda *a, **k: None)
        deployment = pipelines.Deployment(pipeline_image, pipelines.ENV)
        monkeypatch.setattr(deployment, "containers", lambda: pytest.fail("fence before Docker"))
        with pytest.raises(RuntimeError, match="Previous deployment is incomplete"):
            deployment.run({})
        monkeypatch.setattr(auth, "STATE", state)
        monkeypatch.setattr(auth, "root_path", lambda *a, **k: None)
        monkeypatch.setattr(auth, "docker", lambda *a, **k: pytest.fail("fence before Docker"))
        with pytest.raises(RuntimeError):
            auth.deployment()
    finally:
        release.touch()
        deadline = time.monotonic() + 5
        while ready.exists() and not done.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not ready.exists() or done.exists()


@pytest.mark.parametrize(
    "mutation",
    [
        "partial",
        "disabled",
        "foreign-name",
        "function-body",
        "function-owner",
        "search-path",
        "wrong-function",
    ],
)
def test_gate_requires_exact_full_contract(mutation):
    gate = closed_gate()
    if mutation == "partial":
        gate["triggers"].pop()
    elif mutation == "disabled":
        gate["triggers"][0]["tgenabled"] = "O"
    elif mutation == "foreign-name":
        gate["triggers"][0]["tgname"] = "another"
    elif mutation == "function-body":
        gate["function"]["body"] = "BEGIN RETURN NEW; END"
    elif mutation == "function-owner":
        gate["function"]["owner"] = "mate_airflow"
    elif mutation == "search-path":
        gate["function"]["config"] = ["search_path=public"]
    else:
        gate["triggers"][0]["tgfoid"] = "99"
    with pytest.raises(RuntimeError):
        m.validate_gate(gate)


class FakeGate:
    def __init__(self, root, helper, journal):
        self.journal = journal
        self.events = []
        self.original = {
            "phase": "ready",
            "admission_closed": False,
            "image": "pipelines",
            "backup": {"file": "original", "sha256": "original"},
        }
        self.current = {"triggers": [], "function": None}
        self.guard = False
        self.active = False
        self.race = False
        self.unknown_close = False
        self.fail_open = False
        self.dags = {"paused": True, "unpaused": False}

    def identity(self):
        return copy.deepcopy(self.current)

    def pauses(self):
        return self.dags.copy()

    def names(self, dags):
        assert self.journal.value is None

    def pause_finished(self, dags):
        """실제 SQL처럼 실행이 끝난 것만 멈춘다. 멈추기 전에 다시 켤 목록이 기록돼 있어야 한다."""
        journal = self.journal.read()
        assert journal["phase"] == "waiting-idle" and journal["owned_pauses"] == dags
        if not self.active:
            self.events.append("pause")
            self.dags |= dict.fromkeys(dags, True)

    def resume(self, dags):
        assert self.guard
        assert not dags or not self.current["triggers"]
        self.events.append("resume")
        self.dags |= dict.fromkeys(dags, False)

    def busy(self):
        return self.active

    def fence(self):
        assert self.journal.read()["phase"] == "preflight-intent"
        self.events.append("fence")
        self.guard = True

    def check_fence(self):
        assert self.guard

    def restore_record(self):
        self.check_fence()
        self.events.append("restore-record")
        self.guard = False

    def close(self, original):
        assert self.journal.read()["phase"] == "close-admission-intent"
        self.events.append("close")
        if self.unknown_close:
            self.current = closed_gate()
            raise RuntimeError("unknown close result")
        if self.race:
            return None, False
        if original["triggers"]:
            return original, False
        self.current = closed_gate()
        return self.identity(), True

    def open_owned(self, owned):
        assert self.current == owned
        assert self.journal.read()["phase"] == "restoring-admission"
        self.events.append("open")
        self.current = owned | {"triggers": []}
        if self.fail_open:
            raise RuntimeError("lost open acknowledgement")


@pytest.fixture
def scenario(production, monkeypatch):
    p = production
    policy = m.image_policy(policy_info(), IMAGE)
    ledger = {
        "schema": 1,
        "phase": "complete",
        "writer_epoch_floor": 0,
        "run_id": 122,
        "image": OLD_IMAGE,
        "image_id": OLD_ID,
        "container_id": "old-id",
        "active": "blue",
        "topology": "compose-slots-only",
    }
    old = {"id": "old-id", "image_id": OLD_ID}
    routes = {"prod": "prod_blue", "test": "test_green"}
    state = {
        "routes": routes.copy(),
        "running": True,
        "candidate": False,
        "events": [],
        "probes": [True, True, True],
        "fail_start": False,
        "fail_ready": False,
    }
    gate = FakeGate(p.root, deploy, p.journal)
    monkeypatch.setattr(m, "PipelineGate", lambda *a: gate)
    ids = {
        "api": "api-id",
        "scheduler": "scheduler-id",
        "processor": "processor-id",
        "metadata": "metadata-id",
    }
    monkeypatch.setattr(p, "pipeline_ready", lambda *a: ids)
    scheduler = {
        "id": "scheduler-id",
        "image": "pipelines",
        "image_id": OLD_ID,
        "running": True,
        "status": "running",
        "pid": 42,
        "paused": False,
        "restarting": False,
        "restart_count": 0,
        "oom": False,
        "error": "",
        "exit_code": 0,
        "hostname": "scheduler-fixture",
        "started_at": "2026-10-13T00:00:00.000000001Z",
        "finished_at": "0001-01-01T00:00:00Z",
        "restart": {"Name": "unless-stopped", "MaximumRetryCount": 0},
    }
    state["scheduler"] = scheduler
    monkeypatch.setattr(p, "inspect", lambda identity: copy.deepcopy(scheduler))
    monkeypatch.setattr(
        p, "pipeline_inventory", lambda *a: {"api": {"id": "api-id"}, "scheduler": scheduler}
    )
    monkeypatch.setattr(
        p,
        "api_health",
        lambda *a: {key: "healthy" for key in ("metadatabase", "scheduler", "dag_processor")},
    )
    monkeypatch.setattr(p, "pipeline_metadata_ready", lambda *a: None)
    monkeypatch.setattr(
        deploy,
        "wait_until",
        lambda predicate, timeout, interval: any(predicate() for _ in range(3)),
    )
    heartbeat_count = 0

    def heartbeat(*args):
        nonlocal heartbeat_count
        heartbeat_count += 1
        return {"job_id": 1, "heartbeat": m.instant(scheduler["started_at"]) + heartbeat_count}

    monkeypatch.setattr(p, "scheduler_heartbeat", heartbeat)

    def scheduler_command(*args, **kwargs):
        assert args[-1] == "scheduler-id"
        phase = p.journal.read()["phase"]
        if args[:2] == ("update", "--restart=no"):
            assert phase == "scheduler-disable-restart-intent"
            scheduler["restart"] = {"Name": "no", "MaximumRetryCount": 0}
        elif args[:2] == ("kill", "--signal=TERM"):
            assert phase == "scheduler-term-intent"
            scheduler.update(
                running=False, status="exited", pid=0, finished_at="2026-10-13T00:00:01Z"
            )
            state["events"].append("scheduler-stop")
        elif args[0] == "start":
            assert phase == "scheduler-start-intent"
            # Moby v28.5.1 ContainerStart calls ResetRestartManager(true), which
            # resets RestartCount for the explicit start of this same container.
            scheduler.update(
                running=True,
                status="running",
                pid=43,
                started_at="2026-10-13T00:00:02Z",
                restart_count=0,
            )
            state["events"].append("scheduler-start")
        else:
            assert args[:2] == ("update", "--restart=unless-stopped")
            assert phase == "scheduler-restore-restart-intent"
            scheduler["restart"] = {"Name": "unless-stopped", "MaximumRetryCount": 0}
            state["events"].append("scheduler-policy-restored")
        return ""

    monkeypatch.setattr(p, "command", scheduler_command)
    monkeypatch.setattr(p, "read", lambda path: {"image": OLD_IMAGE, "active": "blue"})
    monkeypatch.setattr(p, "image", lambda image: {"id": IMAGE_ID})

    def inventory(expected):
        actual = {"old-id": OLD_ID} if state["running"] else {}
        actual |= {"candidate-id": IMAGE_ID} if state["candidate"] else {}
        assert expected == actual

    monkeypatch.setattr(p, "writer_inventory", inventory)

    def route(expected=None):
        if expected is not None:
            assert expected == state["routes"]
        return state["routes"].copy()

    monkeypatch.setattr(p, "routes", route)
    monkeypatch.setattr(p.deployment, "running", lambda slot: state["candidate"])

    def switch(slot, *, recover=True):
        assert recover is False
        expected, event = {
            "green": ("http-block-intent", "http-block"),
            "blue": ("http-restore-intent", "http-restore"),
        }[slot]
        assert p.journal.read()["phase"] == expected
        state["events"].append(event)
        state["routes"]["prod"] = "prod_" + slot

    monkeypatch.setattr(p.deployment, "switch", switch)
    monkeypatch.setattr(
        deploy, "proxy_command", lambda *a: "# pxname,svname,scur\nprod_blue,BACKEND,0\n"
    )

    def probe(*args):
        assert gate.guard
        state["events"].append("probe-live" if state["running"] else "probe-stopped")
        return state["probes"].pop(0) if len(state["probes"]) > 1 else state["probes"][0]

    monkeypatch.setattr(p, "probe", probe)

    def stop(old):
        state["events"].append("stop")
        state["running"] = False

    monkeypatch.setattr(p, "stop_old", stop)

    def start(slot, image, *, prepared):
        assert not state["running"] and prepared and image == IMAGE
        assert p.journal.read()["phase"] == "migration-may-have-started"
        assert json.loads(p.ledger_path.read_text())["writer_epoch_floor"] == 1
        state["events"].append("start")
        state["candidate"] = True
        if state["fail_start"]:
            raise RuntimeError("unknown compose result")

    monkeypatch.setattr(p.deployment, "start", start)
    monkeypatch.setattr(p, "backend_identity", lambda *a: {"id": "candidate-id"})

    def ready(*args):
        state["events"].append("ready")
        if state["fail_ready"]:
            raise RuntimeError("failed readiness")

    monkeypatch.setattr(p, "ready", ready)
    return p, gate, state, (policy, ledger, old, "blue", "green", routes)


def test_maintenance_orders_stop_post_stop_probe_start_then_owned_open(scenario):
    p, gate, state, args = scenario
    assert p.maintenance(*args) == "DEPLOYED"
    assert state["events"] == [
        "probe-live",
        "scheduler-stop",
        "http-block",
        "probe-live",
        "stop",
        "probe-stopped",
        "start",
        "ready",
        "scheduler-start",
        "scheduler-policy-restored",
        "ready",
    ]
    assert gate.events == ["fence", "pause", "close", "open", "resume", "restore-record"]
    assert gate.dags == {"paused": True, "unpaused": False}
    assert state["routes"]["test"] == "test_green"
    assert p.journal.read()["owned_pauses"] == []
    assert p.journal.read()["pauses_before"] == {"paused": True, "unpaused": False}
    assert p.journal.read()["phase"] == "complete"


@pytest.mark.parametrize("race", [False, True])
def test_busy_deferral_keeps_server_routes_and_gate_unchanged(scenario, race):
    p, gate, state, args = scenario
    gate.race, gate.active = race, not race
    assert p.maintenance(*args) == "DEFERRED_BUSY"
    assert state["events"] == ["probe-live"]
    assert state["running"] and not state["candidate"]
    assert state["routes"] == args[-1]
    assert gate.current["triggers"] == [] and not gate.guard
    assert gate.dags == {"paused": True, "unpaused": False}
    assert p.journal.read()["phase"] == "deferred-busy"
    assert p.journal.read()["owned_pauses"] == []


def test_deploy_waits_until_running_collection_finishes_and_is_paused(scenario):
    """돌고 있는 수집은 끝까지 두고, 끝난 뒤 멈춘 다음에만 서버를 바꾼다."""
    p, gate, _, args = scenario
    gate.active = True
    polls = []
    pause = gate.pause_finished

    def finish_on_second_poll(dags):
        polls.append(gate.dags["unpaused"])
        gate.active = len(polls) < 2
        pause(dags)

    gate.pause_finished = finish_on_second_poll
    assert p.maintenance(*args) == "DEPLOYED"
    assert polls == [False, False]
    assert gate.events.index("pause") < gate.events.index("close")
    assert gate.dags == {"paused": True, "unpaused": False}


def haproxy_session(identity, backend, status, state):
    return (
        f"{identity}: [26/Dec/2026:13:37:14.262751] id=1 proto=tcpv4 source=192.0.2.1:1\n"
        f"  frontend=prod (id=2 mode=http), listener=? (id=1) addr=192.0.2.2:1\n"
        f"  backend={backend} (id=5 mode=http) addr=192.0.2.3:1\n"
        f"  txn=0x7c flags=0x8000 meth=1 status={status} req.st={state} rsp.st={state} req.f=0xcc\n"
        f"      h1s=0x7c h1s.flg=0xc010 .req.state={state} .res.state={state}\n\n"
    )


@pytest.mark.parametrize("cut", [None, "list", "count", "both"])
def test_open_notification_connection_is_closed_and_the_deploy_continues(
    scenario, monkeypatch, cut
):
    """2026-12-26 배포는 열려 있던 알림 WebSocket 하나를 300초 기다리다 실패했다."""
    p, _, _, args = scenario
    sessions = {
        "0xa1": ("prod_blue", 101, "MSG_TUNNEL"),
        "0xa2": ("prod_blue", -1, "MSG_DONE"),
        "0xa3": ("test_green", 101, "MSG_TUNNEL"),
        "0xa4": ("prod_green", 101, "MSG_TUNNEL"),
    }
    closed, stats = [], []

    def proxy(command, *_):
        if command == "show sess all":
            answer = "".join(haproxy_session(key, *value) for key, value in sessions.items())
            if cut in {"list", "both"} and len(stats) == 1:  # 알림 연결까지만 오고 끊긴다.
                return answer[: answer.index("0xa2")]
            return answer
        if command != "show stat":
            assert command == "shutdown sessions server prod_blue/app"
            closed.extend(key for key, value in sessions.items() if value[0] == "prod_blue")
            for key in closed:
                del sessions[key]
            return "\n"
        stats.append(command)
        # 일반 요청은 두 번째 확인 전에 스스로 끝난다. 그 전에 끊으면 closed에 남는다.
        if len(stats) > 1:
            sessions.pop("0xa2", None)
        count = sum(backend == "prod_blue" for backend, *_ in sessions.values())
        end = "\n"
        if len(stats) == 1:
            # count는 목록과 어긋난 수, both는 10 같은 수가 첫 자리에서 끊긴 답이다.
            count, end = {"count": (1, "\n"), "both": (1, "")}.get(cut, (count, end))
        return f"# pxname,svname,scur\nprod_blue,BACKEND,{count}{end}"

    monkeypatch.setattr(deploy, "proxy_command", proxy)
    assert p.maintenance(*args) == "DEPLOYED"
    assert closed == ["0xa1"]
    assert set(sessions) == {"0xa3", "0xa4"}


@pytest.mark.parametrize("answer", ["busy", "no-answer", "empty", "not-a-number", "cut"])
@pytest.mark.parametrize("gate_closed", [False, True])
def test_drain_timeout_returns_the_site_and_collection_to_the_old_state(
    scenario, monkeypatch, answer, gate_closed
):
    p, gate, state, args = scenario
    if gate_closed:
        gate.current = closed_gate()
        gate.original["admission_closed"] = True
        gate.dags = {"paused": True}
    before = gate.dags.copy()

    def proxy(command, *_):
        if answer == "no-answer":
            raise TimeoutError("synthetic socket timeout")
        row = {"busy": ",1\n", "not-a-number": ",?\n", "cut": "\n"}.get(answer)
        return "" if row is None else "# pxname,svname,scur\nprod_blue,BACKEND" + row

    checked = []
    ready = p.ready

    def old_ready(slot, release, identity):
        assert (slot, release, identity) == ("blue", args[1], "old-id")
        assert state["routes"] == args[-1] and gate.current["triggers"]
        checked.append(slot)
        ready()

    monkeypatch.setattr(p, "ready", old_ready)
    monkeypatch.setattr(deploy, "proxy_command", proxy)
    assert p.maintenance(*args) == "DEFERRED_BUSY"
    assert checked == ["blue"]
    assert state["events"] == [
        "probe-live",
        "scheduler-stop",
        "http-block",
        "http-restore",
        "ready",
        "scheduler-start",
        "scheduler-policy-restored",
    ]
    assert state["running"] and not state["candidate"]
    assert state["routes"] == args[-1]
    assert bool(gate.current["triggers"]) is gate_closed and not gate.guard
    assert gate.dags == before
    assert state["scheduler"]["restart"]["Name"] == "unless-stopped"
    journal = p.journal.read()
    assert journal["phase"] == "deferred-busy" and journal["owned_pauses"] == []
    p.journal.refuse_incomplete()


@pytest.mark.parametrize("failure", ["old-server", "pipelines"])
def test_drain_timeout_keeps_collection_off_when_the_old_state_is_not_proven(
    scenario, monkeypatch, failure
):
    """되돌린 이전 서버나 멈춰 둔 수집 상태가 이상하면 사이트 경로만 되돌리고 수집은 켜지 않는다."""
    p, gate, state, args = scenario
    monkeypatch.setattr(
        deploy, "proxy_command", lambda *_: "# pxname,svname,scur\nprod_blue,BACKEND,1\n"
    )
    if failure == "old-server":
        state["fail_ready"] = True
    else:
        quiescent = p.pipeline_quiescent

        def broken(*arguments):
            if p.journal.read()["phase"] == "http-restore-intent":
                raise RuntimeError("synthetic pipelines drift")
            quiescent(*arguments)

        monkeypatch.setattr(p, "pipeline_quiescent", broken)
    with pytest.raises(RuntimeError):
        p.maintenance(*args)
    assert state["routes"] == args[-1] and state["running"]
    assert "scheduler-start" not in state["events"]
    assert not {"open", "resume"} & set(gate.events)
    assert p.journal.read()["phase"] == "http-restore-intent"
    assert p.journal.read()["owned_pauses"] == ["unpaused"]


def test_failure_after_closing_the_gate_keeps_the_list_of_paused_dags(scenario):
    """gate를 닫은 뒤에 멈추면 자동으로 켜지 않고, 다시 켤 목록을 기록에 남긴다."""
    p, gate, state, args = scenario
    state["fail_start"] = True
    with pytest.raises(RuntimeError):
        p.maintenance(*args)
    assert "resume" not in gate.events
    assert p.journal.read()["owned_pauses"] == ["unpaused"]


def test_idle_query_cut_off_by_the_wait_budget_defers_instead_of_failing(scenario, monkeypatch):
    """대기 시간이 끝나기 직전에 시작한 유휴 조회가 끊겨도 기록을 '진행 중'으로 남기지 않고 보류한다."""
    p, gate, state, args = scenario
    clock = [0.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: clock[0])
    production_command = m.Production.command.__get__(p)

    def run(*command, timeout, **kwargs):
        clock[0] += timeout
        raise m.subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(m.subprocess, "run", run)

    def busy():
        clock[0] = m.IDLE_SECONDS - 0.1
        production_command("exec", "metadata", "psql", timeout=15)

    gate.busy = busy
    assert p.maintenance(*args) == "DEFERRED_BUSY"
    assert state["running"] and not state["candidate"] and not gate.guard
    assert p.journal.read()["phase"] == "deferred-busy"


def test_nothing_is_paused_when_the_statement_could_be_cut_off(scenario, monkeypatch):
    """끝까지 기다릴 시간이 없으면 멈추는 SQL을 보내지 않고, 쉬면서 조회만 한다."""
    p, gate, _, args = scenario
    clock, sleeps = [0.0], []
    monkeypatch.setattr(m.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(m.time, "sleep", sleeps.append)

    def pauses():
        if p.journal.value and p.journal.value["phase"] == "waiting-idle":
            clock[0] = m.IDLE_SECONDS - m.SQL_SECONDS + 1
        return gate.dags.copy()

    monkeypatch.setattr(gate, "pauses", pauses)
    assert p.maintenance(*args) == "DEFERRED_BUSY"
    assert "pause" not in gate.events
    assert sleeps == [2, 2, 2]


def test_waiting_rests_between_polls_when_every_dag_was_already_paused(scenario, monkeypatch):
    p, gate, _, args = scenario
    sleeps = []
    monkeypatch.setattr(m.time, "sleep", sleeps.append)
    gate.dags["unpaused"] = True
    gate.active = True
    assert p.maintenance(*args) == "DEFERRED_BUSY"
    assert sleeps == [2, 2, 2]
    assert gate.dags == {"paused": True, "unpaused": True}


@pytest.mark.parametrize("gate_closed", [False, True])
def test_broken_answer_after_a_pause_resumes_only_under_the_original_gate(scenario, gate_closed):
    """일부를 멈춘 뒤 깨진 응답을 받으면 다시 켠다. 그 사이 gate가 바뀌었으면 목록만 남긴다."""
    p, gate, _, args = scenario

    def busy():
        assert gate.dags["unpaused"]
        if gate_closed:
            gate.current = {**gate.current, "triggers": ["someone-else"]}
        return m.strict_json("")

    gate.busy = busy
    with pytest.raises(RuntimeError if gate_closed else ValueError):
        p.maintenance(*args)
    assert gate.dags == {"paused": True, "unpaused": gate_closed}
    assert p.journal.read()["phase"] == "waiting-idle"
    assert p.journal.read()["owned_pauses"] == ["unpaused"]


def test_idle_query_timeout_with_wait_budget_left_still_stops_the_deploy(scenario, monkeypatch):
    """대기 시간이 남았는데 조회가 15초를 넘기면 원인을 모르므로 지금처럼 멈추고 기록을 남긴다."""
    p, gate, _, args = scenario
    clock = [0.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: clock[0])
    production_command = m.Production.command.__get__(p)

    def run(*command, timeout, **kwargs):
        clock[0] += timeout
        raise m.subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(m.subprocess, "run", run)

    def busy():
        clock[0] = 100
        production_command("exec", "metadata", "psql", timeout=15)

    gate.busy = busy
    with pytest.raises(RuntimeError, match="Command outcome unknown") as failure:
        p.maintenance(*args)
    assert not isinstance(failure.value, m.StageExpired)
    assert clock[0] == 115
    assert p.journal.read()["phase"] == "waiting-idle"
    assert gate.events[-1] == "resume"
    assert gate.dags == {"paused": True, "unpaused": False}


@pytest.fixture
def sql_gate(monkeypatch):
    """PipelineGate의 SQL만 본다. 기록·Docker는 쓰지 않는다."""
    gate = object.__new__(m.PipelineGate)
    gate.module = SimpleNamespace(DAG_ID=m.re.compile(r"[A-Za-z0-9_.-]{1,250}"))
    gate.sent = []
    gate.failures = 0

    def sql(statement):
        gate.sent.append(statement)
        if len(gate.sent) <= gate.failures:
            raise RuntimeError("lock timeout")
        return ""

    gate.sql = sql
    return gate


def test_resume_retries_lock_conflicts_and_touches_only_the_listed_dags(sql_gate):
    sql_gate.failures = 2
    sql_gate.resume(["a", "b.c"])
    assert (
        sql_gate.sent == ["UPDATE public.dag SET is_paused=false WHERE dag_id IN ('a','b.c');"] * 3
    )


def test_resume_gives_up_after_the_last_attempt(sql_gate):
    sql_gate.failures = m.RESUME_ATTEMPTS
    with pytest.raises(RuntimeError, match="lock timeout"):
        sql_gate.resume(["a"])
    assert len(sql_gate.sent) == m.RESUME_ATTEMPTS


def test_pause_statement_expires_before_its_command_can_be_cut_off(sql_gate, monkeypatch):
    monkeypatch.setattr(m.time, "time", lambda: 1000.9)
    sql_gate.pause_finished(["a"])
    assert f"to_timestamp({1000 + m.PAUSE_SECONDS})" in sql_gate.sent[0]
    assert m.PAUSE_SECONDS < m.SQL_SECONDS


def test_no_sql_is_sent_when_there_is_nothing_to_pause(sql_gate):
    sql_gate.pause_finished([])
    sql_gate.resume([])
    assert sql_gate.sent == []


def test_unexpected_dag_name_never_reaches_sql(sql_gate):
    for call in (sql_gate.pause_finished, sql_gate.resume):
        with pytest.raises(RuntimeError, match="Unexpected DAG identifier"):
            call(["x'); DROP TABLE dag; --"])
    assert sql_gate.sent == []


def test_original_closed_gate_is_never_reinstalled_or_opened(scenario):
    p, gate, state, args = scenario
    gate.current = closed_gate()
    gate.original["admission_closed"] = True
    gate.pauses = lambda: {"paused": True}
    assert p.maintenance(*args) == "DEPLOYED"
    assert "open" not in gate.events and gate.current == closed_gate()
    assert p.journal.read()["owned_gate"] is False


@pytest.mark.parametrize("failure", ["close", "drain", "post-stop", "start", "readiness", "open"])
def test_unknown_or_unsafe_phase_never_rolls_back_or_restores_record(scenario, failure):
    p, gate, state, args = scenario
    if failure == "close":
        gate.unknown_close = True
    elif failure == "drain":
        state["probes"] = [True, False]
    elif failure == "post-stop":
        state["probes"] = [True, True, False]
    elif failure == "start":
        state["fail_start"] = True
    elif failure == "readiness":
        state["fail_ready"] = True
    else:
        gate.fail_open = True
    with pytest.raises(RuntimeError):
        p.maintenance(*args)
    assert gate.guard and "restore-record" not in gate.events
    if failure in {"close", "drain", "post-stop"}:
        assert "start" not in state["events"]
    if failure != "open":
        assert "open" not in gate.events
    else:
        assert p.journal.read()["phase"] == "restoring-admission"
        assert gate.current["triggers"] == []
    with pytest.raises(RuntimeError, match="Incomplete prod"):
        p.journal.refuse_incomplete()


@pytest.mark.parametrize(
    "phase",
    [
        "preflight-intent",
        "close-admission-intent",
        "http-block-intent",
        "migration-may-have-started",
        "restoring-admission",
        "complete",
    ],
)
def test_each_intent_persistence_failure_stops_later_effects(scenario, monkeypatch, phase):
    p, gate, state, args = scenario
    write = p.journal.write

    def fail(target, **fields):
        if target == phase:
            raise OSError("synthetic fsync failure")
        write(target, **fields)

    monkeypatch.setattr(p.journal, "write", fail)
    with pytest.raises(OSError):
        p.maintenance(*args)
    if phase == "preflight-intent":
        assert not gate.events and not state["events"]
    elif phase == "close-admission-intent":
        assert "close" not in gate.events
    elif phase == "http-block-intent":
        assert "http-block" not in state["events"]
    elif phase == "migration-may-have-started":
        assert "start" not in state["events"]
    elif phase == "restoring-admission":
        assert "open" not in gate.events
    else:
        assert p.journal.read()["phase"] == "scheduler-restart-restored"


@pytest.mark.parametrize(
    "policy_change,ledger_change",
    [
        ({"writer_epoch": 0}, {"writer_epoch_floor": 1}),
        ({"run_id": 120}, {}),
        ({"run_id": 122}, {}),
        ({"mode": "rolling"}, {}),
        ({}, {"phase": "migration-may-have-started"}),
        ({}, {"topology": "unmanaged"}),
    ],
)
def test_release_fences_refuse_stale_runs_lower_epochs_and_implicit_adoption(
    production, policy_change, ledger_change
):
    policy = m.image_policy(policy_info(), IMAGE) | policy_change
    ledger = {
        "schema": 1,
        "phase": "complete",
        "writer_epoch_floor": 0,
        "run_id": 122,
        "image": OLD_IMAGE,
        "active": "blue",
        "topology": "compose-slots-only",
    } | ledger_change
    production.save(production.ledger_path, ledger)
    with pytest.raises(RuntimeError):
        production.release(policy)


@pytest.mark.parametrize("failure", ["timeout", "oom", "bad-exit", "restarting", "foreign-writer"])
def test_old_shutdown_requires_exact_normal_exit_and_no_remaining_writer(
    production, monkeypatch, failure
):
    production.journal.write("pending-drain")
    old = {"id": "old-id", "image_id": OLD_ID}
    state = {
        "id": "old-id",
        "image_id": OLD_ID,
        "running": True,
        "restarting": False,
        "paused": False,
        "pid": 42,
        "status": "running",
        "exit_code": 0,
        "oom": False,
        "error": "",
        "restart": {"Name": "unless-stopped", "MaximumRetryCount": 0},
    }
    calls = []
    monkeypatch.setattr(production, "inspect", lambda identity: state.copy())

    def command(*args, **kwargs):
        calls.append(args)
        if args[0] == "update":
            assert production.journal.read()["phase"] == "disable-old-restart-intent"
            state["restart"] = {"Name": "no", "MaximumRetryCount": 0}
        else:
            assert args == ("kill", "--signal=TERM", "old-id")
            assert production.journal.read()["phase"] == "old-term-intent"
            if failure != "timeout":
                state.update(running=False, pid=0, status="exited", exit_code=143)
            if failure == "oom":
                state["oom"] = True
            if failure == "bad-exit":
                state["exit_code"] = 137
            if failure == "restarting":
                state["restarting"] = True

    def inventory(expected):
        assert expected == {}
        if failure == "foreign-writer":
            raise RuntimeError("unmanaged writer")

    monkeypatch.setattr(production, "command", command)
    monkeypatch.setattr(production, "writer_inventory", inventory)
    with pytest.raises(RuntimeError):
        production.stop_old(old)
    assert calls == [("update", "--restart=no", "old-id"), ("kill", "--signal=TERM", "old-id")]
    assert production.journal.read()["phase"] == "old-term-intent"


def test_atomic_open_checks_identity_after_table_lock_before_drop(tmp_path):
    from types import SimpleNamespace

    gate = object.__new__(m.PipelineGate)
    gate.root = __import__("pathlib").Path(__file__).resolve().parents[1]
    owned = closed_gate()
    current = owned.copy()
    calls = []
    gate.identity = lambda: current
    gate.check_fence = lambda: None

    def sql(statement):
        calls.append(statement)
        current.clear()
        current.update(owned | {"triggers": []})

    gate.runtime = SimpleNamespace(sql=sql)
    gate.open_owned(owned)
    statement = calls[0]
    assert statement.index("LOCK TABLE") < statement.index("Admission ownership changed")
    assert statement.index("Admission ownership changed") < statement.index("DROP TRIGGER")
    assert "::jsonb" in statement


@pytest.mark.parametrize(
    "failure", ["exit-1", "exit-0", "restarted", "term-race", "term-fails", "timeout", "oom", "137"]
)
def test_scheduler_failure_never_reaches_backend_cutover(scenario, monkeypatch, failure):
    p, gate, state, args = scenario
    original_write, original_command = p.journal.write, p.command
    commands = []

    def write(phase, **fields):
        original_write(phase, **fields)
        scheduler = state["scheduler"]
        if phase == "scheduler-disable-restart-intent":
            if failure in {"exit-1", "exit-0"}:
                scheduler.update(running=False, status="exited", pid=0, exit_code=int(failure[-1]))
        if phase == "scheduler-term-intent" and failure == "term-race":
            scheduler.update(running=False, status="exited", pid=0, exit_code=0)

    def command(*call, **kwargs):
        commands.append(call)
        if call[0] == "kill" and failure == "term-fails":
            raise RuntimeError("lost TERM result")
        if call[0] == "kill" and failure == "timeout":
            return ""
        result = original_command(*call, **kwargs)
        if call[:2] == ("update", "--restart=no") and failure == "restarted":
            state["scheduler"]["restart_count"] += 1
        if call[0] == "kill" and failure == "oom":
            state["scheduler"]["oom"] = True
        if call[0] == "kill" and failure == "137":
            state["scheduler"]["exit_code"] = 137
        return result

    monkeypatch.setattr(p.journal, "write", write)
    monkeypatch.setattr(p, "command", command)
    with pytest.raises(RuntimeError):
        p.maintenance(*args)
    assert "http-block" not in state["events"] and "stop" not in state["events"]
    assert "start" not in state["events"] and state["running"]
    assert "open" not in gate.events and gate.guard
    assert "scheduler_stopped_owned" not in p.journal.read()
    assert not any(call[0] == "start" for call in commands)


@pytest.mark.parametrize(
    "failure", ["start", "stale-heartbeat", "no-progress", "restore", "auto-restart"]
)
def test_open_gate_failure_keeps_new_backend_and_never_recloses(scenario, monkeypatch, failure):
    p, gate, state, args = scenario
    original = p.command

    def command(*call, **kwargs):
        if failure == "start" and call[0] == "start":
            raise RuntimeError("unknown scheduler start")
        if failure == "restore" and call[:2] == ("update", "--restart=unless-stopped"):
            raise RuntimeError("unknown restore")
        result = original(*call, **kwargs)
        if failure == "auto-restart" and call[:2] == ("update", "--restart=unless-stopped"):
            state["scheduler"]["restart_count"] += 1
        return result

    monkeypatch.setattr(p, "command", command)
    if failure in {"stale-heartbeat", "no-progress"}:
        value = m.instant(
            "2026-10-13T00:00:01Z" if failure == "stale-heartbeat" else "2026-10-13T00:00:03Z"
        )
        monkeypatch.setattr(p, "scheduler_heartbeat", lambda *a: {"job_id": 1, "heartbeat": value})
    with pytest.raises(RuntimeError):
        p.maintenance(*args)
    assert state["candidate"] and not state["running"]
    assert gate.current["triggers"] == [] and gate.events.count("close") == 1
    assert gate.events.count("open") == 1 and "restore-record" not in gate.events
    assert p.journal.read()["phase"] not in m.TERMINAL_PHASES
    assert json.loads(p.ledger_path.read_text())["phase"] == "migration-may-have-started"


@pytest.mark.parametrize(
    "phase",
    [
        "scheduler-disable-restart-intent",
        "scheduler-term-intent",
        "scheduler-stopped-owned",
        "scheduler-start-intent",
        "scheduler-restore-restart-intent",
        "scheduler-restart-restored",
    ],
)
def test_scheduler_intent_fsync_failure_never_runs_later_effects(scenario, monkeypatch, phase):
    p, gate, state, args = scenario
    original = p.journal.write

    def write(target, **fields):
        if target == phase:
            raise OSError("fsync")
        original(target, **fields)

    monkeypatch.setattr(p.journal, "write", write)
    with pytest.raises(OSError):
        p.maintenance(*args)
    assert "restore-record" not in gate.events
    if phase in {
        "scheduler-disable-restart-intent",
        "scheduler-term-intent",
        "scheduler-stopped-owned",
    }:
        assert "http-block" not in state["events"] and state["running"]
    else:
        assert gate.current["triggers"] == []
        assert state["candidate"] and not state["running"]
    with pytest.raises(RuntimeError):
        p.journal.refuse_incomplete()


def test_original_closed_unpaused_is_rejected_before_journal_or_probe(scenario):
    p, gate, state, args = scenario
    gate.current = closed_gate()
    gate.original["admission_closed"] = True
    with pytest.raises(RuntimeError, match="unpaused"):
        p.maintenance(*args)
    assert not p.journal.path.exists() and not state["events"] and not gate.events


def test_phase_guard_never_accepts_unowned_scheduler_exit(production):
    production.journal.write("admission-closed")
    with pytest.raises(RuntimeError, match="receipt"):
        production.pipeline_quiescent(None, None, None)


def test_shared_stage_budget_does_not_reset_per_child(production, monkeypatch):
    clock = [0]
    monkeypatch.setattr(m.time, "monotonic", lambda: clock[0])
    calls = []

    def run(*a, **kwargs):
        from types import SimpleNamespace

        calls.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(m.subprocess, "run", run)
    with production.stage(10):
        clock[0] = 4
        with production.stage(60):
            production.command("inspect", "fixture", timeout=30)
            clock[0] = 11
            with pytest.raises(RuntimeError, match="timed out"):
                production.command("start", "fixture", timeout=60)
    assert calls == [6]


def test_busy_budget_expiry_does_not_issue_an_expired_final_query(production, monkeypatch):
    clock = [0]
    monkeypatch.setattr(m.time, "monotonic", lambda: clock[0])
    polls = []

    def wait(predicate, timeout, interval):
        assert timeout == 600
        assert predicate() is False
        clock[0] = 600
        return predicate()

    monkeypatch.setattr(production.h, "wait_until", wait)

    def still_busy():
        polls.append(production.timeout(15))
        return False

    with production.stage(600):
        assert production.wait_until(still_busy, 600) is False
    assert polls == [15]


@pytest.mark.parametrize("closed,paused", [(False, False), (True, True), (True, False)])
def test_completed_digest_noop_rechecks_closed_pause_contract(
    production, monkeypatch, closed, paused
):
    p = production
    lock = p.root / "state/deployment.lock"
    lock.touch(mode=0o600)
    monkeypatch.setattr(m, "PIPELINES_STATE", lock.parent)
    gate = SimpleNamespace(
        original={"admission_closed": closed},
        identity=lambda: closed_gate() if closed else {"triggers": []},
        pauses=lambda: {"fixture": paused},
    )
    monkeypatch.setattr(m, "PipelineGate", lambda *a: gate)
    monkeypatch.setattr(p, "image", lambda *a: policy_info())
    monkeypatch.setattr(
        p,
        "release",
        lambda *a: {
            "active": "blue",
            "image": IMAGE,
            "image_id": IMAGE_ID,
            "container_id": "old-id",
        },
    )
    monkeypatch.setattr(p, "routes", lambda: {"prod": "prod_blue", "test": "test_blue"})
    monkeypatch.setattr(p, "backend_identity", lambda *a: {"id": "old-id", "image_id": IMAGE_ID})
    monkeypatch.setattr(p, "writer_inventory", lambda *a: None)
    monkeypatch.setattr(p.deployment, "running", lambda *a: False)
    monkeypatch.setattr(p, "ready", lambda *a: None)
    monkeypatch.setattr(p, "pipeline_ready", lambda *a: {"scheduler": "scheduler-id"})
    monkeypatch.setattr(p, "scheduler_snapshot", lambda *a: None)
    monkeypatch.setattr(p, "command", lambda *a, **k: pytest.fail("No-op must not mutate runtime"))
    if closed and not paused:
        with pytest.raises(RuntimeError, match="unpaused"):
            p.prepare_release(IMAGE)
    else:
        assert p.prepare_release(IMAGE) is None
    assert not p.journal.path.exists()


@pytest.mark.parametrize("lost_response", ["term", "start", "restore-policy"])
def test_applied_scheduler_command_with_lost_response_cannot_complete(
    scenario, monkeypatch, lost_response
):
    """The daemon effect occurred; an absent acknowledgement still is not success."""
    p, gate, state, args = scenario
    original = p.command
    commands = []
    target = {
        "term": ("kill", "--signal=TERM"),
        "start": ("start",),
        "restore-policy": ("update", "--restart=unless-stopped"),
    }[lost_response]

    def command(*call, **kwargs):
        commands.append(call)
        result = original(*call, **kwargs)
        if call[: len(target)] == target:
            raise RuntimeError("synthetic lost acknowledgement after daemon effect")
        return result

    monkeypatch.setattr(p, "command", command)
    with pytest.raises(RuntimeError, match="lost acknowledgement"):
        p.maintenance(*args)
    assert gate.guard and "restore-record" not in gate.events
    assert sum(call[: len(target)] == target for call in commands) == 1
    if lost_response == "term":
        assert not state["scheduler"]["running"]
        assert "scheduler_stopped_owned" not in p.journal.read()
        assert state["running"] and not state["candidate"]
        assert "http-block" not in state["events"] and "open" not in gate.events
    else:
        assert state["scheduler"]["running"]
        assert state["candidate"] and not state["running"]
        assert gate.current["triggers"] == []
        assert gate.events.count("close") == gate.events.count("open") == 1
    with pytest.raises(RuntimeError, match="Incomplete prod"):
        p.run(IMAGE)


@pytest.mark.parametrize(
    "failure",
    ["backend-record", "release-ledger", "pipelines-record", "started-receipt", "fresh-receipt"],
)
def test_completion_persistence_failures_remain_nonterminal(scenario, monkeypatch, failure):
    p, gate, state, args = scenario
    original_save, original_write = p.save, p.journal.write

    def save(path, value):
        if (failure == "backend-record" and path.name == "prod.json") or (
            failure == "release-ledger"
            and path == p.ledger_path
            and value.get("phase") == "complete"
        ):
            raise OSError("synthetic final persistence failure")
        return original_save(path, value)

    def write(phase, **fields):
        if (failure, phase) in {
            ("started-receipt", "scheduler-started"),
            ("fresh-receipt", "scheduler-fresh-ready"),
        }:
            raise OSError("synthetic scheduler receipt failure")
        return original_write(phase, **fields)

    def restore_record():
        raise OSError("synthetic pipeline restoration failure")

    monkeypatch.setattr(p, "save", save)
    monkeypatch.setattr(p.journal, "write", write)
    if failure == "pipelines-record":
        monkeypatch.setattr(gate, "restore_record", restore_record)
    with pytest.raises(OSError):
        p.maintenance(*args)
    assert state["candidate"] and not state["running"]
    assert gate.current["triggers"] == [] and gate.guard
    assert gate.events.count("close") == gate.events.count("open") == 1
    assert "restore-record" not in gate.events
    assert p.journal.read()["phase"] not in m.TERMINAL_PHASES
    if failure in {"started-receipt", "fresh-receipt"}:
        assert state["scheduler"]["restart"]["Name"] == "no"
    with pytest.raises(RuntimeError, match="Incomplete prod"):
        p.run(IMAGE)


@pytest.mark.parametrize("changed", ["metadatabase", "dag_processor", "scheduler-revived"])
def test_closed_phase_runtime_drift_blocks_http_cutover(scenario, monkeypatch, changed):
    p, gate, state, args = scenario
    original_stop = p.stop_scheduler

    def stop(*arguments):
        original_stop(*arguments)
        if changed == "scheduler-revived":
            state["scheduler"].update(running=True, status="running", pid=99)
        else:
            monkeypatch.setattr(
                p,
                "api_health",
                lambda *a: {
                    key: "unhealthy" if key == changed else "healthy"
                    for key in ("metadatabase", "scheduler", "dag_processor")
                },
            )

    monkeypatch.setattr(p, "stop_scheduler", stop)
    with pytest.raises(RuntimeError):
        p.maintenance(*args)
    assert state["running"] and not state["candidate"]
    assert "http-block" not in state["events"] and "stop" not in state["events"]
    assert gate.current["triggers"] and gate.guard
    assert "open" not in gate.events and "restore-record" not in gate.events


@pytest.mark.parametrize("historical_restarts", [0, 1])
def test_owned_scheduler_start_accepts_moby_restart_count_reset(scenario, historical_restarts):
    """A healthy execution may already have a historical automatic restart."""
    p, gate, state, args = scenario
    state["scheduler"]["restart_count"] = historical_restarts
    try:
        result = p.maintenance(*args)
    except RuntimeError:
        # Prove the positive failure is after the owned normal stop/new Backend
        # and gate open, rather than a preflight rejection or a failed start.
        assert p.journal.read()["scheduler_stopped_owned"]["restart_count"] == historical_restarts
        assert p.journal.read()["phase"] == "scheduler-start-intent"
        assert state["scheduler"]["restart_count"] == 0
        assert state["scheduler"]["running"] and state["scheduler"]["restart"]["Name"] == "no"
        assert state["candidate"] and not state["running"]
        assert not gate.current["triggers"] and gate.guard
        assert state["events"].count("scheduler-start") == 1
        assert "restore-record" not in gate.events
        raise
    assert result == "DEPLOYED"
    assert p.journal.read()["scheduler_before"]["restart_count"] == historical_restarts
    assert p.journal.read()["scheduler_started"]["restart_count"] == 0
    assert p.journal.read()["phase"] == "complete"
    assert state["scheduler"]["restart"] == {"Name": "unless-stopped", "MaximumRetryCount": 0}
    assert not gate.guard and gate.events.count("restore-record") == 1


@pytest.mark.parametrize("at", ["start-reply", "heartbeat", "policy-restore"])
@pytest.mark.parametrize("fault", ["exit", "restart"])
def test_new_scheduler_execution_failure_is_rejected_after_count_reset(
    scenario, monkeypatch, at, fault
):
    """Keep fresh-execution guards when fixing the historical-count false failure."""
    p, gate, state, args = scenario
    original_command, original_heartbeat = p.command, p.scheduler_heartbeat
    injected = []

    def change_execution():
        if injected:
            return
        injected.append(p.journal.read()["phase"])
        assert state["scheduler"]["restart_count"] == 0
        if fault == "exit":
            state["scheduler"].update(running=False, status="exited", pid=0, exit_code=1)
        else:
            state["scheduler"].update(restart_count=1, pid=44, started_at="2026-10-13T00:00:03Z")

    def command(*call, **kwargs):
        result = original_command(*call, **kwargs)
        if (at == "start-reply" and call[0] == "start") or (
            at == "policy-restore" and call[:2] == ("update", "--restart=unless-stopped")
        ):
            change_execution()
        return result

    def heartbeat(*arguments):
        result = original_heartbeat(*arguments)
        if at == "heartbeat":
            change_execution()
        return result

    monkeypatch.setattr(p, "command", command)
    monkeypatch.setattr(p, "scheduler_heartbeat", heartbeat)
    with pytest.raises(RuntimeError, match="Scheduler"):
        p.maintenance(*args)
    assert injected == [
        {
            "start-reply": "scheduler-start-intent",
            "heartbeat": "scheduler-started",
            "policy-restore": "scheduler-restore-restart-intent",
        }[at]
    ]
    assert state["candidate"] and not state["running"]
    assert state["events"].count("scheduler-start") == 1
    assert not gate.current["triggers"] and gate.guard
    assert gate.events.count("close") == gate.events.count("open") == 1
    assert "restore-record" not in gate.events
    assert p.journal.read()["phase"] not in m.TERMINAL_PHASES
    assert json.loads(p.ledger_path.read_text())["phase"] == "migration-may-have-started"
    with pytest.raises(RuntimeError, match="Incomplete prod"):
        p.run(IMAGE)


@pytest.mark.parametrize("retained_function", [False, True])
def test_close_rechecks_original_identity_under_lock_before_gate_mutation(
    monkeypatch, retained_function
):
    """SQL contract only: a second session may close between precheck and lock.

    The existing post-DDL identity receipt cannot establish that the state being
    overwritten was still the original open state. No PostgreSQL is run here.
    """
    gate = object.__new__(m.PipelineGate)
    gate.root = Path(__file__).resolve().parents[1]
    gate.module = SimpleNamespace(DOCKER=deploy.DOCKER)
    original = {
        "triggers": [],
        "function": closed_gate()["function"] if retained_function else None,
    }
    observed = copy.deepcopy(original)
    calls = []
    gate.identity = lambda: copy.deepcopy(observed)
    gate.check_fence = lambda: None
    gate.busy = lambda: False

    def submitted(command, **kwargs):
        nonlocal observed
        calls.append(kwargs["input"])
        # Return a valid coordinator-created identity, as the current SQL does
        # after CREATE OR REPLACE/DROP/CREATE. This models only the command seam.
        observed = closed_gate()
        return SimpleNamespace(returncode=0, stdout=json.dumps(observed), stderr="")

    monkeypatch.setattr(m.subprocess, "run", submitted)
    owned, installed = gate.close(original)
    assert installed and owned == closed_gate() and len(calls) == 1
    sql = calls[0]
    lock = "LOCK TABLE public.dag_run, public.task_instance IN ACCESS EXCLUSIVE MODE;"
    before_ddl = sql[sql.index(lock) + len(lock) : sql.index("CREATE SCHEMA")]
    expected_identity = "'" + json.dumps(original, sort_keys=True).replace("'", "''") + "'::jsonb"
    assert expected_identity in before_ddl, (
        "close() must compare the captured original gate identity inside the table lock "
        "before replacing any gate object; a post-DDL owned receipt is too late"
    )
    assert "pg_trigger" in before_ddl and "pg_proc" in before_ddl
    assert "RAISE EXCEPTION" in before_ddl


def test_close_ownership_rejection_does_not_adopt_foreign_gate_or_defer(monkeypatch):
    """Model the SQL rejection response, not a real PostgreSQL transaction race."""
    gate = object.__new__(m.PipelineGate)
    gate.root = Path(__file__).resolve().parents[1]
    gate.module = SimpleNamespace(DOCKER=deploy.DOCKER)
    original = {"triggers": [], "function": None}
    observed = copy.deepcopy(original)
    foreign = closed_gate()
    calls = []
    gate.identity = lambda: copy.deepcopy(observed)
    gate.check_fence = lambda: None
    gate.busy = lambda: pytest.fail("An ownership rejection is not an idle deferral")

    def submitted(command, **kwargs):
        nonlocal observed
        calls.append(kwargs["input"])
        observed = copy.deepcopy(foreign)
        return SimpleNamespace(
            returncode=3, stdout="", stderr="ERROR:  Admission ownership changed\n"
        )

    monkeypatch.setattr(m.subprocess, "run", submitted)
    with pytest.raises(RuntimeError, match="Admission close outcome unknown"):
        gate.close(original)
    assert observed == foreign and len(calls) == 1


@pytest.mark.parametrize("anchor", ["lock", "commit"])
@pytest.mark.parametrize("copies", [0, 2])
def test_close_refuses_missing_or_ambiguous_transaction_anchor(
    tmp_path, monkeypatch, anchor, copies
):
    gate = object.__new__(m.PipelineGate)
    gate.root = tmp_path
    original = {"triggers": [], "function": None}
    gate.identity = lambda: copy.deepcopy(original)
    gate.check_fence = lambda: None
    source = Path(__file__).resolve().parents[1] / "ops/airflow_runtime/close_admission.sql"
    target = tmp_path / "ops/airflow_runtime/close_admission.sql"
    target.parent.mkdir(parents=True)
    marker = (
        "LOCK TABLE public.dag_run, public.task_instance IN ACCESS EXCLUSIVE MODE;"
        if anchor == "lock"
        else "COMMIT;"
    )
    target.write_text(source.read_text().replace(marker, (marker + "\n") * copies))
    monkeypatch.setattr(
        m.subprocess, "run", lambda *a, **k: pytest.fail("Unknown SQL must not be submitted")
    )
    with pytest.raises(RuntimeError, match="Unknown admission close transaction layout"):
        gate.close(original)
