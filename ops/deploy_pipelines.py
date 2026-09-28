#!/usr/bin/python3 -I
"""운영 Airflow 전용 root 명령. idle을 증명할 수 없으면 아무 작업도 종료하지 않는다."""

import base64
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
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

    def docker(self, *args, stdin=None, timeout=120):
        """stderr와 비밀 환경을 노출하지 않으며 고정 Docker socket만 사용한다."""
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
            raise RuntimeError("Deployment command failed; sensitive output suppressed.")
        return result.stdout

    def compose(self, *args, timeout=120):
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
            timeout=timeout,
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
        """busy 사전 검사 후 트랜잭션 lock 아래 재확인하므로 신규 trigger 경합을 닫는다."""
        if self.sql(BUSY_SQL) != "0":
            raise RuntimeError("Deployment deferred: active/queued/deferred/unknown work remains.")
        self.sql((ROOT / "airflow_runtime/close_admission.sql").read_text())
        if not self.gate() or self.sql(BUSY_SQL) != "0":
            raise RuntimeError("Could not prove closed admission and idle metadata.")

    def stop_idle(self, containers):
        """이미 idle인 프로세스만 TERM으로 종료한다. 시간 초과 시 SIGKILL/강제 교체하지 않는다."""
        for service in SERVICES:
            info = containers.get(service)
            if info and info["State"]["Running"]:
                self.docker("kill", "--signal=TERM", info["Id"])
        deadline = time.monotonic() + 90
        while any(i["State"]["Running"] for s, i in self.containers().items() if s in SERVICES):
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
                and self.sql("SELECT slots FROM public.slot_pool WHERE pool='nara_api';") == "4"
                and int(self.sql("SELECT count(*) FROM public.dag;")) >= 10
            )
        except (RuntimeError, ValueError):
            return False

    def run(self, credentials):
        """검증→idle gate→안전 종료→백업→migration→readiness 순서를 지킨다."""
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
        was_closed = True
        if exists == "t":
            was_closed = self.gate()
            self.close_gate()
        elif self.sql("SELECT count(*) FROM pg_tables WHERE schemaname='public';") != "0":
            raise RuntimeError("Metadata is partially initialized; manual recovery required.")
        state = {
            "image": self.image,
            "previous_image": previous["image"] if previous else None,
            "phase": "admission-closed",
            "was_closed": was_closed,
        }
        atomic(record, state)
        try:
            self.stop_idle(containers)
            state["backup"] = self.backup()
            if exists == "f":
                password = credentials["database_password"].replace("'", "''")
                self.sql(
                    "CREATE ROLE mate_airflow LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '"
                    + password
                    + "'; ALTER SCHEMA public OWNER TO mate_airflow; "
                    "GRANT CONNECT, TEMPORARY ON DATABASE mate_airflow TO mate_airflow;"
                )
            # From this point, never claim old-image rollback can undo schema changes.
            state["phase"] = "migration-started"
            atomic(record, state)
            self.compose("run", "--rm", "--no-deps", "admin", "db", "migrate", timeout=600)
            self.compose(
                "run",
                "--rm",
                "--no-deps",
                "admin",
                "db",
                "check-migrations",
                "--migration-wait-timeout",
                "5",
            )
            self.close_gate()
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
            self.compose("up", "-d", "--no-deps", "--pull", "never", *SERVICES)
            deadline = time.monotonic() + 120
            while not self.readiness():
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
                self.sql((ROOT / "airflow_runtime/open_admission.sql").read_text())
                if self.gate():
                    raise RuntimeError("Admission restoration failed.")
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
                        self.sql((ROOT / "airflow_runtime/open_admission.sql").read_text())
                    if self.gate() != was_closed:
                        raise RuntimeError("Could not restore admission state.")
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
    except Exception:
        print(
            "Pipelines deployment refused or incomplete; inspect root-owned state. Details suppressed.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
