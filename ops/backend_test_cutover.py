"""Test-only writer barrier. No recovery, credentials, production imports or CLI overrides."""

import hashlib
import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import time
import uuid

CONTRACT = "test-source-job-drain/v1"
ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root"}
DB_IMAGE = (
    "postgres:16-bookworm@sha256:bb3e1a57e5407e0a5280b4211980a5e537f4abd234a87014ac979849a78dd825"
)
COLUMNS = [
    ["id", "int8", -1, True],
    ["payload_type", "varchar", 54, True],
    ["status", "varchar", 34, True],
    ["processing_token", "uuid", -1, False],
    ["processing_started_at", "timestamptz", -1, False],
    ["next_retry_at", "timestamptz", -1, False],
    ["item_count", "int4", -1, True],
    ["succeeded_item_count", "int4", -1, True],
    ["failed_item_count", "int4", -1, True],
    ["excluded_item_count", "int4", -1, True],
]
CHECKS = [
    [
        "chk_nara_source_payload_jobs_excluded_count_non_negative",
        "CHECK ((excluded_item_count >= 0))",
    ],
    ["chk_nara_source_payload_jobs_failed_count_non_negative", "CHECK ((failed_item_count >= 0))"],
    [
        "chk_nara_source_payload_jobs_failed_counts",
        "CHECK ((((status)::text <> 'FAILED'::text) OR (succeeded_item_count = 0)))",
    ],
    ["chk_nara_source_payload_jobs_item_count_non_negative", "CHECK ((item_count >= 0))"],
    [
        "chk_nara_source_payload_jobs_partial_counts",
        "CHECK ((((status)::text <> 'PARTIALLY_PROCESSED'::text) OR (((payload_type)::text = ANY ((ARRAY['PURCHASE_ITEM'::character varying, 'INDUSTRY_MASTER'::character varying])::text[])) AND (failed_item_count > 0)) OR (((payload_type)::text <> ALL ((ARRAY['PURCHASE_ITEM'::character varying, 'INDUSTRY_MASTER'::character varying])::text[])) AND (succeeded_item_count > 0) AND (failed_item_count > 0))))",
    ],
    [
        "chk_nara_source_payload_jobs_payload_type",
        "CHECK (((payload_type)::text = ANY ((ARRAY['PARTICIPATION_REGION'::character varying, 'BID_NOTICE_LIST'::character varying, 'LICENSE_LIMIT'::character varying, 'BASE_AMOUNT'::character varying, 'PURCHASE_ITEM'::character varying, 'BID_RESULT'::character varying, 'INDUSTRY_MASTER'::character varying])::text[])))",
    ],
    [
        "chk_nara_source_payload_jobs_processed_counts",
        "CHECK ((((status)::text <> 'PROCESSED'::text) OR (failed_item_count = 0)))",
    ],
    [
        "chk_nara_source_payload_jobs_processing_owner",
        "CHECK (((((status)::text = 'PROCESSING'::text) AND (processing_token IS NOT NULL) AND (processing_started_at IS NOT NULL)) OR (((status)::text <> 'PROCESSING'::text) AND (processing_token IS NULL) AND (processing_started_at IS NULL))))",
    ],
    [
        "chk_nara_source_payload_jobs_retry_time",
        "CHECK (((((status)::text = 'RETRY_WAIT'::text) AND (next_retry_at IS NOT NULL)) OR (((status)::text <> 'RETRY_WAIT'::text) AND (next_retry_at IS NULL))))",
    ],
    [
        "chk_nara_source_payload_jobs_status",
        "CHECK (((status)::text = ANY ((ARRAY['RECEIVED'::character varying, 'PROCESSING'::character varying, 'RETRY_WAIT'::character varying, 'PROCESSED'::character varying, 'PARTIALLY_PROCESSED'::character varying, 'FAILED'::character varying])::text[])))",
    ],
    [
        "chk_nara_source_payload_jobs_succeeded_count_non_negative",
        "CHECK ((succeeded_item_count >= 0))",
    ],
    [
        "chk_nara_source_payload_jobs_terminal_counts",
        "CHECK ((((status)::text <> ALL ((ARRAY['PROCESSED'::character varying, 'PARTIALLY_PROCESSED'::character varying])::text[])) OR (item_count = ((succeeded_item_count + failed_item_count) + excluded_item_count))))",
    ],
]
FINGERPRINT = "f11bd2cdf1e55ee89002b2190244a617d220c2427c4cf08669879587eaddaaf2"


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RuntimeError("Duplicate state/output key.")
        result[key] = value
    return result


def decode(text):
    return json.loads(text, object_pairs_hook=unique)


def require(condition):
    if not condition:
        raise RuntimeError("Test writer barrier refused; protected evidence requires review.")


def sha(value):
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def container_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def canonical_hash():
    return hashlib.sha256(
        json.dumps(
            {"columns": sorted(COLUMNS), "checks": CHECKS}, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


# Fixed literals only: no caller input, DB data, identifiers or installation fields enter SQL.
def sql_literal(value):
    return "'" + value.replace("'", "''") + "'"


COLUMN_VALUES = ",\n".join(
    f"({sql_literal(name)},{sql_literal(kind)},{mod},{str(required).lower()})"
    for name, kind, mod, required in COLUMNS
)
CHECK_VALUES = ",\n".join(
    f"({sql_literal(name)},{sql_literal(definition)})" for name, definition in CHECKS
)
SQL = (
    r"""BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='5s';
SET LOCAL lock_timeout='1s';
SET LOCAL idle_in_transaction_session_timeout='5s';
SET LOCAL search_path=pg_catalog;
SET LOCAL row_security=off;
-- Acquire the relation lock before the first RR snapshot/catalog validation.
LOCK TABLE ONLY public.nara_source_payload_processing_jobs IN ACCESS SHARE MODE;
SELECT (current_database()='mate_test' AND session_user='mate_test_app'
 AND current_user='mate_test_app' AND current_setting('transaction_read_only')='on'
 AND current_setting('transaction_isolation')='repeatable read'
 AND current_setting('server_version_num')::integer / 10000 = 16
 AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=current_user
 AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
 AND NOT rolreplication AND NOT rolbypassrls)) AS identity_valid \gset
WITH relation AS (
 SELECT c.* FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='public' AND c.relname='nara_source_payload_processing_jobs'
), expected_columns(name,kind,mod,required) AS (VALUES
"""
    + COLUMN_VALUES
    + r"""
), expected_checks(name,definition) AS (VALUES
"""
    + CHECK_VALUES
    + r"""
)
SELECT (EXISTS (SELECT 1 FROM relation r JOIN pg_catalog.pg_roles owner ON owner.oid=r.relowner
 WHERE r.relkind='r' AND r.relpersistence='p' AND NOT r.relispartition
 AND NOT r.relrowsecurity AND NOT r.relforcerowsecurity AND owner.rolname='mate_test_app'
 AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_inherits WHERE inhrelid=r.oid OR inhparent=r.oid))
 AND NOT EXISTS (
 SELECT 1 FROM expected_columns e WHERE NOT EXISTS (
 SELECT 1 FROM pg_catalog.pg_attribute a JOIN relation r ON r.oid=a.attrelid
 JOIN pg_catalog.pg_type t ON t.oid=a.atttypid
 JOIN pg_catalog.pg_namespace n ON n.oid=t.typnamespace
 LEFT JOIN pg_catalog.pg_collation coll ON coll.oid=a.attcollation
 WHERE a.attname=e.name AND NOT a.attisdropped AND a.attnum>0
 AND n.nspname='pg_catalog' AND t.typname=e.kind AND t.typtype='b'
 AND a.atttypmod=e.mod AND a.attnotnull=e.required
 AND (a.attcollation=0 OR (coll.collname='default' AND coll.collnamespace=n.oid
 AND coll.collisdeterministic))))
 AND NOT EXISTS (
 SELECT 1 FROM expected_checks e WHERE NOT EXISTS (
 SELECT 1 FROM pg_catalog.pg_constraint c JOIN relation r ON r.oid=c.conrelid
 WHERE c.conname=e.name AND c.contype='c' AND c.convalidated AND c.conislocal
 AND c.coninhcount=0 AND NOT c.connoinherit
 AND pg_catalog.pg_get_constraintdef(c.oid,false)=e.definition))
 AND EXISTS (
 SELECT 1 FROM pg_catalog.pg_constraint c JOIN relation r ON r.oid=c.conrelid
 JOIN pg_catalog.pg_attribute a ON a.attrelid=r.oid AND a.attname='id'
 JOIN pg_catalog.pg_index i ON i.indexrelid=c.conindid
 WHERE c.contype='p' AND c.convalidated AND c.conkey=ARRAY[a.attnum]
 AND i.indisvalid AND i.indisready AND i.indisunique AND i.indisprimary)
) AS catalog_valid \gset
\if :identity_valid
\if :catalog_valid
SELECT pg_catalog.pg_stat_clear_snapshot() AS ignored \gset
SELECT count(*) AS sessions_before FROM pg_catalog.pg_stat_activity
 WHERE datname='mate_test' AND usename='mate_test_app' AND pid<>pg_catalog.pg_backend_pid() \gset
SELECT count(*) FILTER (WHERE status IS NULL OR status NOT IN
 ('RECEIVED','PROCESSING','RETRY_WAIT','PROCESSED','PARTIALLY_PROCESSED','FAILED')
 OR payload_type IS NULL OR payload_type NOT IN
 ('PARTICIPATION_REGION','BID_NOTICE_LIST','LICENSE_LIMIT','BASE_AMOUNT','PURCHASE_ITEM','BID_RESULT','INDUSTRY_MASTER')) AS unknown_count,
 count(*) FILTER (WHERE status IS NULL OR status NOT IN
 ('PROCESSED','PARTIALLY_PROCESSED','FAILED')) AS pending_count
 FROM ONLY public.nara_source_payload_processing_jobs \gset
SELECT pg_catalog.pg_stat_clear_snapshot() AS ignored \gset
SELECT json_build_object('schema',1,'identity_valid',true,'catalog_valid',true,
 'unknown_count',:unknown_count::bigint,'pending_count',:pending_count::bigint,
 'other_app_sessions',greatest(:sessions_before::bigint,(SELECT count(*) FROM pg_catalog.pg_stat_activity
 WHERE datname='mate_test' AND usename='mate_test_app' AND pid<>pg_catalog.pg_backend_pid())),
 'prepared_transactions',(SELECT count(*) FROM pg_catalog.pg_prepared_xacts WHERE database='mate_test'));
\else
SELECT '{"schema":1,"identity_valid":true,"catalog_valid":false,"unknown_count":0,"pending_count":0,"other_app_sessions":0,"prepared_transactions":0}';
\endif
\else
SELECT '{"schema":1,"identity_valid":false,"catalog_valid":false,"unknown_count":0,"pending_count":0,"other_app_sessions":0,"prepared_transactions":0}';
\endif
ROLLBACK;
SELECT 'ROLLED_BACK';
"""
)


class ObservedProbeRejection(RuntimeError):
    """A complete, rolled-back observation rejected the contract; never a retry permit."""


def probe_result(output):
    require(isinstance(output, str) and len(output.encode()) <= 4096)
    lines = output.splitlines()
    require(len(lines) == 2 and lines[1] == "ROLLED_BACK")
    value = decode(lines[0])
    require(
        isinstance(value, dict)
        and set(value)
        == {
            "schema",
            "identity_valid",
            "catalog_valid",
            "unknown_count",
            "pending_count",
            "other_app_sessions",
            "prepared_transactions",
        }
    )
    require(type(value["schema"]) is int and value["schema"] == 1)
    require(type(value["identity_valid"]) is bool and type(value["catalog_valid"]) is bool)
    for key in ("unknown_count", "pending_count", "other_app_sessions", "prepared_transactions"):
        require(type(value[key]) is int and 0 <= value[key] < 2**63)
    if not (
        value["identity_valid"]
        and value["catalog_valid"]
        and value["unknown_count"] == 0
        and value["prepared_transactions"] == 0
    ):
        raise ObservedProbeRejection("Completed test DB observation rejected the contract.")
    return value


def read_private(path, api):
    api.root_path(path, private=True)
    info = path.lstat()
    require(info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= 65536)
    return decode(path.read_text())


PHASES = {
    "preflight",
    "initial-probe-intent",
    "initial-probe-rejected",
    "prepared",
    "route-close-intent",
    "http-draining",
    "work-draining",
    "old-disable-restart-intent",
    "old-term-intent",
    "old-stopped",
    "completion-confirmed",
    "candidate-start-intent",
    "candidate-ready",
    "complete",
}


class Journal:
    def __init__(self, root, api):
        self.api = api
        self.path = root / "state/test-cutover.json"
        self.value = None

    def read(self):
        if not self.path.exists() and not self.path.is_symlink():
            return None
        value = read_private(self.path, self.api)
        require(
            isinstance(value, dict)
            and set(value)
            == {
                "schema",
                "operation",
                "phase",
                "image",
                "image_id",
                "old",
                "candidate",
                "routes",
                "receipt",
                "contract",
                "fingerprint",
            }
        )
        require(type(value["schema"]) is int and value["schema"] == 1)
        require(
            value["phase"] in PHASES and str(uuid.UUID(value["operation"])) == value["operation"]
        )
        self.api.validate_image(value["image"])
        require(value["contract"] == CONTRACT and value["fingerprint"] == FINGERPRINT)
        require(value["image_id"] is None or sha(value["image_id"]))
        if value["phase"] == "complete":
            validate_identity(value["old"])
            validate_identity(value["candidate"])
            require(value["candidate"]["image_id"] == value["image_id"])
            require(
                value["routes"]
                in (
                    {"test": t, "prod": p}
                    for t in ("test_blue", "test_green")
                    for p in ("prod_blue", "prod_green")
                )
            )
            require(
                probe_result(json.dumps(value["receipt"]) + "\nROLLED_BACK\n")["pending_count"] == 0
            )
            require(value["receipt"]["other_app_sessions"] == 0)
        return value

    def refuse_incomplete(self):
        value = self.read()
        require(value is None or value["phase"] == "complete")
        return value

    def begin(self, image):
        self.value = dict(
            schema=1,
            operation=str(uuid.uuid4()),
            phase="preflight",
            image=image,
            image_id=None,
            old=None,
            candidate=None,
            routes=None,
            receipt=None,
            contract=CONTRACT,
            fingerprint=FINGERPRINT,
        )
        self.write("preflight")

    def write(self, phase, **updates):
        require(phase in PHASES)
        if self.path.exists() or self.path.is_symlink():
            read_private(self.path, self.api)
        self.api.root_path(self.path.parent, directory=True)
        self.value.update(updates, phase=phase)
        self.api.atomic_write(self.path, json.dumps(self.value, sort_keys=True) + "\n")


IDENTITY_KEYS = {
    "id",
    "name",
    "image_id",
    "image",
    "started",
    "pid",
    "restarts",
    "policy",
    "running",
    "restarting",
    "paused",
    "status",
    "exit",
    "oom",
    "error",
    "project",
    "service",
    "environment",
}
INSPECT = """{"id":{{json .Id}},"name":{{json .Name}},"image_id":{{json .Image}},"image":{{json .Config.Image}},"started":{{json .State.StartedAt}},"pid":{{json .State.Pid}},"restarts":{{json .RestartCount}},"policy":{{json .HostConfig.RestartPolicy}},"running":{{json .State.Running}},"restarting":{{json .State.Restarting}},"paused":{{json .State.Paused}},"status":{{json .State.Status}},"exit":{{json .State.ExitCode}},"oom":{{json .State.OOMKilled}},"error":{{json .State.Error}},"project":{{json (index .Config.Labels "com.docker.compose.project")}},"service":{{json (index .Config.Labels "com.docker.compose.service")}},"environment":[{{range .Config.Env}}{{if eq . "MATE_ENVIRONMENT=test"}}{{json .}},{{end}}{{end}}null]}"""


def validate_identity(value):
    require(isinstance(value, dict) and set(value) == IDENTITY_KEYS)
    require(container_id(value["id"]) and sha(value["image_id"]))
    for key in ("pid", "restarts", "exit"):
        require(type(value[key]) is int and value[key] >= 0)
    for key in ("running", "restarting", "paused", "oom"):
        require(type(value[key]) is bool)
    for key in ("name", "image", "started", "status", "error", "project", "service"):
        require(isinstance(value[key], str))
    require(
        isinstance(value["policy"], dict) and set(value["policy"]) == {"Name", "MaximumRetryCount"}
    )
    require(value["policy"]["Name"] in {"no", "always", "unless-stopped", "on-failure"})
    require(type(value["policy"]["MaximumRetryCount"]) is int)
    require(value["environment"] in ([None], ["MATE_ENVIRONMENT=test", None]))


def alive(value):
    require(value["running"] and value["pid"] > 0 and value["status"] == "running")
    require(
        not value["restarting"] and not value["paused"] and not value["oom"] and not value["error"]
    )


class TestCutover:
    def __init__(self, deployment, api):
        require(deployment.environment == "test")
        self.d, self.api = deployment, api
        self.root = deployment.root
        self.journal = Journal(self.root, api)
        self.deadline = time.monotonic() + 2640
        self.phase_deadline = self.deadline
        deployment.command_timeout = self.timeout

    def timeout(self, maximum):
        remaining = min(self.deadline, self.phase_deadline) - time.monotonic()
        require(remaining > 0)
        return min(maximum, remaining)

    def phase(self, seconds):
        self.phase_deadline = min(self.deadline, time.monotonic() + seconds)

    def wait(self, predicate):
        while not predicate():
            time.sleep(self.timeout(1))
        self.timeout(1)

    def command(self, *args):
        result = self.d.docker(*args)
        require(result.returncode == 0 and not result.stderr)
        return result.stdout.strip()

    def inspect(self, target):
        result = decode(self.command("inspect", "--format", INSPECT, target))
        validate_identity(result)
        return result

    def installation(self):
        value = read_private(self.root / "state/test-cutover-installation.json", self.api)
        require(
            isinstance(value, dict)
            and set(value)
            == {
                "schema",
                "phase",
                "hashes",
                "database",
                "initial_old",
                "release_contract",
                "topology",
            }
        )
        require(
            type(value["schema"]) is int and value["schema"] == 1 and value["phase"] == "complete"
        )
        require(
            value["topology"]
            == {
                "http_only_haproxy": True,
                "no_external_writers": True,
                "scheduler_disabled": True,
                "runner_quiesced_for_install": True,
            }
        )
        require(set(value["hashes"]) == {"deploy.py", "backend_test_cutover.py"})
        for name, expected in value["hashes"].items():
            path = self.root / "ops" / name
            self.api.root_path(path)
            require(path.stat().st_gid == 0 and stat.S_IMODE(path.stat().st_mode) == 0o644)
            require(hashlib.sha256(path.read_bytes()).hexdigest() == expected)
        require(canonical_hash() == FINGERPRINT)
        validate_identity(value["database"])
        db = value["database"]
        alive(db)
        require(db["name"] == "/mate-test-postgres" and db["image"] == DB_IMAGE)
        require(db["project"] == "mate-test-db" and db["service"] == "postgres")
        release = value["initial_old"]
        require(
            isinstance(release, dict)
            and set(release)
            == {"image", "image_id", "contract", "artifact_verified", "normal_exit_codes"}
        )
        self.api.validate_image(release["image"])
        require(sha(release["image_id"]) and release["contract"] == CONTRACT)
        require(release["artifact_verified"] is True and release["normal_exit_codes"] == [0, 143])
        # This is an installation-time acceptance of the existing trusted Backend release
        # workflow's semantic contract, not a new per-release root digest registry.
        require(
            value["release_contract"]
            == {"contract": CONTRACT, "backend_ci_preserves_job_contract": True}
        )
        require(value["release_contract"]["backend_ci_preserves_job_contract"] is True)
        require(all(v is True for v in value["topology"].values()))
        self.install = value
        self.db = db

    def routes(self, closed=False):
        path = self.root / "proxy/maps/routes.map"
        self.api.root_path(path)
        expected = dict(self.original_routes)
        if closed:
            expected["test"] = "test_" + self.new
        require(self.d.routes() == self.api.parse_routes(path.read_text()) == expected)

    def database(self):
        require(self.inspect(self.db["id"]) == self.db)
        require(self.inspect("mate-test-postgres") == self.db)

    def topology(self, expected):
        # Only inspect test-named / test-labelled / approved test-image runtimes.
        ids = set()
        filters = [
            ("name=mate-test",),
            ("label=com.docker.compose.project=mate-test-blue",),
            ("label=com.docker.compose.project=mate-test-green",),
        ]
        filters.extend(
            ("ancestor=" + image_id,)
            for image_id in {self.old["image_id"], self.candidate_image_id}
        )
        for (query,) in filters:
            output = self.command(
                "ps", "--no-trunc", "--filter", query, "--format", "{{.ID}} {{.Names}}"
            )
            for line in output.splitlines():
                parts = line.split()
                require(len(parts) == 2 and container_id(parts[0]))
                # The same published image can also serve prod. Inventory its name only;
                # never inspect prod runtime/config or treat it as a test writer.
                if parts[1] in {"mate-prod-blue", "mate-prod-green"}:
                    require(query.startswith("ancestor="))
                    continue
                ids.add(parts[0])
        writers = set()
        for identifier in ids:
            require(container_id(identifier))
            info = self.inspect(identifier)
            # Existing test infrastructure has its own fixed names; app-labelled instances never exempt.
            if info["name"] in {"/mate-test-postgres", "/mate-test-mailpit"}:
                require(
                    info["service"] in {"postgres", "mailpit"} and info["environment"] == [None]
                )
                continue
            writers.add(identifier)
        require(writers == set(expected))

    def old_identity(self, *, stopped=False, disabled=False):
        current = self.inspect(self.old["id"])
        named = self.inspect(self.old["name"].lstrip("/"))
        require(current == named)
        mutable = {"running", "pid", "status", "exit", "policy"}
        require(all(current[key] == self.old[key] for key in IDENTITY_KEYS - mutable))
        expected_policy = {"Name": "no", "MaximumRetryCount": 0} if disabled else self.old["policy"]
        require(current["policy"] == expected_policy)
        if stopped:
            require(
                not current["running"] and current["pid"] == 0 and current["status"] == "exited"
            )
            require(current["exit"] in (0, 143))
        else:
            alive(current)
            require(current["pid"] == self.old["pid"])
        return current

    def probe(self):
        previous_deadline = self.phase_deadline
        self.phase_deadline = min(previous_deadline, time.monotonic() + 10)
        try:
            return self._probe()
        finally:
            self.phase_deadline = previous_deadline

    def _probe(self):
        self.database()
        args = [
            *self.api.DOCKER,
            "exec",
            "--interactive",
            "--user",
            "postgres",
            self.db["id"],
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
        ]
        output = bounded_probe(args, self.timeout(10))
        self.database()
        return probe_result(output)

    def guard(self, *, stopped=False, disabled=False):
        self.routes(closed=True)
        self.old_identity(stopped=stopped, disabled=disabled)
        require(not self.d.running(self.new))
        self.topology([] if stopped else [self.old["id"]])

    def run(self, image):
        self.api.validate_image(image)
        self.phase(930)
        for path in (self.root, self.root / "ops", self.root / "state"):
            self.api.root_path(path, directory=True)
        self.installation()
        previous = self.journal.refuse_incomplete()
        success = self.root / "state/test.json"
        if success.exists() or success.is_symlink():
            self.api.root_path(success, private=True)
        require(shutil.disk_usage(self.root).free >= 10 * 1024**3)
        # Pull may report progress on stderr; existing bounded Docker method checks its exit.
        self.d.docker("pull", image)
        image_id = self.command("image", "inspect", "--format", "{{.Id}}", image)
        require(sha(image_id))
        self.candidate_image_id = image_id
        self.original_routes = self.d.routes()
        self.old_slot = self.original_routes["test"].rsplit("_", 1)[1]
        self.new = "green" if self.old_slot == "blue" else "blue"
        self.routes()
        require(not self.d.running(self.new))
        self.old = self.inspect(self.d.container(self.old_slot))
        alive(self.old)
        require(self.old["name"] == "/" + self.d.container(self.old_slot))
        require(
            self.old["project"] == self.d.container(self.old_slot)
            and self.old["service"] == "backend"
        )
        require(self.old["environment"] == ["MATE_ENVIRONMENT=test", None])
        if previous:
            require(previous["candidate"] == self.old and previous["image"] == self.old["image"])
        else:
            initial = self.install["initial_old"]
            require(
                self.old["image"] == initial["image"]
                and self.old["image_id"] == initial["image_id"]
            )
        self.topology([self.old["id"]])
        self.d.compose(self.new, image, "config", "--quiet")
        self.phase(30)
        # Even a read-only exec can outlive its Docker client. Persist intent before
        # creating the first DB child; pull/config failures above remain retryable.
        self.journal.begin(image)
        self.journal.write(
            "initial-probe-intent", image_id=image_id, old=self.old, routes=self.original_routes
        )
        try:
            receipt = self.probe()  # Busy is permitted before closing HTTP.
        except ObservedProbeRejection:
            # Exit 0, empty stderr, valid records, ROLLBACK and DB identity were observed.
            # Keep incomplete state, but distinguish this from an unknown child outcome.
            self.journal.write("initial-probe-rejected")
            raise
        self.journal.write(
            "prepared",
            image_id=image_id,
            old=self.old,
            routes=self.original_routes,
            receipt=receipt,
        )
        self.routes()
        self.old_identity()
        require(not self.d.running(self.new))
        self.topology([self.old["id"]])
        self.phase(300)
        self.journal.write("route-close-intent")
        self.d.switch(self.new, recover=False)
        self.journal.write("http-draining")

        def http_done():
            self.guard()
            sessions = self.api.backend_sessions(self.d.proxy("show stat"), "test_" + self.old_slot)
            require(type(sessions) is int and sessions >= 0)
            return sessions == 0

        self.wait(http_done)
        self.phase(300)
        self.journal.write("work-draining")

        def work_done():
            self.guard()
            receipt = self.probe()
            self.journal.write("work-draining", receipt=receipt)
            return receipt["pending_count"] == 0

        self.wait(work_done)
        self.phase(900)
        self.guard()
        self.journal.write("old-disable-restart-intent")
        self.command("update", "--restart=no", self.old["id"])
        self.guard(disabled=True)
        self.journal.write("old-term-intent")
        self.old_identity(disabled=True)
        self.command("kill", "--signal=TERM", self.old["id"])

        def stopped():
            self.routes(closed=True)
            require(not self.d.running(self.new))
            current = self.inspect(self.old["id"])
            if current["running"]:
                self.old_identity(disabled=True)
                self.topology([self.old["id"]])
                return False
            self.guard(stopped=True, disabled=True)
            return True

        self.wait(stopped)
        self.journal.write("old-stopped")
        self.phase(30)

        def no_sessions():
            self.guard(stopped=True, disabled=True)
            receipt = self.probe()
            self.journal.write("old-stopped", receipt=receipt)
            return receipt["other_app_sessions"] == 0

        self.wait(no_sessions)
        self.phase(30)
        self.guard(stopped=True, disabled=True)
        receipt = self.probe()  # Fresh connection/snapshot AFTER session disappearance.
        require(receipt["pending_count"] == receipt["other_app_sessions"] == 0)
        self.guard(stopped=True, disabled=True)
        self.journal.write("completion-confirmed", receipt=receipt)
        require(self.command("image", "inspect", "--format", "{{.Id}}", image) == image_id)
        self.phase(180)
        self.journal.write("candidate-start-intent")
        self.guard(stopped=True, disabled=True)
        self.database()
        self.d.start(self.new, image, prepared=True)
        candidate = self.inspect(self.d.container(self.new))
        alive(candidate)
        require(candidate["image"] == image and candidate["image_id"] == image_id)
        require(candidate["name"] == "/" + self.d.container(self.new))
        require(
            candidate["project"] == self.d.container(self.new) and candidate["service"] == "backend"
        )
        require(candidate["environment"] == ["MATE_ENVIRONMENT=test", None])
        consecutive = 0

        def ready():
            nonlocal consecutive
            require(self.inspect(candidate["id"]) == candidate)
            require(self.inspect(self.d.container(self.new)) == candidate)
            self.old_identity(stopped=True, disabled=True)
            self.routes(closed=True)
            self.topology([candidate["id"]])
            consecutive = (
                consecutive + 1
                if self.api.health_ready(self.d.port_base + (self.new == "green"), self.timeout(3))
                else 0
            )
            return consecutive >= 3 and self.api.backend_up(
                self.d.proxy("show stat"), "test_" + self.new
            )

        self.wait(ready)
        self.phase(30)
        self.journal.write("candidate-ready", candidate=candidate)
        if success.exists() or success.is_symlink():
            self.api.root_path(success, private=True)
        self.api.atomic_write(
            success,
            json.dumps(
                {
                    "image": image,
                    "active": self.new,
                    "previous": self.old_slot,
                    "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            )
            + "\n",
        )
        self.journal.write("complete")
        return "DEPLOYED"


def bounded_probe(args, timeout):
    """Limit stdout/stderr while the child runs; killing exec client is UNKNOWN, not DB proof."""
    deadline = time.monotonic() + timeout
    output = bytearray()
    with subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=ENV
    ) as child:
        try:
            # SQL fits a pipe on the supported Linux host; multiplex stdin as well to avoid hangs.
            pending = memoryview(SQL.encode())
            with selectors.DefaultSelector() as selector:
                for stream, event in (
                    (child.stdin, selectors.EVENT_WRITE),
                    (child.stdout, selectors.EVENT_READ),
                    (child.stderr, selectors.EVENT_READ),
                ):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, event)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    require(remaining > 0)
                    events = selector.select(remaining)
                    require(bool(events))
                    for key, event in events:
                        stream = key.fileobj
                        if event == selectors.EVENT_WRITE:
                            sent = os.write(stream.fileno(), pending[:4096])
                            pending = pending[sent:]
                            if not pending:
                                selector.unregister(stream)
                                stream.close()
                        else:
                            chunk = os.read(stream.fileno(), 4097)
                            if not chunk:
                                selector.unregister(stream)
                                continue
                            require(stream is child.stdout)
                            output.extend(chunk)
                            require(len(output) <= 4096)
            require(child.wait(timeout=max(0.001, deadline - time.monotonic())) == 0)
        except BaseException:
            if child.poll() is None:
                child.kill()  # Only this local Docker CLI client, never container/DB children.
            child.wait(timeout=2)
            raise RuntimeError(
                "Test DB observation UNKNOWN; no retry or candidate start."
            ) from None
    return output.decode("utf-8", errors="strict")
