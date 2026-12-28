"""Prod-only maintenance coordination; no credentials, business SQL, or recovery CLI.

Loaded from a validated root-owned absolute path by deploy.py under the Backend
lock. Pipeline code is loaded the same way, never through cwd or PYTHONPATH.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path

PIPELINES_STATE = Path("/var/lib/mate-pipelines")
TERMINAL_PHASES = {"complete", "deferred-busy"}
SOURCE = "https://github.com/mate-pjt/mate-backend"
ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C"}
CONTAINER_SCOPE = re.compile(r"0::/system\.slice/docker-([0-9a-f]{64})\.scope(?:/|\n)")
PROD_DATABASE = {"name": "/mate-prod-postgres", "project": "mate-prod-db", "service": "postgres"}


def is_prod_database(info):
    """이 서버에서 도는 운영 DB인지 본다. 이름만 같거나 다른 폴더까지 보는 컨테이너는 인정하지 않는다."""
    sources = [mount.get("Source", "") for mount in info["mounts"]]
    config = [source for source in sources if source.startswith("/etc/mate/prod/postgres/")]
    volumes = [source for source in sources if source.startswith("/var/lib/docker/volumes/")]
    return (
        all(info[key] == value for key, value in PROD_DATABASE.items())
        and info["image"].startswith("mate-prod-postgres:")
        and bool(config)
        and len(config) + len(volumes) == len(sources)
    )


# A full gate with a different function, owner, trigger, or transaction identity
# is not this operation's gate. OIDs alone do not detect CREATE OR REPLACE.
GATE_IDENTITY_SQL = """
SELECT json_build_object(
 'triggers', COALESCE((SELECT json_agg(row_to_json(t) ORDER BY t.rel, t.oid)
 FROM (SELECT c.relname AS rel, t.oid::text, t.xmin::text, t.tgname, t.tgenabled,
 t.tgtype, t.tgfoid::text, t.tgattr::text, t.tgnargs, t.tgqual::text,
 octet_length(t.tgargs) AS argument_bytes, pg_get_triggerdef(t.oid) AS definition
 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
 WHERE NOT t.tgisinternal AND t.tgrelid IN
 ('public.dag_run'::regclass,'public.task_instance'::regclass)) t), '[]'::json),
 'function', (SELECT json_build_object('oid',p.oid::text,'xmin',p.xmin::text,
 'owner',r.rolname,'body',p.prosrc,'security_definer',p.prosecdef,
 'config',p.proconfig,'language',l.lanname,'result',p.prorettype::regtype::text)
 FROM pg_proc p JOIN pg_roles r ON r.oid=p.proowner
 JOIN pg_language l ON l.oid=p.prolang
 WHERE p.oid=to_regprocedure('mate_deployment.reject_admission()')));
"""
GATE_BODY = """BEGIN
  RAISE EXCEPTION 'Airflow deployment admission is closed' USING ERRCODE = '55000';
END"""
PAUSES_SQL = """SELECT COALESCE(json_object_agg(dag_id,is_paused), '{}'::json)
FROM public.dag;"""
# 실행 중에 pause하면 그 실행이 '진행 중'으로 남아 배포를 막는다. 실행이 없는 DAG만 멈추고,
# 멈추는 순간 새 실행이 생긴 DAG는 다시 켜서 끝까지 돌게 한다. 실행 사이의 틈이 1초도 안 되는
# DAG가 있어 0.1초마다 보고, 바꾼 것이 있으면 바로 끝내 scheduler가 볼 수 있게 한다.
# scheduler가 잡고 있는 행은 기다리지 않고 다음 차례에 다시 본다.
# 명령이 끊겨도 SQL은 서버에서 마저 돈다. 정한 시각이 지나면 시작하지 않고, 바꾸는 사이에
# 지났으면 되돌려서, 배포가 다시 켠 DAG를 뒤늦게 멈추지 못하게 한다.
PAUSE_FINISHED_SQL = """DO $$ BEGIN
FOR i IN 1..50 LOOP
 EXIT WHEN clock_timestamp() >= to_timestamp({until});
 UPDATE public.dag SET is_paused = NOT is_paused WHERE dag_id IN (
  SELECT d.dag_id FROM public.dag d
  WHERE d.dag_id IN ({names}) AND d.is_paused = (d.dag_id IN (
   SELECT dag_id FROM public.dag_run WHERE state IS NULL OR state NOT IN ('success','failed')))
  FOR NO KEY UPDATE SKIP LOCKED);
 IF FOUND THEN
  IF clock_timestamp() >= to_timestamp({until}) THEN RAISE EXCEPTION 'pause expired'; END IF;
  RETURN;
 END IF;
 PERFORM pg_sleep(0.1);
END LOOP;
END $$;"""
# 실행 기록 14일치로 계산하면 이 안에 97%가 모두 멈춘다. GitHub 배포 작업의 제한 시간은 75분이다.
IDLE_SECONDS = 1200
SQL_SECONDS = 15
# 멈추는 SQL의 유효 시간. 명령이 끊기는 때(SQL_SECONDS)보다 5초 먼저 끝난다.
PAUSE_SECONDS = 10
RESUME_ATTEMPTS = 5
# 이 시간 동안 사이트는 503이다. 안에 끝나지 않으면 배포 전으로 되돌린다.
HTTP_DRAIN_SECONDS = 60
IMAGE_INSPECT = """{"id":{{json .Id}},"os":{{json .Os}},"arch":{{json .Architecture}},
"digests":{{json .RepoDigests}},"labels":{{json .Config.Labels}}}"""
CONTAINER_INSPECT = """{"id":{{json .Id}},"name":{{json .Name}},
"image":{{json .Config.Image}},"image_id":{{json .Image}},
"running":{{json .State.Running}},"restarting":{{json .State.Restarting}},
"paused":{{json .State.Paused}},"pid":{{json .State.Pid}},
"started_at":{{json .State.StartedAt}},"finished_at":{{json .State.FinishedAt}},
"restart_count":{{json .RestartCount}},"hostname":{{json .Config.Hostname}},
"exit_code":{{json .State.ExitCode}},"oom":{{json .State.OOMKilled}},
"error":{{json .State.Error}},"status":{{json .State.Status}},
"health":{{with index .State "Health"}}{{json .Status}}{{else}}null{{end}},
"restart":{{json .HostConfig.RestartPolicy}},"user":{{json .Config.User}},
"read_only":{{json .HostConfig.ReadonlyRootfs}},"mounts":{{json .Mounts}},
"project":{{json (index .Config.Labels "com.docker.compose.project")}},
"service":{{json (index .Config.Labels "com.docker.compose.service")}}}"""
# Docker's Go template map rejects .State.Health when no healthcheck exists;
# index returns nil so the projection remains valid for Backend/probe/Airflow.
API_HEALTH = """import json
from urllib.request import urlopen
with urlopen('http://127.0.0.1:8080/api/v2/monitor/health', timeout=5) as response:
    value = json.load(response)
print(json.dumps({name: value[name]['status'] for name in
                  ('metadatabase', 'scheduler', 'dag_processor')}))
"""


def instant(value):
    """Compare Docker nanoseconds and PostgreSQL microseconds without float rounding."""
    match = re.fullmatch(
        r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)", value
    )
    if not match:
        raise RuntimeError("Unknown runtime timestamp.")
    whole = datetime.fromisoformat(match[1] + match[3].replace("Z", "+00:00"))
    return int(whole.timestamp()) * 10**9 + int((match[2] or "").ljust(9, "0"))


def probe_result(text, old_epoch, new_epoch):
    if len(text) > 1024 or len(text.splitlines()) != 1:
        raise RuntimeError("Unknown cutover probe output.")
    value = strict_json(text)
    if (
        not isinstance(value, dict)
        or set(value)
        != {"schema", "from_writer_epoch", "to_writer_epoch", "status", "incompatible_nonterminal"}
        or type(value["schema"]) is not int
        or value["schema"] != 1
        or not bounded_integer(value["from_writer_epoch"])
        or not bounded_integer(value["to_writer_epoch"])
        or value["from_writer_epoch"] != old_epoch
        or value["to_writer_epoch"] != new_epoch
        or not bounded_integer(value["incompatible_nonterminal"], 2**63 - 1)
        or value["status"] != ("safe" if value["incompatible_nonterminal"] == 0 else "busy")
    ):
        raise RuntimeError("Invalid cutover probe response.")
    return value


def strict_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON key.")
            result[key] = value
        return result

    return json.loads(text, object_pairs_hook=pairs)


def bounded_integer(value, maximum=65535):
    return type(value) is int and 0 <= value <= maximum


def image_policy(info, digest):
    """Validate only projected image fields; missing labels never imply rolling."""
    labels = info.get("labels") or {}
    if not isinstance(labels, dict) or any(not isinstance(v, str) for v in labels.values()):
        raise RuntimeError("Invalid image labels.")
    required = {
        "io.mate.deploy.schema",
        "io.mate.deploy.mode",
        "io.mate.deploy.writer-epoch",
        "io.mate.deploy.run-id",
        "io.mate.deploy.verify-attempt",
        "org.opencontainers.image.revision",
        "org.opencontainers.image.source",
    }
    if (
        info.get("os") != "linux"
        or info.get("arch") != "amd64"
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", info.get("id", ""))
        or digest not in (info.get("digests") or [])
        or not required <= labels.keys()
        or labels["io.mate.deploy.schema"] != "1"
        or labels["io.mate.deploy.mode"] not in {"rolling", "maintenance"}
        or labels["org.opencontainers.image.source"] != SOURCE
        or not re.fullmatch(r"[0-9a-f]{40}", labels["org.opencontainers.image.revision"])
    ):
        raise RuntimeError("Invalid verified image policy or identity.")
    values = {}
    for name, limit in (
        ("writer-epoch", 65535),
        ("run-id", 2**63 - 1),
        ("verify-attempt", 2**31 - 1),
    ):
        text = labels["io.mate.deploy." + name]
        if not isinstance(text, str) or not re.fullmatch(r"0|[1-9][0-9]{0,18}", text):
            raise RuntimeError("Invalid release policy integer.")
        value = int(text)
        if value > limit or (name != "writer-epoch" and value == 0):
            raise RuntimeError("Release policy integer out of range.")
        values[name.replace("-", "_")] = value
    return values | {
        "schema": 1,
        "mode": labels["io.mate.deploy.mode"],
        "source": labels["org.opencontainers.image.revision"],
        "image": digest,
        "image_id": info["id"],
    }


def validate_gate(value):
    """Fail closed on foreign/partial gates, including a replaced function body."""
    if not isinstance(value, dict) or set(value) != {"triggers", "function"}:
        raise RuntimeError("Unknown admission identity.")
    triggers, function = value["triggers"], value["function"]
    if triggers == [] and function is None:
        return value
    if (
        not isinstance(triggers, list)
        or (
            triggers
            and (len(triggers) != 2 or {t["rel"] for t in triggers} != {"dag_run", "task_instance"})
        )
        or not isinstance(function, dict)
        or function.get("owner") != "mate_airflow_admin"
        or function.get("body", "").strip() != GATE_BODY
        or function.get("security_definer") is not True
        or function.get("config") != ["search_path=pg_catalog"]
        or function.get("language") != "plpgsql"
        or function.get("result") != "trigger"
        or any(
            t.get("tgname") != "mate_deployment_admission"
            or t.get("tgenabled") != "A"
            or t.get("tgtype") != 31
            or t.get("tgattr") != ""
            or t.get("tgnargs") != 0
            or t.get("tgqual") is not None
            or t.get("argument_bytes") != 0
            or t.get("tgfoid") != function["oid"]
            for t in triggers
        )
    ):
        raise RuntimeError("Foreign or partial admission gate; operator inspection required.")
    return value


def websockets(text, backend):
    """HAProxy `show sess all`에서 이 backend에 붙은 연결마다 WebSocket인지 돌려준다."""
    return [
        re.search(r"(?m)^  txn=.* status=101 ", session) is not None
        for session in re.split(r"(?m)^(?=0x[0-9a-f]+: )", text)
        if re.search(rf"(?m)^  backend={backend} ", session)
    ]


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@contextlib.contextmanager
def locked(path, helper):
    helper.root_path(path, private=True)
    descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "r+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class StageExpired(RuntimeError):
    """단계 제한 시간이 끝나 명령을 시작하지 못했거나 실행 중에 끊었다."""


class CommandFailed(RuntimeError):
    """docker 명령이 끝났지만 실패로 답했다."""


class Journal:
    def __init__(self, root, helper):
        self.path = root / "state/prod-maintenance.json"
        self.helper = helper
        self.value = None

    def read(self):
        if self.path.exists() or self.path.is_symlink():
            self.helper.root_path(self.path, private=True)
            value = strict_json(self.path.read_text())
            if (
                not isinstance(value, dict)
                or type(value.get("schema")) is not int
                or value.get("schema") != 1
            ):
                raise RuntimeError("Unknown maintenance journal.")
            return value
        return None

    def refuse_incomplete(self):
        value = self.read()
        if value is not None and value.get("phase") not in TERMINAL_PHASES:
            raise RuntimeError("Incomplete prod operation; no automatic resume or rollback.")

    def write(self, phase, **fields):
        value = (self.value or {"schema": 1, "operation": uuid.uuid4().hex}) | fields
        value["phase"] = phase
        self.helper.atomic_write(self.path, json.dumps(value, sort_keys=True) + "\n")
        self.value = value


class PipelineGate:
    def __init__(self, root, helper, journal):
        self.root, self.helper, self.journal = root, helper, journal
        self.module = helper.load_sibling(root, "deploy_pipelines.py")
        self.path = PIPELINES_STATE / "deployment.json"
        self.original = self.record()
        if self.original.get("phase") != "ready":
            raise RuntimeError("Pipelines operation is incomplete.")
        auth = PIPELINES_STATE / "backend-auth.json"
        if auth.exists() or auth.is_symlink():
            helper.root_path(auth, private=True)
            if strict_json(auth.read_text()).get("phase") != "complete":
                raise RuntimeError("Backend authentication preparation is incomplete.")
        self.runtime = self.module.Deployment(self.original["image"], self.module.ENV)
        self.guarded = None

    def sql(self, statement):
        command = getattr(self, "command", None)
        if command is None:
            return self.runtime.sql(statement)
        return command(
            "exec",
            "-i",
            "mate-pipelines-metadata",
            "psql",
            "-X",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "mate_airflow_admin",
            "-d",
            "mate_airflow",
            stdin="SET statement_timeout='10s'; SET lock_timeout='3s';\n" + statement,
            timeout=SQL_SECONDS,
        ).strip()

    def record(self):
        self.helper.root_path(self.path, private=True)
        return strict_json(self.path.read_text())

    def identity(self):
        return validate_gate(strict_json(self.sql(GATE_IDENTITY_SQL)))

    def busy(self):
        value = self.sql(self.module.BUSY_SQL)
        if not re.fullmatch(r"0|[1-9][0-9]*", value):
            raise RuntimeError("Unknown Airflow busy count.")
        return int(value) != 0

    def pauses(self):
        value = strict_json(self.sql(PAUSES_SQL))
        if not isinstance(value, dict) or any(type(v) is not bool for v in value.values()):
            raise RuntimeError("Unknown DAG pause snapshot.")
        return value

    def names(self, dags):
        if any(not isinstance(i, str) or self.module.DAG_ID.fullmatch(i) is None for i in dags):
            raise RuntimeError("Unexpected DAG identifier; manual inspection required.")
        return ",".join(f"'{item}'" for item in dags)

    def pause_finished(self, dags):
        """배포가 멈추기로 한 DAG 중 실행이 끝난 것만 멈춘다. 바뀔 때까지 최대 5초 지켜본다."""
        if dags:
            until = int(time.time()) + PAUSE_SECONDS
            self.sql(PAUSE_FINISHED_SQL.format(names=self.names(dags), until=until))

    def resume(self, dags):
        """배포가 멈추기로 한 DAG만 다시 켠다. 닫힌 gate 아래에서는 부르지 않는다.

        같은 값을 쓰는 일이라 scheduler와 잠금이 겹쳐 실패하면 다시 해도 안전하다.
        """
        if not dags:
            return
        statement = f"UPDATE public.dag SET is_paused=false WHERE dag_id IN ({self.names(dags)});"
        for remaining in reversed(range(RESUME_ATTEMPTS)):
            try:
                self.sql(statement)
                return
            except RuntimeError:
                if not remaining:
                    raise

    def fence(self):
        if self.record() != self.original:
            raise RuntimeError("Pipelines checkpoint changed.")
        self.guarded = self.original | {
            "phase": "backend-maintenance",
            "backend_operation": self.journal.value["operation"],
        }
        self.module.atomic(self.path, self.guarded)

    def check_fence(self):
        if self.guarded is None or self.record() != self.guarded:
            raise RuntimeError("Pipelines fence ownership lost.")

    def restore_record(self):
        self.check_fence()
        self.module.atomic(self.path, self.original)

    def close(self, original):
        self.check_fence()
        if self.identity() != original:
            raise RuntimeError("Admission changed before close.")
        if original["triggers"]:
            if self.busy():
                raise RuntimeError("Closed admission is not idle.")
            return original, False
        script = (self.root / "ops/airflow_runtime/close_admission.sql").read_text()
        lock = "LOCK TABLE public.dag_run, public.task_instance IN ACCESS EXCLUSIVE MODE;"
        if script.count(lock) != 1 or script.count("COMMIT;") != 1:
            raise RuntimeError("Unknown admission close transaction layout.")
        # A competing close may commit between the precheck and this lock.
        # Compare the original catalog identity before replacing any gate object.
        encoded = json.dumps(original, sort_keys=True).replace("'", "''")
        identity_select = GATE_IDENTITY_SQL.strip().removesuffix(";").removeprefix("SELECT ")
        check = (
            "DO $owner$ BEGIN IF ("
            + identity_select
            + ")::jsonb <> '"
            + encoded
            + "'::jsonb THEN RAISE EXCEPTION 'Admission ownership changed'; "
            "END IF; END $owner$;\n"
        )
        script = script.replace(lock, lock + "\n" + check)
        # Receive the identity in the same transaction that installs the gate.
        # A lost command response never authorizes a later open.
        script = script.replace("COMMIT;", GATE_IDENTITY_SQL + "\nCOMMIT;")
        result = subprocess.run(
            [
                *self.module.DOCKER,
                "exec",
                "-i",
                "mate-pipelines-metadata",
                "psql",
                "-X",
                "-qAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "mate_airflow_admin",
                "-d",
                "mate_airflow",
            ],
            input=script,
            capture_output=True,
            text=True,
            env=ENV,
            timeout=getattr(self, "timeout", lambda ceiling: ceiling)(30),
        )
        if result.returncode:
            # Only an attached, exited psql reporting the fixed idle check can
            # prove the gate transaction was rolled back. Timeout is unknown.
            if (
                result.returncode == 3
                and "ERROR:  Deployment deferred: metadata is not idle" in result.stderr
                and self.identity() == original
            ):
                self.check_fence()
                return None, False
            raise RuntimeError("Admission close outcome unknown; inspect durable state.")
        owned = validate_gate(strict_json(result.stdout))
        if not owned["triggers"] or self.identity() != owned or self.busy():
            raise RuntimeError("Could not prove owned closed idle admission.")
        return owned, True

    def open_owned(self, owned):
        self.check_fence()
        if not owned["triggers"] or self.identity() != owned:
            raise RuntimeError("Admission ownership lost; refusing to open.")
        # The ownership check and DROP must share the same table locks.
        # Exact, validated identity is encoded as a SQL string generated by root.
        encoded = json.dumps(owned, sort_keys=True).replace("'", "''")
        identity_select = GATE_IDENTITY_SQL.strip().removesuffix(";").removeprefix("SELECT ")
        check = (
            "DO $owner$ BEGIN IF ("
            + identity_select
            + ")::jsonb <> '"
            + encoded
            + "'::jsonb THEN RAISE EXCEPTION 'Admission ownership changed'; "
            "END IF; END $owner$;\n"
        )
        script = (self.root / "ops/airflow_runtime/open_admission.sql").read_text()
        script = script.replace(
            "DROP TRIGGER mate_deployment_admission ON public.dag_run;",
            check + "DROP TRIGGER mate_deployment_admission ON public.dag_run;",
        )
        self.sql(script)
        if self.identity()["triggers"]:
            raise RuntimeError("Admission did not reopen.")


class Production:
    """Only this class dispatches prod; test never constructs it or reads prod state."""

    def __init__(self, deployment, helper):
        self.deployment, self.h, self.root = deployment, helper, deployment.root
        self.journal = Journal(self.root, helper)
        self.ledger_path = self.root / "state/prod-release.json"
        self.sequence = 0
        self.deadline = None
        self.deployment.command_timeout = self.timeout

    @contextlib.contextmanager
    def stage(self, seconds):
        previous = self.deadline
        self.deadline = min(previous or float("inf"), time.monotonic() + seconds)
        try:
            yield
        finally:
            self.deadline = previous

    def timeout(self, ceiling):
        remaining = (
            ceiling if self.deadline is None else min(ceiling, self.deadline - time.monotonic())
        )
        if remaining <= 0:
            raise StageExpired("Maintenance stage timed out; no automatic recovery.")
        return remaining

    def wait_until(self, predicate, seconds, interval=2):
        def within_budget():
            if self.deadline is not None and time.monotonic() >= self.deadline:
                return False
            return predicate()

        return self.h.wait_until(within_budget, self.timeout(seconds), interval)

    def read(self, path):
        self.h.root_path(path, private=True)
        return strict_json(path.read_text())

    def save(self, path, value):
        self.h.atomic_write(path, json.dumps(value, sort_keys=True) + "\n")

    def command(self, *args, timeout=30, stdin=None, quiet_stderr=False):
        try:
            result = subprocess.run(
                [*self.h.DOCKER, *args],
                capture_output=True,
                text=True,
                input=stdin,
                env=ENV,
                timeout=self.timeout(timeout),
            )
        except (OSError, subprocess.TimeoutExpired) as failure:
            message = "Command outcome unknown; inspect durable prod state."
            expired = self.deadline is not None and time.monotonic() >= self.deadline
            if isinstance(failure, subprocess.TimeoutExpired) and expired:
                raise StageExpired(message) from None
            raise RuntimeError(message) from None
        if result.returncode or (quiet_stderr and result.stderr):
            raise CommandFailed("Prod command failed; sensitive output suppressed.")
        return result.stdout

    def inspect(self, identity):
        return strict_json(self.command("inspect", "--format", CONTAINER_INSPECT, identity))

    def image(self, image):
        return strict_json(self.command("image", "inspect", "--format", IMAGE_INSPECT, image))

    def validate_installation(self):
        for name in (
            "deploy.py",
            "backend_maintenance.py",
            "compose/backend.yaml",
            "runtime/logback-spring.xml",
        ):
            self.h.root_path(self.root / "ops" / name)
        self.h.root_path(self.root / "state", directory=True, private=True)
        self.h.root_path(self.root / "proxy/maps/routes.map", private=True)

    def prepare_compose(self, slot, policy):
        result = self.deployment.compose(slot, policy["image"], "config", "--format", "json")
        config = strict_json(result.stdout)
        services = config.get("services", {})
        if set(services) != {"backend"}:
            raise RuntimeError("Unexpected Backend Compose services.")
        service = services["backend"]
        if (
            service.get("image") != policy["image"]
            or service.get("container_name") != self.deployment.container(slot)
            or service.get("network_mode") != "host"
            or service.get("user") != "10001:10001"
            or service.get("read_only") is not True
            or service.get("init") is not True
            or service.get("entrypoint") is not None
            or service.get("privileged", False)
            or service.get("ports")
            or service.get("env_file")
            or service.get("cap_drop") != ["ALL"]
            or service.get("security_opt") != ["no-new-privileges:true"]
        ):
            raise RuntimeError("Prepared Compose security contract differs.")
        mounts = service.get("volumes", [])
        expected = {
            "/run/identity": "/etc/mate/prod/identity",
            "/run/rds-ca-bundle.pem": "/etc/mate/rds-ca-bundle.pem",
            "/run/mate/logback-spring.xml": str(self.root / "ops/runtime/logback-spring.xml"),
        }
        if len(mounts) != len(expected) or any(
            mount.get("type") != "bind"
            or mount.get("read_only") is not True
            or mount.get("bind", {}).get("create_host_path", False)
            or expected.get(mount.get("target")) != mount.get("source")
            for mount in mounts
        ):
            raise RuntimeError("Prepared Compose mount contract differs.")

    def release(self, policy):
        value = self.read(self.ledger_path)
        if (
            value.get("schema") != 1
            or value.get("phase") != "complete"
            or not bounded_integer(value.get("writer_epoch_floor"))
            or not bounded_integer(value.get("run_id"), 2**63 - 1)
            or value.get("topology") != "compose-slots-only"
            or value.get("active") not in {"blue", "green"}
        ):
            raise RuntimeError("Explicit completed release/topology adoption required.")
        self.h.validate_image(value.get("image", ""))
        floor = value["writer_epoch_floor"]
        if (
            policy["writer_epoch"] < floor
            or policy["run_id"] < value["run_id"]
            or (policy["run_id"] == value["run_id"] and policy["image"] != value["image"])
            or (policy["writer_epoch"] > floor and policy["mode"] != "maintenance")
        ):
            raise RuntimeError("Stale release or incompatible rolling epoch refused.")
        if policy["image"] == value["image"] and any(
            policy[key] != value.get(key)
            for key in ("run_id", "source", "image_id", "verify_attempt")
        ):
            raise RuntimeError("Completed digest policy mismatch.")
        return value

    def routes(self, expected=None):
        routes = self.deployment.routes()
        if self.h.parse_routes((self.root / "proxy/maps/routes.map").read_text()) != routes:
            raise RuntimeError("Disk/runtime route mismatch.")
        if expected is not None and routes != expected:
            raise RuntimeError("Routing changed during maintenance.")
        return routes

    def containers(self):
        return [self.inspect(i) for i in self.command("ps", "-aq", "--no-trunc").split()]

    def writer_inventory(self, expected):
        # `docker run --rm` 같은 임시 컨테이너가 목록을 읽는 사이 사라지면 docker 명령이 실패한다.
        # 건너뛰지 않고 처음부터 다시 세어, 한 번은 빠짐없이 확인해야 통과한다.
        for _ in range(2):
            try:
                return self._writer_inventory(expected)
            except CommandFailed:
                time.sleep(self.timeout(1))
        return self._writer_inventory(expected)

    def _writer_inventory(self, expected):
        """Verify adopted topology, identity mounts, and uid/JVM process containment.

        Initial adoption must establish that no out-of-contract writer exists.
        This is drift detection, not a claim to identify arbitrary root programs.
        No command line or environment is persisted.
        """
        containers = self.containers()
        prod = {}
        permitted_pids = set()
        for info in containers:
            name = info["name"].removeprefix("/")
            is_backend = name in {
                f"mate-{env}-{slot}" for env in ("prod", "test") for slot in ("blue", "green")
            }
            prod_mount = any(
                m.get("Source", "").startswith("/etc/mate/prod") for m in info["mounts"]
            )
            backend_image = info["image"].startswith(self.h.REPOSITORY)
            if info["running"] or info["restarting"] or info["pid"]:
                if (
                    (prod_mount or backend_image or name.startswith("mate-prod-"))
                    and not is_backend
                    and not is_prod_database(info)
                ):
                    raise RuntimeError("Unmanaged Backend writer container.")
                # Account for processes in non-Backend containers regardless of
                # user naming; host uid 10001 and JVMs remain restricted.
                if not is_backend:
                    pids = self.command("top", info["id"], "-eo", "pid").splitlines()
                    if not pids or pids[0].strip() != "PID":
                        raise RuntimeError("Unknown process inventory.")
                    permitted_pids.update(int(p.strip()) for p in pids[1:])
                if is_backend:
                    if info["project"] != name or info["service"] != "backend":
                        raise RuntimeError("Backend container ownership drift.")
                    if info["paused"] or info["restarting"] or not info["running"]:
                        raise RuntimeError("Backend container state is unknown.")
                    if name.startswith("mate-test-") and prod_mount:
                        raise RuntimeError("Test container has prod identity access.")
                    pids = self.command("top", info["id"], "-eo", "pid").splitlines()
                    if not pids or pids[0].strip() != "PID":
                        raise RuntimeError("Unknown process inventory.")
                    permitted_pids.update(int(p.strip()) for p in pids[1:])
                    if name.startswith("mate-prod-"):
                        prod[info["id"]] = info["image_id"]
        if prod != expected:
            raise RuntimeError("Active prod writer inventory differs from adopted slots.")
        # 위에서 하나라도 잘못된 컨테이너가 있으면 멈췄으므로, 실행 중인 것은 모두 확인한 컨테이너다.
        checked = {info["id"] for info in containers if info["running"]}
        for process in Path("/proc").iterdir():
            if not process.name.isdigit():
                continue
            try:
                uid = process.stat().st_uid
                comm = (process / "comm").read_text().strip()
                if (uid != 10001 and comm != "java") or int(process.name) in permitted_pids:
                    continue
                # 컨테이너 상태 점검은 top으로 목록을 읽은 뒤에도 잠깐 떴다 사라진다.
                # 확인한 컨테이너의 프로세스인지 cgroup으로 가리고, 모르는 형식이면 거부한다.
                scope = CONTAINER_SCOPE.match((process / "cgroup").read_text())
            except (FileNotFoundError, ProcessLookupError):
                continue
            if scope is None or scope.group(1) not in checked:
                raise RuntimeError("Unmanaged runtime process; review writer topology.")

    def backend_identity(self, slot, image, image_id, container_id=None):
        info = self.inspect(self.deployment.container(slot))
        if (
            info["name"] != "/" + self.deployment.container(slot)
            or info["project"] != self.deployment.container(slot)
            or info["service"] != "backend"
            or info["image"] != image
            or info["image_id"] != image_id
            or (container_id is not None and info["id"] != container_id)
            or not info["running"]
            or info["restarting"]
            or info["paused"]
            or info["pid"] <= 0
            or info["user"] != "10001:10001"
            or not info["read_only"]
        ):
            raise RuntimeError("Backend runtime identity mismatch.")
        expected_mounts = {
            "/run/identity": "/etc/mate/prod/identity",
            "/run/rds-ca-bundle.pem": "/etc/mate/rds-ca-bundle.pem",
            "/run/mate/logback-spring.xml": str(self.root / "ops/runtime/logback-spring.xml"),
        }
        binds = {}
        for mount in info["mounts"]:
            if mount["Type"] == "tmpfs" and mount["Destination"] == "/tmp":
                continue
            if mount["Type"] != "bind" or mount["RW"]:
                raise RuntimeError("Unexpected Backend mount.")
            binds[mount["Destination"]] = mount["Source"]
        if binds != expected_mounts:
            raise RuntimeError("Backend mount identity mismatch.")
        return info

    def pipeline_inventory(self, gate, expected=None):
        identifiers = self.command(
            "ps", "-aq", "--no-trunc", "--filter", "label=com.docker.compose.project=mate-pipelines"
        ).split()
        containers = {}
        runtime_image_id = self.image(gate.original["image"])["id"]
        for identifier in identifiers:
            info = self.inspect(identifier)
            service = info["service"]
            if (
                service not in {"api", "scheduler", "processor", "metadata"}
                or service in containers
                or info["name"] != "/mate-pipelines-" + service
                or info["project"] != "mate-pipelines"
                or info["paused"]
                or info["restarting"]
            ):
                raise RuntimeError("Pipelines container identity/state drift.")
            if service != "scheduler" and (not info["running"] or info["pid"] <= 0):
                raise RuntimeError("Pipelines companion process is not running.")
            if service == "metadata":
                if info["image"] != gate.module.METADATA_IMAGE or info["health"] != "healthy":
                    raise RuntimeError("Metadata runtime is not healthy.")
            elif (
                info["image"] != gate.original["image"]
                or info["image_id"] != runtime_image_id
                or info["user"] != "50000:0"
                or info["read_only"] is not True
            ):
                raise RuntimeError("Pipelines image/security identity drift.")
            containers[service] = info
        if set(containers) != {"api", "scheduler", "processor", "metadata"}:
            raise RuntimeError("Incomplete Pipelines runtime.")
        if expected is not None and {k: v["id"] for k, v in containers.items()} != expected:
            raise RuntimeError("Pipelines containers changed during maintenance.")
        return containers

    def pipeline_metadata_ready(self, gate):
        if (
            gate.sql("SELECT count(*) FROM public.import_error;") != "0"
            or gate.sql("SELECT slots FROM public.slot_pool WHERE pool='nara_api';") != "4"
            or int(gate.sql("SELECT count(*) FROM public.dag;")) < 10
        ):
            raise RuntimeError("Pipelines metadata readiness failed.")

    def api_health(self, api_id):
        value = strict_json(
            self.command("exec", "-i", api_id, "python", "-", stdin=API_HEALTH, timeout=10)
        )
        if (
            not isinstance(value, dict)
            or set(value) != {"metadatabase", "scheduler", "dag_processor"}
            or any(v not in {"healthy", "unhealthy"} for v in value.values())
        ):
            raise RuntimeError("Unknown Pipelines health response.")
        return value

    def pipeline_ready(self, gate, expected=None):
        containers = self.pipeline_inventory(gate, expected)
        scheduler = containers["scheduler"]
        if not scheduler["running"] or scheduler["pid"] <= 0:
            raise RuntimeError("Scheduler is not running.")
        # Preserve the existing global readiness contract; no skip flag exists.
        self.command(
            "exec",
            "-i",
            containers["api"]["id"],
            "python",
            "-",
            stdin=(self.root / "ops/airflow_runtime/readiness.py").read_text(),
            timeout=10,
        )
        self.pipeline_metadata_ready(gate)
        return {k: v["id"] for k, v in containers.items()}

    def scheduler_execution(self, expected, restart, *, running):
        current = self.inspect(expected["id"])
        keys = ("id", "image", "image_id", "started_at", "restart_count")
        if (
            any(current[k] != expected[k] for k in keys)
            or current["paused"]
            or current["restarting"]
            or current["oom"]
            or current["error"]
            or current["restart"] != restart
        ):
            raise RuntimeError("Scheduler execution or restart policy changed.")
        if running:
            if (
                not current["running"]
                or current["status"] != "running"
                or current["pid"] <= 0
                or current["pid"] != expected["pid"]
            ):
                raise RuntimeError("Scheduler exited before owned shutdown or changed process.")
        elif (
            current["running"]
            or current["status"] != "exited"
            or current["pid"] != 0
            or current["exit_code"] != 0
        ):
            raise RuntimeError("Scheduler has no normal exit receipt.")
        return current

    def scheduler_snapshot(self, identity):
        current = self.inspect(identity)
        if current["restart"] != {"Name": "unless-stopped", "MaximumRetryCount": 0}:
            raise RuntimeError("Scheduler restart policy differs from the fixed runtime contract.")
        instant(current["started_at"])
        return self.scheduler_execution(current, current["restart"], running=True)

    def stop_scheduler(self, gate, original, owned):
        with self.stage(90):
            gate.check_fence()
            if gate.identity() != owned or gate.busy():
                raise RuntimeError("Closed idle gate required before scheduler shutdown.")
            self.journal.write("scheduler-disable-restart-intent")
            self.scheduler_execution(original, original["restart"], running=True)
            self.command("update", "--restart=no", original["id"])
            disabled = {"Name": "no", "MaximumRetryCount": 0}
            self.scheduler_execution(original, disabled, running=True)
            self.journal.write("scheduler-term-intent")
            self.scheduler_execution(original, disabled, running=True)
            self.command("kill", "--signal=TERM", original["id"])

            def exited():
                current = self.inspect(original["id"])
                if current["running"]:
                    self.scheduler_execution(original, disabled, running=True)
                    return False
                self.scheduler_execution(original, disabled, running=False)
                return True

            if not self.wait_until(exited, 90):
                raise RuntimeError("Scheduler shutdown timed out; no Backend cutover.")
            receipt = self.scheduler_execution(original, disabled, running=False)
            if instant(receipt["finished_at"]) <= instant(original["started_at"]):
                raise RuntimeError("Unknown scheduler completion time.")
            self.journal.write("scheduler-stopped-owned", scheduler_stopped_owned=receipt)

    def stopped_scheduler(self):
        receipt = self.journal.value.get("scheduler_stopped_owned")
        if not isinstance(receipt, dict):
            raise RuntimeError("Owned scheduler shutdown receipt required.")
        current = self.scheduler_execution(
            receipt, {"Name": "no", "MaximumRetryCount": 0}, running=False
        )
        if current["finished_at"] != receipt["finished_at"]:
            raise RuntimeError("Scheduler stopped execution changed.")
        return current

    def pipeline_quiescent(self, gate, expected, owned):
        # The only reduced-health phase requires a durable owned normal exit,
        # exact process identity and a still closed/idle gate on every call.
        self.stopped_scheduler()
        gate.check_fence()
        if gate.identity() != owned or gate.busy():
            raise RuntimeError("Owned closed idle gate changed while scheduler was stopped.")
        containers = self.pipeline_inventory(gate, expected)
        if containers["scheduler"]["id"] != self.journal.value["scheduler_stopped_owned"]["id"]:
            raise RuntimeError("Stopped scheduler identity changed.")
        health = self.api_health(containers["api"]["id"])
        if health["metadatabase"] != "healthy" or health["dag_processor"] != "healthy":
            raise RuntimeError("Pipelines companion health failed during owned shutdown.")
        self.pipeline_metadata_ready(gate)

    def scheduler_heartbeat(self, gate, execution):
        hostname = execution["hostname"]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,253}", hostname):
            raise RuntimeError("Unknown scheduler hostname.")
        result = strict_json(
            gate.sql(
                "SELECT COALESCE(json_agg(t), '[]'::json) FROM (SELECT id, latest_heartbeat::text AS heartbeat "
                "FROM public.job WHERE job_type='SchedulerJob' AND state='running' AND hostname='"
                + hostname
                + "' ORDER BY id DESC LIMIT 1) t;"
            )
        )
        if result == []:
            return None
        if (
            not isinstance(result, list)
            or len(result) != 1
            or set(result[0]) != {"id", "heartbeat"}
        ):
            raise RuntimeError("Unknown scheduler heartbeat receipt.")
        # PostgreSQL text uses a space and +00, normalize only those fixed spellings.
        value = result[0]
        timestamp = value["heartbeat"].replace(" ", "T")
        if re.search(r"[+-]\d\d$", timestamp):
            timestamp += ":00"
        return {"job_id": value["id"], "heartbeat": instant(timestamp)}

    def restart_scheduler(self, gate, expected, restored_gate, original):
        with self.stage(120):
            gate.check_fence()
            if gate.identity() != restored_gate:
                raise RuntimeError("Gate changed before scheduler start.")
            if restored_gate["triggers"] and not all(gate.pauses().values()):
                raise RuntimeError(
                    "Closed original gate requires all DAGs paused; no pause writes."
                )
            self.stopped_scheduler()
            self.journal.write("scheduler-start-intent")
            self.stopped_scheduler()
            self.command("start", original["id"])
            current = self.inspect(original["id"])
            # Explicit Docker start resets the historical restart count. This
            # new execution becomes the baseline for all subsequent checks.
            if (
                current["id"] != original["id"]
                or current["image_id"] != original["image_id"]
                or current["image"] != original["image"]
                or current["restart_count"] != 0
                or instant(current["started_at"]) <= instant(original["started_at"])
            ):
                raise RuntimeError(
                    "Scheduler start did not produce the same container's new execution."
                )
            disabled = {"Name": "no", "MaximumRetryCount": 0}
            self.scheduler_execution(current, disabled, running=True)
            self.journal.write("scheduler-started", scheduler_started=current)
            first = None

            def fresh_ready():
                nonlocal first
                self.scheduler_execution(current, disabled, running=True)
                self.pipeline_inventory(gate, expected)
                health = self.api_health(expected["api"])
                heartbeat = self.scheduler_heartbeat(gate, current)
                if heartbeat is None or heartbeat["heartbeat"] <= instant(current["started_at"]):
                    return False
                if first is None:
                    first = heartbeat
                    return False
                if heartbeat["job_id"] != first["job_id"]:
                    raise RuntimeError("Scheduler heartbeat execution changed.")
                if heartbeat["heartbeat"] <= first["heartbeat"] or any(
                    v != "healthy" for v in health.values()
                ):
                    return False
                self.pipeline_ready(gate, expected)
                self.journal.write(
                    "scheduler-fresh-ready",
                    scheduler_heartbeat_first=first,
                    scheduler_heartbeat_ready=heartbeat,
                )
                return True

            if not self.wait_until(fresh_ready, 120):
                raise RuntimeError("No progressing heartbeat from the new scheduler execution.")

    def restore_scheduler_policy(self, gate, expected, original):
        current = self.journal.value["scheduler_started"]
        self.journal.write("scheduler-restore-restart-intent")
        self.scheduler_execution(current, {"Name": "no", "MaximumRetryCount": 0}, running=True)
        # Preflight accepts only this exact policy, including MaximumRetryCount=0.
        self.command("update", "--restart=unless-stopped", original["id"])
        self.scheduler_execution(current, original["restart"], running=True)
        self.journal.write(
            "scheduler-restart-restored",
            scheduler_final=current | {"restart": original["restart"]},
        )
        self.pipeline_ready(gate, expected)
        self.scheduler_execution(current, original["restart"], running=True)

    def probe(self, policy, old_epoch):
        with self.stage(60):
            return self._probe(policy, old_epoch)

    def _probe(self, policy, old_epoch):
        if (
            not bounded_integer(old_epoch)
            or not bounded_integer(policy["writer_epoch"])
            or (old_epoch, policy["writer_epoch"]) not in {(0, 1), (1, 1)}
        ):
            raise RuntimeError("Unsupported cutover probe epoch pair.")
        self.sequence += 1
        name = "mate-cutover-" + self.journal.value["operation"] + "-" + str(self.sequence)
        request = (
            json.dumps(
                {
                    "schema": 1,
                    "from_writer_epoch": old_epoch,
                    "to_writer_epoch": policy["writer_epoch"],
                }
            )
            + "\n"
        )
        if len(request.encode("utf-8")) > 256:
            raise RuntimeError("Probe request exceeds the fixed input contract.")
        self.journal.write("probe-create-intent", probe_name=name, probe_container=None)
        identifier = self.command(
            "create",
            "--name",
            name,
            "--pull",
            "never",
            "--network",
            "host",
            "--user",
            "10001:10001",
            "--read-only",
            "--init",
            "--restart",
            "no",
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
            "--mount",
            "type=bind,src=/etc/mate/prod/identity,dst=/run/identity,readonly",
            "--mount",
            "type=bind,src=/etc/mate/rds-ca-bundle.pem,dst=/run/rds-ca-bundle.pem,readonly",
            "-e",
            "AWS_REGION=ap-northeast-2",
            "-e",
            "AWS_PROFILE=mate-prod-runtime",
            "-e",
            "AWS_CONFIG_FILE=/run/identity/config",
            "-e",
            "AWS_SDK_LOAD_CONFIG=1",
            "-e",
            "AWS_EC2_METADATA_DISABLED=true",
            "-i",
            policy["image"],
            "--mate-cutover-probe",
        ).strip()
        if not re.fullmatch(r"[0-9a-f]{64}", identifier):
            raise RuntimeError("Unknown probe container creation result.")
        info = self.inspect(identifier)
        if (
            info["image_id"] != policy["image_id"]
            or info["name"] != "/" + name
            or info["running"]
            or info["status"] != "created"
        ):
            raise RuntimeError("Probe identity mismatch before execution.")
        self.journal.write("probe-start-intent", probe_container=identifier)
        # No --rm: retain the exact ID after timeout or a lost client response.
        output = self.command(
            "start",
            "--attach",
            "--interactive",
            identifier,
            stdin=request,
            timeout=60,
            quiet_stderr=True,
        )
        info = self.inspect(identifier)
        if (
            info["id"] != identifier
            or info["image_id"] != policy["image_id"]
            or info["running"]
            or info["restarting"]
            or info["pid"] != 0
            or info["status"] != "exited"
            or info["exit_code"] != 0
            or info["oom"]
            or info["error"]
        ):
            raise RuntimeError("Probe completion unknown.")
        result = probe_result(output, old_epoch, policy["writer_epoch"])
        self.journal.write("probe-complete", probe_result=result)
        # A completed read-only child may be removed by exact ID; never force.
        self.command("rm", identifier)
        return result["status"] == "safe"

    def http_drained(self, slot):
        """이전 서버로 가던 연결이 모두 끝났는지 본다.

        일반 요청은 끊지 않고 기다린다. 알림 WebSocket은 화면을 닫기 전에는 끝나지 않으므로,
        그것만 남으면 끊는다. 화면이 스스로 다시 연결한다. 연결 번호는 다른 연결이 다시 쓸 수 있어
        번호로 끊지 않고, 새 요청이 더 오지 않는 이전 서버의 연결을 통째로 끊는다.
        """

        def ask(command):
            answer = self.h.proxy_command(command, self.root, self.timeout(5))
            if not answer.endswith("\n"):
                raise RuntimeError("HAProxy answer was cut off.")
            return answer

        backend = "prod_" + slot
        try:
            remaining = self.h.backend_sessions(ask("show stat"), backend)
            # 답이 중간에 잘리면 통계와 목록의 수가 맞지 않으므로 끊지 않는다.
            if remaining and websockets(ask("show sess all"), backend) == [True] * remaining:
                ask(f"shutdown sessions server {backend}/app")
            return remaining == 0
        except (RuntimeError, OSError, TypeError, ValueError):
            return False  # 답이 없거나 읽을 수 없으면 끝나지 않은 것으로 본다.

    def ready(self, slot, policy, identity=None):
        with self.stage(180):
            return self._ready(slot, policy, identity)

    def _ready(self, slot, policy, identity):
        consecutive = 0

        def check():
            nonlocal consecutive
            self.backend_identity(slot, policy["image"], policy["image_id"], identity)
            consecutive = (
                consecutive + 1
                if self.h.health_ready(
                    self.deployment.port_base + (slot == "green"), self.timeout(3)
                )
                else 0
            )
            return consecutive >= 3 and self.h.backend_up(
                self.h.proxy_command("show stat", self.root, self.timeout(5)), "prod_" + slot
            )

        if not self.wait_until(check, 180):
            raise RuntimeError(f"Backend {slot} readiness failed; no automatic rollback.")

    def stop_old(self, old):
        with self.stage(900):
            return self._stop_old(old)

    def _stop_old(self, old):
        info = self.inspect(old["id"])
        if (
            info["id"] != old["id"]
            or info["image_id"] != old["image_id"]
            or not info["running"]
            or info["restarting"]
            or info["paused"]
        ):
            raise RuntimeError("Old writer identity/state changed before TERM.")
        self.journal.write("disable-old-restart-intent", old_restart=info["restart"])
        self.command("update", "--restart=no", old["id"])
        if self.inspect(old["id"])["restart"]["Name"] != "no":
            raise RuntimeError("Old restart policy did not change.")
        self.journal.write("old-term-intent")
        self.command("kill", "--signal=TERM", old["id"])

        def stopped():
            current = self.inspect(old["id"])
            return not current["running"] and not current["restarting"] and current["pid"] == 0

        if not self.wait_until(stopped, 900):
            raise RuntimeError("Old shutdown timed out; no forced termination.")
        info = self.inspect(old["id"])
        # HotSpot exits 128+SIGTERM after shutdown hooks; init forwards this status.
        if (
            info["status"] != "exited"
            or info["exit_code"] not in {0, 143}
            or info["oom"]
            or info["error"]
            or info["image_id"] != old["image_id"]
        ):
            raise RuntimeError("Old process did not exit normally.")
        self.writer_inventory({})
        self.journal.write("old-stopped", old_exit_code=info["exit_code"])

    def publish_release(self, policy, slot, identity):
        value = policy | {
            "schema": 1,
            "phase": "complete",
            "writer_epoch_floor": policy["writer_epoch"],
            "active": slot,
            "container_id": identity,
            "topology": "compose-slots-only",
        }
        self.save(self.ledger_path, value)

    def run(self, image):
        self.journal.refuse_incomplete()
        self.validate_installation()
        self.h.validate_image(image)
        if self.h.shutil.disk_usage(self.root).free < 10 * 1024**3:
            raise RuntimeError("At least 10 GiB free disk space is required.")
        self.command("pull", image, timeout=900)
        with self.stage(120):
            prepared = self.prepare_release(image)
            remaining = self.timeout(120)
        if prepared is None:
            return "DEPLOYED"
        policy, ledger, old, old_slot, new_slot, routes = prepared
        if policy["mode"] == "rolling":
            self.journal.write("rolling-start-intent", policy=policy, release_before=ledger)
            result = self.deployment.rolling_deploy(image, prepared=True)
            active = self.routes()["prod"].removeprefix("prod_")
            current = self.backend_identity(active, image, policy["image_id"])
            self.publish_release(policy, active, current["id"])
            self.journal.write("complete", result=result)
            return result
        with locked(PIPELINES_STATE / "deployment.lock", self.h):
            return self.maintenance(*prepared, preflight_seconds=remaining)

    def prepare_release(self, image):
        policy = image_policy(self.image(image), image)
        ledger = self.release(policy)
        routes = self.routes()
        old_slot = routes["prod"].removeprefix("prod_")
        new_slot = "green" if old_slot == "blue" else "blue"
        if ledger["active"] != old_slot:
            raise RuntimeError("Release ledger and route disagree.")
        old = self.backend_identity(
            old_slot, ledger["image"], ledger["image_id"], ledger["container_id"]
        )
        self.writer_inventory({old["id"]: old["image_id"]})
        if self.deployment.running(new_slot):
            raise RuntimeError("Inactive slot is still running.")
        if policy["image"] == ledger["image"]:
            self.ready(old_slot, policy, old["id"])
            if policy["mode"] == "maintenance":
                with locked(PIPELINES_STATE / "deployment.lock", self.h), self.stage(120):
                    gate = PipelineGate(self.root, self.h, self.journal)
                    gate.command, gate.timeout = self.command, self.timeout
                    identifiers = self.pipeline_ready(gate)
                    self.scheduler_snapshot(identifiers["scheduler"])
                    if bool(gate.identity()["triggers"]) != gate.original.get("admission_closed"):
                        raise RuntimeError(
                            "Completed deployment admission differs from its record."
                        )
                    if gate.original["admission_closed"] and not all(gate.pauses().values()):
                        raise RuntimeError("Completed closed gate has unpaused DAGs.")
            return None
        self.prepare_compose(new_slot, policy)
        return policy, ledger, old, old_slot, new_slot, routes

    def maintenance(
        self, policy, ledger, old, old_slot, new_slot, routes, *, preflight_seconds=120
    ):
        with self.stage(preflight_seconds):
            for name in (
                "deploy_pipelines.py",
                "airflow_runtime/close_admission.sql",
                "airflow_runtime/open_admission.sql",
                "airflow_runtime/readiness.py",
            ):
                self.h.root_path(self.root / "ops" / name)
            self.h.root_path(Path("/etc/mate/prod/identity"), directory=True)
            self.h.root_path(Path("/etc/mate/rds-ca-bundle.pem"))
            gate = PipelineGate(self.root, self.h, self.journal)
            gate.command, gate.timeout = self.command, self.timeout
            pipeline_ids = self.pipeline_ready(gate)
            scheduler = self.scheduler_snapshot(pipeline_ids["scheduler"])
            original_gate = gate.identity()
            if bool(original_gate["triggers"]) != gate.original.get("admission_closed"):
                raise RuntimeError("Recorded and actual admission disagree.")
            pauses = gate.pauses()
            if original_gate["triggers"] and not all(pauses.values()):
                raise RuntimeError("Original closed gate with unpaused DAGs cannot be maintained.")
            # 원래 켜져 있던 DAG만 멈추고, 끝나면 정확히 그 DAG만 다시 켠다.
            collecting = sorted(dag for dag, paused in pauses.items() if not paused)
            gate.names(collecting)
            before = self.read(self.root / "state/prod.json")
            if before.get("image") != ledger["image"] or before.get("active") != old_slot:
                raise RuntimeError("Backend deployment record differs from release ledger.")
            self.journal.write(
                "preflight-intent",
                policy=policy,
                release_before=ledger,
                backend_before=before,
                pipelines_before=gate.original,
                original_gate=original_gate,
                owned_gate=False,
                owned_pauses=[],
                pauses_before=pauses,
                scheduler_before=scheduler,
                old=old,
                old_slot=old_slot,
                candidate_slot=new_slot,
                pipeline_ids=pipeline_ids,
                routes_before=routes,
            )
            # Fence before even the read-only probe: a timed-out child can outlive flock.
            gate.fence()
            self.probe(policy, ledger["writer_epoch_floor"])
        # 멈추기 전에 기록해, 중간에 끊겨도 다시 켤 목록이 남는다.
        self.journal.write("waiting-idle", owned_pauses=collecting)

        def pipelines_idle():
            # 대기 시간이 끝나는 순간에 걸린 조회는 읽기 전용이라 결과를 몰라도 안전하게 보류할 수 있다.
            # 오류로 끝내면 기록이 '진행 중'으로 남아 이후 배포가 모두 막힌다.
            try:
                current = gate.pauses()
                if all(current.get(dag, True) for dag in collecting) and not gate.busy():
                    return True
                # 멈추는 SQL은 안에서 최대 5초를 지켜본다. 도중에 끊길 수 있으면 보내지 않고 쉰다.
                if collecting and self.timeout(SQL_SECONDS) == SQL_SECONDS:
                    gate.pause_finished(collecting)
                else:
                    time.sleep(self.timeout(2))
            except StageExpired:
                pass
            return False

        try:
            with self.stage(IDLE_SECONDS):
                idle = self.wait_until(pipelines_idle, IDLE_SECONDS, interval=0)
        except Exception:
            # 배포는 멈추더라도 수집까지 멈춘 채 두지 않는다.
            self.resume_collection(gate, original_gate)
            raise
        if not idle:
            return self.defer(gate, original_gate, routes, old, pipeline_ids)
        self.journal.write("close-admission-intent")
        owned, installed = gate.close(original_gate)
        if owned is None:
            return self.defer(gate, original_gate, routes, old, pipeline_ids)
        self.journal.write(
            "admission-closed",
            owned_gate=installed,
            gate_identity=owned,
            gate_fingerprint=fingerprint(owned),
        )
        self.stop_scheduler(gate, scheduler, owned)
        self.pipeline_quiescent(gate, pipeline_ids, owned)
        self.writer_inventory({old["id"]: old["image_id"]})
        self.routes(routes)
        if self.deployment.running(new_slot):
            raise RuntimeError("Candidate slot became occupied.")
        self.journal.write("http-block-intent")
        self.deployment.switch(new_slot, recover=False)
        expected_routes = routes | {"prod": "prod_" + new_slot}
        self.routes(expected_routes)
        with self.stage(HTTP_DRAIN_SECONDS):
            drained = self.wait_until(lambda: self.http_drained(old_slot), HTTP_DRAIN_SECONDS)
        if not drained:
            # 이전 서버를 끄기 전이라 그대로 되돌릴 수 있다. 사이트부터 살린다.
            self.journal.write("http-restore-intent")
            self.deployment.switch(old_slot, recover=False)
            self.routes(routes)
            # 수집은 이전 서버가 요청을 받을 수 있을 때만 다시 켠다.
            self.ready(old_slot, ledger, old["id"])
            self.pipeline_quiescent(gate, pipeline_ids, owned)
            restored_gate = self.reopen_scheduler(gate, owned, installed, pipeline_ids, scheduler)
            with self.stage(120):
                self.restore_scheduler_policy(gate, pipeline_ids, scheduler)
            return self.defer(gate, restored_gate, routes, old, pipeline_ids)
        self.journal.write("pending-drain")
        with self.stage(300):
            pending_safe = self.wait_until(
                lambda: self.probe(policy, ledger["writer_epoch_floor"]), 300
            )
        if not pending_safe:
            raise RuntimeError("Legacy pending drain timed out; no candidate start.")
        self.pipeline_quiescent(gate, pipeline_ids, owned)
        self.stop_old(old)
        if not self.probe(policy, ledger["writer_epoch_floor"]):
            raise RuntimeError("Post-stop legacy pending remains; no candidate start.")
        self.writer_inventory({})
        self.pipeline_quiescent(gate, pipeline_ids, owned)
        gate.check_fence()
        if gate.identity() != owned or gate.busy():
            raise RuntimeError("Closed idle admission identity changed.")
        self.routes(expected_routes)
        if self.image(policy["image"])["id"] != policy["image_id"]:
            raise RuntimeError("Prepared image identity changed.")
        self.journal.write("migration-may-have-started", target_epoch_floor=policy["writer_epoch"])
        self.save(
            self.ledger_path,
            ledger
            | {"phase": "migration-may-have-started", "writer_epoch_floor": policy["writer_epoch"]},
        )
        self.deployment.start(new_slot, policy["image"], prepared=True)
        candidate = self.backend_identity(new_slot, policy["image"], policy["image_id"])
        self.journal.write("candidate-started", candidate_id=candidate["id"])
        self.ready(new_slot, policy, candidate["id"])
        self.writer_inventory({candidate["id"]: policy["image_id"]})
        self.routes(expected_routes)
        self.pipeline_quiescent(gate, pipeline_ids, owned)
        if gate.identity() != owned:
            raise RuntimeError("Admission ownership changed before restoration.")
        self.journal.write("backend-ready-admission-closed")
        restored_gate = self.reopen_scheduler(gate, owned, installed, pipeline_ids, scheduler)
        gate.resume(collecting)
        self.journal.write("collection-resumed", owned_pauses=[])
        with self.stage(120):
            self.restore_scheduler_policy(gate, pipeline_ids, scheduler)
            self.ready(new_slot, policy, candidate["id"])
            self.routes(expected_routes)
            self.writer_inventory({candidate["id"]: policy["image_id"]})
            self.pipeline_ready(gate, pipeline_ids)
            self.scheduler_execution(
                self.journal.value["scheduler_final"], scheduler["restart"], running=True
            )
            self.save(
                self.root / "state/prod.json",
                {
                    "image": policy["image"],
                    "active": new_slot,
                    "previous": old_slot,
                    "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
            )
            self.publish_release(policy, new_slot, candidate["id"])
            if gate.identity() != restored_gate:
                raise RuntimeError("Admission changed during finalization.")
            gate.restore_record()
            self.journal.write("complete", result="DEPLOYED")
        return "DEPLOYED"

    def reopen_scheduler(self, gate, owned, installed, pipeline_ids, scheduler):
        """닫은 gate를 열고 scheduler를 다시 켠다. 돌려주는 값은 열린 뒤의 gate다."""
        if installed:
            self.journal.write("restoring-admission")
            gate.open_owned(owned)
        elif not all(gate.pauses().values()):
            raise RuntimeError(
                "Original closed gate requires all DAGs paused before scheduler start."
            )
        restored_gate = owned | {"triggers": []} if installed else owned
        if gate.identity() != restored_gate:
            raise RuntimeError("Admission restoration mismatch.")
        self.restart_scheduler(gate, pipeline_ids, restored_gate, scheduler)
        return restored_gate

    def resume_collection(self, gate, original_gate):
        """gate가 처음 그대로일 때만 켠다. 확인할 수 없으면 켤 목록을 기록에 남긴 채 멈춘다."""
        if gate.identity() != original_gate:
            raise RuntimeError("Cannot prove unchanged gate; collection stays paused.")
        gate.resume(self.journal.value["owned_pauses"])

    def defer(self, gate, original_gate, routes, old, pipeline_ids):
        self.resume_collection(gate, original_gate)
        self.routes(routes)
        self.writer_inventory({old["id"]: old["image_id"]})
        self.pipeline_ready(gate, pipeline_ids)
        gate.restore_record()
        self.journal.write("deferred-busy", result="DEFERRED_BUSY", owned_pauses=[])
        return "DEFERRED_BUSY"
