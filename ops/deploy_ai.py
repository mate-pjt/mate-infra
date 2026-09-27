#!/usr/bin/python3 -I
"""단일 GPU OCR만 digest로 교체한다. 비밀값·하위 명령 출력은 공개하지 않는다."""

import fcntl
import hmac
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

REPOSITORY = "ghcr.io/mate-pjt/mate-ai"
COMPOSE = Path("/opt/mate/ops/compose/ai.yaml")
CONFIG = Path("/etc/mate/ai/runtime.json")
STATE_DIR = Path("/var/lib/mate-ai")
DOCKER = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]
ENVIRONMENT = {"PATH": "/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C"}
PROJECT = "mate-ai"
PREVIOUS = "mate-ai-previous"
WARMUP = "mate-ai-warmup"
LABEL = {"io.mate.managed": "ai-v1"}
TMPFS = (
    "/tmp:rw,nosuid,size=256m,uid=10001,gid=10001,mode=700",
    "/models/locks:rw,noexec,nosuid,size=16m,uid=10001,gid=10001,mode=700",
    "/models/func_ret:rw,noexec,nosuid,size=16m,uid=10001,gid=10001,mode=700",
    "/models/temp:rw,noexec,nosuid,size=64m,uid=10001,gid=10001,mode=700",
)
# CPU-only metadata check runs before the currently serving GPU model is stopped.
MODEL_CHECK = """
from importlib.metadata import version, PackageNotFoundError
from pathlib import Path
assert version('paddlepaddle-gpu') == '3.3.1'
assert version('paddleocr') == '3.7.0'
try:
    version('paddlepaddle')
except PackageNotFoundError:
    pass
else:
    raise RuntimeError('CPU runtime conflict')
p = Path('/models/official_models')
assert p.is_dir() and any(p.iterdir()) and not p.is_symlink()
assert not any(x.is_symlink() for x in p.rglob('*'))
"""
GPU_CHECK = (
    "from mate_ai.capabilities.business_registration_ocr.adapters.providers.paddle "
    "import PaddleOcrEngine; PaddleOcrEngine().load()"
)


def validate_image(image: str) -> str:
    """태그·옵션·다른 저장소를 허용하지 않는다."""
    if re.fullmatch(re.escape(REPOSITORY) + r"@sha256:[0-9a-f]{64}", image) is None:
        raise RuntimeError("Supply one immutable Mate AI SHA256 image digest.")
    return image


def project_name(image: str) -> str:
    """이전 컨테이너를 Compose가 새 배포의 서비스로 재사용하지 않게 분리한다."""
    return "mate-ai-" + validate_image(image).rsplit(":", 1)[1]


def trusted_path(path: Path, *, directory: bool = False, private: bool = False) -> None:
    """모든 부모와 파일의 root 소유·단일 링크·쓰기 권한을 검사한다."""
    for entry in (*reversed(path.parents), path):
        info = entry.lstat()
        is_directory = entry != path or directory
        correct_type = stat.S_ISDIR if is_directory else stat.S_ISREG
        if (
            not correct_type(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o022
            or (not is_directory and info.st_nlink != 1)
            or (entry == path and private and info.st_mode & 0o077)
        ):
            raise RuntimeError("Unsafe root-owned deployment input; inspect permissions.")


def unique_json(text: str):
    """중복 JSON 키를 거부하여 보안 설정 해석을 하나로 만든다."""

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise RuntimeError("Duplicate configuration key.")
            result[key] = value
        return result

    return json.loads(text, object_pairs_hook=unique)


def validate_config(config: dict) -> dict[str, str]:
    """root가 검증한 test/prod 계약 스냅샷과 공유 서버 설정을 대조한다."""
    expected = {"shared_token", "download_allowed_hosts", "minimum_confidence", "backends"}
    if not isinstance(config, dict) or set(config) != expected:
        raise RuntimeError("AI runtime configuration keys do not match the reviewed contract.")
    token = config["shared_token"]
    if not isinstance(token, str) or re.fullmatch(r"[A-Za-z0-9_+=/.-]{32,512}", token) is None:
        raise RuntimeError("AI shared token is missing or malformed.")
    hosts, confidence, backends = (
        config["download_allowed_hosts"],
        config["minimum_confidence"],
        config["backends"],
    )
    if (
        not isinstance(hosts, list)
        or len(hosts) != 2
        or any(
            not isinstance(host, str)
            or re.fullmatch(
                r"mate-(?:test|prod)-documents-[a-z0-9-]+\.s3\.ap-northeast-2\.amazonaws\.com", host
            )
            is None
            for host in hosts
        )
        or len(set(hosts)) != 2
        or not isinstance(confidence, (int, float))
        or isinstance(confidence, bool)
        or not math.isfinite(confidence)
        or not 0 <= confidence <= 1
        or not isinstance(backends, dict)
        or set(backends) != {"test", "prod"}
    ):
        raise RuntimeError(
            "Explicit S3 bucket allowlist, confidence and both backend contracts required."
        )
    for environment in ("test", "prod"):
        item = backends[environment]
        if (
            not isinstance(item, dict)
            or set(item) != {"base_url", "internal_token", "document_host"}
            or item["base_url"] != "http://10.60.0.2:8100"
            or not isinstance(item["internal_token"], str)
            or not hmac.compare_digest(item["internal_token"].encode(), token.encode())
            or not isinstance(item["document_host"], str)
            or not item["document_host"].startswith(f"mate-{environment}-documents-")
            or item["document_host"] not in hosts
        ):
            raise RuntimeError("Test/prod OCR URL, shared token or S3 host contract mismatch.")
    return {
        **ENVIRONMENT,
        "MATE_AI_TOKEN": token,
        "MATE_AI_DOWNLOAD_HOSTS": json.dumps(hosts),
        "MATE_AI_CONFIDENCE": str(confidence),
    }


def write_state(path: Path, state: dict) -> None:
    """교체 단계·이전 digest만 원자 기록한다. 비밀값은 저장하지 않는다."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(state, stream, sort_keys=True)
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


class Deployment:
    """운영 경로는 고정하며 테스트는 의존성만 가짜로 주입한다."""

    def __init__(self):
        self.state_path = STATE_DIR / "deployment.json"
        self.environment = {}

    def command(self, *args: str, environment=None, timeout=900):
        """Docker 출력에는 토큰이 있을 수 있어 모든 오류 출력을 억제한다."""
        try:
            result = subprocess.run(
                [*DOCKER, *args],
                env=environment or ENVIRONMENT,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd="/",
            )
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError(
                "AI Docker operation failed or timed out; details suppressed."
            ) from None
        if result.returncode:
            raise RuntimeError("AI Docker operation failed; details suppressed.")
        return result.stdout

    def container(self, name: str):
        """존재하지 않음과 Docker 조회 실패를 구분하고 관리 대상만 허용한다."""
        names = self.command("ps", "-a", "--filter", f"name=^/{name}$", "--format", "{{.Names}}")
        if not names.strip():
            return None
        if names.strip() != name:
            raise RuntimeError("Unexpected AI container inventory.")
        item = json.loads(self.command("inspect", name))[0]
        if (
            item["Name"] != f"/{name}"
            or any(item["Config"].get("Labels", {}).get(k) != v for k, v in LABEL.items())
            or (
                name != WARMUP
                and item["Config"]["Labels"].get("com.docker.compose.project")
                != project_name(item["Config"]["Image"])
            )
            or (
                name != WARMUP
                and item["Config"]["Labels"].get("com.docker.compose.service") != "ai"
            )
            or item["State"].get("Paused")
            or item["State"].get("Restarting")
        ):
            raise RuntimeError("Existing AI container is not in the reviewed managed state.")
        validate_image(item["Config"]["Image"])
        return item

    def check_inventory(self, state: dict):
        """중간에 끊긴 배포나 수동 변경을 자동 추정하여 덮어쓰지 않는다."""
        if not isinstance(state, dict) or set(state) != {"phase", "current", "previous"}:
            raise RuntimeError("Unknown AI deployment state.")
        if state["phase"] != "idle":
            raise RuntimeError(
                "RECOVERY_REQUIRED: interrupted AI deployment; inspect before retry."
            )
        for key in ("current", "previous"):
            if state[key] is not None:
                validate_image(state[key])
        current, previous = self.container(PROJECT), self.container(PREVIOUS)
        for item, key in ((current, "current"), (previous, "previous")):
            if (item is None) != (state[key] is None) or (
                item is not None and item["Config"]["Image"] != state[key]
            ):
                raise RuntimeError("AI digest state and container inventory disagree.")
        if previous and previous["State"]["Running"]:
            raise RuntimeError("Previous AI container is unexpectedly running; no GPU replacement.")
        if self.container(WARMUP):
            raise RuntimeError("Existing GPU warmup needs manual inspection.")
        return current, previous

    def isolated_run(self, image: str, code: str, *, gpu=False):
        """서빙 중 모델을 건드리지 않는 CPU 검사와 오프라인 GPU 예열을 분리한다."""
        args = [
            "run",
            "--rm",
            "--name",
            WARMUP,
            "--label",
            "io.mate.managed=ai-v1",
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--user",
            "10001:10001",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "256",
            "--cpus",
            "4",
            "--memory",
            "6g",
            "--shm-size",
            "256m",
            "--env",
            "HOME=/tmp",
            "--env",
            "PADDLE_PDX_CACHE_HOME=/models",
            "--env",
            "PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True",
        ]
        for mount in TMPFS:
            args.extend(["--tmpfs", mount])
        if gpu:
            args.extend(["--gpus", "device=0"])
        args.extend(["--entrypoint", "python", image, "-c", code])
        try:
            self.command(*args, timeout=360)
        finally:
            # CLI timeout does not stop its container. Remove only the inspected dedicated smoke.
            if self.container(WARMUP):
                self.command("stop", "--time", "45", WARMUP)
                # --rm can already have removed the stopped container.
                if self.container(WARMUP):
                    self.command("rm", WARMUP)

    def preflight(self, image: str):
        """이미지를 확보하고 OS·UID·숨겨진 volume 및 실제 모델 탑재를 확인한다."""
        self.command("pull", image, timeout=3600)
        item = json.loads(self.command("image", "inspect", image))[0]
        if (
            item["Os"] != "linux"
            or item["Architecture"] != "amd64"
            or item["Config"]["User"] != "10001:10001"
            or item["Config"].get("Volumes")
            or image not in item.get("RepoDigests", [])
        ):
            raise RuntimeError("AI image does not satisfy the immutable GPU runtime contract.")
        self.isolated_run(image, MODEL_CHECK)
        self.compose(image, "config", "--quiet")

    def compose(self, image: str, *args: str):
        """환경·파일·프로젝트·서비스를 runner 입력과 완전히 분리한다."""
        return self.command(
            "compose",
            "--project-name",
            project_name(image),
            "--project-directory",
            "/opt/mate/ops",
            "--env-file",
            "/dev/null",
            "--file",
            str(COMPOSE),
            *args,
            environment={**self.environment, "MATE_AI_IMAGE": image},
        )

    def ready(self, image: str, timeout=360):
        """프로세스 생존이 아니라 실제 Paddle GPU warmup 후 readiness를 기다린다."""
        deadline = time.monotonic() + timeout
        opener = build_opener(ProxyHandler({}))
        while True:
            item = self.container(PROJECT)
            if item and item["State"]["Running"] and item["Config"]["Image"] == image:
                try:
                    with opener.open(
                        "http://127.0.0.1:8100/internal/health/ready", timeout=3
                    ) as response:
                        if (
                            response.status == 200
                            and response.geturl() == "http://127.0.0.1:8100/internal/health/ready"
                            and json.loads(response.read(1024)) == {"status": "UP"}
                        ):
                            return
                except (OSError, ValueError):
                    pass
            if time.monotonic() >= deadline:
                raise RuntimeError("AI GPU readiness did not become healthy.")
            time.sleep(2)

    def deploy(self, image: str, state: dict):
        """단일 모델을 교체하고 실패 시 기존 컨테이너 설정 그대로 복원한다."""
        validate_image(image)
        current, previous = self.check_inventory(state)
        if state["current"] == image:
            expected = {
                "MATE_OCR_INTERNAL_TOKEN": self.environment["MATE_AI_TOKEN"],
                "MATE_OCR_DOWNLOAD_ALLOWED_HOSTS": self.environment["MATE_AI_DOWNLOAD_HOSTS"],
                "MATE_OCR_MINIMUM_CONFIDENCE": self.environment["MATE_AI_CONFIDENCE"],
                "MATE_OCR_PROVIDER": "paddle",
                "MATE_OCR_ENVIRONMENT": "production",
                "MATE_OCR_ALLOW_HTTP_DOWNLOAD": "false",
            }
            actual = {}
            for entry in current["Config"].get("Env", []):
                key, _, value = entry.partition("=")
                if key in expected:
                    if key in actual:
                        raise RuntimeError("Duplicate running AI runtime configuration.")
                    actual[key] = value
            if set(actual) != set(expected) or any(
                not hmac.compare_digest(actual[key].encode(), value.encode())
                for key, value in expected.items()
            ):
                raise RuntimeError("Running AI config differs; review a controlled config restart.")
            self.ready(image)
            return
        self.preflight(image)
        # 먼저 상태를 기록하므로 중간에 전원이 꺼져도 무조건 재배포하지 않는다.
        write_state(self.state_path, {**state, "phase": "replacing"})
        renamed = False
        candidate_started = False
        previous_removed = False
        try:
            if previous:
                self.command(
                    "rm", PREVIOUS
                )  # stopped, validated, two-generations-old container only
                previous_removed = True
            if current:
                self.command("stop", "--time", "45", PROJECT)
                self.command("rename", PROJECT, PREVIOUS)
                renamed = True
            self.isolated_run(image, GPU_CHECK, gpu=True)
            candidate_started = True  # compose can create a container even when CLI exits nonzero
            self.compose(image, "up", "-d", "--no-deps", "--pull", "never", "--no-build", "ai")
            self.ready(image)
            write_state(
                self.state_path, {"phase": "idle", "current": image, "previous": state["current"]}
            )
        except Exception:
            try:
                if self.container(WARMUP):
                    raise RuntimeError("GPU warmup still exists; do not start a second GPU model.")
                if candidate_started and self.container(PROJECT):
                    self.command("stop", "--time", "45", PROJECT)
                    self.command("rm", PROJECT)
                if renamed:
                    self.command("rename", PREVIOUS, PROJECT)
                    self.command("start", PROJECT)
                    self.ready(state["current"])
                elif current:
                    # A failed rename or stop may have already stopped the serving container.
                    self.command("start", PROJECT)
                    self.ready(state["current"])
                write_state(
                    self.state_path,
                    {
                        "phase": "idle",
                        "current": state["current"],
                        "previous": None if previous_removed or renamed else state["previous"],
                    },
                )
            except Exception:
                raise RuntimeError(
                    "RECOVERY_REQUIRED: AI rollback failed; state retained, inspect manually."
                ) from None
            raise RuntimeError(
                "AI update failed; previous service restored (or initial service absent)."
            ) from None


def main() -> None:
    """고정 root 경로·프로세스 lock을 확보한 뒤에만 배포를 시작한다."""
    try:
        if sys.platform != "linux" or os.geteuid() != 0 or len(sys.argv) != 2:
            raise RuntimeError("Run the fixed AI deployment command as root with one digest.")
        image = validate_image(sys.argv[1])
        os.umask(0o077)
        os.chdir("/")
        trusted_path(Path(__file__))
        trusted_path(COMPOSE)
        trusted_path(CONFIG, private=True)
        trusted_path(STATE_DIR, directory=True, private=True)
        trusted_path(STATE_DIR / "deployment.json", private=True)
        lock = os.open(STATE_DIR / "deploy.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock, "w") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != 0
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                raise RuntimeError("Unsafe AI deployment lock.")
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Another AI deployment is in progress.") from None
            deployment = Deployment()
            deployment.environment = validate_config(unique_json(CONFIG.read_text()))
            deployment.deploy(image, unique_json(deployment.state_path.read_text()))
        print("DEPLOYED: shared AI GPU readiness passed; previous digest retained when present.")
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit(
            "AI deployment failed; sensitive details suppressed; inspect durable state."
        ) from None


if __name__ == "__main__":
    main()
