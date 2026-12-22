#!/usr/bin/python3 -I
"""운영 Airflow 전용 root 명령. 실행 중 task가 없음을 증명할 수 없으면 아무 작업도 종료하지 않는다."""

import base64
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

ROOT = Path("/opt/mate/ops")
STATE = Path("/var/lib/mate-pipelines")
CONFIG = Path("/etc/mate/pipelines/runtime.json")
DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C"}
SERVICES = ("api", "processor", "scheduler")
REPOSITORY = "ghcr.io/mate-pjt/mate-pipelines"
METADATA_IMAGE = (
    "postgres:16-bookworm@sha256:bb3e1a57e5407e0a5280b4211980a5e537f4abd234a87014ac979849a78dd825"
)
BUSY_SQL = """
SELECT (SELECT count(*) FROM public.dag_run WHERE state IS NULL OR state NOT IN
('success','failed')) + (SELECT count(*) FROM public.task_instance WHERE state IS NULL OR
state NOT IN ('success','failed','skipped','upstream_failed','removed'));
"""
# Backend maintenance는 위 BUSY_SQL과 close_admission.sql을 그대로 쓴다. 아래는 Pipelines 배포 전용이다.
# DAG를 모두 멈추면 DagRun은 DB에 남은 채 멈추고, 다시 켜면 멈춘 지점부터 이어진다.
# 그래서 DagRun 종료가 아니라 "지금 실행 중인 task가 없음"만 기다린다.
RESTING_TASK_STATES = (
    "success",
    "failed",
    "skipped",
    "upstream_failed",
    "removed",
    "scheduled",
    "up_for_retry",
    "up_for_reschedule",
)
_RESTING = ",".join(f"'{state}'" for state in RESTING_TASK_STATES)
EXECUTING_SQL = f"""
SELECT (SELECT count(*) FROM public.dag WHERE NOT is_paused) + (SELECT count(*) FROM
public.task_instance WHERE state IS NOT NULL AND state NOT IN ({_RESTING}));
"""
IDLE_CHECK = """LOCK TABLE public.dag_run, public.task_instance IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM public.dag_run WHERE state IS NULL OR state NOT IN ('success', 'failed'))
     OR EXISTS (SELECT 1 FROM public.task_instance WHERE state IS NULL OR state NOT IN
       ('success', 'failed', 'skipped', 'upstream_failed', 'removed')) THEN
    RAISE EXCEPTION 'Deployment deferred: metadata is not idle';
  END IF;
END $$;
"""
# scheduler와 같은 dag → dag_run/task_instance 순서로 잠가 lock 순환을 만들지 않는다.
DRAINED_CHECK = f"""LOCK TABLE public.dag IN SHARE MODE;
LOCK TABLE public.dag_run, public.task_instance IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM public.dag WHERE NOT is_paused)
     OR EXISTS (SELECT 1 FROM public.task_instance WHERE state IS NOT NULL AND state NOT IN
       ({_RESTING})) THEN
    RAISE EXCEPTION 'Deployment deferred: tasks are still executing';
  END IF;
END $$;
"""
ACTIVE_DAGS_SQL = (
    "SELECT COALESCE(json_agg(dag_id ORDER BY dag_id), '[]') FROM public.dag WHERE NOT is_paused;"
)
POOL_SQL = "SELECT slots FROM public.slot_pool WHERE pool='nara_api';"
DAG_ID = re.compile(r"[A-Za-z0-9_.-]{1,250}")
DRAIN_SECONDS = 600
OPEN_ATTEMPTS = 5
CHECK_MIGRATIONS = (
    "run",
    "--rm",
    "--no-deps",
    "admin",
    "db",
    "check-migrations",
    "--migration-wait-timeout",
    "5",
)
# Airflow 3.2.1이 schema가 다를 때만 stderr에 쓰는 문구다. 접속 오류 같은 다른 실패에는 나오지 않는다.
SCHEMA_OUTDATED = b"There are still unapplied migrations"
# processor를 다시 켠 뒤 그 릴리스로 읽힌 DAG 수에서, 릴리스에 없는데 아직 꺼지지 않은 DAG 수를 뺀다.
# 이전에 읽은 기록이나 heartbeat는 증거로 보지 않는다.
LOADED_SQL = """SELECT count(*) FILTER (WHERE dag_id IN ({0}) AND bundle_version='{1}'
AND last_parsed_time > to_timestamp({2})) - count(*) FILTER (WHERE dag_id NOT IN ({0}))
FROM public.dag WHERE NOT is_stale;"""
# 남은 파일에서 빠진 DAG를 Airflow가 끄기까지 기본 설정으로 2분을 넘을 수 있다(기준 50초, 확인 주기 60초).
LOAD_SECONDS = 240
CODE_REJECTED = "MATE_CODE_REJECTED"
CHECK_CODE = f"""import json, sys
from airflow.dag_processing.bundles.manager import DagBundlesManager
from airflow.dag_processing.dagbag import BundleDagBag
bundle = DagBundlesManager().get_bundle("dags-folder", version=sys.argv[1])
bundle.initialize()
bag = BundleDagBag(dag_folder=str(bundle.path), bundle_path=bundle.path, bundle_name=bundle.name)
if bag.import_errors or len(bag.dags) < 10:
    sys.exit("{CODE_REJECTED}")
print()
print(json.dumps(sorted(bag.dags)))
"""
GATE_SQL = """SELECT CASE WHEN count(*)=0 THEN '0'
WHEN count(*)=2 AND count(*) FILTER (WHERE tgenabled='A' AND tgtype=31
AND tgrelid IN ('public.dag_run'::regclass,'public.task_instance'::regclass)
AND tgfoid=to_regprocedure('mate_deployment.reject_admission()'))=2 THEN '2'
ELSE 'unknown' END FROM pg_trigger WHERE tgname='mate_deployment_admission';"""
SECRETS = {
    "database_password",
    "fernet_key",
    "jwt_secret",
    "fab_secret_key",
    "ingestion_token",
    "nara_service_key",
}


def validate_image(value):
    """태그·다른 저장소·옵션 주입 없이 고정 저장소의 정확한 digest만 받는다."""
    if re.fullmatch(re.escape(REPOSITORY) + r"@sha256:[0-9a-f]{64}", value) is None:
        raise RuntimeError("Exactly one immutable Mate pipelines digest is required.")
    return value


def runtime_content(info):
    """이미지를 실행 환경(layer와 실행 설정)과 수집 코드 릴리스 이름으로 나눈다.

    mate-pipelines 이미지는 수집 코드를 항상 마지막 layer 하나에만 둔다. 라벨은 commit마다 달라 비교하지 않는다.
    """
    *layers, code = info["RootFS"]["Layers"]
    config = {key: value for key, value in info["Config"].items() if key != "Labels"}
    return (layers, config), code.removeprefix("sha256:")[:12]


def dag_ids(text):
    """JSON 목록이 SQL에 그대로 넣어도 되는 DAG id로만 이루어졌는지 확인한다."""
    value = json.loads(text)
    if not isinstance(value, list) or any(
        not isinstance(item, str) or DAG_ID.fullmatch(item) is None for item in value
    ):
        raise RuntimeError("Unexpected DAG identifier; manual inspection required.")
    return value


def root_path(path, *, directory=False, private=False):
    """조상까지 symlink/쓰기 권한을 검사해 runner가 root 입력을 바꾸지 못하게 한다."""
    for current in (*reversed(path.parents), path):
        info = current.lstat()
        expected = stat.S_ISDIR if current != path or directory else stat.S_ISREG
        if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("Unsafe deployment path; inspect root-owned installation.")
        if current == path and not directory and info.st_nlink != 1:
            raise RuntimeError("Hard-linked deployment inputs are not supported.")
        if current == path and private and info.st_mode & 0o077:
            raise RuntimeError("Private deployment file permissions are too broad.")


def drained_gate_sql():
    """검토한 gate SQL의 trigger 설치부는 그대로 두고, 재검사 조건만 drain 기준으로 바꾼다."""
    text = (ROOT / "airflow_runtime/close_admission.sql").read_text()
    if text.count(IDLE_CHECK) != 1:
        raise RuntimeError("Reviewed admission SQL changed; inspect root-owned installation.")
    return text.replace(IDLE_CHECK, DRAINED_CHECK)


def safe_reason(error):
    """이 파일이 고정 문구로 만든 RuntimeError만 보여준다. 그 밖의 예외 내용은 숨긴다."""
    trace = error.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    if (
        type(error) is RuntimeError
        and trace is not None
        and trace.tb_frame.f_code.co_filename == __file__
        and len(error.args) == 1
        and isinstance(error.args[0], str)
    ):
        return error.args[0]
    return "Details suppressed."


def atomic(path, value):
    """root 소유 디렉터리 안에서 fsync 후 원자적으로 상태를 게시한다."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(json.dumps(value, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def runtime_environment(value):
    """허용된 비밀 키만 해석하고 실행 경로/Backend/Compose 옵션은 외부에서 받지 않는다."""
    if not isinstance(value, dict) or set(value) != SECRETS:
        raise RuntimeError("Runtime JSON must contain exactly the documented secret keys.")
    if any(not isinstance(v, str) or not v or "\x00" in v or "\n" in v for v in value.values()):
        raise RuntimeError("Runtime secret value format is invalid.")
    if any(len(value[k]) < 32 for k in ("database_password", "jwt_secret", "fab_secret_key")):
        raise RuntimeError("Metadata/signing credentials must have at least 32 characters.")
    try:
        if len(base64.b64decode(value["fernet_key"], altchars=b"-_", validate=True)) != 32:
            raise ValueError
    except ValueError:
        raise RuntimeError("An explicit valid Fernet key is required.") from None
    result = ENV | {
        "PIPELINES_DATABASE_URL": "postgresql+psycopg2://mate_airflow:"
        + quote(value["database_password"], safe="")
        + "@metadata:5432/mate_airflow",
        "PIPELINES_FERNET_KEY": value["fernet_key"],
        "PIPELINES_JWT_SECRET": value["jwt_secret"],
        "PIPELINES_FAB_SECRET_KEY": value["fab_secret_key"],
        "PIPELINES_INGESTION_TOKEN": value["ingestion_token"],
        "PIPELINES_NARA_SERVICE_KEY": value["nara_service_key"],
    }
    return result


class Deployment:
    """CLI/metadata 응답을 검사하고 변경 단계별 복구 경계를 영속적으로 남긴다."""

    def __init__(self, image, environment):
        self.image = validate_image(image)
        self.env = environment | {"PIPELINES_IMAGE": image}

    def docker(self, *args, stdin=None, timeout=120, negative=None):
        """stderr와 비밀 환경을 노출하지 않으며 고정 Docker socket만 사용한다.

        negative는 "아니오"라는 답을 뜻하는 stderr 문구다. 그 문구로 실패했을 때만 None을 돌려준다.
        """
        try:
            result = subprocess.run(
                [*DOCKER, *args],
                input=stdin,
                capture_output=True,
                env=self.env,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError(
                "Deployment command timed out or could not start; inspect state."
            ) from None
        if result.returncode:
            if negative and negative in result.stderr:
                return None
            raise RuntimeError("Deployment command failed; sensitive output suppressed.")
        return result.stdout

    def compose(self, *args, stdin=None, timeout=120, negative=None):
        """암묵적 .env/project-directory/runner cwd 입력을 배제한 고정 Compose 호출이다."""
        return self.docker(
            "compose",
            "--project-name",
            "mate-pipelines",
            "--project-directory",
            str(ROOT),
            "--env-file",
            "/dev/null",
            "-f",
            str(ROOT / "compose/pipelines.yaml"),
            *args,
            stdin=stdin,
            timeout=timeout,
            negative=negative,
        )

    def sql(self, sql):
        """metadata 관리자만 고정 SQL을 실행하고 결과는 비밀 없는 검사에만 사용한다."""
        return (
            self.docker(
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
                stdin=sql.encode(),
            )
            .decode()
            .strip()
        )

    def containers(self):
        """프로젝트 소유권·구동 이미지·알 수 없는 컨테이너를 검증한다."""
        identifiers = self.docker(
            "ps", "-aq", "--filter", "label=com.docker.compose.project=mate-pipelines"
        )
        result = {}
        for identifier in identifiers.decode().split():
            info = json.loads(self.docker("inspect", identifier))[0]
            service = info["Config"]["Labels"]["com.docker.compose.service"]
            if service not in {*SERVICES, "metadata"} or service in result:
                raise RuntimeError("Unexpected pipelines container; manual inspection required.")
            if info["Name"] != f"/mate-pipelines-{service}":
                raise RuntimeError("Unexpected container identity.")
            result[service] = info
        return result

    def gate(self):
        """양쪽 테이블의 gate가 모두 열렸거나 닫혔는지 확인한다. 부분 상태는 거절한다."""
        value = self.sql(GATE_SQL)
        if value not in {"0", "2"}:
            raise RuntimeError("Partial/unknown admission gate state; do not deploy.")
        return value == "2"

    def refuse_unmanaged_storage(self):
        """첫 설치에서 같은 이름의 기존 DB volume/network를 암묵적으로 채택하지 않는다."""
        volumes = self.docker(
            "volume", "ls", "--format", "{{.Name}}", "--filter", "name=mate_pipelines_metadata"
        )
        networks = self.docker(
            "network", "ls", "--format", "{{.Name}}", "--filter", "name=mate_pipelines"
        )
        if (
            "mate_pipelines_metadata" in volumes.decode().splitlines()
            or "mate_pipelines" in networks.decode().splitlines()
        ):
            raise RuntimeError(
                "Existing metadata volume/network requires explicit adoption; nothing was started."
            )

    def close_gate(self):
        """실행 중 task 사전 검사 후 트랜잭션 lock 아래 재확인하므로 신규 trigger 경합을 닫는다."""
        if self.sql(EXECUTING_SQL) != "0":
            raise RuntimeError("Deployment deferred: tasks are still executing.")
        self.sql(drained_gate_sql())
        if not self.gate() or self.sql(EXECUTING_SQL) != "0":
            raise RuntimeError("Could not prove closed admission and drained tasks.")

    def active_dags(self):
        """배포가 잠시 멈출 DAG id를 검증한다. 배포 뒤에는 정확히 이 DAG만 다시 켠다."""
        return dag_ids(self.sql(ACTIVE_DAGS_SQL))

    def set_paused(self, dags, paused):
        """DAG pause만 바꾼다. 멈춘 DagRun과 task 기록은 그대로 두어 다시 켜면 이어진다."""
        if any(not isinstance(item, str) or DAG_ID.fullmatch(item) is None for item in dags):
            raise RuntimeError("Unexpected DAG identifier; manual inspection required.")
        if dags:
            names = ",".join(f"'{item}'" for item in dags)
            value = "true" if paused else "false"
            self.sql(f"UPDATE public.dag SET is_paused={value} WHERE dag_id IN ({names});")

    def drain(self):
        """새 task 시작이 멈춘 상태에서 실행 중 task만 끝나길 기다린 뒤 gate를 닫는다.

        재시도하는 경우는 두 가지뿐이다: 실행 중 task가 남아 있음, gate 설치 트랜잭션이
        rollback되어 gate가 여전히 열려 있음(재검사 실패·lock timeout). 그 밖의 오류는
        기다리지 않고 바로 올려 run()이 admission과 pause를 즉시 되돌리게 한다.
        """
        script = drained_gate_sql()
        deadline = time.monotonic() + DRAIN_SECONDS
        while True:
            if self.sql(EXECUTING_SQL) == "0":
                try:
                    self.sql(script)
                except RuntimeError:
                    if self.gate():
                        raise RuntimeError(
                            "Admission gate closed without a proven drain; restoring."
                        ) from None
                else:
                    if not self.gate() or self.sql(EXECUTING_SQL) != "0":
                        raise RuntimeError("Could not prove closed admission and drained tasks.")
                    return
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Deployment deferred: tasks were still executing after the drain window."
                )
            time.sleep(5)

    def open_gate(self):
        """gate를 연다. 떠 있는 scheduler의 조회와 교착되면 rollback되므로 닫힌 채일 때만 다시 시도한다."""
        script = (ROOT / "airflow_runtime/open_admission.sql").read_text()
        for remaining in reversed(range(OPEN_ATTEMPTS)):
            try:
                self.sql(script)
                return
            except RuntimeError:
                # 일부만 열렸거나 알 수 없는 상태면 gate()가 바로 거절한다.
                if not self.gate():
                    return
                if not remaining:
                    raise
            time.sleep(2)

    def release(self, dags, was_closed):
        """drain을 멈출 때 원래 admission을 먼저 복원한 뒤 배포가 멈춘 DAG만 다시 켠다."""
        if not was_closed and self.gate():
            self.open_gate()
        if self.gate() != was_closed:
            raise RuntimeError("Could not restore admission state.")
        self.set_paused(dags, False)

    def stop_idle(self, containers):
        """이미 idle인 프로세스만 TERM으로 종료한다. 시간 초과 시 SIGKILL/강제 교체하지 않는다."""
        for service in SERVICES:
            info = containers.get(service)
            if info and info["State"]["Running"]:
                self.docker("kill", "--signal=TERM", info["Id"])
        deadline = time.monotonic() + 90
        while any(
            i["State"]["Running"]
            for s, i in self.containers().items()
            if s in SERVICES and s in containers
        ):
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Idle service shutdown timed out; no forced stop or replacement."
                )
            time.sleep(2)

    def backup(self):
        """아카이브를 root 전용 파일로 보관하고 pg_restore 목록 검증 후에만 migration한다."""
        content = self.docker(
            "exec",
            "mate-pipelines-metadata",
            "pg_dump",
            "-U",
            "mate_airflow_admin",
            "-d",
            "mate_airflow",
            "--format=custom",
            timeout=600,
        )
        if not content.startswith(b"PGDMP"):
            raise RuntimeError("Metadata backup was not a PostgreSQL archive.")
        self.docker("exec", "-i", "mate-pipelines-metadata", "pg_restore", "--list", stdin=content)
        descriptor, filename = tempfile.mkstemp(
            prefix="metadata-", suffix=".dump", dir=STATE / "backups"
        )
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        descriptor = os.open(STATE / "backups", os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return {"file": filename, "sha256": hashlib.sha256(content).hexdigest()}

    def readiness(self):
        """실제 이미지 일치, 모든 heartbeat, import 오류, 필수 pool을 검사한다."""
        containers = self.containers()
        if set(containers) != {*SERVICES, "metadata"}:
            return False
        if any(
            not containers[s]["State"]["Running"] or containers[s]["Config"]["Image"] != self.image
            for s in SERVICES
        ):
            return False
        try:
            self.docker(
                "exec",
                "-i",
                "mate-pipelines-api",
                "python",
                "-",
                stdin=(ROOT / "airflow_runtime/readiness.py").read_bytes(),
                timeout=10,
            )
            return (
                self.sql("SELECT count(*) FROM public.import_error;") == "0"
                and self.sql(POOL_SQL) == "4"
                and int(self.sql("SELECT count(*) FROM public.dag;")) >= 10
            )
        except (RuntimeError, ValueError):
            return False

    def publish_code(self, release):
        """승인된 이미지의 수집 코드를 릴리스 폴더로 꺼내고 오류 없이 읽히는지 본다. 도는 수집에는 영향이 없다.

        배포 뒤 모두 읽혔는지 확인할 수 있게 그 릴리스의 DAG id 목록을 돌려준다.
        """
        releases = STATE / "releases"
        releases.mkdir(exist_ok=True)
        root_path(releases, directory=True)
        releases.chmod(0o755)
        if not (releases / release).exists():
            archive = self.docker(
                "run",
                "--rm",
                "--name",
                f"mate-pipelines-code-{os.getpid()}",
                "--pull",
                "never",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--entrypoint",
                "tar",
                self.image,
                "-cf",
                "-",
                "-C",
                "/opt/mate/dags",
                ".",
                "-C",
                "/opt/mate/components",
                ".",
            )
            temporary = Path(tempfile.mkdtemp(prefix=".new-", dir=releases))
            try:
                with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
                    stream.extractall(temporary, filter="data")
                for path in (temporary, *temporary.rglob("*")):
                    path.chmod(0o755 if path.is_dir() else 0o644)
                os.sync()
                temporary.rename(releases / release)  # 다 꺼낸 폴더만 릴리스 이름을 갖는다.
            finally:
                shutil.rmtree(temporary, ignore_errors=True)
        command = ("run", "--rm", "-T", "--no-deps", "--entrypoint", "python", "admin", "-")
        output = self.compose(
            *command, release, stdin=CHECK_CODE.encode(), negative=CODE_REJECTED.encode()
        )
        if output is None:
            raise RuntimeError("New DAG code does not load; running services were kept.")
        return dag_ids(output.decode().splitlines()[-1])

    def select_code(self, release):
        """새 실행이 쓸 릴리스를 한 번에 바꾼다. 이미 시작한 실행은 Airflow에 기록된 릴리스를 계속 쓴다."""
        link = STATE / "releases/current"
        temporary = link.with_name(".current")
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(release)
        os.replace(temporary, link)

    def loaded(self, release, dags, since):
        """runtime이 정상이고 since 이후에 읽은 DAG가 그 릴리스의 DAG와 정확히 같을 때만 참이다."""
        names = ",".join(f"'{item}'" for item in dags)
        return self.readiness() and self.sql(LOADED_SQL.format(names, release, since)) == str(
            len(dags)
        )

    def load_code(self, release, dags):
        """DAG 파일을 읽는 processor만 다시 켜고 모든 DAG가 그 릴리스로 읽힐 때까지 기다린다.

        processor를 멈춘 채 링크를 바꿔야 옛 파일을 읽던 결과가 새 릴리스로 기록되지 않는다.
        """
        processor = self.containers()["processor"]
        self.stop_idle({"processor": processor})
        self.select_code(release)
        since = time.time()
        self.docker("start", processor["Id"])
        deadline = time.monotonic() + LOAD_SECONDS
        while not self.loaded(release, dags, since):
            if time.monotonic() >= deadline:
                raise RuntimeError("DAG code was not loaded in time.")
            time.sleep(3)

    def switch_code(self, running, previous, release, dags):
        """scheduler와 수집을 그대로 둔 채 코드만 바꾼다. 읽지 못하면 이전 릴리스로 되돌린다."""
        record = STATE / "deployment.json"
        state = previous | {
            "code_image": self.image,
            "release": release,
            "dags": dags,
            "previous_release": previous["release"],
        }
        # 중간에 끊기면 운영자가 되돌린 뒤 restore를 그대로 다시 기록으로 쓴다.
        atomic(record, state | {"phase": "code-switching", "restore": previous})
        try:
            running.load_code(release, dags)
        except Exception:
            try:
                running.load_code(previous["release"], previous["dags"])
                atomic(record, previous)
            except Exception:
                raise RuntimeError(
                    "Code switch and restoration failed; scheduler was kept. "
                    "Inspect releases/current and the processor."
                ) from None
            raise RuntimeError(
                "New code was not loaded; previous code restored and collection kept."
            ) from None
        atomic(record, state)

    def same_runtime(self, containers, previous, content):
        """코드를 뺀 이미지와 Compose 설정이 지금 도는 것과 같고 runtime이 정상이면 그 runtime을 돌려준다."""
        if self.image == previous.get("code_image") or "release" not in previous:
            # 마지막으로 배포한 digest(code_image)를 다시 배포하는 것은 운영자가 재기동을 요청한 것이다.
            # 떠 있는 컨테이너의 digest(image)가 그것과 다르면, 그 배포는 코드를 되돌리는 요청이다.
            return None
        current = json.loads(self.docker("image", "inspect", previous["image"]))[0]
        if runtime_content(current)[0] != content:
            return None
        running = Deployment(previous["image"], self.env)
        # 이미지 이름도 hash에 들어가므로 지금 도는 이미지로 계산한다. 비밀값 변경도 hash가 달라진다.
        lines = running.compose("config", "--hash", "*").decode().splitlines()
        hashes = dict(line.split() for line in lines)
        same = all(
            containers[s]["Config"]["Labels"].get("com.docker.compose.config-hash") == hashes[s]
            for s in SERVICES
        )
        return running if same and running.readiness() else None

    def schema_current(self):
        """새 이미지가 기대하는 schema와 지금 DB를 비교만 한다. 답을 얻지 못하면 서비스를 멈추기 전에 거절한다."""
        if self.compose(*CHECK_MIGRATIONS, negative=SCHEMA_OUTDATED) is not None:
            return True
        self.containers()  # 확인용 컨테이너가 남았으면 뒤의 종료·복구가 막히므로 여기서 거절한다.
        return False

    def run(self, credentials):
        """검증→수집 중 준비→idle gate→안전 종료→필요할 때만 migration→readiness 순서를 지킨다."""
        record = STATE / "deployment.json"
        if record.exists():
            root_path(record, private=True)
            previous = json.loads(record.read_text())
            if previous.get("phase") != "ready":
                raise RuntimeError(
                    "Previous deployment is incomplete; operator recovery is required."
                )
        else:
            previous = None
        containers = self.containers()
        if previous is None:
            if containers:
                raise RuntimeError("Unmanaged existing services; refuse first-install takeover.")
            self.refuse_unmanaged_storage()
        if previous and (
            set(containers) != {*SERVICES, "metadata"}
            or any(containers[s]["Config"]["Image"] != previous["image"] for s in SERVICES)
        ):
            raise RuntimeError("Deployed state and container images disagree.")
        self.docker("pull", self.image, timeout=900)
        image = json.loads(self.docker("image", "inspect", self.image))[0]
        if image["Architecture"] != "amd64" or image["Os"] != "linux":
            raise RuntimeError("Only the verified Linux amd64 runtime is supported on this VM.")
        if (
            self.docker(
                "run",
                "--rm",
                "--name",
                f"mate-pipelines-version-{os.getpid()}",
                "--pull",
                "never",
                "--network",
                "none",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,nosuid,size=64m",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "-e",
                "AIRFLOW_HOME=/tmp/airflow",
                self.image,
            )
            .decode()
            .strip()
            != "3.2.1"
        ):
            raise RuntimeError("Airflow upgrades require a separately reviewed migration plan.")
        content, release = runtime_content(image)
        if previous is None:
            # DB를 만들기 전에 검사해야 거절된 뒤 고친 이미지로 첫 설치를 다시 할 수 있다.
            try:
                dags = self.publish_code(release)
            except Exception:
                # 검사용 컨테이너가 만든 network도 남으면 다음 첫 설치를 막는다. 위에서 없던 것을 확인했다.
                self.compose("down")
                raise
        if "metadata" in containers:
            # 구성 drift를 이유로 사용 중인 DB를 재생성하면 진행 task가 손상될 수 있다.
            metadata = containers["metadata"]
            if (
                not metadata["State"]["Running"]
                or metadata["State"].get("Health", {}).get("Status") != "healthy"
                or metadata["Config"]["Image"] != METADATA_IMAGE
            ):
                raise RuntimeError("Existing metadata DB is not healthy; no automatic restart.")
        else:
            self.compose("up", "-d", "--no-deps", "--wait", "--wait-timeout", "90", "metadata")
        exists = self.sql("SELECT to_regclass('public.dag_run') IS NOT NULL;")
        if exists not in {"t", "f"} or (previous and exists != "t"):
            raise RuntimeError("Unexpected metadata schema state.")
        if exists == "t" and previous is None:
            raise RuntimeError("Unmanaged metadata database; explicit adoption review required.")
        if previous:
            self.gate()  # 일부만 설치된 gate는 재시작을 건너뛰는 배포에서도 거절한다.
            running = self.same_runtime(containers, previous, content)
            if running and release == previous["release"]:
                # 기록과 컨테이너의 이미지가 같아야 하므로 deployment.json도 바꾸지 않는다.
                print(
                    "READY: runtime content is unchanged; running services and collection were kept."
                )
                return
            dags = self.publish_code(release)
            if running:
                self.switch_code(running, previous, release, dags)
                print("READY: DAG code was switched; scheduler and collection were kept.")
                return
        # schema가 그대로면 오래 걸리는 백업을 수집이 도는 동안 끝낸다. 실패해도 멈춘 것이 없다.
        # migration이 필요하면 복구 지점이 migration 직전이어야 하므로 서비스를 멈춘 뒤에 백업한다.
        backup = self.backup() if exists == "t" and self.schema_current() else None
        was_closed = True
        paused = []
        state = {
            "image": self.image,
            "previous_image": previous["image"] if previous else None,
            "code_image": self.image,
            "release": release,
            "dags": dags,
            "phase": "admission-closed",
            "was_closed": was_closed,
        }
        if exists == "t":
            was_closed = self.gate()
            if not was_closed:
                paused = self.active_dags()
            # pause 전에 기록한다. 중간에 끊기면 다음 배포를 막고 다시 켤 DAG를 남긴다.
            state |= {"phase": "draining", "was_closed": was_closed, "paused_dags": paused}
            atomic(record, state)
            try:
                self.set_paused(paused, True)
                self.drain()
            except Exception as error:
                try:
                    self.release(paused, was_closed)
                    atomic(record, previous)
                except Exception:
                    raise RuntimeError(
                        "Drain stopped but DAG/admission restoration failed; "
                        "inspect paused_dags in the durable record."
                    ) from None
                if type(error) is RuntimeError and str(error).startswith("Deployment deferred"):
                    raise error from None
                raise RuntimeError(
                    "Drain failed; previous DAG and admission state restored."
                ) from None
        elif self.sql("SELECT count(*) FROM pg_tables WHERE schemaname='public';") != "0":
            raise RuntimeError("Metadata is partially initialized; manual recovery required.")
        state["phase"] = "admission-closed"
        atomic(record, state)
        try:
            self.stop_idle(containers)
            state["backup"] = backup or self.backup()
            if exists == "f":
                password = credentials["database_password"].replace("'", "''")
                self.sql(
                    "CREATE ROLE mate_airflow LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '"
                    + password
                    + "'; ALTER SCHEMA public OWNER TO mate_airflow; "
                    "GRANT CONNECT, TEMPORARY ON DATABASE mate_airflow TO mate_airflow;"
                )
            if backup is None:
                # From this point, never claim old-image rollback can undo schema changes.
                state["phase"] = "migration-started"
                atomic(record, state)
                self.compose("run", "--rm", "--no-deps", "admin", "db", "migrate", timeout=600)
                self.compose(*CHECK_MIGRATIONS)
            self.close_gate()
            if self.sql(POOL_SQL) != "4":
                self.compose(
                    "run",
                    "--rm",
                    "--no-deps",
                    "admin",
                    "pools",
                    "set",
                    "nara_api",
                    "4",
                    "Shared Nara OpenAPI request pool",
                )
            if state["phase"] == "admission-closed":
                # 여기부터 기존 컨테이너가 교체되므로 기존 컨테이너를 다시 켜는 복구를 할 수 없다.
                state["phase"] = "runtime-starting"
                atomic(record, state)
            self.select_code(release)
            since = time.time()
            self.compose("up", "-d", "--no-deps", "--pull", "never", *SERVICES)
            deadline = time.monotonic() + LOAD_SECONDS
            while not self.loaded(release, dags, since):
                if time.monotonic() >= deadline:
                    raise RuntimeError("Runtime readiness failed; admission remains closed.")
                time.sleep(3)
            if (
                previous is None
                and self.sql("SELECT count(*) FROM public.dag WHERE NOT is_paused;") != "0"
            ):
                raise RuntimeError("First installation must have every DAG paused.")
            state["phase"] = "runtime-ready-admission-closed"
            atomic(record, state)
            if not was_closed:
                # 이 기록 이후 중단되면 gate가 열렸을 가능성이 있다. closed로 단정하지 않는다.
                state["phase"] = "restoring-admission"
                atomic(record, state)
                self.open_gate()
                if self.gate():
                    raise RuntimeError("Admission restoration failed.")
                # gate를 연 뒤에만 다시 켠다. 닫힌 gate 아래 due DAG는 scheduler를 종료시킨다.
                self.set_paused(paused, False)
            state.pop("paused_dags", None)
            state["phase"] = "ready"
            state["admission_closed"] = was_closed
            atomic(record, state)
        except Exception:
            if state["phase"] in {"restoring-admission", "ready"}:
                # 새 작업이 이미 들어올 수 있으므로 다시 stop/pause/rollback하지 않는다.
                raise RuntimeError(
                    "Runtime is running but admission/state finalization failed; inspect actual gate "
                    "and durable phase before retry. No stop or rollback was attempted."
                ) from None
            # 마이그레이션 전에만 동일한 기존 컨테이너를 재개한다. 새 이미지로 대체하지 않는다.
            if state["phase"] == "admission-closed" and previous:
                try:
                    current = self.containers()
                    for service in SERVICES:
                        if current[service]["Id"] != containers[service]["Id"]:
                            raise RuntimeError("Original container identity changed.")
                        if not current[service]["State"]["Running"]:
                            self.docker("start", current[service]["Id"])
                    old = Deployment(previous["image"], self.env)
                    deadline = time.monotonic() + 120
                    while not old.readiness():
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Old runtime did not become ready.")
                        time.sleep(3)
                    if not was_closed:
                        self.open_gate()
                    if self.gate() != was_closed:
                        raise RuntimeError("Could not restore admission state.")
                    self.set_paused(paused, False)
                    atomic(record, previous)
                    raise RuntimeError(
                        "Deployment failed before migration; previous runtime restored."
                    )
                except RuntimeError as error:
                    if (
                        str(error)
                        == "Deployment failed before migration; previous runtime restored."
                    ):
                        raise
                except Exception:
                    pass
            raise RuntimeError(
                "Pipelines deployment incomplete; inspect actual admission, durable phase and backup."
            ) from None
        print(
            "READY: pipelines runtime verified. Collection activation is a separate operator gate."
        )


def main():
    """root 고정 경로만 읽고 runner 환경에서 비밀/실행 대상을 상속하지 않는다."""
    try:
        if sys.platform != "linux" or os.geteuid() != 0 or len(sys.argv) != 2:
            raise RuntimeError("Use the reviewed Linux root deployment command with one digest.")
        image = validate_image(sys.argv[1])
        os.chdir("/")
        os.umask(0o077)
        for relative in (
            "deploy_pipelines.py",
            "compose/pipelines.yaml",
            "airflow_runtime/close_admission.sql",
            "airflow_runtime/open_admission.sql",
            "airflow_runtime/readiness.py",
        ):
            root_path(ROOT / relative)
        for path in (STATE, STATE / "backups"):
            root_path(path, directory=True)
        root_path(CONFIG, private=True)
        root_path(Path("/etc/mate/pipelines/admin-password"), private=True)
        lock = STATE / "deployment.lock"
        if lock.exists():
            root_path(lock, private=True)
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            credentials = json.loads(CONFIG.read_text())
            environment = runtime_environment(credentials)
            admin_password = Path("/etc/mate/pipelines/admin-password").read_text().strip()
            if len(admin_password) < 32 or "\n" in admin_password or "\x00" in admin_password:
                raise RuntimeError("Explicit metadata admin credential is required.")
            environment["PIPELINES_ADMIN_PASSWORD"] = admin_password
            Deployment(image, environment).run(credentials)
    except Exception as error:
        print(
            "Pipelines deployment refused or incomplete; inspect root-owned state. Reason: "
            + safe_reason(error),
            file=sys.stderr,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
