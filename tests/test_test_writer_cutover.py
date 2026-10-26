"""Test-only writer barrier; synthetic data, never the shared database."""

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import backend_test_cutover as m
from ops import deploy

# V16 required checks + V127 final payload_type/partial_counts; unrelated columns are synthetic.
FIXTURE_DDL = """CREATE TABLE public.nara_source_payload_processing_jobs (id bigint PRIMARY KEY, payload_type varchar(50) NOT NULL, status varchar(30) NOT NULL,
processing_token uuid, processing_started_at timestamptz, next_retry_at timestamptz,
item_count integer NOT NULL DEFAULT 0, succeeded_item_count integer NOT NULL DEFAULT 0,
failed_item_count integer NOT NULL DEFAULT 0, excluded_item_count integer NOT NULL DEFAULT 0,
deleted_at timestamptz, parser_version text, payload_json text,
CONSTRAINT chk_nara_source_payload_jobs_status CHECK (status IN ('RECEIVED', 'PROCESSING', 'RETRY_WAIT', 'PROCESSED', 'PARTIALLY_PROCESSED', 'FAILED')),
CONSTRAINT chk_nara_source_payload_jobs_payload_type CHECK (payload_type IN (
        'PARTICIPATION_REGION','BID_NOTICE_LIST','LICENSE_LIMIT','BASE_AMOUNT','PURCHASE_ITEM','BID_RESULT','INDUSTRY_MASTER'
    )),
CONSTRAINT chk_nara_source_payload_jobs_processing_owner CHECK (
            (status = 'PROCESSING' AND processing_token IS NOT NULL AND processing_started_at IS NOT NULL)
            OR
            (status <> 'PROCESSING' AND processing_token IS NULL AND processing_started_at IS NULL)
        ),
CONSTRAINT chk_nara_source_payload_jobs_retry_time CHECK (
            (status = 'RETRY_WAIT' AND next_retry_at IS NOT NULL)
            OR
            (status <> 'RETRY_WAIT' AND next_retry_at IS NULL)
        ),
CONSTRAINT chk_nara_source_payload_jobs_terminal_counts CHECK (
            status NOT IN ('PROCESSED', 'PARTIALLY_PROCESSED')
            OR item_count = succeeded_item_count + failed_item_count + excluded_item_count
        ),
CONSTRAINT chk_nara_source_payload_jobs_processed_counts CHECK (status <> 'PROCESSED' OR failed_item_count = 0),
CONSTRAINT chk_nara_source_payload_jobs_failed_counts CHECK (status <> 'FAILED' OR succeeded_item_count = 0),
CONSTRAINT chk_nara_source_payload_jobs_partial_counts CHECK (
        status <> 'PARTIALLY_PROCESSED'
        OR (payload_type IN ('PURCHASE_ITEM','INDUSTRY_MASTER') AND failed_item_count > 0)
        OR (payload_type NOT IN ('PURCHASE_ITEM','INDUSTRY_MASTER') AND succeeded_item_count > 0 AND failed_item_count > 0)
    ),
CONSTRAINT chk_nara_source_payload_jobs_item_count_non_negative CHECK (item_count >= 0),
CONSTRAINT chk_nara_source_payload_jobs_succeeded_count_non_negative CHECK (succeeded_item_count >= 0),
CONSTRAINT chk_nara_source_payload_jobs_failed_count_non_negative CHECK (failed_item_count >= 0),
CONSTRAINT chk_nara_source_payload_jobs_excluded_count_non_negative CHECK (excluded_item_count >= 0));"""

IMAGE = deploy.REPOSITORY + "@sha256:" + "a" * 64
OLD_IMAGE = deploy.REPOSITORY + "@sha256:" + "b" * 64
IMAGE_ID = "sha256:" + "c" * 64
OLD_ID = "sha256:" + "d" * 64
SAFE = dict(
    schema=1,
    identity_valid=True,
    catalog_valid=True,
    unknown_count=0,
    pending_count=0,
    other_app_sessions=0,
    prepared_transactions=0,
)


def identity(slot="blue"):
    return dict(
        id=("e" if slot == "blue" else "f") * 64,
        name="/mate-test-" + slot,
        image_id=OLD_ID if slot == "blue" else IMAGE_ID,
        image=OLD_IMAGE if slot == "blue" else IMAGE,
        started="2026-10-26T00:00:00Z",
        pid=100 if slot == "blue" else 200,
        restarts=0,
        policy={"Name": "unless-stopped", "MaximumRetryCount": 0},
        running=True,
        restarting=False,
        paused=False,
        status="running",
        exit=0,
        oom=False,
        error="",
        project="mate-test-" + slot,
        service="backend",
        environment=["MATE_ENVIRONMENT=test", None],
    )


@pytest.fixture
def harness(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / "proxy/maps").mkdir(parents=True)
    (tmp_path / "proxy/maps/routes.map").write_text("prod prod_blue\ntest test_blue\n")
    monkeypatch.setattr(deploy, "root_path", lambda *a, **kw: None)
    monkeypatch.setattr(m, "read_private", lambda path, api: m.decode(path.read_text()))
    monkeypatch.setattr(m.shutil, "disk_usage", lambda p: SimpleNamespace(free=20 * 1024**3))
    monkeypatch.setattr(m.time, "sleep", lambda _: None)
    monkeypatch.setattr(deploy, "health_ready", lambda *a: True)
    d = deploy.Deployment("test", tmp_path)
    h = m.TestCutover(d, deploy)
    events = []
    state = dict(
        old=identity(),
        candidate=None,
        routes={"prod": "prod_blue", "test": "test_blue"},
        counts=[],
        fault=None,
        busy_limit=0,
        probes=0,
    )

    def installation():
        h.install = {"initial_old": dict(image=OLD_IMAGE, image_id=OLD_ID)}

    monkeypatch.setattr(h, "installation", installation)
    monkeypatch.setattr(h, "database", lambda: None)
    monkeypatch.setattr(d, "routes", lambda: state["routes"].copy())
    monkeypatch.setattr(
        d,
        "running",
        lambda slot: state["candidate"] is not None if slot == "green" else state["old"]["running"],
    )
    monkeypatch.setattr(d, "compose", lambda *a: events.append("compose-config"))
    monkeypatch.setattr(h, "topology", lambda expected: events.append(("topology", expected)))

    def inspect(target):
        item = state["old"] if target in ("mate-test-blue", "e" * 64) else state["candidate"]
        assert item is not None
        return copy.deepcopy(item)

    monkeypatch.setattr(h, "inspect", inspect)

    def docker(*args):
        events.append(args)
        if args[0] == "image":
            return SimpleNamespace(returncode=0, stderr="", stdout=IMAGE_ID)
        if args[0] == "update":
            assert h.journal.read()["phase"] == "old-disable-restart-intent"
            assert args[-1] == "e" * 64
            state["old"]["policy"] = {"Name": "no", "MaximumRetryCount": 0}
        if args[0] == "kill":
            assert h.journal.read()["phase"] == "old-term-intent"
            assert args == ("kill", "--signal=TERM", "e" * 64)
            state["old"].update(running=False, status="exited", pid=0)
            if state["fault"] == "term-unknown":
                raise RuntimeError("unknown")
            if state["fault"] == "oom":
                state["old"]["oom"] = True
            if state["fault"] == "137":
                state["old"]["exit"] = 137
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(d, "docker", docker)

    def switch(slot, recover):
        assert recover is False and h.journal.read()["phase"] == "route-close-intent"
        events.append("route-close")
        state["routes"]["test"] = "test_" + slot
        (tmp_path / "proxy/maps/routes.map").write_text("prod prod_blue\ntest test_" + slot + "\n")
        if state["fault"] == "route":
            raise RuntimeError("unknown route")

    monkeypatch.setattr(d, "switch", switch)

    def proxy(command):
        assert command == "show stat"
        events.append("http-stat")
        if state["fault"] == "http":
            raise RuntimeError("unknown stat")
        return "# pxname,svname,scur,status\ntest_blue,BACKEND,0,UP\ntest_green,app,0,UP\n"

    monkeypatch.setattr(d, "proxy", proxy)

    def probe():
        state["probes"] += 1
        events.append("probe")
        if state["fault"] == "probe" and state["probes"] == 2:
            raise RuntimeError("UNKNOWN")
        if state["counts"]:
            return SAFE | state["counts"].pop(0)
        return SAFE.copy()

    monkeypatch.setattr(h, "probe", probe)

    def start(slot, image, prepared):
        assert h.journal.read()["phase"] == "candidate-start-intent"
        assert prepared and not state["old"]["running"]
        events.append("start")
        state["candidate"] = identity("green")
        if state["fault"] == "start":
            raise RuntimeError("unknown start outcome")

    monkeypatch.setattr(d, "start", start)
    return h, events, state


def test_full_order_and_durable_success(harness):
    h, events, state = harness
    state["counts"] = [{}, {"pending_count": 2}, {}, {"other_app_sessions": 1}, {}, {}]
    assert h.run(IMAGE) == "DEPLOYED"
    assert events.index("route-close") < events.index(("update", "--restart=no", "e" * 64))
    term = events.index(("kill", "--signal=TERM", "e" * 64))
    assert events[:term].count("probe") == 3
    assert events[term:].count("probe") == 3
    assert events.index("start") > term
    saved = h.journal.refuse_incomplete()
    assert saved["phase"] == "complete" and saved["receipt"] == SAFE
    assert saved["candidate"] == state["candidate"]
    assert json.loads((h.root / "state/test.json").read_text())["active"] == "green"
    assert state["routes"]["prod"] == "prod_blue"


@pytest.mark.parametrize("fault", ["route", "http", "probe", "term-unknown", "oom", "137", "start"])
def test_unknown_stops_without_rollback_kill_or_replay(harness, fault):
    h, events, state = harness
    state["fault"] = fault
    with pytest.raises(RuntimeError):
        h.run(IMAGE)
    assert events.count("start") == (1 if fault == "start" else 0)
    assert sum(isinstance(e, tuple) and e[0] == "kill" for e in events) <= 1
    with pytest.raises(RuntimeError):
        h.journal.refuse_incomplete()
    before = list(events)
    with pytest.raises(RuntimeError):
        h.run(IMAGE)
    assert before == events


@pytest.mark.parametrize(
    "phase", sorted(m.PHASES - {"preflight", "complete", "initial-probe-rejected"})
)
@pytest.mark.parametrize("after", [False, True])
def test_every_phase_persistence_failure_stops_next_effect(harness, monkeypatch, phase, after):
    h, events, state = harness
    original = h.journal.write

    def fail(current, **updates):
        if current == phase and not after:
            raise OSError("fsync failed")
        original(current, **updates)
        if current == phase:
            raise OSError("parent fsync failed")

    monkeypatch.setattr(h.journal, "write", fail)
    with pytest.raises(OSError):
        h.run(IMAGE)
    assert ("start" in events) == (phase == "candidate-ready")
    with pytest.raises(RuntimeError):
        h.journal.refuse_incomplete()


def test_post_stop_busy_cannot_start(harness):
    h, events, state = harness
    state["counts"] = [{}, {}, {}, {"pending_count": 1}]
    with pytest.raises(RuntimeError):
        h.run(IMAGE)
    assert "start" not in events
    assert not state["old"]["running"]


@pytest.mark.parametrize(
    "change",
    [
        {"id": "a" * 64},
        {"started": "later"},
        {"pid": 101},
        {"restarts": 1},
        {"oom": True},
        {"paused": True},
        {"error": "failure"},
        {"status": "dead"},
    ],
)
def test_old_execution_change_is_not_owned_shutdown(harness, change):
    h, events, state = harness
    h.old = identity()
    state["old"].update(change)
    with pytest.raises(RuntimeError):
        h.old_identity()


@pytest.mark.parametrize(
    "change",
    [
        {"schema": True},
        {"schema": 2},
        {"identity_valid": False},
        {"catalog_valid": False},
        {"unknown_count": 1},
        {"pending_count": -1},
        {"pending_count": True},
        {"pending_count": 2**63},
        {"other_app_sessions": None},
        {"prepared_transactions": 1},
        {"extra": 0},
    ],
)
def test_probe_never_accepts_invalid_receipt(change):
    with pytest.raises(RuntimeError):
        m.probe_result(json.dumps(SAFE | change) + "\nROLLED_BACK\n")


@pytest.mark.parametrize(
    "output",
    [
        "",
        "{}",
        json.dumps(SAFE),
        json.dumps(SAFE) + "\nROLLED_BACK\nextra",
        json.dumps(SAFE) + "\nROLLED_BACK\n\n",
        json.dumps(SAFE).replace('"schema": 1', '"schema": 1,"schema": 1') + "\nROLLED_BACK",
    ],
)
def test_probe_requires_exact_records_and_rollback(output):
    with pytest.raises((RuntimeError, ValueError)):
        m.probe_result(output)


def test_fixed_sql_contract_and_fingerprint():
    assert m.canonical_hash() == m.FINGERPRINT
    assert len(m.CHECKS) == 12
    assert "flyway" not in m.SQL.lower()
    assert "payload_json" not in m.SQL and "deleted_at" not in m.SQL
    assert "READ ONLY" in m.SQL and "\\gset" in m.SQL
    assert m.SQL.index("LOCK TABLE") < m.SQL.index("SELECT")
    assert m.SQL.count("pg_stat_clear_snapshot()") == 2
    assert "FROM ONLY public.nara_source_payload_processing_jobs" in m.SQL


@pytest.mark.parametrize(
    "script",
    [
        "import sys;sys.stdout.write('x'*5000)",
        "import sys;sys.stderr.write('private-sentinel')",
        "import sys;sys.stdout.write('ok');sys.exit(2)",
        "import time;time.sleep(2)",
    ],
)
def test_bounded_client_rejects_overflow_stderr_nonzero_timeout(script):
    with pytest.raises(RuntimeError) as error:
        m.bounded_probe([sys.executable, "-c", script], 0.1)
    assert "private-sentinel" not in str(error.value)


def test_test_dispatch_does_not_import_production(tmp_path, monkeypatch):
    calls = []
    fake = SimpleNamespace(
        TestCutover=lambda d, api: SimpleNamespace(
            run=lambda image: calls.append(image) or "DEPLOYED"
        )
    )

    def sibling(root, name):
        assert name == "backend_test_cutover.py"
        return fake

    monkeypatch.setattr(deploy, "load_sibling", sibling)
    assert deploy.Deployment("test", tmp_path).deploy(IMAGE) == "DEPLOYED"
    assert calls == [IMAGE]


def test_missing_test_module_has_no_rolling_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "root_path", lambda p, **k: p.stat())
    with pytest.raises(FileNotFoundError):
        deploy.Deployment("test", tmp_path).deploy(IMAGE)


def wait_for_final_pg16(command, identifier, deadline):
    # Official-image init uses a socket-only temporary server. TCP SELECT cannot
    # accept that server, and this retries only a read, never setup DDL.
    while True:
        result = command(
            "exec",
            identifier,
            "psql",
            "-X",
            "-w",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-h",
            "127.0.0.1",
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-c",
            "SELECT 1",
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip() == "1" and not result.stderr:
            return
        assert time.monotonic() < deadline, "Final PG16 TCP readiness timed out"
        time.sleep(0.2)


@pytest.fixture(scope="module")
def pg16():
    if (
        os.environ.get("MATE_DOCKER_TESTS") != "1"
        and os.environ.get("MATE_TEST_WRITER_PG16") != "1"
    ):
        pytest.skip("PG16 matrix requires MATE_DOCKER_TESTS=1 or MATE_TEST_WRITER_PG16=1")
    docker = shutil.which("docker")
    assert docker, "Required Docker missing"
    name = "mat276-writer-fixture-" + uuid.uuid4().hex[:10]
    image = "postgres:16-bookworm@sha256:d81f7b51697014367236d07ec58b54153fc28f828b72bf247fe5c7487520bcb0"

    def command(*args, input=None, check=True):
        try:
            return subprocess.run(
                [docker, *args],
                input=input,
                capture_output=True,
                text=True,
                check=check,
                timeout=30,
            )
        except subprocess.CalledProcessError as failure:
            # Synthetic fixture only: keep a bounded connection diagnostic in CI.
            failure.add_note("PG16 fixture stderr: " + (failure.stderr or "")[-1000:])
            raise

    identifier = command(
        "run",
        "--detach",
        "--name",
        name,
        "--label",
        "mate.fixture=mat276",
        "--env",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        image,
        "-c",
        "max_prepared_transactions=10",
    ).stdout.strip()

    def sql(text, role="postgres", db="mate_test", check=True):
        return command(
            "exec",
            "-i",
            identifier,
            "psql",
            "-X",
            "-w",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            role,
            "-d",
            db,
            "-f",
            "-",
            input=text,
            check=check,
        )

    try:
        deadline = time.monotonic() + 30
        wait_for_final_pg16(command, identifier, deadline)
        sql(
            "CREATE ROLE mate_test_app LOGIN; CREATE DATABASE mate_test OWNER mate_test_app;",
            db="postgres",
        )
        yield SimpleNamespace(sql=sql, command=command, id=identifier, docker=docker)
    finally:
        # Only this owned synthetic fixture; no shared containers or force termination.
        command("stop", "--time", "20", identifier)
        command("rm", identifier)


@pytest.fixture
def db(pg16):
    pg16.sql("DROP SCHEMA public CASCADE; CREATE SCHEMA public AUTHORIZATION mate_test_app;")
    pg16.sql(FIXTURE_DDL, role="mate_test_app")
    return pg16


def pg_probe(db, sql=None):
    result = db.command(
        "exec",
        "-i",
        "--user",
        "postgres",
        db.id,
        "/usr/bin/env",
        "-i",
        "PATH=/usr/bin:/bin",
        "HOME=/nonexistent",
        "LC_ALL=C",
        "PGCONNECT_TIMEOUT=3",
        "PGPASSFILE=/dev/null/mate-test-cutover.pgpass",
        "/usr/bin/psql",
        "-X",
        "-w",
        "-q",
        "-A",
        "-t",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        "/var/run/postgresql",
        "-p",
        "5432",
        "-U",
        "mate_test_app",
        "-d",
        "mate_test",
        "-f",
        "-",
        input=m.SQL if sql is None else sql,
        check=False,
    )
    assert result.returncode == 0 and result.stderr == "", "Probe UNKNOWN (details suppressed)"
    return m.probe_result(result.stdout)


def test_pg16_exact_fingerprint_and_no_history_dependency(db):
    raw = db.sql(
        "SET search_path=pg_catalog; SELECT json_agg(json_build_array(conname,pg_get_constraintdef(oid,false)) ORDER BY conname) FROM pg_constraint WHERE conrelid='public.nara_source_payload_processing_jobs'::regclass AND contype='c';",
        role="mate_test_app",
    )
    assert json.loads(raw.stdout) == m.CHECKS
    assert pg_probe(db) == SAFE
    db.sql(
        "SET ROLE mate_test_app; CREATE TABLE public.flyway_schema_history(version text); INSERT INTO public.flyway_schema_history VALUES ('130'),('131'),('132'); CREATE TABLE public.unrelated(id bigint CHECK(id>0)); ALTER TABLE public.nara_source_payload_processing_jobs ADD COLUMN unrelated text; CREATE INDEX unrelated_idx ON public.nara_source_payload_processing_jobs(unrelated);"
    )
    assert pg_probe(db) == SAFE


PAYLOADS = [
    "PARTICIPATION_REGION",
    "BID_NOTICE_LIST",
    "LICENSE_LIMIT",
    "BASE_AMOUNT",
    "PURCHASE_ITEM",
    "BID_RESULT",
    "INDUSTRY_MASTER",
]


@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize(
    "status", ["RECEIVED", "PROCESSING", "RETRY_WAIT", "PROCESSED", "PARTIALLY_PROCESSED", "FAILED"]
)
def test_pg16_global_jobs_include_all_types_statuses_deleted_future_retry(db, payload, status):
    token = "'00000000-0000-0000-0000-000000000001'" if status == "PROCESSING" else "NULL"
    started = "now()" if status == "PROCESSING" else "NULL"
    retry = "now()+interval '10 days'" if status == "RETRY_WAIT" else "NULL"
    partial = status == "PARTIALLY_PROCESSED"
    db.sql(
        f"INSERT INTO public.nara_source_payload_processing_jobs (id,payload_type,status,processing_token,processing_started_at,next_retry_at,item_count,succeeded_item_count,failed_item_count,deleted_at,parser_version,payload_json) VALUES(1,'{payload}','{status}',{token},{started},{retry},{2 if partial else 0},{1 if partial else 0},{1 if partial else 0},now(),'industry-master-v3','private-payload-sentinel');",
        role="mate_test_app",
    )
    before = db.sql(
        "TABLE public.nara_source_payload_processing_jobs;", role="mate_test_app"
    ).stdout
    result = pg_probe(db)
    assert result["pending_count"] == (status in ["RECEIVED", "PROCESSING", "RETRY_WAIT"])
    assert "private-payload-sentinel" not in json.dumps(result)
    assert (
        db.sql("TABLE public.nara_source_payload_processing_jobs;", role="mate_test_app").stdout
        == before
    )


@pytest.mark.parametrize(
    "ddl",
    [
        "ALTER TABLE public.nara_source_payload_processing_jobs ENABLE ROW LEVEL SECURITY;",
        "ALTER TABLE public.nara_source_payload_processing_jobs OWNER TO postgres;",
        "ALTER TABLE public.nara_source_payload_processing_jobs ALTER COLUMN item_count DROP NOT NULL;",
        "ALTER TABLE public.nara_source_payload_processing_jobs ALTER COLUMN item_count TYPE bigint;",
        "ALTER TABLE public.nara_source_payload_processing_jobs DROP CONSTRAINT chk_nara_source_payload_jobs_status;",
        "ALTER TABLE public.nara_source_payload_processing_jobs DROP CONSTRAINT chk_nara_source_payload_jobs_status, ADD CONSTRAINT chk_nara_source_payload_jobs_status CHECK(status IN ('RECEIVED','PROCESSING','RETRY_WAIT','PROCESSED','PARTIALLY_PROCESSED','FAILED','NEW'));",
        "ALTER TABLE public.nara_source_payload_processing_jobs DROP CONSTRAINT chk_nara_source_payload_jobs_terminal_counts, ADD CONSTRAINT chk_nara_source_payload_jobs_terminal_counts CHECK(item_count>=0);",
        "ALTER TABLE public.nara_source_payload_processing_jobs DROP CONSTRAINT chk_nara_source_payload_jobs_failed_counts, ADD CONSTRAINT chk_nara_source_payload_jobs_failed_counts CHECK(status<>'FAILED' OR succeeded_item_count=0) NOT VALID;",
        "ALTER TABLE public.nara_source_payload_processing_jobs RENAME TO former; CREATE VIEW public.nara_source_payload_processing_jobs AS SELECT * FROM public.former;",
        "DROP TABLE public.nara_source_payload_processing_jobs;",
        "CREATE TABLE public.child () INHERITS(public.nara_source_payload_processing_jobs);",
    ],
)
def test_pg16_contract_drift_is_unknown_even_empty(db, ddl):
    db.sql(ddl)
    with pytest.raises((RuntimeError, AssertionError)):
        pg_probe(db)


def test_pg16_inflated_role_rejected_and_restored(db):
    db.sql("ALTER ROLE mate_test_app BYPASSRLS;")
    try:
        with pytest.raises(RuntimeError):
            pg_probe(db)
    finally:
        db.sql("ALTER ROLE mate_test_app NOBYPASSRLS;")


def test_pg16_prepared_transaction_is_not_safe(db):
    db.sql(
        "BEGIN; INSERT INTO public.nara_source_payload_processing_jobs(id,payload_type,status) VALUES(1,'BID_NOTICE_LIST','RECEIVED'); PREPARE TRANSACTION 'mat276_fixture';",
        role="mate_test_app",
    )
    try:
        with pytest.raises(RuntimeError):
            pg_probe(db)
    finally:
        db.sql("ROLLBACK PREPARED 'mat276_fixture';", role="mate_test_app")


def test_pg16_uncommitted_terminal_and_remaining_session(db):
    db.sql(
        "INSERT INTO public.nara_source_payload_processing_jobs(id,payload_type,status) VALUES(1,'BID_NOTICE_LIST','RECEIVED');",
        role="mate_test_app",
    )
    child = subprocess.Popen(
        [
            db.docker,
            "exec",
            "-i",
            db.id,
            "psql",
            "-X",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "mate_test_app",
            "-d",
            "mate_test",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        child.stdin.write(
            "BEGIN; UPDATE public.nara_source_payload_processing_jobs SET status='PROCESSED'; SELECT 'HELD';\n"
        )
        child.stdin.flush()
        assert child.stdout.readline().strip() == "HELD"
        held = pg_probe(db)
        assert held["pending_count"] == 1 and held["other_app_sessions"] >= 1
        child.stdin.write("COMMIT; SELECT 'COMMITTED';\n")
        child.stdin.flush()
        assert child.stdout.readline().strip() == "COMMITTED"
        committed = pg_probe(db)
        assert committed["pending_count"] == 0 and committed["other_app_sessions"] >= 1
        child.stdin.close()
        assert child.wait(timeout=10) == 0
        assert pg_probe(db) == SAFE
    finally:
        if child.poll() is None:
            child.stdin.close()
            child.wait(timeout=10)


def test_pg16_passfile_warning_is_not_ignored(db):
    output = db.command(
        "exec",
        "-i",
        "--user",
        "postgres",
        db.id,
        "env",
        "-i",
        "PATH=/usr/bin:/bin",
        "PGPASSFILE=/dev/null",
        "psql",
        "-X",
        "-w",
        "-qAt",
        "-U",
        "mate_test_app",
        "-d",
        "mate_test",
        input="SELECT 1;",
    )
    assert "not a plain file" in output.stderr
    assert pg_probe(db) == SAFE


@pytest.mark.parametrize("stage", ["http", "work", "term", "health"])
def test_deadline_never_advances_or_rolls_back(harness, monkeypatch, stage):
    h, events, state = harness
    original = h.wait
    calls = 0
    target = {"http": 1, "work": 2, "term": 3, "health": 5}[stage]

    def timeout(predicate):
        nonlocal calls
        calls += 1
        if calls == target:
            h.phase_deadline = time.monotonic() - 1
            h.timeout(1)
        return original(predicate)

    monkeypatch.setattr(h, "wait", timeout)
    with pytest.raises(RuntimeError):
        h.run(IMAGE)
    assert ("start" in events) == (stage == "health")
    if stage in ("http", "work"):
        assert not any(isinstance(e, tuple) and e[0] in ("kill", "update") for e in events)


def test_pull_failure_leaves_no_new_incomplete_operation(harness, monkeypatch):
    h, events, _ = harness
    monkeypatch.setattr(
        h.d, "docker", lambda *a: (_ for _ in ()).throw(RuntimeError("pull failed"))
    )
    with pytest.raises(RuntimeError):
        h.run(IMAGE)
    assert h.journal.read() is None
    assert not events


def test_next_old_must_match_complete_candidate(harness):
    h, events, state = harness
    assert h.run(IMAGE) == "DEPLOYED"
    saved = h.journal.read()
    saved["candidate"]["started"] = "different-execution"
    h.journal.path.write_text(json.dumps(saved))
    state["routes"] = {"prod": "prod_blue", "test": "test_blue"}
    (h.root / "proxy/maps/routes.map").write_text("prod prod_blue\ntest test_blue\n")
    state["old"] = identity()
    state["candidate"] = None
    before = events.count("route-close")
    with pytest.raises(RuntimeError):
        h.run(IMAGE)
    assert events.count("route-close") == before


def test_test_finish_drain_refuses_without_route_or_signal(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / "state/deploy.lock").write_text("")
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    monkeypatch.setattr(deploy.os, "geteuid", lambda: 0)
    monkeypatch.setattr(deploy, "root_path", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["deploy.py", "test", "--finish-drain"])
    monkeypatch.setattr(
        deploy,
        "load_sibling",
        lambda root, name: m if name == "backend_test_cutover.py" else pytest.fail("prod import"),
    )
    monkeypatch.setattr(deploy.Deployment, "routes", lambda *a: pytest.fail("route read"))
    monkeypatch.setattr(deploy.Deployment, "retire", lambda *a: pytest.fail("legacy retire"))
    with pytest.raises(RuntimeError, match="not supported"):
        deploy.main()


def test_probe_command_exact_identity_sanitized_env_and_total_budget(harness, monkeypatch):
    h, _, _ = harness
    h.db = {"id": "1" * 64}
    calls = []
    monkeypatch.setattr(h, "database", lambda: calls.append("identity"))

    def bounded(args, timeout):
        calls.append(args)
        assert 0 < timeout <= 10
        assert args[: len(deploy.DOCKER)] == deploy.DOCKER
        assert args[len(deploy.DOCKER) : len(deploy.DOCKER) + 5] == [
            "exec",
            "--interactive",
            "--user",
            "postgres",
            "1" * 64,
        ]
        assert "PGPASSFILE=/dev/null/mate-test-cutover.pgpass" in args
        assert args[-4:] == ["-d", "mate_test", "-f", "-"]
        assert "mate_test_admin" not in args
        return json.dumps(SAFE) + "\nROLLED_BACK\n"

    monkeypatch.setattr(m, "bounded_probe", bounded)
    assert m.TestCutover.probe(h) == SAFE
    assert calls[0] == calls[-1] == "identity"


# Approved base 1871c01d9b36c7435b23c569f522eb0de076d83c, extracted with Python 3.14.
# Literal baselines retain the AST/byte checks in depth-1 CI; never derive expected
# hashes from the checkout under test or silently skip when Git history is absent.
PROD_METHOD_AST_SHA256 = {
    "docker": "0514b7be5ed018d4c95bae8ecb939300306ac457a7b5877a4def680b4db2dd8b",
    "compose": "ac9a03c814a8bcc01403db5f887388f71892fb9cb94943746373b562099af52d",
    "switch": "fc1d0fcf452d887a0c2c1a63d20728d818775a8c43a8ee63c2a58878c8a63328",
    "start": "f38dd55422463326d3293d12dad7b220fe6329aee156cd6315c0435d3c2d040c",
    "retire": "9983d9fe2f6995af3fadff8614da584b8151bb82c910b8374f3cc580f6182144",
    "rolling_deploy": "b2702dbe8dd1290c621ff145b8b5181037cbf248c7cce6f190de7f06c81360cc",
}
PROD_FILE_SHA256 = {
    "backend_maintenance.py": "46a4984047eba703fb6a86884d36b51eb66112388c8d82e4aa67ef079bfcb230",
    "deploy_prod.py": "b4824ad615959506434e40b412c160e00e19769a66af787c30aa291be5375231",
    "deploy_pipelines.py": "0981328e293f10fb6f2e0262d55e46714e05167ab4a0e313b91841bc09cec850",
    "install.py": "b050f142e3fda17201558bc9fc42416fd209a85758155fac9db877f50acbb4a3",
}


def test_prod_implementation_bodies_unchanged_from_base():
    import ast

    tree = ast.parse(Path(deploy.__file__).read_text())
    for method, expected in PROD_METHOD_AST_SHA256.items():
        definitions = [
            n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == method
        ]
        assert len(definitions) == 1
        actual = hashlib.sha256(ast.dump(definitions[0]).encode()).hexdigest()
        assert actual == expected, f"Approved production method changed: {method}"
    for filename, expected in PROD_FILE_SHA256.items():
        actual = hashlib.sha256((Path(deploy.__file__).parent / filename).read_bytes()).hexdigest()
        assert actual == expected, f"Approved production file changed: {filename}"


@pytest.mark.parametrize("failure", [None, "backend_test_cutover.py", "deploy.py"])
def test_documented_minimal_publication_holds_same_lock_and_fails_closed(tmp_path, failure):
    import re

    doc = (Path(__file__).parents[1] / "docs/backend-deployment.md").read_text()
    scripts = re.findall(r"sudo /usr/bin/python3 -I - <<'PY'\n(.*?)\nPY", doc, flags=re.S)
    script = scripts[-1]
    assert "names = ('backend_test_cutover.py', 'deploy.py')" in script
    assert "ops-installation" not in script and "pipelines" not in script
    root, stage = tmp_path / "runtime", tmp_path / "stage"
    (root / "state").mkdir(parents=True)
    (root / "ops").mkdir()
    stage.mkdir(mode=0o700)
    lock = root / "state/deploy.lock"
    lock.write_bytes(b"")
    lock.chmod(0o600)
    old = b"old-entrypoint"
    (root / "ops/deploy.py").write_bytes(old)
    hashes = {}
    for name in ("deploy.py", "backend_test_cutover.py"):
        data = ("reviewed-" + name).encode()
        (stage / name).write_bytes(data)
        (stage / name).chmod(0o644)
        hashes[name] = hashlib.sha256(data).hexdigest()
    record = dict(
        schema=1,
        phase="complete",
        hashes=hashes,
        database={},
        initial_old={},
        release_contract={},
        topology=dict(
            http_only_haproxy=True,
            no_external_writers=True,
            scheduler_disabled=True,
            runner_quiesced_for_install=True,
        ),
    )
    (stage / "approved.json").write_text(
        json.dumps(
            dict(
                old_hashes={
                    "deploy.py": hashlib.sha256(old).hexdigest(),
                    "backend_test_cutover.py": None,
                },
                installation=record,
            )
        )
    )
    (stage / "approved.json").chmod(0o600)
    inode = lock.stat().st_ino
    # Only portability substitutions: use this synthetic root and current fixture owner.
    script = script.replace("Path('/opt/mate')", f"Path({str(root)!r})").replace(
        "Path('/root/mat-276-reviewed')", f"Path({str(stage)!r})"
    )
    script = script.replace(
        "st.st_uid == st.st_gid == 0", "st.st_uid == os.getuid() and st.st_gid == os.getgid()"
    )
    script = script.replace(
        "for item in (*reversed(path.parents), path):",
        f"for item in [p for p in (*reversed(path.parents), path) if p.is_relative_to(Path({str(tmp_path)!r}))]:",
    )
    if failure:
        script = script.replace(
            "os.replace(temporary, path)",
            f"\n        if path.name == {failure!r} and path.parent == root / 'ops': raise OSError('fixture publication failure')\n        os.replace(temporary, path)",
        )
        with pytest.raises(OSError):
            exec(compile(script, "reviewed-command", "exec"), {})
        marker = json.loads((root / "state/test-cutover-installation.json").read_text())
        assert marker["phase"] == "installing"
        assert (root / "ops/deploy.py").read_bytes() == old
    else:
        exec(compile(script, "reviewed-command", "exec"), {})
        assert json.loads((root / "state/test-cutover-installation.json").read_text()) == record
        assert (root / "ops/deploy.py").read_bytes() == b"reviewed-deploy.py"
    assert (stage / "backup/deploy.py").read_bytes() == old
    assert lock.stat().st_ino == inode


def admit_runtime_artifacts(provenance, expected_sha256):
    """Read-only artifact admission for the independent test chat; never substitute a checkout JAR."""
    import re
    import zipfile

    assert provenance.is_absolute() and provenance.is_file() and not provenance.is_symlink()
    raw = provenance.read_bytes()
    assert re.fullmatch("[0-9a-f]{64}", expected_sha256)
    assert hashlib.sha256(raw).hexdigest() == expected_sha256
    record = m.decode(raw)
    assert type(record["schema"]) is int and record["schema"] == 1
    old, new = record["old"], record["new"]
    assert old["identity_unchanged_before_after_copy"] is True
    assert old["remote_artifact_hash_matches_local_copy"] is True
    assert old["restart_count"] == 0 and old["status"] == "running"
    assert m.container_id(old["container_id"]) and m.sha(old["container_image_id"])
    deploy.validate_image(old["image_reference"])
    assert re.fullmatch("[0-9a-f]{40}", old["revision_label"])
    assert new["tracked_worktree_clean"] is True and new["deployed"] is False
    accepted = {}
    for name, entry in [("old", old), ("new", new)]:
        jar = Path(entry["artifact"])
        assert jar.is_absolute() and jar.is_file() and not jar.is_symlink()
        assert re.fullmatch("[0-9a-f]{64}", entry["sha256"])
        assert hashlib.sha256(jar.read_bytes()).hexdigest() == entry["sha256"]
        with zipfile.ZipFile(jar) as archive:
            libs = [
                n
                for n in archive.namelist()
                if re.fullmatch(r"BOOT-INF/lib/spring-context-[0-9][^/]+\.jar", n)
            ]
            assert len(libs) == 1
        accepted[name] = dict(path=jar, sha256=entry["sha256"], spring_context=libs[0])
    assert accepted["old"]["path"].stat().st_size == old["bytes"]
    backend = accepted["new"]["path"].parents[3]
    head = subprocess.check_output(
        ["git", "-C", str(backend), "rev-parse", "HEAD"], text=True
    ).strip()
    assert head == new["head"]
    return accepted


def test_explicit_actual_runtime_artifacts_read_only():
    path = os.environ.get("MATE_TEST_WRITER_PROVENANCE")
    if not path:
        pytest.skip(
            "Actual artifact admission excluded; explicit provenance path + SHA256 required"
        )
    checksum = os.environ.get("MATE_TEST_WRITER_PROVENANCE_SHA256")
    assert checksum, "Explicit approved provenance SHA256 required"
    artifacts = admit_runtime_artifacts(Path(path), checksum)
    assert artifacts["old"]["path"] != artifacts["new"]["path"]
    # This proves bytes/dependency admission only, NOT actual executor completion or shutdown.
    assert all("spring-context-" in item["spring_context"] for item in artifacts.values())


@pytest.mark.parametrize(
    "fault", [None, "pair", "installing", "topology", "release-contract", "db-image"]
)
def test_installation_requires_complete_pair_and_semantic_acceptance(harness, monkeypatch, fault):
    h, _, _ = harness
    (h.root / "ops").mkdir()
    hashes = {}
    for name in ("deploy.py", "backend_test_cutover.py"):
        (h.root / "ops" / name).write_text(name)
        hashes[name] = hashlib.sha256(name.encode()).hexdigest()
    db = identity()
    db.update(
        name="/mate-test-postgres",
        image=m.DB_IMAGE,
        service="postgres",
        project="mate-test-db",
        environment=[None],
    )
    record = dict(
        schema=1,
        phase="complete",
        hashes=hashes,
        database=db,
        initial_old=dict(
            image=OLD_IMAGE,
            image_id=OLD_ID,
            contract=m.CONTRACT,
            artifact_verified=True,
            normal_exit_codes=[0, 143],
        ),
        release_contract=dict(contract=m.CONTRACT, backend_ci_preserves_job_contract=True),
        topology=dict(
            http_only_haproxy=True,
            no_external_writers=True,
            scheduler_disabled=True,
            runner_quiesced_for_install=True,
        ),
    )
    if fault == "pair":
        hashes["deploy.py"] = "0" * 64
    if fault == "installing":
        record["phase"] = "installing"
    if fault == "topology":
        record["topology"]["no_external_writers"] = False
    if fault == "release-contract":
        record["release_contract"]["backend_ci_preserves_job_contract"] = False
    if fault == "db-image":
        record["database"]["image"] = "postgres:16"
    monkeypatch.setattr(m, "read_private", lambda *a: record)
    original = Path.stat

    def mode(path, *a, **kw):
        if path.parent == h.root / "ops":
            return SimpleNamespace(st_gid=0, st_mode=0o100644)
        return original(path, *a, **kw)

    monkeypatch.setattr(Path, "stat", mode)
    if fault:
        with pytest.raises(RuntimeError):
            m.TestCutover.installation(h)
    else:
        m.TestCutover.installation(h)
        assert h.db == db


@pytest.mark.parametrize("rogue", [False, True])
def test_topology_refuses_extra_test_writer(harness, monkeypatch, rogue):
    h, _, _ = harness
    h.old = identity()
    h.candidate_image_id = IMAGE_ID
    ids = ["e" * 64] + (["a" * 64] if rogue else [])
    monkeypatch.setattr(h, "command", lambda *a: "\n".join(i + " mate-test-extra" for i in ids))
    monkeypatch.setattr(h, "inspect", lambda identifier: identity() | {"id": identifier})
    if rogue:
        with pytest.raises(RuntimeError):
            m.TestCutover.topology(h, ["e" * 64])
    else:
        m.TestCutover.topology(h, ["e" * 64])


def test_pg16_lock_timeout_is_unknown(db):
    child = subprocess.Popen(
        [
            db.docker,
            "exec",
            "-i",
            db.id,
            "psql",
            "-X",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "mate_test_app",
            "-d",
            "mate_test",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        child.stdin.write(
            "BEGIN; LOCK TABLE public.nara_source_payload_processing_jobs IN ACCESS EXCLUSIVE MODE; SELECT 'LOCKED';\n"
        )
        child.stdin.flush()
        assert child.stdout.readline().strip() == "LOCKED"
        with pytest.raises(AssertionError, match="UNKNOWN"):
            pg_probe(db)
    finally:
        child.stdin.close()
        assert child.wait(timeout=10) == 0
    assert pg_probe(db) == SAFE


@pytest.mark.parametrize("shape", ["partition", "domain", "collation", "unknown-row"])
def test_pg16_additional_schema_substitutions_rejected(db, shape):
    if shape == "partition":
        db.sql("DROP TABLE public.nara_source_payload_processing_jobs;")
        db.sql(FIXTURE_DDL.removesuffix(";") + " PARTITION BY RANGE(id);", role="mate_test_app")
    elif shape == "domain":
        db.sql(
            "CREATE DOMAIN public.count_value AS integer; ALTER TABLE public.nara_source_payload_processing_jobs ALTER COLUMN item_count TYPE public.count_value;"
        )
    elif shape == "collation":
        db.sql(
            'ALTER TABLE public.nara_source_payload_processing_jobs ALTER COLUMN status TYPE varchar(30) COLLATE "C";'
        )
    else:
        db.sql(
            "ALTER TABLE public.nara_source_payload_processing_jobs DROP CONSTRAINT chk_nara_source_payload_jobs_status; INSERT INTO public.nara_source_payload_processing_jobs(id,payload_type,status) VALUES(1,'BID_NOTICE_LIST','UNKNOWN');"
        )
    with pytest.raises((RuntimeError, AssertionError)):
        pg_probe(db)


def test_pg16_auth_required_never_falls_back_to_admin(db):
    # Only this owned fixture's initial trust configuration is temporarily replaced.
    path = "/var/lib/postgresql/data/pg_hba.conf"
    original = db.command("exec", db.id, "cat", path).stdout

    def config(text):
        db.command(
            "exec",
            "-i",
            db.id,
            "sh",
            "-c",
            "cat > /var/lib/postgresql/data/pg_hba.conf",
            input=text,
        )
        db.sql("SELECT pg_reload_conf();")
        time.sleep(0.2)

    try:
        config("local all mate_test_app scram-sha-256\n" + original)
        with pytest.raises(AssertionError, match="UNKNOWN"):
            pg_probe(db)
    finally:
        config(original)
    assert pg_probe(db) == SAFE


def test_shared_image_production_is_not_inspected_as_test_writer(harness, monkeypatch):
    h, _, _ = harness
    h.old = identity()
    h.candidate_image_id = IMAGE_ID

    def command(*args):
        query = args[args.index("--filter") + 1]
        result = "e" * 64 + " mate-test-blue"
        return result + (
            "\n" + "a" * 64 + " mate-prod-blue" if query.startswith("ancestor=") else ""
        )

    def inspect(identifier):
        assert identifier == "e" * 64, "Production identity must not be inspected"
        return identity()

    monkeypatch.setattr(h, "command", command)
    monkeypatch.setattr(h, "inspect", inspect)
    m.TestCutover.topology(h, ["e" * 64])


@pytest.mark.parametrize("failure", ["unknown", "timeout", "cancel", "rejected"])
def test_initial_probe_failure_durably_blocks_every_retry_effect(harness, monkeypatch, failure):
    h, events, state = harness

    def probe():
        saved = h.journal.read()
        assert saved["phase"] == "initial-probe-intent"
        assert saved["image_id"] == IMAGE_ID and saved["old"] == identity()
        events.append("first-db-exec")
        if failure == "cancel":
            raise KeyboardInterrupt()
        if failure == "timeout":
            raise subprocess.TimeoutExpired("fixture-exec", 10)
        if failure == "rejected":
            return m.probe_result(json.dumps(SAFE | {"catalog_valid": False}) + "\nROLLED_BACK\n")
        raise RuntimeError("DB child outcome unknown")

    monkeypatch.setattr(h, "probe", probe)
    with pytest.raises((RuntimeError, subprocess.TimeoutExpired, KeyboardInterrupt)):
        h.run(IMAGE)
    assert h.journal.read()["phase"] == (
        "initial-probe-rejected" if failure == "rejected" else "initial-probe-intent"
    )
    assert events.count("first-db-exec") == 1
    assert "route-close" not in events and "start" not in events
    events.clear()
    with pytest.raises(RuntimeError):
        h.run(IMAGE)
    assert events == []  # No DB exec, pull, route, TERM, or candidate start on retry.


def test_missing_rollback_is_unknown_even_when_receipt_rejects():
    with pytest.raises(RuntimeError) as failure:
        m.probe_result(json.dumps(SAFE | {"catalog_valid": False}) + "\n")
    assert not isinstance(failure.value, m.ObservedProbeRejection)


def test_config_failure_before_any_db_child_remains_retryable(harness, monkeypatch):
    h, events, _ = harness
    monkeypatch.setattr(h.d, "compose", lambda *a: (_ for _ in ()).throw(RuntimeError("config")))
    with pytest.raises(RuntimeError):
        h.run(IMAGE)
    assert h.journal.read() is None and "probe" not in events


@pytest.mark.parametrize("generic,dedicated", [("1", "0"), ("0", "1"), ("1", "1")])
def test_pg16_opt_in_requires_docker_instead_of_skipping(monkeypatch, generic, dedicated):
    monkeypatch.setenv("MATE_DOCKER_TESTS", generic)
    monkeypatch.setenv("MATE_TEST_WRITER_PG16", dedicated)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(AssertionError, match="Required Docker missing"):
        next(pg16.__wrapped__())


def test_pg16_without_either_opt_in_is_explicitly_excluded(monkeypatch):
    monkeypatch.delenv("MATE_DOCKER_TESTS", raising=False)
    monkeypatch.delenv("MATE_TEST_WRITER_PG16", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: pytest.fail("No Docker request"))
    with pytest.raises(pytest.skip.Exception, match="MATE_DOCKER_TESTS=1"):
        next(pg16.__wrapped__())


@pytest.mark.parametrize("reason", ["daemon unavailable", "image unavailable"])
def test_pg16_generic_opt_in_command_failure_is_not_a_skip(monkeypatch, reason):
    monkeypatch.setenv("MATE_DOCKER_TESTS", "1")
    monkeypatch.delenv("MATE_TEST_WRITER_PG16", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/fixture/docker")

    def unavailable(args, **kwargs):
        assert kwargs["check"] is True
        raise subprocess.CalledProcessError(1, args, stderr=reason)

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(subprocess.CalledProcessError):
        next(pg16.__wrapped__())


def test_pg16_initial_socket_ready_is_not_final_server(tmp_path):
    if (
        os.environ.get("MATE_DOCKER_TESTS") != "1"
        and os.environ.get("MATE_TEST_WRITER_PG16") != "1"
    ):
        pytest.skip("PG16 startup reproduction requires Docker opt-in")
    docker = shutil.which("docker")
    assert docker, "Required Docker missing"
    init = tmp_path / "hold-init.sh"
    init.write_text(
        "touch /tmp/mat276-init-ready\nwhile [ ! -f /tmp/mat276-init-release ]; do sleep 0.1; done\n"
    )
    init.chmod(0o644)
    name = "mat276-init-race-" + uuid.uuid4().hex[:10]
    image = "postgres:16-bookworm@sha256:d81f7b51697014367236d07ec58b54153fc28f828b72bf247fe5c7487520bcb0"

    def command(*args, check=True):
        return subprocess.run(
            [docker, *args], capture_output=True, text=True, check=check, timeout=30
        )

    identifier = command(
        "run",
        "--detach",
        "--name",
        name,
        "--label",
        "mate.fixture=mat276",
        "--env",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "--mount",
        f"type=bind,src={init},dst=/docker-entrypoint-initdb.d/01-hold.sh,readonly",
        image,
    ).stdout.strip()
    client = None
    try:
        deadline = time.monotonic() + 30
        while command(
            "exec", identifier, "test", "-f", "/tmp/mat276-init-ready", check=False
        ).returncode:
            assert time.monotonic() < deadline
            time.sleep(0.1)
        # The former readiness condition succeeds while the final server does not exist.
        assert command("exec", identifier, "pg_isready", "-U", "postgres").returncode == 0
        tcp = command(
            "exec",
            identifier,
            "psql",
            "-X",
            "-w",
            "-qAt",
            "-h",
            "127.0.0.1",
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-c",
            "SELECT 1",
            check=False,
        )
        assert tcp.returncode == 2 and "Connection refused" in tcp.stderr
        client = subprocess.Popen(
            [
                docker,
                "exec",
                identifier,
                "psql",
                "-X",
                "-w",
                "-qAt",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-c",
                "SELECT pg_sleep(30)",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 10
        while (
            command(
                "exec",
                identifier,
                "psql",
                "-X",
                "-qAt",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-c",
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep'",
            ).stdout.strip()
            != "1"
        ):
            assert time.monotonic() < deadline
            time.sleep(0.1)
        command("exec", identifier, "touch", "/tmp/mat276-init-release")
        _, stderr = client.communicate(timeout=15)
        assert client.returncode == 2 and "administrator command" in stderr
        wait_for_final_pg16(command, identifier, time.monotonic() + 30)
        # Setup DDL is issued exactly once, only after the final-server read succeeds.
        command(
            "exec",
            identifier,
            "psql",
            "-X",
            "-w",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-c",
            "CREATE ROLE mat276_once LOGIN",
        )
        count = command(
            "exec",
            identifier,
            "psql",
            "-X",
            "-qAt",
            "-U",
            "postgres",
            "-d",
            "postgres",
            "-c",
            "SELECT count(*) FROM pg_roles WHERE rolname='mat276_once'",
        )
        assert count.stdout.strip() == "1"
    finally:
        command("exec", identifier, "touch", "/tmp/mat276-init-release", check=False)
        if client and client.poll() is None:
            client.communicate(timeout=35)
        command("stop", "--time", "20", identifier)
        command("rm", identifier)


def test_final_pg16_readiness_retries_only_tcp_select(monkeypatch):
    calls = []
    replies = iter(
        [
            SimpleNamespace(returncode=2, stdout="", stderr="initializing"),
            SimpleNamespace(returncode=0, stdout="1\n", stderr=""),
        ]
    )

    def command(*args, **kwargs):
        calls.append((args, kwargs))
        return next(replies)

    monkeypatch.setattr(time, "sleep", lambda _: None)
    wait_for_final_pg16(command, "fixture", time.monotonic() + 10)
    assert len(calls) == 2
    for args, kwargs in calls:
        assert args[-2:] == ("-c", "SELECT 1")
        assert args[args.index("-h") + 1] == "127.0.0.1"
        assert kwargs == {"check": False}


@pytest.mark.parametrize(
    "method", ["docker", "compose", "switch", "start", "retire", "rolling_deploy"]
)
def test_approved_ast_baseline_detects_method_changes(method):
    import ast

    tree = ast.parse(Path(deploy.__file__).read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == method)
    node.body.append(ast.Pass())
    assert hashlib.sha256(ast.dump(node).encode()).hexdigest() != PROD_METHOD_AST_SHA256[method]
