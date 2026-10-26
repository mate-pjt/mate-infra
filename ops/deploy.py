#!/usr/bin/env python3
"""고정된 Mate 이미지에 한해 health check → 라우팅 전환 → 안전 종료한다.

운영 VM에서는 root 소유 /opt/mate/ops에 설치한다. PR 작업을 이 도구로
실행하지 않는다. 제한 시간을 넘긴 기존 컨테이너는 강제 종료하지 않는다.
"""

import argparse
import csv
import fcntl
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

ROOT = Path("/opt/mate")
MAP_FILE = "/usr/local/etc/haproxy/maps/routes.map"
REPOSITORY = "ghcr.io/mate-pjt/mate-backend"
DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]


def root_path(path: Path, *, directory=False, private=False) -> None:
    for current in (*reversed(path.parents), path):
        info = current.lstat()
        expected = stat.S_ISDIR if current != path or directory else stat.S_ISREG
        if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("Unsafe root-owned deployment path.")
        if current == path and not directory and info.st_nlink != 1:
            raise RuntimeError("Hard-linked deployment file refused.")
        if current == path and private and info.st_mode & 0o077:
            raise RuntimeError("Private deployment state is readable by other users.")


def load_sibling(root: Path, name: str):
    if name not in {"backend_maintenance.py", "deploy_pipelines.py", "backend_test_cutover.py"}:
        raise RuntimeError("Unknown deployment dependency.")
    path = root / "ops" / name
    root_path(path)
    spec = importlib.util.spec_from_file_location("mate_" + path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_image(image: str) -> str:
    if re.fullmatch(re.escape(REPOSITORY) + r"@sha256:[0-9a-f]{64}", image) is None:
        raise ValueError(
            "Only the Mate backend repository with an immutable SHA256 digest is allowed."
        )
    return image


def atomic_write(path: Path, content: str) -> None:
    """같은 디렉터리에서 원자적으로 교체하고 재부팅 시에도 기록을 남긴다."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def proxy_command(command: str, root: Path = ROOT, timeout: float = 5) -> str:
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect(str(root / "proxy/run/admin.sock"))
        connection.sendall((command + "\n").encode())
        connection.shutdown(socket.SHUT_WR)
        chunks = []
        while chunk := connection.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks).decode()


def parse_routes(text: str) -> dict[str, str]:
    routes = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split()
        # Runtime API는 각 항목 앞에 메모리 주소를 출력한다.
        key, value = parts[-2:]
        if key not in {"test", "prod"} or value not in {f"{key}_blue", f"{key}_green"}:
            raise ValueError("Unexpected HAProxy routing map entry.")
        if key in routes:
            raise ValueError("Duplicate HAProxy routing map entry.")
        routes[key] = value
    if set(routes) != {"test", "prod"}:
        raise ValueError("Both test and prod routes must exist.")
    return routes


def backend_sessions(stats: str, backend: str) -> int:
    reader = csv.DictReader(io.StringIO(stats.removeprefix("# ")))
    for row in reader:
        if row.get("pxname") == backend and row.get("svname") == "BACKEND":
            return int(row["scur"])
    # 조회 실패를 0으로 취급하면 실행 중 요청을 자를 수 있다.
    raise RuntimeError("HAProxy did not return the expected backend session count.")


def backend_up(stats: str, backend: str) -> bool:
    reader = csv.DictReader(io.StringIO(stats.removeprefix("# ")))
    return any(
        row.get("pxname") == backend and row.get("svname") == "app" and row.get("status") == "UP"
        for row in reader
    )


def health_ready(port: int, timeout: float = 3) -> bool:
    try:
        with urlopen(
            f"http://127.0.0.1:{port}/actuator/health/readiness", timeout=timeout
        ) as response:
            return response.status == 200 and json.load(response).get("status") == "UP"
    except (OSError, ValueError):
        return False


def wait_until(predicate, timeout: int, interval: float = 2) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))


class Deployment:
    def __init__(self, environment: str, root: Path = ROOT):
        if environment not in {"test", "prod"}:
            raise ValueError("Environment must be test or prod.")
        self.environment = environment
        self.root = root
        self.port_base = 18200 if environment == "prod" else 18210

    def docker(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        # runner가 Docker endpoint나 config 경로를 주입하지 못하게 고정한다.
        return subprocess.run(
            [*DOCKER, *args],
            check=check,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root"},
            timeout=getattr(self, "command_timeout", lambda value: value)(900),
        )

    def container(self, slot: str) -> str:
        return f"mate-{self.environment}-{slot}"

    def running(self, slot: str) -> bool:
        result = self.docker(
            "inspect", "--format", "{{.State.Running}}", self.container(slot), check=False
        )
        if result.returncode:
            # Docker 버전별 대소문자 차이를 허용하되, 대상 컨테이너 부재만 정상 처리한다.
            missing = {
                f"{prefix}no such {kind}: {self.container(slot)}"
                for prefix in ("", "error: ", "error response from daemon: ")
                for kind in ("object", "container")
            }
            if result.stderr.strip().casefold() in missing:
                return False
            raise RuntimeError("Cannot inspect backend container; Docker may be unavailable.")
        return result.stdout.strip() == "true"

    def proxy(self, command: str) -> str:
        if hasattr(self, "command_timeout"):
            return proxy_command(command, self.root, self.command_timeout(5))
        return proxy_command(command, self.root)

    def routes(self) -> dict[str, str]:
        return parse_routes(self.proxy(f"show map {MAP_FILE}"))

    def switch(self, slot: str, *, recover: bool = True) -> None:
        """라우팅 한 항목을 전환하고 디스크 map도 보존한다. 호출자는 전역 lock 보유."""
        routes = self.routes()
        path = self.root / "proxy/maps/routes.map"
        original = path.read_text()
        if parse_routes(original) != routes:
            raise RuntimeError(
                "Routing map mismatch; reconcile disk and HAProxy before deployment."
            )
        updated = f"{self.environment}_{slot}"
        try:
            reply = self.proxy(f"set map {MAP_FILE} {self.environment} {updated}")
            if reply.strip():
                raise RuntimeError("HAProxy refused the route switch.")
            if self.routes()[self.environment] != updated:
                raise RuntimeError("HAProxy route verification failed.")
            routes[self.environment] = updated
            atomic_write(
                path,
                "".join(f"{key} {value}\n" for key, value in sorted(routes.items())),
            )
        except Exception as failure:
            if not recover:
                raise RuntimeError(
                    "Maintenance route outcome unknown; no automatic route recovery."
                ) from failure
            # replace 이후 fsync 오류도 가능하므로 메모리만 되돌리면 안 된다.
            recovery_error = None
            try:
                atomic_write(path, original)
            except Exception as error:
                recovery_error = error
            try:
                persisted = parse_routes(path.read_text())
                reply = self.proxy(
                    f"set map {MAP_FILE} {self.environment} {persisted[self.environment]}"
                )
                if reply.strip() or self.routes() != persisted:
                    raise RuntimeError("HAProxy recovery verification failed.")
            except Exception as error:
                raise RuntimeError(
                    "RECOVERY_REQUIRED: disk and HAProxy consistency could not be verified; "
                    "keep both containers running and reconcile routing before retry or restart."
                ) from error
            if recovery_error is not None:
                raise RuntimeError(
                    "RECOVERY_REQUIRED: HAProxy matches the current disk map, but durable "
                    "rollback failed; keep both containers running and repair persistence "
                    "before retry or restart."
                ) from recovery_error
            raise failure

    def start(self, slot: str, image: str, *, prepared: bool = False) -> None:
        self.compose(
            slot,
            image,
            "up",
            "--detach",
            "--no-deps",
            "--force-recreate",
            "--pull",
            "never" if prepared else "always",
            "backend",
            timeout=180 if prepared else 900,
        )

    def compose(self, slot: str, image: str, *arguments: str, timeout: int = 30):
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": "/root",
            "MATE_ENVIRONMENT": self.environment,
            "SLOT": slot,
            "BACKEND_IMAGE": image,
            "BACKEND_PORT": str(self.port_base + (slot == "green")),
            "BACKEND_MEMORY": "2g" if self.environment == "prod" else "1536m",
            "BACKEND_CPUS": "2" if self.environment == "prod" else "1",
            # 실제 서버용 프로필만 선택한다. 자동화 테스트 전용 test 프로필은 사용하지 않는다.
            "BACKEND_SPRING_PROFILE": "prod" if self.environment == "prod" else "dev",
        }
        # 운영에는 테스트 SMTP 허용 주소를 전달하지 않는다.
        test_files = (
            ["--file", str(self.root / "ops/compose/backend-test.yaml")]
            if self.environment == "test"
            else []
        )
        return subprocess.run(
            [
                *DOCKER,
                "compose",
                "--project-name",
                self.container(slot),
                "--project-directory",
                str(self.root / "ops"),
                "--env-file",
                "/dev/null",
                "--file",
                str(self.root / "ops/compose/backend.yaml"),
                *test_files,
                *arguments,
            ],
            check=True,
            env=env,
            timeout=getattr(self, "command_timeout", lambda value: value)(timeout),
            capture_output=True,
            text=True,
        )

    def retire(self, slot: str, drain_seconds: int, shutdown_seconds: int) -> bool:
        if not self.running(slot):
            return True
        backend = f"{self.environment}_{slot}"
        if not wait_until(
            lambda: backend_sessions(proxy_command("show stat", self.root), backend) == 0,
            drain_seconds,
        ):
            return False
        # docker stop은 기한 후 SIGKILL을 보내므로 사용하지 않는다.
        self.docker("update", "--restart=no", self.container(slot))
        self.docker("kill", "--signal=TERM", self.container(slot))
        return wait_until(lambda: not self.running(slot), shutdown_seconds)

    def deploy(
        self,
        image: str,
        *,
        health_seconds: int = 180,
        drain_seconds: int = 300,
        shutdown_seconds: int = 900,
    ) -> str:
        if self.environment == "prod":
            maintenance = load_sibling(self.root, "backend_maintenance.py")
            return maintenance.Production(self, sys.modules[__name__]).run(image)
        cutover = load_sibling(self.root, "backend_test_cutover.py")
        return cutover.TestCutover(self, sys.modules[__name__]).run(image)

    def rolling_deploy(
        self,
        image: str,
        *,
        health_seconds: int = 180,
        drain_seconds: int = 300,
        shutdown_seconds: int = 900,
        prepared: bool = False,
    ) -> str:
        validate_image(image)
        # 31GiB가 남은 현재 VM에서 무한 이미지 적재를 하지 않도록 여유를 확인한다.
        if shutil.disk_usage(self.root).free < 10 * 1024**3:
            raise RuntimeError("At least 10 GiB free disk space is required before deployment.")
        routes = self.routes()
        old = routes[self.environment].rsplit("_", 1)[1]
        new = "green" if old == "blue" else "blue"
        # 이전 배포에서 drain이 끝나지 않은 슬롯을 덮어쓰지 않는다.
        if self.running(new):
            raise RuntimeError(
                "Inactive slot is still running. Finish its drain before another deployment."
            )
        if prepared:
            self.start(new, image, prepared=True)
        else:
            self.start(new, image)
        port = self.port_base + (new == "green")
        consecutive = 0

        def healthy():
            nonlocal consecutive
            consecutive = consecutive + 1 if health_ready(port) else 0
            return consecutive >= 3 and backend_up(
                proxy_command("show stat", self.root), f"{self.environment}_{new}"
            )

        if not wait_until(healthy, health_seconds):
            # 실패한 새 인스턴스에도 background 작업이 있을 수 있으므로 강제 삭제하지 않는다.
            if self.running(new):
                self.docker("update", "--restart=no", self.container(new))
                self.docker("kill", "--signal=TERM", self.container(new))
            raise RuntimeError("Candidate readiness failed. Existing routing is unchanged.")
        self.switch(new)
        if not health_ready(port):
            if self.running(old) and health_ready(self.port_base + (old == "green")):
                self.switch(old)
            raise RuntimeError(
                "Health failed after switching; inspect active routing and both containers."
            )
        atomic_write(
            self.root / f"state/{self.environment}.json",
            json.dumps(
                {
                    "image": image,
                    "active": new,
                    "previous": old,
                    "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            )
            + "\n",
        )
        if not self.retire(old, drain_seconds, shutdown_seconds):
            return "DRAIN_PENDING"
        return "DEPLOYED"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=("test", "prod"))
    parser.add_argument("image", nargs="?")
    parser.add_argument("--finish-drain", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("Install and run the reviewed root-owned deployment command through sudo.")
    if args.finish_drain == bool(args.image):
        parser.error("Supply an image digest OR --finish-drain.")
    # test/prod 모두 map 파일을 공유하므로 전체 배포를 직렬화한다.
    lock_path = ROOT / "state/deploy.lock"
    root_path(lock_path, private=True)
    descriptor = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "r+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another deployment is running.") from None
        installation = ROOT / "state/ops-installation.json"
        if installation.exists() or installation.is_symlink():
            root_path(installation, private=True)
            if json.loads(installation.read_text()).get("phase") != "complete":
                raise RuntimeError("Deployment tool installation is incomplete.")
        deploy = Deployment(args.environment)
        if args.finish_drain:
            if args.environment == "test":
                cutover = load_sibling(ROOT, "backend_test_cutover.py")
                cutover.Journal(ROOT, sys.modules[__name__]).refuse_incomplete()
                raise RuntimeError("Test finish-drain is not supported by the writer barrier.")
            if args.environment == "prod":
                maintenance = load_sibling(ROOT, "backend_maintenance.py")
                maintenance.Journal(ROOT, sys.modules[__name__]).refuse_incomplete()
            active = deploy.routes()[args.environment].rsplit("_", 1)[1]
            inactive = "green" if active == "blue" else "blue"
            result = "DEPLOYED" if deploy.retire(inactive, 300, 900) else "DRAIN_PENDING"
        else:
            result = deploy.deploy(args.image)
        print(result)
        if result in {"DRAIN_PENDING", "DEFERRED_BUSY"}:
            raise SystemExit(2)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError:
        # compose 출력에는 설정값이 포함될 수 있어 그대로 노출하지 않는다.
        print("Docker command failed; inspect protected VM logs.", file=sys.stderr)
        raise SystemExit(1) from None
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        print(
            "Deployment refused or incomplete; inspect root-owned state. Details suppressed.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
