"""고정 배포 경계와 일회성 PostgreSQL admission gate를 검증한다."""

import base64
import io
import json
import os
import re
import sqlite3
import subprocess
import tarfile
import time
import uuid
from pathlib import Path

import pytest

from ops import deploy_pipelines as deploy

IMAGE = deploy.REPOSITORY + "@sha256:" + "a" * 64
ROOT = Path(__file__).resolve().parents[1]


def secrets():
    return dict(
        database_password="p" * 32,
        fernet_key=base64.urlsafe_b64encode(b"f" * 32).decode(),
        jwt_secret="j" * 32,
        fab_secret_key="s" * 32,
        ingestion_token="fixture",
        nara_service_key="fixture",
    )


@pytest.mark.parametrize(
    "image",
    [
        "latest",
        IMAGE.upper(),
        IMAGE + "\n",
        IMAGE + " extra",
        "--help",
        IMAGE.replace("mate-pipelines", "other"),
    ],
)
def test_reject_mutable_foreign_or_injected_image(image):
    with pytest.raises(RuntimeError):
        deploy.validate_image(image)


def test_digest_and_runtime_allowlist():
    assert deploy.validate_image(IMAGE) == IMAGE
    environment = deploy.runtime_environment(secrets())
    assert "@metadata:5432/mate_airflow" in environment["PIPELINES_DATABASE_URL"]
    assert "DOCKER_HOST" not in environment and "AWS_PROFILE" not in environment
    with pytest.raises(RuntimeError):
        deploy.runtime_environment(secrets() | {"MATE_BACKEND_BASE_URL": "http://test"})


@pytest.mark.parametrize(
    "key,value",
    [
        ("database_password", "airflow"),
        ("fernet_key", "bad"),
        ("jwt_secret", "x"),
        ("ingestion_token", "x\nsecret"),
    ],
)
def test_invalid_secrets_are_rejected_without_values(key, value):
    with pytest.raises(RuntimeError) as error:
        deploy.runtime_environment(secrets() | {key: value})
    assert value not in str(error.value)


def test_fixed_docker_and_compose_no_runner_environment(monkeypatch):
    calls = []
    monkeypatch.setenv("DOCKER_HOST", "attacker")
    monkeypatch.setenv("COMPOSE_FILE", "attacker")

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(deploy.subprocess, "run", run)
    deployment = deploy.Deployment(IMAGE, deploy.runtime_environment(secrets()))
    deployment.compose("config", "--quiet")
    args, options = calls[0]
    assert args[:3] == deploy.DOCKER
    assert "--env-file" in args and "/dev/null" in args
    assert "attacker" not in str(options)
    assert options["env"]["PIPELINES_IMAGE"] == IMAGE


def test_command_errors_do_not_expose_output(monkeypatch):
    monkeypatch.setattr(
        deploy.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, b"secret", b"secret"),
    )
    with pytest.raises(RuntimeError) as error:
        deploy.Deployment(IMAGE, {}).docker("inspect")
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("state", ["1", "2", "unknown", "", "-1"])
def test_busy_or_unknown_state_never_closes_gate(state):
    deployment = deploy.Deployment(IMAGE, {})
    calls = []

    def sql(value):
        calls.append(value)
        return state

    deployment.sql = sql
    with pytest.raises(RuntimeError):
        deployment.close_gate()
    assert calls == [deploy.EXECUTING_SQL]


def test_drained_gate_only_swaps_the_recheck_and_keeps_reviewed_triggers(monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", ROOT / "ops")
    original = (ROOT / "ops/airflow_runtime/close_admission.sql").read_text()
    drained = deploy.drained_gate_sql()
    assert original.count(deploy.IDLE_CHECK) == 1
    assert drained == original.replace(deploy.IDLE_CHECK, deploy.DRAINED_CHECK)
    # scheduler와 같은 순서(dag → dag_run/task_instance)로 잠가 lock 순환을 만들지 않는다.
    assert drained.index("LOCK TABLE public.dag IN") < drained.index("LOCK TABLE public.dag_run")
    assert drained.count("LOCK TABLE public.dag_run") == 1
    assert drained.index("LOCK TABLE public.dag_run") < drained.index("CREATE TRIGGER")
    # 실행 중으로 보는 상태는 남기고, DB에 멈춰 있을 수 있는 상태만 허용한다.
    for executing in ("running", "queued", "restarting", "deferred"):
        assert executing not in deploy.RESTING_TASK_STATES
    assert "NOT is_paused" in deploy.DRAINED_CHECK and "NOT is_paused" in deploy.EXECUTING_SQL


def test_changed_reviewed_gate_sql_is_refused(tmp_path, monkeypatch):
    (tmp_path / "airflow_runtime").mkdir()
    (tmp_path / "airflow_runtime/close_admission.sql").write_text("BEGIN; COMMIT;")
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    with pytest.raises(RuntimeError, match="Reviewed admission SQL changed"):
        deploy.drained_gate_sql()


@pytest.mark.parametrize("value", ['["ok", "bad\'id"]', '{"a": 1}', "[1]", '["' + "x" * 251 + '"]'])
def test_unexpected_dag_identifiers_are_never_written_back(value):
    deployment = deploy.Deployment(IMAGE, {})
    calls = []
    deployment.sql = lambda text: calls.append(text) or value
    with pytest.raises(RuntimeError, match="Unexpected DAG identifier"):
        deployment.active_dags()
    with pytest.raises(RuntimeError, match="Unexpected DAG identifier"):
        deployment.set_paused(["ok", "bad'id"], True)
    assert calls == [deploy.ACTIVE_DAGS_SQL]


def test_drain_waits_for_executing_tasks_then_refuses_after_window(monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", ROOT / "ops")
    deployment = deploy.Deployment(IMAGE, {})
    answers = iter(["2", "1", "0"])
    calls = []

    def sql(text):
        calls.append(text)
        if text == deploy.EXECUTING_SQL:
            return next(answers, "0")
        if text == deploy.GATE_SQL:
            return "2"
        return ""

    deployment.sql = sql
    monkeypatch.setattr(deploy.time, "sleep", lambda seconds: None)
    deployment.drain()
    assert calls.count(deploy.drained_gate_sql()) == 1
    deployment.sql = lambda text: "1"
    ticks = iter([0, 100, deploy.DRAIN_SECONDS + 1])
    monkeypatch.setattr(deploy.time, "monotonic", lambda: next(ticks))
    with pytest.raises(RuntimeError, match="after the drain window"):
        deployment.drain()


class DrainModel:
    """gate 설치 결과와 재확인 응답을 조절하는 drain 전용 SQL 모델."""

    def __init__(self, install, gate_after, executing_after="0"):
        self.install, self.gate_after, self.executing_after = install, gate_after, executing_after
        self.installs = 0

    def __call__(self, text):
        if text == deploy.EXECUTING_SQL:
            return "0" if not self.installs else self.executing_after
        if text == deploy.GATE_SQL:
            return self.gate_after if self.installs else "0"
        self.installs += 1
        if self.install == "fail":
            raise RuntimeError("Deployment command failed; sensitive output suppressed.")
        return ""


@pytest.mark.parametrize(
    "model, message",
    [
        # gate는 닫혔는데 사후 재확인이 실패하면 기다리지 않고 바로 되돌린다.
        (DrainModel("ok", "2", executing_after="1"), "Could not prove closed admission"),
        (DrainModel("ok", "0"), "Could not prove closed admission"),
        # 설치 명령이 실패했는데 gate가 닫혀 있으면(timeout 뒤 commit 등) 바로 되돌린다.
        (DrainModel("fail", "2"), "closed without a proven drain"),
        # 일부 trigger만 남은 gate는 알 수 없는 상태이므로 바로 올린다.
        (DrainModel("fail", "unknown"), "Partial/unknown admission gate"),
    ],
)
def test_drain_raises_at_once_when_gate_may_be_closed_or_unknown(model, message, monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", ROOT / "ops")
    monkeypatch.setattr(
        deploy.time, "sleep", lambda seconds: pytest.fail("must not wait on this error")
    )
    deployment = deploy.Deployment(IMAGE, {})
    deployment.sql = model
    with pytest.raises(RuntimeError, match=message):
        deployment.drain()
    assert model.installs == 1


def test_drain_retries_only_rolled_back_gate_installation(monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", ROOT / "ops")
    monkeypatch.setattr(deploy.time, "sleep", lambda seconds: None)
    attempts = iter(["fail", "ok"])
    state = {"closed": False}

    def sql(text):
        if text == deploy.EXECUTING_SQL:
            return "0"
        if text == deploy.GATE_SQL:
            return "2" if state["closed"] else "0"
        if next(attempts) == "fail":
            # 재검사 실패·lock timeout은 트랜잭션 rollback이라 gate가 열린 채다.
            raise RuntimeError("Deployment command failed; sensitive output suppressed.")
        state["closed"] = True
        return ""

    deployment = deploy.Deployment(IMAGE, {})
    deployment.sql = sql
    deployment.drain()
    assert state["closed"]


@pytest.mark.parametrize(
    "code,stderr,expected",
    [
        (0, b"", b"ok"),
        (1, b"TimeoutError: There are still unapplied migrations after 5 seconds.", None),
        (1, b"OperationalError: password authentication failed", RuntimeError),
    ],
)
def test_only_explicit_schema_answer_counts_as_outdated(monkeypatch, code, stderr, expected):
    result = subprocess.CompletedProcess([], code, b"ok", stderr)
    monkeypatch.setattr(deploy.subprocess, "run", lambda *a, **k: result)
    deployment = deploy.Deployment(IMAGE, {})
    if expected is RuntimeError:
        with pytest.raises(RuntimeError, match="sensitive output suppressed"):
            deployment.compose(*deploy.CHECK_MIGRATIONS, negative=deploy.SCHEMA_OUTDATED)
    else:
        assert (
            deployment.compose(*deploy.CHECK_MIGRATIONS, negative=deploy.SCHEMA_OUTDATED)
            == expected
        )


def test_changed_gate_sql_fails_before_waiting_or_installing(tmp_path, monkeypatch):
    (tmp_path / "airflow_runtime").mkdir()
    (tmp_path / "airflow_runtime/close_admission.sql").write_text("BEGIN; COMMIT;")
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    calls = []
    deployment = deploy.Deployment(IMAGE, {})
    deployment.sql = lambda text: calls.append(text) or "1"
    with pytest.raises(RuntimeError, match="Reviewed admission SQL changed"):
        deployment.drain()
    assert calls == []


def test_only_this_module_fixed_runtime_errors_are_shown():
    def module_error():
        try:
            deploy.validate_image("bad")
        except RuntimeError as error:
            return error

    assert deploy.safe_reason(module_error()).startswith("Exactly one immutable")
    for error in (ValueError("secret-value"), KeyError("secret-value"), OSError("secret-value")):
        try:
            raise error
        except Exception as caught:
            assert deploy.safe_reason(caught) == "Details suppressed."
    try:
        raise RuntimeError("secret-value")
    except RuntimeError as caught:
        assert deploy.safe_reason(caught) == "Details suppressed."


def test_every_module_runtime_error_message_is_a_fixed_string():
    import ast

    tree = ast.parse((ROOT / "ops/deploy_pipelines.py").read_text())
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "RuntimeError"
        ):
            assert len(node.args) == 1 and isinstance(node.args[0], ast.Constant), ast.unparse(node)
            assert isinstance(node.args[0].value, str)


def test_gate_installation_requires_transaction_lock_and_recheck():
    text = (ROOT / "ops/airflow_runtime/close_admission.sql").read_text()
    assert text.index("LOCK TABLE") < text.index("IF EXISTS") < text.index("CREATE TRIGGER")
    assert "ACCESS EXCLUSIVE" in text and "SET LOCAL lock_timeout" in text
    assert text.count("ENABLE ALWAYS TRIGGER") == 2
    assert "INSERT OR UPDATE OR DELETE" in text
    assert "is_paused" not in text


@pytest.mark.parametrize("existing", ["volume", "network"])
def test_first_install_never_opens_existing_unmanaged_storage(existing):
    deployment = deploy.Deployment(IMAGE, {})
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        return (
            (b"mate_pipelines_metadata\n" if existing == "volume" else b"")
            if args[0] == "volume"
            else (b"mate_pipelines\n" if existing == "network" else b"")
        )

    deployment.docker = command
    with pytest.raises(RuntimeError, match="explicit adoption"):
        deployment.refuse_unmanaged_storage()
    assert all(args[1] == "ls" for args in calls)


def test_shutdown_never_uses_sigkill_or_docker_stop(monkeypatch):
    deployment = deploy.Deployment(IMAGE, {})
    calls = []
    deployment.docker = lambda *args, **kwargs: calls.append(args)
    deployment.containers = lambda: {"scheduler": {"State": {"Running": True}}}
    ticks = iter([0, 91])
    monkeypatch.setattr(deploy.time, "monotonic", lambda: next(ticks))
    with pytest.raises(RuntimeError, match="no forced"):
        deployment.stop_idle({"scheduler": {"Id": "fixed", "State": {"Running": True}}})
    assert calls == [("kill", "--signal=TERM", "fixed")]


def test_backup_failure_refuses_non_archive_without_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "STATE", tmp_path)
    deployment = deploy.Deployment(IMAGE, {})
    deployment.docker = lambda *a, **k: b"not-a-backup"
    with pytest.raises(RuntimeError, match="archive"):
        deployment.backup()
    assert list(tmp_path.iterdir()) == []


def test_atomic_state_is_private_and_valid(tmp_path):
    target = tmp_path / "deployment.json"
    deploy.atomic(target, {"phase": "migration-started"})
    assert json.loads(target.read_text()) == {"phase": "migration-started"}
    assert target.stat().st_mode & 0o777 == 0o600


def test_readiness_uses_all_three_health_states():
    source = (ROOT / "ops/airflow_runtime/readiness.py").read_text()
    assert '"metadatabase", "scheduler", "dag_processor"' in source
    assert "/api/v2/monitor/health" in source


def loaded_count(query, rows):
    """배포가 쓰는 SQL 문장을 그대로 실행한다. 조건이 빠지면 이 값을 쓰는 테스트가 실패한다."""
    with sqlite3.connect(":memory:") as database:
        database.create_function("to_timestamp", 1, float)
        database.execute("ATTACH ':memory:' AS public")
        database.execute(
            "CREATE TABLE public.dag (dag_id, bundle_version, is_stale, last_parsed_time)"
        )
        database.executemany("INSERT INTO public.dag VALUES (?, ?, ?, ?)", rows)
        return str(database.execute(query).fetchone()[0])


@pytest.mark.parametrize(
    "second, expected",
    [
        (("b", "new", False, 101), "2"),
        (("b", "old", False, 101), "1"),  # 이전 릴리스로 읽혔다.
        (("b", None, False, 101), "1"),
        (("b", "new", False, 99), "1"),  # processor를 다시 켜기 전의 기록이다.
        (("b", "new", True, 101), "1"),
        (("removed", "old", False, 99), "0"),  # 삭제했는데 아직 켜져 있다.
        (("removed", "old", True, 99), "1"),
    ],
)
def test_loaded_sql_counts_only_fresh_dags_and_subtracts_leftovers(second, expected):
    query = deploy.LOADED_SQL.format("'a','b'", "new", 100)
    assert loaded_count(query, [("a", "new", False, 101), second]) == expected


class SyntheticDeployment(deploy.Deployment):
    """실제 외부 명령 없이 배포 순서/영속 실패 경계를 검사하는 상태 모델."""

    def __init__(self, image=IMAGE, environment=None):
        super().__init__(image, environment or {})
        self.events = []
        self.closed = False
        self.current_image = deploy.REPOSITORY + "@sha256:" + "b" * 64
        self.busy = False
        self.fail_at = None
        self.schema_outdated = False
        self.check_error = None
        self.leftover = False
        self.deadlocks = 0
        self.metadata_health = "healthy"
        self.gate_state = None
        self.pool_slots = "4"
        self.old_ready = True
        self.code_rejected = False
        self.unloadable = set()
        self.code_dags = [f"dag-{i}" for i in range(11)]
        self.registered = len(self.code_dags)
        self.leftovers = 0
        self.loaded_since = []
        # 마지막 layer가 수집 코드다. 기본은 실행 환경과 코드가 모두 바뀐 배포다.
        self.contents = {
            self.current_image: {
                "RootFS": {"Layers": ["base", "old"]},
                "Config": {"User": "50000"},
            },
            image: {"RootFS": {"Layers": ["base2", "new"]}, "Config": {"User": "50000"}},
        }
        self.file_hashes = {s: f"hash-{s}" for s in deploy.SERVICES}
        # 운영과 같이 일부 DAG만 켜져 있고, 끝나지 않은 DagRun은 멈춘 채 남을 수 있다.
        self.active = ["mate-base-amount-recheck", "nara_bid_backfill_sync"]
        self.paused = set()

    def containers(self):
        result = {
            s: {
                "Id": s,
                "Config": {
                    "Image": self.current_image,
                    "Labels": {"com.docker.compose.config-hash": f"hash-{s}"},
                },
                "State": {"Running": True},
            }
            for s in deploy.SERVICES
        }
        result["metadata"] = {
            "Config": {"Image": deploy.METADATA_IMAGE},
            "State": {"Running": True, "Health": {"Status": self.metadata_health}},
        }
        if self.leftover:
            raise RuntimeError("Unexpected pipelines container; manual inspection required.")
        return result

    def docker(self, *args, **kwargs):
        self.events.append(args)
        if args[:2] == ("image", "inspect"):
            info = {"Architecture": "amd64", "Os": "linux"} | self.contents[args[2]]
            return json.dumps([info]).encode()
        if "tar" in args:
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w") as archive:
                for name in ("./dag.py", "./mate_pipelines/__init__.py"):
                    archive.addfile(tarfile.TarInfo(name), io.BytesIO())
            return stream.getvalue()
        if args[0] == "run":
            return b"3.2.1\n"
        return b""

    def current_release(self):
        return os.readlink(deploy.STATE / "releases/current")

    def sql(self, value):
        if value == deploy.GATE_SQL:
            return self.gate_state or ("2" if self.closed else "0")
        if value == deploy.BUSY_SQL:
            raise AssertionError("Pipelines deploy must not wait for DagRun completion")
        if value == deploy.EXECUTING_SQL:
            unpaused = [dag for dag in self.active if dag not in self.paused]
            return "1" if self.busy or unpaused else "0"
        if value == deploy.ACTIVE_DAGS_SQL:
            return json.dumps([dag for dag in self.active if dag not in self.paused])
        if value.startswith("UPDATE public.dag SET is_paused="):
            names = set(re.findall(r"'([^']+)'", value))
            if "is_paused=true" in value:
                self.events.append(("pause",))
                self.paused |= names
            else:
                assert not self.closed, "DAG must never be unpaused under a closed gate"
                self.events.append(("unpause",))
                self.paused -= names
            return ""
        if "to_regclass" in value:
            return "t"
        if value == deploy.POOL_SQL:
            return self.pool_slots
        if "bundle_version" in value:
            assert f"bundle_version='{self.current_release()}'" in value
            assert all(f"'{dag}'" in value for dag in self.code_dags)
            self.loaded_since.append(float(re.search(r"to_timestamp\((.+?)\)", value)[1]))
            release = (
                "other" if self.current_release() in self.unloadable else self.current_release()
            )
            parsed = self.loaded_since[-1] + 1
            rows = [(dag, release, False, parsed) for dag in self.code_dags[: self.registered]]
            rows += [(f"removed-{i}", "old", False, parsed) for i in range(self.leftovers)]
            return loaded_count(value, rows)
        if "CREATE TRIGGER" in value:
            self.events.append(("close",))
            self.closed = True
        elif "DROP TRIGGER" in value:
            if self.deadlocks:
                self.deadlocks -= 1  # 교착되면 트랜잭션이 rollback되어 gate는 닫힌 채다.
                raise RuntimeError("fixture")
            self.events.append(("open",))
            self.closed = False
        return "0"

    def stop_idle(self, containers):
        if set(containers) == {"processor"}:
            self.events.append(("stop-processor",))
            return
        assert self.closed and not self.busy
        self.events.append(("stop",))

    def backup(self):
        self.events.append(("backup",))
        if self.fail_at == "backup":
            raise RuntimeError("fixture")
        return {"file": "synthetic.dump", "sha256": "0" * 64}

    def compose(self, *args, **kwargs):
        self.events.append(args)
        if (
            args[:6] == ("run", "--rm", "--no-deps", "admin", "db", "migrate")
            and self.fail_at == "migrate"
        ):
            raise RuntimeError("fixture")
        if args == deploy.CHECK_MIGRATIONS and self.check_error:
            raise RuntimeError(self.check_error)
        if args == deploy.CHECK_MIGRATIONS and self.schema_outdated:
            assert kwargs == {"negative": deploy.SCHEMA_OUTDATED}
            self.schema_outdated = False  # 다음 확인은 migrate 뒤에 온다.
            self.leftover = self.fail_at == "leftover"
            return None
        if "--entrypoint" in args:
            assert (deploy.STATE / "releases" / args[-1] / "dag.py").exists()
            assert kwargs["stdin"] == deploy.CHECK_CODE.encode()
            return None if self.code_rejected else f"log\n{json.dumps(self.code_dags)}\n".encode()
        if args[0] == "config":
            return "".join(f"{s} {value}\n" for s, value in self.file_hashes.items()).encode()
        if args[0] == "up":
            assert self.current_release() == deploy.runtime_content(self.contents[self.image])[1]
            if self.fail_at == "up":
                raise RuntimeError("fixture")
            self.current_image = self.image
        return b""

    def readiness(self):
        self.events.append(("ready",))
        return self.old_ready or self.current_image == self.image


@pytest.fixture
def synthetic_deployment(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", ROOT / "ops")
    monkeypatch.setattr(deploy, "STATE", tmp_path)
    monkeypatch.setattr(deploy, "root_path", lambda *a, **k: None)
    deployment = SyntheticDeployment()
    deploy.atomic(
        tmp_path / "deployment.json",
        {
            "phase": "ready",
            "image": deployment.current_image,
            "code_image": deployment.current_image,
            "release": "old",
            "dags": deployment.code_dags,
            "admission_closed": False,
        },
    )
    (tmp_path / "releases/old").mkdir(parents=True)
    (tmp_path / "releases/old/dag.py").touch()
    (tmp_path / "releases/current").symlink_to("old")
    return deployment, tmp_path


MIGRATE = ("run", "--rm", "--no-deps", "admin", "db", "migrate")


def test_unchanged_schema_prepares_before_pause_and_only_restarts_inside(synthetic_deployment):
    deployment, directory = synthetic_deployment
    deployment.run(secrets())
    events = deployment.events
    # 수집이 멈춘 구간(pause~unpause)에는 종료와 기동만 남아야 한다.
    assert events.index(deploy.CHECK_MIGRATIONS) < events.index(("backup",))
    assert events.index(("backup",)) < events.index(("pause",))
    window = events[events.index(("pause",)) : events.index(("unpause",))]
    assert ("stop",) in window and any(event[0] == "up" for event in window)
    assert not any(event[0] == "run" for event in window)
    # 새 코드도 멈추기 전에 꺼내고 검사한다.
    assert any("--entrypoint" in event for event in events[: events.index(("pause",))])
    assert events.count(("backup",)) == 1 and MIGRATE not in events
    record = json.loads((directory / "deployment.json").read_text())
    assert record["phase"] == "ready" and record["image"] == IMAGE
    assert record["backup"]["file"] == "synthetic.dump"


def test_changed_pool_is_restored_before_new_runtime_starts(synthetic_deployment):
    deployment, _ = synthetic_deployment
    deployment.pool_slots = "128"
    deployment.run(secrets())
    names = [event[:6] for event in deployment.events]
    pool = names.index(("run", "--rm", "--no-deps", "admin", "pools", "set"))
    assert pool < next(i for i, event in enumerate(names) if event[0] == "up")


def test_failed_preparation_leaves_collection_running(synthetic_deployment):
    deployment, directory = synthetic_deployment
    before = (directory / "deployment.json").read_bytes()
    deployment.fail_at = "backup"
    with pytest.raises(RuntimeError, match="fixture"):
        deployment.run(secrets())
    assert before == (directory / "deployment.json").read_bytes()
    assert ("pause",) not in deployment.events and ("stop",) not in deployment.events


@pytest.mark.parametrize("problem", ["timeout", "failed", "leftover"])
def test_unanswered_schema_check_is_refused_before_collection_stops(synthetic_deployment, problem):
    deployment, directory = synthetic_deployment
    before = (directory / "deployment.json").read_bytes()
    messages = {
        "timeout": "Deployment command timed out or could not start; inspect state.",
        # 접속 오류처럼 확인 명령 자체가 실패하고 컨테이너는 정리된 경우다.
        "failed": "Deployment command failed; sensitive output suppressed.",
        "leftover": "Unexpected pipelines container; manual inspection required.",
    }
    message = messages[problem]
    if problem == "leftover":
        deployment.schema_outdated = True
        deployment.fail_at = "leftover"
    else:
        deployment.check_error = message
    with pytest.raises(RuntimeError, match=message):
        deployment.run(secrets())
    # 확인용 컨테이너가 남아도 기존 서비스와 기록은 그대로여야 한다.
    assert before == (directory / "deployment.json").read_bytes()
    assert not {("pause",), ("stop",), ("backup",)} & set(deployment.events)


def test_failed_start_without_migration_records_replaced_runtime(synthetic_deployment):
    deployment, directory = synthetic_deployment
    deployment.fail_at = "up"
    with pytest.raises(RuntimeError, match="incomplete"):
        deployment.run(secrets())
    assert deployment.closed and ("unpause",) not in deployment.events
    record = json.loads((directory / "deployment.json").read_text())
    assert record["phase"] == "runtime-starting"
    assert record["paused_dags"] == ["mate-base-amount-recheck", "nara_bid_backfill_sync"]


@pytest.mark.parametrize(
    "difference", [None, "layer", "config", "compose", "missing-label", "unready", "same-digest"]
)
def test_only_identical_healthy_runtime_is_kept_without_restart(
    synthetic_deployment, monkeypatch, difference
):
    deployment, directory = synthetic_deployment
    running = deployment.current_image
    same = {"RootFS": {"Layers": ["base", "old"]}, "Config": {"User": "50000"}}
    # 문서만 바뀐 commit의 이미지: 내용은 같고 commit 라벨만 다르다.
    deployment.contents[IMAGE] = same | {"Config": same["Config"] | {"Labels": {"revision": "x"}}}
    if difference == "layer":
        deployment.contents[IMAGE]["RootFS"] = {"Layers": ["base2", "old"]}
    elif difference == "config":
        deployment.contents[IMAGE]["Config"]["User"] = "0"
    elif difference == "compose":
        deployment.file_hashes["scheduler"] = "changed"
    elif difference == "missing-label":
        original = deployment.containers

        def containers():
            result = original()
            result["api"]["Config"]["Labels"] = {}
            return result

        deployment.containers = containers
    elif difference == "unready":
        deployment.old_ready = False
    elif difference == "same-digest":
        deployment.image = running
    before = (directory / "deployment.json").read_bytes()

    def running_runtime(image, environment):
        assert image == running
        return deployment

    monkeypatch.setattr(deploy, "Deployment", running_runtime)
    deployment.run(secrets())
    restarted = any(event[0] == "up" for event in deployment.events)
    assert restarted == (difference is not None)
    if difference is None:
        assert before == (directory / "deployment.json").read_bytes()
        assert not {("pause",), ("backup",), ("stop",)} & set(deployment.events)


@pytest.fixture
def code_only_deployment(synthetic_deployment, monkeypatch):
    """실행 환경은 그대로이고 수집 코드 layer만 바뀐 배포다."""
    deployment, directory = synthetic_deployment
    deployment.contents[IMAGE] = {
        "RootFS": {"Layers": ["base", "new"]},
        "Config": {"User": "50000", "Labels": {"revision": "x"}},
    }
    monkeypatch.setattr(deploy, "Deployment", lambda image, environment: deployment)
    ticks = iter(range(0, 10_000, 60))
    monkeypatch.setattr(deploy.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(deploy.time, "sleep", lambda seconds: None)
    return deployment, directory


RESTARTS = {("pause",), ("close",), ("stop",), ("backup",)}


def test_code_only_change_reloads_only_the_processor(code_only_deployment):
    deployment, directory = code_only_deployment
    running = deployment.current_image
    deployment.run(secrets())
    assert not RESTARTS & set(deployment.events)
    assert not any(event[0] == "up" for event in deployment.events)
    assert [e for e in deployment.events if e[0] in {"stop-processor", "start"}] == [
        ("stop-processor",),
        ("start", "processor"),
    ]
    assert deployment.current_release() == "new"
    # 도는 실행이 계속 읽는 이전 릴리스는 남긴다.
    assert (directory / "releases/old/dag.py").exists()
    assert (directory / "releases/new/mate_pipelines/__init__.py").stat().st_mode & 0o777 == 0o644
    assert (directory / "releases/new").stat().st_mode & 0o777 == 0o755
    record = json.loads((directory / "deployment.json").read_text())
    assert record["phase"] == "ready" and record["image"] == running
    assert (record["release"], record["code_image"]) == ("new", IMAGE)


def test_code_can_return_to_the_running_image_without_restart(code_only_deployment):
    deployment, directory = code_only_deployment
    running = deployment.current_image
    deployment.run(secrets())
    deployment.image = running
    deployment.events.clear()
    deployment.run(secrets())
    assert not RESTARTS & set(deployment.events) and deployment.current_release() == "old"
    # 같은 digest를 한 번 더 배포하면 재기동 요청이다.
    deployment.run(secrets())
    assert ("stop",) in deployment.events


@pytest.mark.parametrize("code_only", [True, False])
def test_code_that_does_not_load_changes_nothing(code_only_deployment, code_only):
    deployment, directory = code_only_deployment
    if not code_only:
        deployment.contents[IMAGE]["RootFS"] = {"Layers": ["base2", "new"]}
    before = (directory / "deployment.json").read_bytes()
    deployment.code_rejected = True
    with pytest.raises(RuntimeError, match="does not load"):
        deployment.run(secrets())
    assert before == (directory / "deployment.json").read_bytes()
    assert deployment.current_release() == "old"
    assert not (RESTARTS | {("stop-processor",)}) & set(deployment.events)


def test_code_that_is_not_picked_up_returns_to_previous_release(code_only_deployment):
    deployment, directory = code_only_deployment
    before = (directory / "deployment.json").read_bytes()
    deployment.unloadable = {"new"}
    with pytest.raises(RuntimeError, match="previous code restored"):
        deployment.run(secrets())
    assert before == (directory / "deployment.json").read_bytes()
    assert deployment.current_release() == "old"
    assert deployment.events.count(("start", "processor")) == 2
    assert not RESTARTS & set(deployment.events)


@pytest.mark.parametrize("problem", ["registered", "leftovers"])
@pytest.mark.parametrize("code_only", [True, False])
def test_missing_or_leftover_dag_never_counts_as_loaded(code_only_deployment, code_only, problem):
    """새 DAG가 덜 읽혔거나 삭제한 DAG가 아직 켜져 있으면 배포를 끝내지 않는다."""
    deployment, directory = code_only_deployment
    if not code_only:
        deployment.contents[IMAGE]["RootFS"] = {"Layers": ["base2", "new"]}
    if problem == "registered":
        deployment.registered -= 1
    else:
        deployment.leftovers = 1
    with pytest.raises(RuntimeError):
        deployment.run(secrets())
    phase = json.loads((directory / "deployment.json").read_text())["phase"]
    assert phase == ("code-switching" if code_only else "runtime-starting")
    assert code_only or (deployment.closed and ("unpause",) not in deployment.events)


def test_restoration_requires_parsing_after_its_own_restart(code_only_deployment, monkeypatch):
    """되돌릴 때 이전 릴리스의 옛 기록을 성공으로 보지 않도록 다시 켠 시각을 새로 잡는다."""
    deployment, _ = code_only_deployment
    clock = iter([1000.5, 2000.5])
    monkeypatch.setattr(deploy.time, "time", lambda: next(clock))
    deployment.unloadable = {"new"}
    with pytest.raises(RuntimeError, match="previous code restored"):
        deployment.run(secrets())
    assert (deployment.loaded_since[0], deployment.loaded_since[-1]) == (1000.5, 2000.5)


def test_rejected_first_install_leaves_nothing_that_blocks_the_next(
    synthetic_deployment, monkeypatch
):
    deployment, directory = synthetic_deployment
    (directory / "deployment.json").unlink()
    monkeypatch.setattr(deployment, "containers", lambda: {})
    monkeypatch.setattr(deployment, "refuse_unmanaged_storage", lambda: None)
    deployment.code_rejected = True
    with pytest.raises(RuntimeError, match="does not load"):
        deployment.run(secrets())
    assert ("down",) in deployment.events
    assert not any(event[0] == "up" for event in deployment.events)
    assert not (directory / "deployment.json").exists()


def test_failed_code_restoration_blocks_the_next_deployment(code_only_deployment):
    deployment, directory = code_only_deployment
    before = json.loads((directory / "deployment.json").read_text())
    deployment.unloadable = {"new", "old"}
    with pytest.raises(RuntimeError, match="restoration failed"):
        deployment.run(secrets())
    record = json.loads((directory / "deployment.json").read_text())
    assert record["phase"] == "code-switching" and record["previous_release"] == "old"
    assert record["restore"] == before
    with pytest.raises(RuntimeError, match="operator recovery"):
        deployment.run(secrets())


def test_first_release_based_deployment_restarts_once(code_only_deployment):
    deployment, directory = code_only_deployment
    record = {"phase": "ready", "image": deployment.current_image, "admission_closed": False}
    deploy.atomic(directory / "deployment.json", record)
    deployment.run(secrets())
    assert ("stop",) in deployment.events and deployment.current_release() == "new"
    assert json.loads((directory / "deployment.json").read_text())["release"] == "new"


@pytest.mark.parametrize("problem", ["partial-gate", "unhealthy-metadata"])
def test_identical_image_never_hides_broken_gate_or_metadata(synthetic_deployment, problem):
    deployment, _ = synthetic_deployment
    deployment.contents[IMAGE] = deployment.contents[deployment.current_image]
    if problem == "partial-gate":
        deployment.gate_state = "unknown"
    else:
        deployment.metadata_health = "unhealthy"
    with pytest.raises(RuntimeError, match="admission gate|metadata DB is not healthy"):
        deployment.run(secrets())
    assert ("pause",) not in deployment.events


def test_schema_change_orders_idle_backup_migrate_health_and_restore_gate(synthetic_deployment):
    deployment, directory = synthetic_deployment
    deployment.schema_outdated = True
    deployment.run(secrets())
    events = deployment.events
    migration = events.index(MIGRATE)
    assert (
        events.index(("pause",))
        < events.index(("close",))
        < events.index(("stop",))
        < events.index(("backup",))
        < migration
    )
    assert migration < events.index(("ready",)) < events.index(("open",))
    assert events.index(("open",)) < events.index(("unpause",))
    assert not deployment.closed and not deployment.paused
    record = json.loads((directory / "deployment.json").read_text())
    assert record["phase"] == "ready" and "paused_dags" not in record
    assert not any(event[0] == "up" and "metadata" in event for event in events)


def test_long_dag_runs_do_not_block_deploy_once_executing_tasks_finish(
    synthetic_deployment, monkeypatch
):
    deployment, directory = synthetic_deployment
    checks = iter([True, True, False])
    original = deployment.sql

    def sql(value):
        # pause 뒤에도 잠깐 task가 실행 중이다가 끝난다. 끝나지 않은 DagRun은 계속 남아 있다.
        if value == deploy.EXECUTING_SQL and deployment.paused:
            deployment.busy = next(checks, False)
        return original(value)

    deployment.sql = sql
    monkeypatch.setattr(deploy.time, "sleep", lambda seconds: None)
    deployment.run(secrets())
    assert json.loads((directory / "deployment.json").read_text())["phase"] == "ready"
    assert deployment.events.count(("pause",)) == 1 and deployment.events.count(("unpause",)) == 1


def test_drain_timeout_restores_pause_and_state_without_stop_or_migration(
    synthetic_deployment, monkeypatch
):
    deployment, directory = synthetic_deployment
    before = (directory / "deployment.json").read_bytes()
    deployment.busy = True
    ticks = iter([0, deploy.DRAIN_SECONDS + 1])
    monkeypatch.setattr(deploy.time, "monotonic", lambda: next(ticks))
    with pytest.raises(RuntimeError, match="after the drain window") as error:
        deployment.run(secrets())
    assert deploy.safe_reason(error.value).startswith("Deployment deferred")
    assert before == (directory / "deployment.json").read_bytes()
    assert not deployment.closed and not deployment.paused
    assert deployment.events.index(("pause",)) < deployment.events.index(("unpause",))
    # 백업은 수집이 도는 동안 끝난 준비 단계다. 보류되면 종료·migration은 시작하지 않는다.
    assert deployment.events.index(("backup",)) < deployment.events.index(("pause",))
    assert ("stop",) not in deployment.events and MIGRATE not in deployment.events


def test_failed_drain_restoration_keeps_paused_list_in_durable_record(
    synthetic_deployment, monkeypatch
):
    deployment, directory = synthetic_deployment
    deployment.busy = True
    ticks = iter([0, deploy.DRAIN_SECONDS + 1])
    monkeypatch.setattr(deploy.time, "monotonic", lambda: next(ticks))
    original = deployment.set_paused

    def set_paused(dags, paused):
        if not paused:
            raise RuntimeError("fixture")
        return original(dags, paused)

    deployment.set_paused = set_paused
    with pytest.raises(RuntimeError, match="restoration failed"):
        deployment.run(secrets())
    record = json.loads((directory / "deployment.json").read_text())
    assert record["phase"] == "draining"
    assert record["paused_dags"] == ["mate-base-amount-recheck", "nara_bid_backfill_sync"]


def test_migration_failure_preserves_closed_gate_and_never_blind_rolls_back(synthetic_deployment):
    deployment, directory = synthetic_deployment
    deployment.schema_outdated = True
    deployment.fail_at = "migrate"
    with pytest.raises(RuntimeError, match="incomplete"):
        deployment.run(secrets())
    assert deployment.closed
    assert ("open",) not in deployment.events and ("unpause",) not in deployment.events
    assert not any(event[0] in {"up", "start"} for event in deployment.events)
    record = json.loads((directory / "deployment.json").read_text())
    assert record["phase"] == "migration-started"
    assert record["paused_dags"] == ["mate-base-amount-recheck", "nara_bid_backfill_sync"]


def test_backup_failure_restores_old_gate_only_after_verified_old_health(
    synthetic_deployment, monkeypatch
):
    deployment, directory = synthetic_deployment
    deployment.schema_outdated = True
    deployment.fail_at = "backup"

    def old_runtime(image, environment):
        assert image == deployment.current_image
        return deployment

    monkeypatch.setattr(deploy, "Deployment", old_runtime)
    with pytest.raises(RuntimeError, match="previous runtime restored"):
        deployment.run(secrets())
    assert deployment.events.index(("ready",)) < deployment.events.index(("open",))
    assert deployment.events.index(("open",)) < deployment.events.index(("unpause",))
    assert not deployment.closed and not deployment.paused
    assert (
        json.loads((directory / "deployment.json").read_text())["image"] == deployment.current_image
    )


def test_deadlock_while_opening_gate_is_retried_until_collection_resumes(
    synthetic_deployment, monkeypatch
):
    deployment, directory = synthetic_deployment
    monkeypatch.setattr(deploy.time, "sleep", lambda seconds: None)
    deployment.deadlocks = deploy.OPEN_ATTEMPTS - 1
    deployment.run(secrets())
    assert not deployment.closed and not deployment.paused
    assert json.loads((directory / "deployment.json").read_text())["phase"] == "ready"


def test_gate_that_never_opens_keeps_dags_paused_and_recorded(synthetic_deployment, monkeypatch):
    deployment, directory = synthetic_deployment
    monkeypatch.setattr(deploy.time, "sleep", lambda seconds: None)
    deployment.deadlocks = deploy.OPEN_ATTEMPTS
    with pytest.raises(RuntimeError, match="admission/state finalization"):
        deployment.run(secrets())
    assert deployment.closed and ("unpause",) not in deployment.events
    record = json.loads((directory / "deployment.json").read_text())
    assert record["phase"] == "restoring-admission" and record["paused_dags"]


@pytest.mark.parametrize("state,opened", [("0", True), ("unknown", False)])
def test_failed_open_trusts_only_the_observed_gate(monkeypatch, state, opened):
    deployment = deploy.Deployment(IMAGE, {})
    calls = []

    def sql(value):
        if value == deploy.GATE_SQL:
            return state
        calls.append(value)
        raise RuntimeError("fixture")

    deployment.sql = sql
    monkeypatch.setattr(deploy, "ROOT", ROOT / "ops")
    if opened:
        deployment.open_gate()
    else:
        with pytest.raises(RuntimeError, match="Partial/unknown"):
            deployment.open_gate()
    assert len(calls) == 1


def test_existing_closed_admission_is_not_implicitly_activated(synthetic_deployment):
    deployment, directory = synthetic_deployment
    deployment.closed = True
    deployment.active = []
    deployment.run(secrets())
    assert deployment.closed
    assert ("open",) not in deployment.events
    assert ("pause",) not in deployment.events and ("unpause",) not in deployment.events
    assert json.loads((directory / "deployment.json").read_text())["admission_closed"] is True


def test_final_checkpoint_failure_never_claims_open_admission_is_closed(
    synthetic_deployment, monkeypatch
):
    deployment, directory = synthetic_deployment
    original = deploy.atomic

    def write(path, value):
        if value["phase"] == "ready":
            raise OSError("synthetic disk failure")
        return original(path, value)

    monkeypatch.setattr(deploy, "atomic", write)
    with pytest.raises(RuntimeError, match="admission/state finalization") as error:
        deployment.run(secrets())
    assert "admission closed" not in str(error.value)
    assert not deployment.closed
    assert deployment.current_image == IMAGE
    assert deployment.events[-2:] == [("open",), ("unpause",)]
    assert json.loads((directory / "deployment.json").read_text())["phase"] == "restoring-admission"


@pytest.fixture
def metadata_pg():
    if os.environ.get("MATE_PIPELINES_PG_QC") != "1":
        pytest.skip("Explicit opt-in starts an isolated temporary PostgreSQL container")
    name = "mate-pipelines-gate-qc-" + uuid.uuid4().hex[:12]
    image = subprocess.check_output(
        ["docker", "image", "inspect", "postgres:16-alpine", "--format", "{{.Id}}"], text=True
    ).strip()
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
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
            image,
        ],
        check=True,
        capture_output=True,
    )
    args = [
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
    ]

    def sql(text, check=True):
        return subprocess.run(
            args, input=text, text=True, capture_output=True, check=check, timeout=15
        )

    try:
        for _ in range(40):
            if sql("SELECT 1", check=False).returncode == 0:
                break
            time.sleep(0.25)
        sql(
            "CREATE TABLE dag_run(id int PRIMARY KEY, state text); CREATE TABLE task_instance(id int PRIMARY KEY, state text);"
        )
        yield sql, args
    finally:
        # Only this fixture's exact UUID-named container; no shared DB or Testcontainers cleanup.
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False, timeout=20)


def test_postgres_backend_deploy_pauses_only_finished_dags(metadata_pg):
    """Backend 배포는 실행이 끝난 DAG만 멈추고, 멈추는 순간 실행이 생긴 DAG는 다시 켠다."""
    from ops import backend_maintenance

    sql, args = metadata_pg
    sql(
        "CREATE TABLE dag(dag_id text PRIMARY KEY, is_paused boolean); "
        "ALTER TABLE dag_run ADD dag_id text; "
        "INSERT INTO dag VALUES ('done',false),('running',false),('raced',true),"
        "('locked',false),('operator',true),('other',false); "
        "INSERT INTO dag_run VALUES (1,'success','done'),(2,'running','running'),"
        "(3,'queued','raced'),(4,'failed','locked');"
    )

    def pause(seconds=60):
        return "SET statement_timeout='10s'; SET lock_timeout='3s';\n" + (
            backend_maintenance.PAUSE_FINISHED_SQL.format(
                names="'done','running','raced','locked'", until=int(time.time()) + seconds
            )
        )

    def paused():
        return sql("SELECT string_agg(dag_id, ',' ORDER BY dag_id) FROM dag WHERE is_paused;")

    # 정한 시각이 지난 뒤에 도는 SQL은 아무것도 바꾸지 않는다.
    sql(pause(seconds=-1))
    assert paused().stdout.strip() == "operator,raced"
    # 시각 전에 시작했어도 바꾸는 사이에 지나면 되돌린다.
    blocker = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    blocker.stdin.write("BEGIN; LOCK TABLE dag; SELECT 'held'; SELECT pg_sleep(2.5); COMMIT;\n")
    blocker.stdin.close()
    assert blocker.stdout.readline().strip() == "held"
    late = sql(pause(seconds=2), check=False)
    blocker.wait(timeout=10)
    assert late.returncode != 0 and "pause expired" in late.stderr
    assert paused().stdout.strip() == "operator,raced"
    # scheduler가 행을 잡고 있어도 기다리거나 실패하지 않고 나머지를 처리한다.
    holder = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        holder.stdin.write(
            "BEGIN; SELECT 'held' FROM dag WHERE dag_id='locked' FOR NO KEY UPDATE;\n"
        )
        holder.stdin.flush()
        assert holder.stdout.readline().strip() == "held"
        sql(pause())
        assert paused().stdout.strip() == "done,operator"
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)
    sql(pause())
    assert paused().stdout.strip() == "done,locked,operator"
    # 끝나는 순간을 기다렸다가 멈춘다.
    finish = subprocess.Popen(args, stdin=subprocess.PIPE, text=True)
    finish.stdin.write("SELECT pg_sleep(1); UPDATE dag_run SET state='success';\n")
    finish.stdin.close()
    sql(pause())
    finish.wait(timeout=10)
    assert paused().stdout.strip() == "done,locked,operator,raced,running"


def test_postgres_gate_busy_null_and_deferred_are_fail_closed(metadata_pg):
    sql, _ = metadata_pg
    gate = (ROOT / "ops/airflow_runtime/close_admission.sql").read_text()
    for state in (
        "'running'",
        "'queued'",
        "'deferred'",
        "'up_for_retry'",
        "'up_for_reschedule'",
        "'unknown'",
        "NULL",
    ):
        sql(f"INSERT INTO task_instance VALUES (1,{state});")
        assert sql(gate, check=False).returncode != 0
        assert (
            sql(
                "SELECT count(*) FROM pg_trigger WHERE tgname='mate_deployment_admission';"
            ).stdout.strip()
            == "0"
        )
        sql("DELETE FROM task_instance;")
    sql(gate)
    assert sql("INSERT INTO dag_run VALUES (1,'queued');", check=False).returncode != 0
    assert sql("INSERT INTO task_instance VALUES (1,NULL);", check=False).returncode != 0
    sql("ALTER TABLE public.dag_run ENABLE TRIGGER mate_deployment_admission;")
    assert sql(deploy.GATE_SQL).stdout.strip() == "unknown"
    sql("ALTER TABLE public.dag_run ENABLE ALWAYS TRIGGER mate_deployment_admission;")
    assert sql(deploy.GATE_SQL).stdout.strip() == "2"
    sql((ROOT / "ops/airflow_runtime/open_admission.sql").read_text())
    sql("INSERT INTO dag_run VALUES (1,'queued');")


def test_postgres_gate_rechecks_transaction_race(metadata_pg):
    sql, args = metadata_pg
    racer = subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    racer.stdin.write(
        "BEGIN; INSERT INTO dag_run VALUES (1,'queued'); SELECT pg_sleep(1); COMMIT;\n"
    )
    racer.stdin.close()
    for _ in range(40):
        if (
            sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep';").stdout.strip()
            == "1"
        ):
            break
        time.sleep(0.025)
    else:
        pytest.fail("Synthetic concurrent transaction never acquired admission")
    result = sql((ROOT / "ops/airflow_runtime/close_admission.sql").read_text(), check=False)
    assert racer.wait(timeout=5) == 0
    assert result.returncode != 0
    assert sql("SELECT state FROM dag_run WHERE id=1;").stdout.strip() == "queued"
    assert (
        sql(
            "SELECT count(*) FROM pg_trigger WHERE tgname='mate_deployment_admission';"
        ).stdout.strip()
        == "0"
    )


@pytest.mark.parametrize("unpaused_due", [False, True])
def test_real_airflow_321_gate_migration_and_due_crash_regression(
    metadata_pg, unpaused_due, tmp_path
):
    sql, args = metadata_pg
    sql("DROP TABLE public.task_instance, public.dag_run;")
    sql(
        "CREATE ROLE mate_airflow LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD 'fixture'; "
        "ALTER SCHEMA public OWNER TO mate_airflow; "
        "GRANT CONNECT, TEMPORARY ON DATABASE mate_airflow TO mate_airflow;"
    )
    # Cached image, same namespace as network-none PostgreSQL: no external call possible.
    container = args[3]
    environment = {
        "AIRFLOW_HOME": "/tmp/airflow",
        "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN": "postgresql+psycopg2://mate_airflow:fixture@127.0.0.1/mate_airflow",
        "AIRFLOW__CORE__FERNET_KEY": secrets()["fernet_key"],
        "AIRFLOW__API_AUTH__JWT_SECRET": "j" * 32,
        "AIRFLOW__CORE__AUTH_MANAGER": "airflow.providers.fab.auth_manager.fab_auth_manager.FabAuthManager",
    }
    image = subprocess.check_output(
        ["docker", "image", "inspect", "mate-pipelines:mat242-runtime", "--format", "{{.Id}}"],
        text=True,
    ).strip()
    command = [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "container:" + container,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,nosuid,size=512m",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
    ]
    for key, value in environment.items():
        command.extend(["-e", key + "=" + value])
    command.append(image)
    subprocess.run([*command, "db", "migrate"], check=True, capture_output=True, timeout=120)
    gate = (ROOT / "ops/airflow_runtime/close_admission.sql").read_text()
    sql(gate)
    assert sql(deploy.BUSY_SQL).stdout.strip() == "0"
    assert sql(deploy.GATE_SQL).stdout.strip() == "2"
    subprocess.run([*command, "db", "migrate"], check=True, capture_output=True, timeout=120)
    subprocess.run(
        [*command, "db", "check-migrations", "--migration-wait-timeout", "5"],
        check=True,
        capture_output=True,
        timeout=30,
    )
    assert sql("SELECT count(*) FROM public.import_error;").stdout.strip() == "0"
    # Full packaged services, same network-none namespace, temporary files only.
    # Closed admission + default paused DAGs prevent collection even if a schedule changes.
    service_environment = environment | {
        "MATE_BACKEND_BASE_URL": "https://api.mate-bid.com",
        "MATE_BACKEND_INGESTION_TOKEN": "fixture-not-a-token",
        "NARA_SERVICE_KEY": "fixture-not-a-key",
        "AIRFLOW__API__SECRET_KEY": "s" * 32,
        "AIRFLOW__API_AUTH__JWT_EXPIRATION_TIME": "3600",
        "AIRFLOW__CORE__EXECUTION_API_SERVER_URL": "http://127.0.0.1:8080/execution/",
    }
    started = []
    try:
        subprocess.run(
            [*command, "pools", "set", "nara_api", "4", "fixture"],
            check=True,
            capture_output=True,
            timeout=30,
        )
        for role in ("api-server", "scheduler", "dag-processor"):
            name = container + "-" + role
            launch = [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "--pull",
                "never",
                "--network",
                "container:" + container,
                "--read-only",
                "--tmpfs",
                "/tmp:rw,nosuid,size=512m",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
            ]
            for key, value in service_environment.items():
                launch.extend(["-e", key + "=" + value])
            subprocess.run([*launch, image, role], check=True, capture_output=True, timeout=30)
            started.append(name)
        deadline = time.monotonic() + 150
        while True:
            result = subprocess.run(
                ["docker", "exec", "-i", started[0], "python", "-"],
                input=(ROOT / "ops/airflow_runtime/readiness.py").read_text(),
                text=True,
                capture_output=True,
                timeout=15,
            )
            if (
                result.returncode == 0
                and sql("SELECT count(*) FROM public.dag;").stdout.strip() == "10"
            ):
                break
            if time.monotonic() >= deadline:
                for name in started:
                    logs = subprocess.run(
                        ["docker", "logs", "--tail", "15", name], text=True, capture_output=True
                    )
                    print(name, logs.stdout, logs.stderr)
                pytest.fail("Isolated API/scheduler/processor did not become ready")
            time.sleep(2)
        assert sql("SELECT count(*) FROM public.dag WHERE NOT is_paused;").stdout.strip() == "0"
        assert sql("SELECT count(*) FROM public.dag_run;").stdout.strip() == "0"
        assert sql("SELECT count(*) FROM public.import_error;").stdout.strip() == "0"
        assert sql(deploy.GATE_SQL).stdout.strip() == "2"
        if unpaused_due:
            # Establish an originally unpaused scheduled DAG before installing
            # the gate, then let its next schedule become due under the full gate.
            # All services share network-none: this cannot reach external APIs.
            sql((ROOT / "ops/airflow_runtime/open_admission.sql").read_text())
            selected = sql(
                "SELECT dag_id FROM public.dag WHERE next_dagrun IS NOT NULL ORDER BY dag_id LIMIT 1;"
            ).stdout.strip()
            assert selected
            literal = selected.replace("'", "''")
            sql(
                "UPDATE public.dag SET is_paused=false, next_dagrun_create_after=now()+interval '5 seconds' WHERE dag_id='"
                + literal
                + "';"
            )
            sql(gate)
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                # Let repeated due scheduling attempts exercise the real
                # scheduler's transaction rollback and heartbeat behavior.
                time.sleep(2)
                assert sql(deploy.BUSY_SQL).stdout.strip() == "0"
            result = subprocess.run(
                ["docker", "exec", "-i", started[0], "python", "-"],
                input=(ROOT / "ops/airflow_runtime/readiness.py").read_text(),
                text=True,
                capture_output=True,
                timeout=15,
            )
            if result.returncode:
                diagnostic = subprocess.run(
                    [
                        "docker",
                        "exec",
                        started[0],
                        "python",
                        "-c",
                        "from urllib.request import urlopen; print(urlopen('http://127.0.0.1:8080/api/v2/monitor/health').read().decode())",
                    ],
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                print("isolated full-gate health:", diagnostic.stdout)
                for name in started:
                    status = subprocess.run(
                        ["docker", "inspect", "--format", "{{json .State}}", name],
                        text=True,
                        capture_output=True,
                        timeout=15,
                    )
                    state = json.loads(status.stdout) if status.returncode == 0 else {}
                    print(
                        "fixture process:",
                        name.rsplit("-", 1)[-1],
                        {
                            key: state.get(key)
                            for key in ("Status", "Running", "ExitCode", "OOMKilled")
                        },
                    )
                logs = subprocess.run(
                    ["docker", "logs", "--tail", "45", started[1]],
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                log = logs.stdout + logs.stderr
                print(
                    "isolated scheduler markers:",
                    {
                        marker: marker in log
                        for marker in (
                            "Airflow deployment admission is closed",
                            "PendingRollbackError",
                            "InternalError",
                            "ObjectNotInPrerequisiteState",
                            "TriggerException",
                        )
                    },
                )
            # Historical failure is an explicit negative regression. A scheduler
            # crash is never accepted as the coordinator's owned normal shutdown.
            assert result.returncode != 0
            state = json.loads(
                subprocess.check_output(
                    ["docker", "inspect", "--format", "{{json .State}}", started[1]],
                    text=True,
                )
            )
            assert state["Status"] == "exited" and not state["Running"]
            assert state["ExitCode"] == 1 and not state["OOMKilled"]
            assert "Airflow deployment admission is closed" in log
            assert "PendingRollbackError" in log
            from types import SimpleNamespace

            from ops import backend_maintenance as maintenance
            from ops import deploy as backend

            helper = SimpleNamespace(
                **{key: value for key, value in vars(backend).items() if not key.startswith("__")}
            )
            helper.DOCKER = [
                "docker",
                "--host",
                "unix://" + str(Path.home() / ".orbstack/run/docker.sock"),
            ]
            host = maintenance.Production(backend.Deployment("prod", tmp_path), helper)
            crashed = host.inspect(started[1])
            with pytest.raises(RuntimeError, match="Scheduler exited"):
                host.scheduler_execution(crashed, crashed["restart"], running=True)
            host.journal.value = {"schema": 1, "phase": "admission-closed"}
            with pytest.raises(RuntimeError, match="Owned scheduler shutdown receipt required"):
                host.stopped_scheduler()
            assert (
                sql(
                    "SELECT is_paused FROM public.dag WHERE dag_id='" + literal + "';"
                ).stdout.strip()
                == "f"
            )
    finally:
        for name in started:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)
    if not unpaused_due:
        sql((ROOT / "ops/airflow_runtime/open_admission.sql").read_text())


DRAIN_FIXTURE_DAG = """
import time
from datetime import datetime, timedelta

from airflow.sdk import dag, get_current_context, task


@dag(
    dag_id="mate_drain_fixture",
    schedule=None,
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_tasks=3,
)
def mate_drain_fixture():
    @task
    def items():
        return list(range(16))

    @task
    def work(item):
        time.sleep(3)
        return item

    @task
    def done(values):
        assert sorted(values) == list(range(16))

    # 운영 센서처럼 reschedule 방식으로 기다린다. 멈출 때 up_for_reschedule로 남는다.
    @task.sensor(mode="reschedule", poke_interval=5, timeout=600)
    def wait_for_minute():
        started = get_current_context()["dag_run"].start_date
        return (datetime.now(started.tzinfo) - started).total_seconds() > 60

    # 첫 시도만 실패하고 재시도를 기다린다. 멈출 때 up_for_retry로 남는다.
    @task(retries=1, retry_delay=timedelta(seconds=30))
    def flaky_once():
        if get_current_context()["ti"].try_number == 1:
            raise RuntimeError("fixture first attempt")

    done(work.expand(item=items()))
    wait_for_minute()
    flaky_once()


mate_drain_fixture()
"""


def test_real_airflow_321_frozen_run_survives_drained_restart_and_resumes(
    metadata_pg, tmp_path, monkeypatch
):
    """긴 DagRun 도중 pause→task drain→gate→서비스 교체→gate 해제→unpause 뒤 이어서 끝나는지 본다."""
    sql, args = metadata_pg
    sql("DROP TABLE public.task_instance, public.dag_run;")
    sql(
        "CREATE ROLE mate_airflow LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD 'fixture'; "
        "ALTER SCHEMA public OWNER TO mate_airflow; "
        "GRANT CONNECT, TEMPORARY ON DATABASE mate_airflow TO mate_airflow;"
    )
    dags = tmp_path / "dags"
    dags.mkdir()
    dags.chmod(0o755)
    (dags / "mate_drain_fixture.py").write_text(DRAIN_FIXTURE_DAG)
    (dags / "mate_drain_fixture.py").chmod(0o644)
    container = args[3]
    environment = {
        "AIRFLOW_HOME": "/tmp/airflow",
        "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN": "postgresql+psycopg2://mate_airflow:fixture@127.0.0.1/mate_airflow",
        "AIRFLOW__CORE__FERNET_KEY": secrets()["fernet_key"],
        "AIRFLOW__API_AUTH__JWT_SECRET": "j" * 32,
        "AIRFLOW__CORE__AUTH_MANAGER": "airflow.providers.fab.auth_manager.fab_auth_manager.FabAuthManager",
        "AIRFLOW__CORE__DAGS_FOLDER": "/opt/fixture-dags",
    }
    image = subprocess.check_output(
        ["docker", "image", "inspect", "mate-pipelines:mat242-runtime", "--format", "{{.Id}}"],
        text=True,
    ).strip()
    isolated = [
        "--pull",
        "never",
        "--network",
        "container:" + container,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,nosuid,size=512m",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "-v",
        str(dags) + ":/opt/fixture-dags:ro",
    ]
    command = ["docker", "run", "--rm", *isolated]
    for key, value in environment.items():
        command.extend(["-e", key + "=" + value])
    command.append(image)
    subprocess.run([*command, "db", "migrate"], check=True, capture_output=True, timeout=180)
    service_environment = environment | {
        "MATE_BACKEND_BASE_URL": "https://api.mate-bid.com",
        "MATE_BACKEND_INGESTION_TOKEN": "fixture-not-a-token",
        "NARA_SERVICE_KEY": "fixture-not-a-key",
        "AIRFLOW__API__SECRET_KEY": "s" * 32,
        "AIRFLOW__API_AUTH__JWT_EXPIRATION_TIME": "3600",
        "AIRFLOW__CORE__EXECUTION_API_SERVER_URL": "http://127.0.0.1:8080/execution/",
    }
    started = []

    def value(text):
        return sql(text).stdout.strip()

    def launch(generation):
        names = []
        for role in ("api-server", "scheduler", "dag-processor"):
            name = f"{container}-{generation}-{role}"
            run = ["docker", "run", "-d", "--name", name, *isolated]
            for key, item in service_environment.items():
                run.extend(["-e", key + "=" + item])
            subprocess.run([*run, image, role], check=True, capture_output=True, timeout=30)
            started.append(name)
            names.append(name)
        return names

    def ready(names, seconds=180):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            result = subprocess.run(
                ["docker", "exec", "-i", names[0], "python", "-"],
                input=(ROOT / "ops/airflow_runtime/readiness.py").read_text(),
                text=True,
                capture_output=True,
                timeout=15,
            )
            if (
                result.returncode == 0
                and value("SELECT count(*) FROM public.dag WHERE dag_id='mate_drain_fixture';")
                == "1"
            ):
                return
            time.sleep(2)
        for name in names:
            logs = subprocess.run(
                ["docker", "logs", "--tail", "20", name], text=True, capture_output=True
            )
            print(name, logs.stdout[-3000:], logs.stderr[-3000:])
        pytest.fail("Isolated Airflow services did not become ready")

    def wait_for(query, expected, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if value(query) == expected:
                return
            time.sleep(1)
        pytest.fail(f"Timed out waiting for {query!r} == {expected!r}: {value(query)!r}")

    def running(name):
        state = json.loads(
            subprocess.check_output(
                ["docker", "inspect", "--format", "{{json .State}}", name], text=True
            )
        )
        return state["Running"], state["ExitCode"]

    monkeypatch.setattr(deploy, "ROOT", ROOT / "ops")
    deployment = deploy.Deployment(IMAGE, {})
    deployment.sql = value
    work_done = (
        "SELECT count(*) FROM public.task_instance WHERE task_id='work' AND state='success';"
    )
    try:
        first = launch("g1")
        ready(first)
        deployment.set_paused(["mate_drain_fixture"], False)
        subprocess.run(
            ["docker", "exec", first[0], "airflow", "dags", "trigger", "mate_drain_fixture"],
            check=True,
            capture_output=True,
            timeout=120,
        )
        deadline = time.monotonic() + 180
        while int(value(work_done) or 0) < 3:
            if time.monotonic() >= deadline:
                pytest.fail("Fixture run never reached the middle of its mapped work")
            time.sleep(1)

        # 운영 배포와 같은 함수로 멈추고 drain한다. DagRun 종료를 기다리지 않는다.
        assert deployment.active_dags() == ["mate_drain_fixture"]
        deployment.set_paused(["mate_drain_fixture"], True)
        deployment.drain()
        assert deployment.gate()
        assert value("SELECT state FROM public.dag_run;") == "running"
        frozen = int(value(work_done))
        assert 3 <= frozen < 16
        resting = value(
            "SELECT string_agg(task_id || '=' || state, ',' ORDER BY task_id) FROM "
            "public.task_instance WHERE task_id IN ('wait_for_minute','flaky_once');"
        )
        # 센서 대기·재시도 대기로 멈춘 task도 서비스 교체를 거쳐 이어지는지 본다.
        assert resting == "flaky_once=up_for_retry,wait_for_minute=up_for_reschedule", resting
        assert value(deploy.BUSY_SQL) != "0"  # 예전 기준이었다면 영원히 배포할 수 없던 상태다.

        for name in first:
            subprocess.run(
                ["docker", "kill", "--signal=TERM", name], check=True, capture_output=True
            )
        for name in first:
            deadline = time.monotonic() + 90
            while running(name)[0]:
                if time.monotonic() >= deadline:
                    pytest.fail(f"{name} did not stop on TERM")
                time.sleep(1)

        # 새 세대가 닫힌 gate 아래에서 멈춘 run을 보고도 죽지 않아야 한다.
        second = launch("g2")
        ready(second)
        time.sleep(45)
        assert all(running(name) == (True, 0) for name in second)
        assert value("SELECT state FROM public.dag_run;") == "running"
        assert int(value(work_done)) == frozen
        assert deployment.gate()

        sql((ROOT / "ops/airflow_runtime/open_admission.sql").read_text())
        deployment.set_paused(["mate_drain_fixture"], False)
        wait_for("SELECT state FROM public.dag_run;", "success", 240)
        assert value(work_done) == "16"
        # 실행 중 task를 끊지 않았으므로 의도한 재시도 외에는 어떤 task도 다시 실행되지 않았다.
        assert (
            value("SELECT max(try_number) FROM public.task_instance WHERE task_id <> 'flaky_once';")
            == "1"
        )
        assert (
            value(
                "SELECT state || ':' || try_number FROM public.task_instance "
                "WHERE task_id='flaky_once';"
            )
            == "success:2"
        )
        assert (
            value("SELECT state FROM public.task_instance WHERE task_id='wait_for_minute';")
            == "success"
        )
    finally:
        for name in started:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)


def test_backend_gate_owns_exact_transaction_identity_and_preserves_foreign_reinstall(
    metadata_pg, monkeypatch
):
    from types import SimpleNamespace

    from ops import backend_maintenance as maintenance

    sql, args = metadata_pg
    gate = object.__new__(maintenance.PipelineGate)
    gate.root = ROOT
    gate.module = deploy
    gate.runtime = SimpleNamespace(sql=lambda text: sql(text).stdout.strip())
    gate.guarded = {"phase": "backend-maintenance", "backend_operation": "fixture"}
    gate.record = lambda: gate.guarded
    original_run = subprocess.run

    def execute(command, **kwargs):
        # This is the one production Docker exec seam. All SQL goes to the
        # UUID network-none fixture, never a production container or endpoint.
        assert command[: len(deploy.DOCKER)] == deploy.DOCKER
        assert command[len(deploy.DOCKER) : len(deploy.DOCKER) + 3] == [
            "exec",
            "-i",
            "mate-pipelines-metadata",
        ]
        return original_run(args, **kwargs)

    original = gate.identity()
    assert original == {"triggers": [], "function": None}
    with monkeypatch.context() as patch:
        patch.setattr(maintenance.subprocess, "run", execute)
        # Avoid re-entering the patched process function from read-only queries.
        gate.runtime.sql = lambda text: original_run(
            args, input=text, capture_output=True, text=True, check=True, timeout=15
        ).stdout.strip()
        owned, changed = gate.close(original)
        assert changed and maintenance.validate_gate(owned) == owned
        assert gate.close(owned) == (owned, False)
    gate.runtime.sql = lambda text: sql(text).stdout.strip()
    sql((ROOT / "ops/airflow_runtime/close_admission.sql").read_text())
    assert gate.identity() != owned
    with pytest.raises(RuntimeError, match="ownership lost"):
        gate.open_owned(owned)
    replacement = gate.identity()
    gate.open_owned(replacement)
    assert gate.identity() == replacement | {"triggers": []}


@pytest.mark.parametrize("retained_function", [False, True])
def test_backend_gate_foreign_close_between_precheck_and_lock_is_preserved(
    metadata_pg, monkeypatch, retained_function
):
    """Two real PG sessions, deterministically ordered across the precheck gap."""
    from types import SimpleNamespace

    from ops import backend_maintenance as maintenance

    _, args = metadata_pg
    run = subprocess.run

    def sql(statement, check=True):
        return run(args, input=statement, capture_output=True, text=True, check=check, timeout=15)

    close_sql = (ROOT / "ops/airflow_runtime/close_admission.sql").read_text()
    if retained_function:
        sql(close_sql)
        sql((ROOT / "ops/airflow_runtime/open_admission.sql").read_text())
    gate = object.__new__(maintenance.PipelineGate)
    gate.root, gate.module = ROOT, deploy
    gate.runtime = SimpleNamespace(sql=lambda statement: sql(statement).stdout.strip())
    gate.guarded = {"phase": "backend-maintenance", "backend_operation": "fixture"}
    gate.record = lambda: gate.guarded
    original = gate.identity()
    assert not original["triggers"]
    assert (original["function"] is not None) == retained_function
    foreign = None
    submissions = []

    def execute(command, **kwargs):
        nonlocal foreign
        assert command[: len(deploy.DOCKER)] == deploy.DOCKER
        assert command[len(deploy.DOCKER) : len(deploy.DOCKER) + 3] == [
            "exec",
            "-i",
            "mate-pipelines-metadata",
        ]
        submissions.append(kwargs["input"])
        # close() has already compared original outside its transaction. A
        # separate session closes and commits before the coordinator can lock.
        sql(close_sql)
        foreign = gate.identity()
        assert foreign["triggers"] and foreign != original
        return run(args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(maintenance.subprocess, "run", execute)
        with pytest.raises(RuntimeError, match="Admission close outcome unknown"):
            gate.close(original)
    assert len(submissions) == 1
    assert gate.identity() == foreign
    assert sql("INSERT INTO public.dag_run VALUES (1,'queued');", check=False).returncode != 0
    assert (
        sql("INSERT INTO public.task_instance VALUES (1,'running');", check=False).returncode != 0
    )
    assert gate.record() == {"phase": "backend-maintenance", "backend_operation": "fixture"}


def test_backend_gate_busy_race_is_proven_rollback_only(metadata_pg, monkeypatch):
    from types import SimpleNamespace

    from ops import backend_maintenance as maintenance

    sql, args = metadata_pg
    gate = object.__new__(maintenance.PipelineGate)
    gate.root, gate.module = ROOT, deploy
    gate.runtime = SimpleNamespace(sql=lambda text: sql(text).stdout.strip())
    gate.guarded = {"phase": "backend-maintenance"}
    gate.record = lambda: gate.guarded
    original = gate.identity()
    sql("INSERT INTO dag_run VALUES (1,'queued');")
    run = subprocess.run

    def execute(command, **kwargs):
        assert "mate-pipelines-metadata" in command
        return run(args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(maintenance.subprocess, "run", execute)
        gate.runtime.sql = lambda text: run(
            args, input=text, capture_output=True, text=True, check=True, timeout=15
        ).stdout.strip()
        assert gate.close(original) == (None, False)
        assert gate.identity() == original


SHIPPING_PIPELINES = "ghcr.io/mate-pjt/mate-pipelines@sha256:37d03f717abc2049580f34ea99600a11d2f3e1bfd56a9c622c454b81c88b1329"


@pytest.fixture
def shipping_airflow(metadata_pg, tmp_path):
    """Shipping amd64 runtime, real init/spawn/tmpfs; only DAG/workload inputs are synthetic."""
    from types import SimpleNamespace

    from ops import backend_maintenance as maintenance
    from ops import deploy as backend

    sql, psql = metadata_pg
    namespace = psql[3]
    image_info = json.loads(
        subprocess.check_output(["docker", "image", "inspect", SHIPPING_PIPELINES], text=True)
    )[0]
    assert (image_info["Os"], image_info["Architecture"]) == ("linux", "amd64")
    assert image_info["Config"]["Entrypoint"] == [
        "/usr/bin/dumb-init",
        "--",
        "python",
        "/opt/mate/ops/runtime/entrypoint.py",
    ]
    environment = {
        "AIRFLOW_HOME": "/opt/airflow",
        "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN": "postgresql+psycopg2://mate_airflow:fixture@127.0.0.1/mate_airflow",
        "AIRFLOW__CORE__FERNET_KEY": secrets()["fernet_key"],
        "AIRFLOW__API_AUTH__JWT_SECRET": "j" * 32,
        "AIRFLOW__API__SECRET_KEY": "s" * 32,
        "AIRFLOW__CORE__AUTH_MANAGER": "airflow.providers.fab.auth_manager.fab_auth_manager.FabAuthManager",
        "AIRFLOW__CORE__SIMPLE_AUTH_MANAGER_ALL_ADMINS": "false",
        "AIRFLOW__CORE__EXECUTOR": "LocalExecutor",
        # Limit only local fixture fan-out: shipping init/spawn/runtime code is unchanged.
        # The 32-worker default saturated this 8 GiB arm64 host under amd64 emulation.
        "AIRFLOW__CORE__PARALLELISM": "2",
        "AIRFLOW__CORE__LOAD_EXAMPLES": "false",
        "AIRFLOW__CORE__DAGS_ARE_PAUSED_AT_CREATION": "true",
        "AIRFLOW__CORE__EXECUTION_API_SERVER_URL": "http://127.0.0.1:8080/execution/",
        "AIRFLOW__API_AUTH__JWT_EXPIRATION_TIME": "3600",
        "MATE_BACKEND_BASE_URL": "http://127.0.0.1:18250",
        "MATE_BACKEND_INGESTION_TOKEN": "fixture-not-a-token",
        "NARA_SERVICE_KEY": "fixture-not-a-key",
    }
    logs = tmp_path / "logs"
    logs.mkdir(mode=0o777)
    logs.chmod(0o777)
    sql(
        "DROP TABLE public.task_instance, public.dag_run; CREATE ROLE mate_airflow LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD 'fixture'; ALTER SCHEMA public OWNER TO mate_airflow; GRANT CONNECT,TEMPORARY ON DATABASE mate_airflow TO mate_airflow;"
    )
    extract = namespace + "-extract"
    dags = tmp_path / "dags"
    dags.mkdir()
    subprocess.run(
        ["docker", "create", "--name", extract, "--pull", "never", SHIPPING_PIPELINES],
        check=True,
        capture_output=True,
    )
    try:
        subprocess.run(
            ["docker", "cp", extract + ":/opt/mate/dags/.", str(dags)],
            check=True,
            capture_output=True,
        )
    finally:
        subprocess.run(["docker", "rm", extract], check=True, capture_output=True)
    dags.chmod(0o755)
    (dags / "mat269_fixture.py").write_text("""from airflow.sdk import DAG, task
import pendulum
with DAG(dag_id="mat269_fixture", start_date=pendulum.datetime(2026,1,1,tz="UTC"), schedule="* * * * *", catchup=False, is_paused_upon_creation=True):
    @task
    def observe():
        import time
        from urllib.request import urlopen
        time.sleep(2)
        value=urlopen("http://127.0.0.1:18250/",timeout=5).read().decode()
        with open("/opt/airflow/logs/mat269-observed", "a") as output:
            output.write(value+"\\n")
    observe()
""")
    common = [
        "docker",
        "run",
        "--pull",
        "never",
        "--network",
        "container:" + namespace,
        "--user",
        "50000:0",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--tmpfs",
        "/tmp:rw,nosuid,size=512m,mode=1777",
        "--tmpfs",
        "/opt/airflow:rw,nosuid,size=64m,uid=50000,gid=0",
        "--mount",
        f"type=bind,src={logs},dst=/opt/airflow/logs",
        "--mount",
        f"type=bind,src={dags},dst=/opt/mate/dags,readonly",
    ]
    for key, value in environment.items():
        common.extend(["-e", key + "=" + value])
    started = {}

    def run(*args, **kwargs):
        return subprocess.run(
            ["docker", *args], check=True, capture_output=True, text=True, timeout=30, **kwargs
        ).stdout

    def wait(predicate, seconds=120):
        deadline = time.monotonic() + seconds
        while not predicate():
            if time.monotonic() > deadline:
                pytest.fail("Shipping fixture condition timed out")
            time.sleep(1)

    root = tmp_path / "host"
    (root / "state").mkdir(parents=True)
    scripts = root / "ops/airflow_runtime"
    scripts.mkdir(parents=True)
    for name in ("readiness.py", "close_admission.sql", "open_admission.sql"):
        (scripts / name).write_bytes((ROOT / "ops/airflow_runtime" / name).read_bytes())
    helpers = SimpleNamespace(
        **{key: value for key, value in vars(backend).items() if not key.startswith("__")}
    )
    helpers.DOCKER = [
        "docker",
        "--host",
        "unix://" + str(Path.home() / ".orbstack/run/docker.sock"),
    ]
    helpers.root_path = lambda *a, **k: None
    host = maintenance.Production(backend.Deployment("prod", root), helpers)
    gate = object.__new__(maintenance.PipelineGate)
    gate.root, gate.helper, gate.journal = root, helpers, host.journal
    gate.original = {"phase": "ready", "image": SHIPPING_PIPELINES, "admission_closed": False}
    gate.guarded = {"phase": "backend-maintenance", "backend_operation": "fixture"}
    gate.record = lambda: gate.guarded
    gate.runtime = SimpleNamespace(sql=lambda text: sql(text).stdout.strip())
    gate.module = SimpleNamespace(BUSY_SQL=deploy.BUSY_SQL, DOCKER=["docker"])
    gate.timeout = host.timeout

    def inventory(g, expected=None):
        result = {
            key: host.inspect(identifier)
            for key, identifier in started.items()
            if key in {"api", "scheduler", "processor"}
        }
        for key in ("api", "processor"):
            assert result[key]["running"] and not result[key]["restarting"]
        if expected:
            assert {key: value["id"] for key, value in result.items()} == expected
        assert sql("SELECT 1;").stdout.strip() == "1"
        return result

    host.pipeline_inventory = inventory
    # Fixed SQL is still the production SQL; only its exact container destination is replaced.
    command = host.command

    def fixture_command(*args, **kwargs):
        args = list(args)
        if args[:3] == ["exec", "-i", "mate-pipelines-metadata"]:
            args[2] = namespace
        return command(*args, **kwargs)

    host.command = fixture_command
    gate.command = host.command
    try:
        subprocess.run(
            [*common, "--rm", SHIPPING_PIPELINES, "db", "migrate"],
            check=True,
            capture_output=True,
            timeout=120,
        )
        subprocess.run(
            [*common, "--rm", SHIPPING_PIPELINES, "pools", "set", "nara_api", "4", "fixture"],
            check=True,
            capture_output=True,
            timeout=30,
        )
        (logs / "writer").write_text("old")
        backend_script = "from http.server import BaseHTTPRequestHandler,HTTPServer\nfrom pathlib import Path\nclass H(BaseHTTPRequestHandler):\n def do_GET(self):\n  body=Path('/logs/writer').read_bytes();self.send_response(200);self.end_headers();self.wfile.write(body)\n def log_message(self,*args):pass\nHTTPServer(('127.0.0.1',18250),H).serve_forever()"
        started["fixture-backend"] = run(
            "run",
            "-d",
            "--name",
            namespace + "-backend",
            "--pull",
            "never",
            "--network",
            "container:" + namespace,
            "--mount",
            f"type=bind,src={logs},dst=/logs,readonly",
            "python:3.14-alpine",
            "python",
            "-c",
            backend_script,
        ).strip()
        for key, role in (
            ("api", "api-server"),
            ("scheduler", "scheduler"),
            ("processor", "dag-processor"),
        ):
            extra = (
                ["-e", "MATE_AIRFLOW_LOCAL_EXECUTOR_START_METHOD=spawn"]
                if key == "scheduler"
                else []
            )
            started[key] = subprocess.check_output(
                [
                    *common,
                    "-d",
                    "--name",
                    namespace + "-" + key,
                    "--restart",
                    "unless-stopped",
                    *extra,
                    SHIPPING_PIPELINES,
                    role,
                ],
                text=True,
            ).strip()
        ids = {key: value for key, value in started.items() if key != "fixture-backend"}

        def ready():
            try:
                host.pipeline_ready(gate, ids)
                return sql("SELECT count(*) FROM public.dag;").stdout.strip() == "11"
            except RuntimeError:
                return False

        wait(ready, 180)
        yield SimpleNamespace(
            host=host,
            gate=gate,
            sql=sql,
            ids=ids,
            wait=wait,
            logs=logs,
            run=run,
            image_info=image_info,
            environment=environment,
            root=root,
        )
    finally:
        for identifier in started.values():
            subprocess.run(["docker", "rm", "-f", identifier], capture_output=True, timeout=30)


def test_shipping_scheduler_owned_stop_start_after_real_spawn_task(shipping_airflow):
    from ops import backend_maintenance as maintenance

    f = shipping_airflow
    p, gate = f.host, f.gate
    f.sql(
        "UPDATE public.dag SET is_paused=false, next_dagrun_create_after=now() WHERE dag_id='mat269_fixture';"
    )
    f.wait(
        lambda: (
            int(
                f.sql(
                    "SELECT count(*) FROM public.dag_run WHERE dag_id='mat269_fixture' AND state='success';"
                ).stdout.strip()
            )
            >= 1
        ),
        180,
    )
    assert set((f.logs / "mat269-observed").read_text().splitlines()) == {"old"}
    f.wait(lambda: not gate.busy())
    # Keep a future schedule unpaused. It becomes due while the exact scheduler is stopped.
    f.sql(
        "UPDATE public.dag SET next_dagrun_create_after=now()+interval '120 seconds' WHERE dag_id='mat269_fixture';"
    )
    pauses = gate.pauses()
    original = p.scheduler_snapshot(f.ids["scheduler"])
    p.journal.write("preflight-intent", scheduler_before=original, owned_pauses=[])
    # Execute the same close SQL in this UUID fixture, then capture the same catalog identity.
    f.sql((ROOT / "ops/airflow_runtime/close_admission.sql").read_text())
    owned = gate.identity()
    p.stop_scheduler(gate, original, owned)
    p.pipeline_quiescent(gate, f.ids, owned)
    assert p.inspect(original["id"])["exit_code"] == 0
    marker = (f.logs / "mat269-observed").read_text()
    f.sql("UPDATE public.dag SET next_dagrun_create_after=now() WHERE dag_id='mat269_fixture';")
    time.sleep(5)
    assert not gate.busy() and (f.logs / "mat269-observed").read_text() == marker
    assert gate.pauses() == pauses
    (f.logs / "writer").write_text("new")
    p.journal.write("restoring-admission")
    gate.open_owned(owned)
    restored = owned | {"triggers": []}
    p.restart_scheduler(gate, f.ids, restored, original)
    with p.stage(120):
        p.restore_scheduler_policy(gate, f.ids, original)
    p.pipeline_ready(gate, f.ids)
    final = p.inspect(original["id"])
    assert final["id"] == original["id"] and final["image_id"] == original["image_id"]
    assert final["started_at"] != original["started_at"]
    assert final["restart"] == original["restart"]
    assert (
        p.journal.read()["scheduler_heartbeat_ready"]["heartbeat"]
        > p.journal.read()["scheduler_heartbeat_first"]["heartbeat"]
    )
    assert p.journal.read()["scheduler_heartbeat_first"]["heartbeat"] > maintenance.instant(
        final["started_at"]
    )
    old_lines = len(marker.splitlines())
    f.wait(lambda: len((f.logs / "mat269-observed").read_text().splitlines()) > old_lines, 90)
    assert set((f.logs / "mat269-observed").read_text().splitlines()[old_lines:]) == {"new"}
    assert gate.pauses() == pauses


def test_shipping_scheduler_historical_restart_count_resets_and_new_restart_is_rejected(
    shipping_airflow,
):
    """Real daemon restart history; TERM is sent inside this UUID fixture only."""
    from ops import backend_maintenance as maintenance

    f = shipping_airflow
    p, gate = f.host, f.gate
    identifier = f.ids["scheduler"]
    initial = p.scheduler_snapshot(identifier)
    pauses = gate.pauses()
    assert pauses and all(pauses.values()) and not gate.busy()

    def self_term():
        # Unlike Docker kill/stop, a process-originated TERM does not mark the
        # container manually stopped. unless-stopped can record a real restart.
        subprocess.run(
            [
                "docker",
                "exec",
                identifier,
                "python",
                "-c",
                "import os,signal;os.kill(1,signal.SIGTERM)",
            ],
            capture_output=True,
            timeout=30,
        )

    self_term()

    def recovered():
        try:
            execution = p.scheduler_snapshot(identifier)
            if execution["restart_count"] <= initial["restart_count"]:
                return False
            heartbeat = p.scheduler_heartbeat(gate, execution)
            if heartbeat is None or heartbeat["heartbeat"] <= maintenance.instant(
                execution["started_at"]
            ):
                return False
            p.pipeline_ready(gate, f.ids)
            return True
        except RuntimeError:
            return False

    f.wait(recovered, 180)
    original = p.scheduler_snapshot(identifier)
    assert original["restart_count"] > 0 and original["id"] == initial["id"]
    assert original["started_at"] != initial["started_at"] and not gate.busy()
    p.journal.write("preflight-intent", scheduler_before=original, owned_pauses=[])
    f.sql((ROOT / "ops/airflow_runtime/close_admission.sql").read_text())
    owned = gate.identity()
    p.stop_scheduler(gate, original, owned)
    p.pipeline_quiescent(gate, f.ids, owned)
    stopped = p.journal.read()["scheduler_stopped_owned"]
    assert stopped["restart_count"] == original["restart_count"] and stopped["exit_code"] == 0
    p.journal.write("restoring-admission")
    gate.open_owned(owned)
    p.restart_scheduler(gate, f.ids, owned | {"triggers": []}, original)
    with p.stage(120):
        p.restore_scheduler_policy(gate, f.ids, original)
    restarted = p.inspect(identifier)
    assert restarted["id"] == original["id"] and restarted["image_id"] == original["image_id"]
    assert restarted["restart_count"] == 0 and restarted["started_at"] != original["started_at"]
    assert restarted["restart"] == original["restart"]
    assert gate.pauses() == pauses and not gate.identity()["triggers"]

    # A new spontaneous restart after the owned start must not be mistaken for
    # the permitted historical-count reset, even if the same ID becomes healthy.
    self_term()
    f.wait(lambda: p.inspect(identifier)["restart_count"] > 0, 90)
    with pytest.raises(RuntimeError, match="Scheduler execution"):
        p.scheduler_execution(restarted, original["restart"], running=True)
    print(
        "Independent scheduler restart history:",
        {
            "historical": original["restart_count"],
            "owned_stop": stopped["restart_count"],
            "owned_start": restarted["restart_count"],
            "later_restart": p.inspect(identifier)["restart_count"],
        },
    )


def test_shipping_scheduler_restores_original_closed_all_paused(shipping_airflow):
    f = shipping_airflow
    p, gate = f.host, f.gate
    pauses = gate.pauses()
    assert pauses and all(pauses.values())
    f.sql((ROOT / "ops/airflow_runtime/close_admission.sql").read_text())
    owned = gate.identity()
    original = p.scheduler_snapshot(f.ids["scheduler"])
    config = json.loads(f.run("inspect", original["id"]))[0]
    assert config["HostConfig"]["ReadonlyRootfs"] is True
    assert config["Config"]["User"] == "50000:0"
    assert set(config["HostConfig"]["Tmpfs"]) == {"/tmp", "/opt/airflow"}
    f.run(
        "exec",
        original["id"],
        "python",
        "-c",
        "from pathlib import Path;Path('/tmp/mat269-sentinel').touch();Path('/opt/airflow/mat269-sentinel').touch()",
    )
    p.journal.write("preflight-intent", scheduler_before=original, owned_pauses=[])
    p.stop_scheduler(gate, original, owned)
    p.pipeline_quiescent(gate, f.ids, owned)
    with pytest.raises(subprocess.CalledProcessError):
        f.run("top", original["id"])
    p.restart_scheduler(gate, f.ids, owned, original)
    with p.stage(120):
        p.restore_scheduler_policy(gate, f.ids, original)
    assert gate.identity() == owned and gate.pauses() == pauses
    assert not gate.busy()
    assert p.inspect(original["id"])["restart"] == original["restart"]
    f.run(
        "exec",
        original["id"],
        "python",
        "-c",
        "from pathlib import Path;assert not Path('/tmp/mat269-sentinel').exists();assert not Path('/opt/airflow/mat269-sentinel').exists()",
    )


def test_shipping_due_gate_crash_cannot_be_adopted_as_owned_shutdown(shipping_airflow):
    f = shipping_airflow
    p, gate = f.host, f.gate
    original = p.scheduler_snapshot(f.ids["scheduler"])
    p.journal.write("preflight-intent", scheduler_before=original, owned_pauses=[])
    f.sql(
        "UPDATE public.dag SET is_paused=false, next_dagrun_create_after=now()+interval '5 seconds' "
        "WHERE dag_id='mat269_fixture';"
    )
    f.sql((ROOT / "ops/airflow_runtime/close_admission.sql").read_text())
    owned = gate.identity()

    def changed():
        value = p.inspect(original["id"])
        return (
            not value["running"]
            or value["restarting"]
            or value["restart_count"] != original["restart_count"]
        )

    f.wait(changed, 60)
    failed = p.inspect(original["id"])
    logs = subprocess.run(
        ["docker", "logs", original["id"]], capture_output=True, text=True, check=True, timeout=30
    )
    log = logs.stdout + logs.stderr
    assert "Airflow deployment admission is closed" in log
    assert "PendingRollbackError" in log
    assert not failed["oom"]
    assert failed["exit_code"] == 1 or failed["restart_count"] > original["restart_count"]
    assert not gate.busy() and gate.pauses()["mat269_fixture"] is False
    calls = []
    command = p.command

    def observed(*args, **kwargs):
        calls.append(args[0])
        return command(*args, **kwargs)

    p.command = observed
    with pytest.raises(RuntimeError, match="Scheduler"):
        p.stop_scheduler(gate, original, owned)
    assert not ({"update", "kill", "start"} & set(calls))
    assert "scheduler_stopped_owned" not in p.journal.read()
    print(
        "Shipping due/full-gate rejection:",
        {
            "exit": failed["exit_code"],
            "restart_count": failed["restart_count"],
            "oom": failed["oom"],
        },
    )
