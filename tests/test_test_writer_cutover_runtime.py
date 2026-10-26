"""Opt-in isolated exact-JAR and HAProxy evidence; no deployment credentials."""

import hashlib
import json
import os
import subprocess
import time
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_haproxy_routing as routing

from ops import backend_test_cutover as cutover
from ops import deploy

OLD_SHA = "329f76b65b38cf47b10a4b4ea53021e383d247c092a75134b69e7df6e42575d2"
NEW_SHA = "d62e3b9c3c5b74109dffc4fe586f596ac5f2ea50f09a802647e9222d04aa5429"
JAVA = "eclipse-temurin@sha256:086bc99de5abd9225f65b9f3f9f7484b34ad9d35b40b4422178d08a368bfca88"


def docker(*args, input=None, timeout=60):
    return subprocess.run(
        ["docker", *args], input=input, text=True, capture_output=True, check=True, timeout=timeout
    ).stdout.strip()


def until(predicate, timeout=300):
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, "Isolated runtime condition timed out"
        time.sleep(0.5)


@pytest.fixture
def empty_test_slot(tmp_path_factory, monkeypatch):
    # Reuse the existing isolated fixture without changing its production route or skip policy.
    monkeypatch.setattr(
        routing,
        "SYNTHETIC_BACKEND",
        routing.SYNTHETIC_BACKEND.replace('(18211, "test-green")', "").replace(
            '(18210, "test-blue"), )', '(18210, "test-blue"))'
        ),
    )
    fixture = routing.haproxy.__wrapped__(tmp_path_factory)
    try:
        yield next(fixture)
    finally:
        fixture.close()


@pytest.mark.skipif(
    os.environ.get("MATE_DOCKER_TESTS") != "1",
    reason="Set MATE_DOCKER_TESTS=1 for isolated real HAProxy routing",
)
def test_real_empty_test_route_503_preserves_inflight_and_prod(empty_test_slot):
    h = empty_test_slot
    slow = subprocess.Popen(
        ["docker", "exec", "-i", h.app, "python", "-c", routing.REQUESTS_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        slow.stdin.write(json.dumps([routing.request("GET", "/api/v1/public?hold=1", port=18081)]))
        slow.stdin.close()
        slow.stdin = None
        until(lambda: deploy.backend_sessions(h.control("show stat"), "test_blue") > 0, 20)
        before = deploy.parse_routes(h.control("show map /usr/local/etc/haproxy/maps/routes.map"))
        assert not h.control(
            "set map /usr/local/etc/haproxy/maps/routes.map test test_green"
        ).strip()
        assert h.send([routing.request("GET", "/api/v1/public", port=18081)])[0]["status"] == 503
        assert h.send([routing.request("GET", "/api/v1/public")])[0]["backend"] == "prod-blue"
        assert slow.poll() is None
        docker(
            "exec",
            h.app,
            "python",
            "-c",
            "from pathlib import Path; Path('/tmp/release-inflight').touch()",
        )
        out, err = slow.communicate(timeout=20)
        assert slow.returncode == 0, err
        assert json.loads(out)[0]["status"] == 200
        assert json.loads(out)[0]["backend"] == "test-blue"
        until(lambda: deploy.backend_sessions(h.control("show stat"), "test_blue") == 0, 20)
        assert deploy.parse_routes(
            h.control("show map /usr/local/etc/haproxy/maps/routes.map")
        ) == before | {"test": "test_green"}
    finally:
        if slow.poll() is None:
            docker(
                "exec",
                h.app,
                "python",
                "-c",
                "from pathlib import Path; Path('/tmp/release-inflight').touch()",
            )
            slow.communicate(timeout=40)


@pytest.fixture
def runtime(tmp_path):
    requested = os.environ.get("MATE_TEST_WRITER_RUNTIME")
    if requested in (None, "0"):
        pytest.skip(
            "Exact-JAR workload excluded: explicit MATE_TEST_WRITER_RUNTIME=1 and artifact inputs required"
        )
    assert requested == "1", "MATE_TEST_WRITER_RUNTIME must be exactly 0 or 1"
    old = Path(os.environ["MATE_TEST_OLD_JAR"])
    new = Path(os.environ["MATE_TEST_NEW_JAR"])
    backend = Path(os.environ["MATE_TEST_BACKEND_CHECKOUT"])
    for path, checksum in ((old, OLD_SHA), (new, NEW_SHA)):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == checksum
    with zipfile.ZipFile(old) as a, zipfile.ZipFile(new) as b:
        libs = [n for n in a.namelist() if n.startswith("BOOT-INF/lib/") and n.endswith(".jar")]
        assert len(libs) == 174
        assert libs == [
            n for n in b.namelist() if n.startswith("BOOT-INF/lib/") and n.endswith(".jar")
        ]
        assert all(a.read(n) == b.read(n) for n in libs)
        classes = [
            n
            for n in a.namelist()
            if n.startswith("BOOT-INF/classes/")
            and n.endswith(".class")
            and any(
                part in n
                for part in (
                    "AsyncConfig",
                    "NaraSourcePayloadJobDispatcher",
                    "NaraSourcePayloadJobCoordinator",
                    "SourcePayloadJobFinalizer",
                )
            )
        ]
        assert len(classes) == 18
        assert all(a.read(n) == b.read(n) for n in classes)
    config = tmp_path / "application-test.yml"
    (tmp_path / "logback.xml").write_text(
        '<configuration><appender name="STDOUT" class="ch.qos.logback.core.ConsoleAppender"><encoder><pattern>%d %level %logger - %msg%n</pattern></encoder></appender><root level="INFO"><appender-ref ref="STDOUT"/></root></configuration>'
    )
    config.write_bytes((backend / "mate-api/src/test/resources/application-test.yml").read_bytes())
    prefix = "mat276-runtime-" + uuid.uuid4().hex[:12]
    db, client = prefix + "-db", prefix + "-client"
    created = []
    evidence = {
        "old_jar": OLD_SHA,
        "new_jar": NEW_SHA,
        "events": [],
        "old_source": "f3e8f8d55a4827230269d5a0e5f6da195deebd2d",
        "new_source": "98314a1ba31c0086a31b2cf44ddf2148b070afdd",
        "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest(),
        "published_candidate_equivalence": "not asserted; supplied local QC artifact",
    }
    assert (
        subprocess.check_output(["git", "-C", str(backend), "rev-parse", "HEAD"], text=True).strip()
        == evidence["new_source"]
    )

    def sql(statement, role="postgres"):
        return docker(
            "exec",
            "-i",
            db,
            "psql",
            "-X",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            role,
            "-d",
            "mate_test",
            input=statement,
        )

    def start(jar, name):
        created.append(name)
        evidence["events"].append(["start-" + name.rsplit("-", 1)[1], time.time()])
        return docker(
            "run",
            "-d",
            "--name",
            name,
            "--pull=never",
            "--platform=linux/arm64",
            "--init",
            "--network",
            "container:" + db,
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
            "--tmpfs",
            "/tmp:rw,nosuid,size=256m,mode=1777",
            "--mount",
            f"type=bind,src={jar},dst=/app/app.jar,readonly",
            "--mount",
            f"type=bind,src={tmp_path},dst=/fixture,readonly",
            "-e",
            "AWS_EC2_METADATA_DISABLED=true",
            "--entrypoint",
            "java",
            JAVA,
            "-XX:MaxRAMPercentage=65.0",
            "-XX:+ExitOnOutOfMemoryError",
            "-jar",
            "/app/app.jar",
            "--logging.config=file:/fixture/logback.xml",
            "--spring.profiles.active=test",
            "--spring.config.additional-location=file:/fixture/",
            "--spring.datasource.url=jdbc:postgresql://127.0.0.1:5432/mate_test",
            "--spring.datasource.username=mate_test_app",
            "--spring.datasource.password=synthetic",
            "--spring.flyway.enabled=true",
            "--server.shutdown=graceful",
            "--mate.source-payload.async-concurrency=1",
            "--mate.source-payload.async-queue-capacity=2",
        )

    def request(path, body=None):
        script = "import urllib.request,sys; r=urllib.request.Request('http://127.0.0.1:8080'+sys.argv[1], data=sys.argv[2].encode() or None,headers={'Content-Type':'application/json'}); print(urllib.request.urlopen(r,timeout=10).read().decode())"
        return json.loads(
            docker(
                "exec",
                client,
                "python",
                "-c",
                script,
                path,
                json.dumps(body) if body else "",
            )
        )

    def ready(name):
        info = json.loads(docker("inspect", name))[0]
        assert info["State"]["Running"], docker("logs", "--tail", "35", name)
        try:
            return request("/actuator/health/readiness")["status"] == "UP"
        except subprocess.CalledProcessError:
            return False

    try:
        created.append(db)
        docker(
            "run",
            "-d",
            "--name",
            db,
            "--pull=never",
            "--network=none",
            "--tmpfs",
            "/var/lib/postgresql/data:rw,nosuid,size=512m",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            "-e",
            "POSTGRES_DB=mate_test",
            "postgres@sha256:d81f7b51697014367236d07ec58b54153fc28f828b72bf247fe5c7487520bcb0",
        )
        until(
            lambda: (
                subprocess.run(
                    ["docker", "exec", db, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                    capture_output=True,
                ).returncode
                == 0
            ),
            30,
        )
        sql(
            "CREATE ROLE mate_test_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS; ALTER DATABASE mate_test OWNER TO mate_test_app; GRANT ALL ON SCHEMA public TO mate_test_app;"
        )
        created.append(client)
        docker(
            "run",
            "-d",
            "--name",
            client,
            "--pull=never",
            "--network",
            "container:" + db,
            "python@sha256:c6ead215bfd31f1e433d968853b7a769989117115b728874824e6c0a27cb96fc",
            "sleep",
            "infinity",
        )
        old_name = prefix + "-old"
        start(old, old_name)
        until(lambda: ready(old_name))
        evidence["platform"] = "linux/arm64; native synthetic runtime, not deployed AMD64 image"
        evidence["java_image"] = json.loads(docker("image", "inspect", JAVA))[0]["Id"]
        evidence["postgres_image"] = json.loads(docker("inspect", db))[0]["Image"]
        yield SimpleNamespace(
            sql=sql,
            start=start,
            ready=ready,
            request=request,
            db=db,
            old=old_name,
            new=prefix + "-new",
            new_jar=new,
            evidence=evidence,
        )
    finally:
        for name in reversed(created):
            logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
            (tmp_path / (name + ".log")).write_text(logs.stdout + logs.stderr)
            state = subprocess.run(
                ["docker", "inspect", "--format", "{{json .State}}", name],
                capture_output=True,
                text=True,
            )
            (tmp_path / (name + ".state.json")).write_text(state.stdout)
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
        (tmp_path / "runtime-evidence.json").write_text(json.dumps(evidence, indent=2))
        for path, checksum in ((old, OLD_SHA), (new, NEW_SHA)):
            assert hashlib.sha256(path.read_bytes()).hexdigest() == checksum
        print("Runtime evidence:", tmp_path)


def wire_cutover(r, tmp_path, monkeypatch, work_timeout=300):
    """Transport seams only: isolated names, local journal and no registry/root install.

    The real run/wait/old_identity/guard/probe parser and SQL decide progression.
    HAProxy's network behavior is separately exercised above; this seam reports HTTP=0.
    """
    root = tmp_path / "controller"
    (root / "state").mkdir(parents=True)
    (root / "ops").mkdir()
    (root / "proxy/maps").mkdir(parents=True)
    route_file = root / "proxy/maps/routes.map"
    route_file.write_text("prod prod_blue\ntest test_blue\n")
    monkeypatch.setattr(deploy, "root_path", lambda *a, **k: None)
    monkeypatch.setattr(cutover, "read_private", lambda p, a: cutover.decode(p.read_text()))
    d = deploy.Deployment("test", root)
    h = cutover.TestCutover(d, deploy)
    refs = {
        "blue": deploy.REPOSITORY + "@sha256:" + OLD_SHA,
        "green": deploy.REPOSITORY + "@sha256:" + NEW_SHA,
    }
    names = {"blue": r.old, "green": r.new}
    routes = {"prod": "prod_blue", "test": "test_blue"}
    starts = []
    probes = []
    effects = []
    monkeypatch.setattr(d, "container", lambda slot: names[slot])

    def inspect(target):
        raw = json.loads(docker("inspect", target))[0]
        state = raw["State"]
        slot = "blue" if raw["Name"] == "/" + r.old else "green"
        return dict(
            id=raw["Id"],
            name=raw["Name"],
            image_id=raw["Image"],
            image=refs[slot],
            started=state["StartedAt"],
            pid=state["Pid"],
            restarts=raw["RestartCount"],
            policy=raw["HostConfig"]["RestartPolicy"],
            running=state["Running"],
            restarting=state["Restarting"],
            paused=state["Paused"],
            status=state["Status"],
            exit=state["ExitCode"],
            oom=state["OOMKilled"],
            error=state["Error"],
            project=names[slot],
            service="backend",
            environment=["MATE_ENVIRONMENT=test", None],
        )

    def running(slot):
        if slot == "green" and not starts:
            return False
        return inspect(names[slot])["running"]

    def install():
        h.install = {"initial_old": {"image": refs["blue"], "image_id": inspect(r.old)["image_id"]}}

    def command(*args):
        if args[0] == "pull":
            out = ""  # Supplied exact JAR; no claim this is a published OCI digest.
        elif args[0] == "image":
            out = json.loads(docker("image", "inspect", JAVA))[0]["Id"]
        else:
            assert args[0] in {"update", "kill"}
            if args[0] == "kill":
                assert probe()["pending_count"] == 0
                business_rows = r.sql("SELECT count(*) FROM bid_notice_license_limit_requirements")
                assert business_rows == "3"
                r.evidence["business_rows_visible_before_term"] = business_rows
                effects.append(["term", time.time()])
            out = docker(*args)
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    def switch(slot, recover):
        assert not recover
        routes["test"] = "test_" + slot
        route_file.write_text("prod prod_blue\ntest test_" + slot + "\n")

    def probe():
        result = cutover.probe_result(r.sql(cutover.SQL, "mate_test_app"))
        probes.append([time.time(), result])
        return result

    def topology(expected):
        actual = [inspect(name)["id"] for slot, name in names.items() if running(slot)]
        assert actual == expected

    def start(slot, image, prepared):
        assert prepared and not running("blue")
        result = probe()
        assert result["pending_count"] == result["other_app_sessions"] == 0
        effects.append(["candidate-start", time.time()])
        starts.append(r.start(r.new_jar, r.new))

    phase = h.phase
    monkeypatch.setattr(
        h, "phase", lambda seconds: phase(work_timeout if seconds == 300 else seconds)
    )
    monkeypatch.setattr(h, "installation", install)
    monkeypatch.setattr(h, "inspect", inspect)
    monkeypatch.setattr(h, "database", lambda: None)
    monkeypatch.setattr(h, "topology", topology)
    monkeypatch.setattr(h, "probe", probe)
    monkeypatch.setattr(d, "running", running)
    monkeypatch.setattr(d, "routes", lambda: routes.copy())
    monkeypatch.setattr(d, "docker", command)
    monkeypatch.setattr(d, "compose", lambda *a: None)
    monkeypatch.setattr(d, "switch", switch)
    monkeypatch.setattr(
        d,
        "proxy",
        lambda _: "# pxname,svname,scur,status\ntest_blue,BACKEND,0,UP\ntest_green,app,0,UP\n",
    )
    monkeypatch.setattr(d, "start", start)
    monkeypatch.setattr(deploy, "health_ready", lambda *a: r.ready(r.new))
    r.evidence.update(probes=probes, effects=effects)
    return h, refs["green"], starts, probes, effects


def accept(r, key):
    return r.request(
        "/internal/v1/nara/bid-notice-license-limits/source-payloads/ingest",
        {
            "source": "NARA",
            "operation": "getBidPblancListInfoLicenseLimit",
            "requestKey": key,
            "requestScope": "BID_NOTICE",
            "bidNtceNo": "MAT276SYNTHETIC",
            "bidNtceOrd": "00",
            "requestParams": {},
            "fetchedAt": "2026-10-26T01:00:00Z",
            "payloadJson": {
                "response": {
                    "header": {"resultCode": "00"},
                    "body": {
                        "items": {
                            "item": [
                                {
                                    "bidNtceNo": "MAT276SYNTHETIC",
                                    "bidNtceOrd": "00",
                                    "lmtGrpNo": "1",
                                    "lmtSno": "1",
                                    "licnsLmtNm": "synthetic-license",
                                }
                            ]
                        }
                    },
                }
            },
        },
    )


def long_finalizer(r):
    # Delay the actual app finalizer transaction, not an invented pending row.
    r.sql("""
INSERT INTO public.bid_notices(bid_ntce_no,bid_ntce_ord,notice_name,bid_type,status) VALUES ('MAT276SYNTHETIC','00','Synthetic runtime fixture','CONSTRUCTION','NORMAL');
CREATE TABLE public.fixture_commits(job_id bigint, observed_at timestamptz DEFAULT clock_timestamp());
GRANT INSERT, SELECT ON public.fixture_commits TO mate_test_app;
CREATE FUNCTION public.fixture_delay() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.status IN ('PROCESSED','PARTIALLY_PROCESSED','FAILED') AND OLD.status='PROCESSING' THEN
  IF NEW.request_key='mat276-slow' THEN PERFORM pg_sleep(45); END IF;
  INSERT INTO public.fixture_commits(job_id) VALUES (NEW.id);
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER fixture_delay BEFORE UPDATE ON public.nara_source_payload_processing_jobs
FOR EACH ROW EXECUTE FUNCTION public.fixture_delay();
""")
    accept(r, "mat276-slow")
    until(
        lambda: (
            r.sql(
                "SELECT count(*) FROM nara_source_payload_processing_jobs WHERE status='PROCESSING'"
            )
            == "1"
        ),
        20,
    )


def test_real_long_work_and_queue_finish_before_term_and_new_flyway(runtime, tmp_path, monkeypatch):
    r = runtime
    long_finalizer(r)
    accept(r, "mat276-queued-1")
    accept(r, "mat276-queued-2")
    assert (
        r.sql("SELECT count(*) FROM nara_source_payload_processing_jobs WHERE status='RECEIVED'")
        == "2"
    )
    began = time.time()
    h, image, starts, probes, effects = wire_cutover(r, tmp_path, monkeypatch)
    assert h.run(image) == "DEPLOYED"
    assert len(starts) == 1
    assert effects[0][0] == "term" and effects[1][0] == "candidate-start"
    assert effects[0][1] - began > 30
    assert any(p[1]["pending_count"] == 3 for p in probes)
    assert (
        r.sql("SELECT count(*) FROM nara_source_payload_processing_jobs WHERE status='PROCESSED'")
        == "3"
    )
    assert r.sql("SELECT count(*) FROM fixture_commits") == "3"
    assert r.sql("SELECT count(*) FROM bid_notice_license_limit_requirements") == "3"
    old = json.loads(docker("inspect", r.old))[0]
    assert old["State"]["Pid"] == 0 and old["State"]["ExitCode"] in {0, 143}
    assert not old["State"]["OOMKilled"] and old["HostConfig"]["Init"]
    final_commit_visible = next(t for t, p in probes if p["pending_count"] == 0)
    assert final_commit_visible < effects[0][1] < effects[1][1]
    r.evidence["old_final_state"] = old["State"]
    r.evidence["migration_version"] = r.sql(
        "SELECT version FROM flyway_schema_history ORDER BY installed_rank DESC LIMIT 1"
    )
    r.evidence["final_jobs"] = r.sql(
        "SELECT status,count(*) FROM nara_source_payload_processing_jobs GROUP BY status"
    )


def test_actual_rejected_submission_stays_pending_and_timeout_never_starts(
    runtime, tmp_path, monkeypatch
):
    r = runtime
    long_finalizer(r)
    for index in range(4):
        accept(r, "mat276-overflow-" + str(index))
    assert (
        r.sql("SELECT count(*) FROM nara_source_payload_processing_jobs WHERE status='RECEIVED'")
        == "4"
    )
    h, image, starts, probes, effects = wire_cutover(r, tmp_path, monkeypatch, work_timeout=4)
    with pytest.raises(RuntimeError):
        h.run(image)
    assert not starts and not effects
    assert h.journal.read()["phase"] == "work-draining"
    assert any(p["pending_count"] == 5 for _, p in probes)
    assert json.loads(docker("inspect", r.old))[0]["State"]["Running"]
    # Complete accepted queued tasks; rejected submissions remain RECEIVED (scheduler disabled).
    until(
        lambda: (
            r.sql(
                "SELECT count(*) FROM nara_source_payload_processing_jobs WHERE status='PROCESSED'"
            )
            == "3"
        ),
        60,
    )
    assert (
        r.sql("SELECT count(*) FROM nara_source_payload_processing_jobs WHERE status='RECEIVED'")
        == "2"
    )
    assert "TaskRejectedException" in docker("logs", r.old)
    # Future retry is also pending even with HTTP=0 and an idle executor.
    r.sql(
        "UPDATE nara_source_payload_processing_jobs SET status='RETRY_WAIT',next_retry_at=now()+interval '1 day' WHERE status='RECEIVED'"
    )
    assert cutover.probe_result(r.sql(cutover.SQL, "mate_test_app"))["pending_count"] == 2
    retry, image, retry_starts, _, retry_effects = wire_cutover(
        r, tmp_path / "retry", monkeypatch, work_timeout=4
    )
    with pytest.raises(RuntimeError):
        retry.run(image)
    assert not retry_starts and not retry_effects
    assert retry.journal.read()["phase"] == "work-draining"
