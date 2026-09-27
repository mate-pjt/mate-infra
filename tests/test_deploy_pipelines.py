"""고정 배포 경계와 일회성 PostgreSQL admission gate를 검증한다."""

import base64
import json
import os
import subprocess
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
    assert calls == [deploy.BUSY_SQL]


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


class SyntheticDeployment(deploy.Deployment):
    """실제 외부 명령 없이 배포 순서/영속 실패 경계를 검사하는 상태 모델."""

    def __init__(self, image=IMAGE, environment=None):
        super().__init__(image, environment or {})
        self.events = []
        self.closed = False
        self.current_image = deploy.REPOSITORY + "@sha256:" + "b" * 64
        self.busy = False
        self.fail_at = None

    def containers(self):
        result = {
            s: {"Id": s, "Config": {"Image": self.current_image}, "State": {"Running": True}}
            for s in deploy.SERVICES
        }
        result["metadata"] = {
            "Config": {"Image": deploy.METADATA_IMAGE},
            "State": {"Running": True, "Health": {"Status": "healthy"}},
        }
        return result

    def docker(self, *args, **kwargs):
        self.events.append(args)
        if args[:2] == ("image", "inspect"):
            return b'[{"Architecture":"amd64","Os":"linux"}]'
        if args[0] == "run":
            return b"3.2.1\n"
        return b""

    def sql(self, value):
        if value == deploy.GATE_SQL:
            return "2" if self.closed else "0"
        if value == deploy.BUSY_SQL:
            return "1" if self.busy else "0"
        if "to_regclass" in value:
            return "t"
        if "CREATE TRIGGER" in value:
            self.events.append(("close",))
            self.closed = True
        elif "DROP TRIGGER" in value:
            self.events.append(("open",))
            self.closed = False
        return "0"

    def stop_idle(self, containers):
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
        if args[0] == "up":
            self.current_image = self.image

    def readiness(self):
        self.events.append(("ready",))
        return True


@pytest.fixture
def synthetic_deployment(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "ROOT", ROOT / "ops")
    monkeypatch.setattr(deploy, "STATE", tmp_path)
    monkeypatch.setattr(deploy, "root_path", lambda *a, **k: None)
    deployment = SyntheticDeployment()
    deploy.atomic(
        tmp_path / "deployment.json",
        {"phase": "ready", "image": deployment.current_image, "admission_closed": False},
    )
    return deployment, tmp_path


def test_success_orders_idle_backup_migrate_health_and_restore_gate(synthetic_deployment):
    deployment, directory = synthetic_deployment
    deployment.run(secrets())
    events = deployment.events
    migration = next(
        i
        for i, event in enumerate(events)
        if event[:6] == ("run", "--rm", "--no-deps", "admin", "db", "migrate")
    )
    assert (
        events.index(("close",)) < events.index(("stop",)) < events.index(("backup",)) < migration
    )
    assert migration < events.index(("ready",)) < events.index(("open",))
    assert not deployment.closed
    assert json.loads((directory / "deployment.json").read_text())["phase"] == "ready"
    assert not any(event[0] == "up" and "metadata" in event for event in events)


def test_busy_deploy_does_not_stop_pause_migrate_or_change_state(synthetic_deployment):
    deployment, directory = synthetic_deployment
    before = (directory / "deployment.json").read_bytes()
    deployment.busy = True
    with pytest.raises(RuntimeError, match="deferred"):
        deployment.run(secrets())
    assert before == (directory / "deployment.json").read_bytes()
    assert not deployment.closed
    assert ("stop",) not in deployment.events and ("backup",) not in deployment.events


def test_migration_failure_preserves_closed_gate_and_never_blind_rolls_back(synthetic_deployment):
    deployment, directory = synthetic_deployment
    deployment.fail_at = "migrate"
    with pytest.raises(RuntimeError, match="incomplete"):
        deployment.run(secrets())
    assert deployment.closed
    assert ("open",) not in deployment.events
    assert not any(event[0] in {"up", "start"} for event in deployment.events)
    assert json.loads((directory / "deployment.json").read_text())["phase"] == "migration-started"


def test_backup_failure_restores_old_gate_only_after_verified_old_health(
    synthetic_deployment, monkeypatch
):
    deployment, directory = synthetic_deployment
    deployment.fail_at = "backup"

    def old_runtime(image, environment):
        assert image == deployment.current_image
        return deployment

    monkeypatch.setattr(deploy, "Deployment", old_runtime)
    with pytest.raises(RuntimeError, match="previous runtime restored"):
        deployment.run(secrets())
    assert deployment.events.index(("ready",)) < deployment.events.index(("open",))
    assert not deployment.closed
    assert (
        json.loads((directory / "deployment.json").read_text())["image"] == deployment.current_image
    )


def test_existing_closed_admission_is_not_implicitly_activated(synthetic_deployment):
    deployment, directory = synthetic_deployment
    deployment.closed = True
    deployment.run(secrets())
    assert deployment.closed
    assert ("open",) not in deployment.events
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
    assert deployment.events[-1] == ("open",)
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


def test_postgres_gate_busy_null_and_deferred_are_fail_closed(metadata_pg):
    sql, _ = metadata_pg
    gate = (ROOT / "ops/airflow_runtime/close_admission.sql").read_text()
    for state in ("'running'", "'queued'", "'deferred'", "'up_for_reschedule'", "NULL"):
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


def test_gate_accepts_real_airflow_321_metadata_and_idempotent_migration(metadata_pg):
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
                "--rm",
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
    finally:
        for name in started:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)
    sql((ROOT / "ops/airflow_runtime/open_admission.sql").read_text())
