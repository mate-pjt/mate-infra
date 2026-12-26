"""실제 HAProxy와 합성 인증 backend로 검증한다. Spring 인증 검증은 아니다."""

import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from ops.backend_maintenance import Production
from ops.deploy import Deployment, backend_sessions, parse_routes

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "/internal/v1/nara"
AUTHORIZATION = "Bearer synthetic-ingestion-test-only"
OPERATIONS = (
    "BID_NOTICE_LIST",
    "LICENSE_LIMIT",
    "PARTICIPATION_REGION",
    "BASE_AMOUNT",
    "PURCHASE_ITEM",
    "BID_RESULT",
)
# mate-pipelines components/mate_pipelines/{nara,backend,backfill,base_amount,
# bid_notice_enrichment,bid_result,purchase_item,license_limit}의 실제 호출 계약.
# HAProxy 설정에서 테스트 사례를 생성하지 않아 허용 경로 누락도 탐지한다.
GET_PATHS = [
    "industry-master/sync-runs/17",
    "bid-notices/license-limit-collection-targets",
    "base-amount-collection-requests/pending",
    *(f"collection-runs/17/operations/{operation}/readiness" for operation in OPERATIONS),
    "collection-runs/17/operations/PURCHASE_ITEM/unresolved-targets",
    "collection-runs/17/operations/BID_RESULT/unresolved-targets",
    "range-collection/attempts/23/progress",
    "range-collection/attempts/23/notices",
]
POST_PATHS = [
    "industry-master/sync-runs",
    "industry-master/sync-runs/17/completion",
    "source-payloads",
    "bid-notice-license-limits/source-payloads/ingest",
    "bid-notice-participation-regions/source-payloads",
    "bid-notice-base-amounts/source-payloads",
    "bid-notice-purchase-items/source-payloads",
    "bid-result-source-payloads",
    "industry-master/source-payloads/ingest",
    "collection-runs",
    "base-amount-recheck-runs",
    "bid-result-recheck-runs",
    "bid-notices/base-amount-collection-failures",
    "bid-notice-purchase-items/collection-failures",
    *(
        f"collection-runs/17/operations/{operation}/{action}"
        for operation in OPERATIONS
        for action in ("complete", "failure")
    ),
    "collection-runs/17/operations/PURCHASE_ITEM/targets",
    "collection-runs/17/operations/BID_RESULT/detail-targets",
    "base-amount-collection-requests/31/claim",
    *(
        f"purchase-item-collection-requests/31/{action}"
        for action in ("claim", "complete", "failure")
    ),
    "bid-result-targets/43/failures",
    *(
        f"range-collection/attempts/23/{action}"
        for action in ("claim", "lease-renewals", "terminal")
    ),
    *(
        f"range-collection/attempts/23/operations/{operation}/{action}"
        for operation in OPERATIONS
        for action in ("completions", "failures")
    ),
    *(
        f"range-collection/attempts/23/initial-targets/{phase}"
        for phase in ("BASE_AMOUNT", "A_VALUE", "BID_RESULT_SUMMARY")
    ),
]
COLLECTION_REQUESTS = [
    (method, f"{PREFIX}/{path}")
    for method, paths in (("GET", GET_PATHS), ("POST", POST_PATHS))
    for path in paths
]
pytestmark = pytest.mark.skipif(
    os.environ.get("MATE_DOCKER_TESTS") != "1",
    reason="Set MATE_DOCKER_TESTS=1 for isolated HAProxy integration tests",
)

# 실제 secret·DB·외부 API 없이 header 전달과 proxy 차단을 구별하는 테스트 double.
# 내부 경로 이외에는 전부 200으로 응답하여 잘못 통과한 요청이 404처럼 보이지 않게 한다.
SYNTHETIC_BACKEND = r"""
import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

def handler(slot):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle_request(self):
            if self.headers.get("Upgrade") == "websocket":
                key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", accept)
                self.end_headers()
                self.rfile.read(1)
                self.close_connection = True
                return
            body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
            valid = self.headers.get("Authorization") == "Bearer synthetic-ingestion-test-only"
            status = 401 if self.path.startswith("/internal/") and not valid else 200
            if self.path.endswith("?hold=1") and status == 200:
                Path("/tmp/inflight-started").touch()
                deadline = time.monotonic() + 30
                while not Path("/tmp/release-inflight").exists():
                    if time.monotonic() >= deadline:
                        status = 504
                        break
                    time.sleep(0.05)
            data = json.dumps({"slot": slot, "method": self.command,
                               "path": self.path, "body": body}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Synthetic-Backend", slot)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = handle_request

        def log_message(self, *_args):
            pass

    return Handler

for port, slot in ((18200, "prod-blue"), (18201, "prod-green"),
                   (18210, "test-blue"), (18211, "test-green")):
    server = ThreadingHTTPServer(("127.0.0.1", port), handler(slot))
    threading.Thread(target=server.serve_forever, daemon=True).start()
threading.Event().wait()
"""

# http.client는 dot segment·중복 slash를 고치지 않으므로 HAProxy에 원문이 도달한다.
REQUESTS_SCRIPT = r"""
import http.client
import json
import sys

responses = []
for request in json.load(sys.stdin):
    connection = http.client.HTTPConnection("127.0.0.1", request["port"], timeout=40)
    connection.request(request["method"], request["path"],
                       body=request["body"], headers=request["headers"])
    response = connection.getresponse()
    body = response.read().decode()
    responses.append({"status": response.status,
                      "backend": response.getheader("X-Synthetic-Backend"),
                      "body": json.loads(body) if body.startswith("{") else None})
    connection.close()
print(json.dumps(responses))
"""


# 화면의 알림 연결처럼, 연결한 뒤 서버나 proxy가 끊을 때까지 그대로 둔다.
WEBSOCKET_SCRIPT = r"""
import socket
import sys

connection = socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=60)
connection.sendall(b"GET /ws HTTP/1.1\r\nHost: synthetic\r\nUpgrade: websocket\r\n"
                   b"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                   b"Sec-WebSocket-Key: c3ludGhldGljLXdlYi1rZXk=\r\n\r\n")
print(connection.recv(4096).split(b"\r\n")[0].decode(), flush=True)
while connection.recv(4096):
    pass
print("closed", flush=True)
"""


def docker(*args, **kwargs):
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=True, timeout=90, **kwargs
    ).stdout


def wait_for(predicate):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except subprocess.CalledProcessError, ValueError:
            pass
        time.sleep(0.2)
    pytest.fail("Isolated HAProxy condition timed out")


def request(method, path, *, port=18080, authorization=AUTHORIZATION):
    headers = {"Content-Type": "application/json"}
    if authorization is not None:
        headers["Authorization"] = authorization
    return {
        "method": method,
        "path": path,
        "port": port,
        "headers": headers,
        "body": '{"synthetic":true}' if method == "POST" else "",
    }


@pytest.fixture(scope="module")
def haproxy(tmp_path_factory):
    """고정 이미지·network-none·임시 mount만 사용하고 이번 컨테이너만 정리한다."""
    directory = tmp_path_factory.mktemp("haproxy-routing")
    identifier = uuid.uuid4().hex[:12]
    app, proxy = f"mate-routing-app-{identifier}", f"mate-routing-proxy-{identifier}"
    config = (
        (ROOT / "ops/haproxy/haproxy.cfg")
        .read_text()
        .replace(
            "stats socket /run/haproxy/admin.sock mode 600 level admin",
            "stats socket ipv4@127.0.0.1:19999 level admin",
        )
    )
    (directory / "haproxy.cfg").write_text(config)
    (directory / "backend.py").write_text(SYNTHETIC_BACKEND)
    (directory / "maps").mkdir()
    (directory / "maps/routes.map").write_text((ROOT / "ops/haproxy/routes.map").read_text())
    proxy_image = yaml.safe_load((ROOT / "ops/compose/proxy.yaml").read_text())["services"][
        "proxy"
    ]["image"]

    def control(command):
        script = (
            "import socket; s=socket.create_connection(('127.0.0.1',19999)); s.sendall("
            + repr((command + "\n").encode())
            + "); s.shutdown(socket.SHUT_WR); data=b''\n"
            "while chunk:=s.recv(65536): data+=chunk\nprint(data.decode())"
        )
        return docker("exec", app, "python", "-c", script)

    def send(requests):
        return json.loads(
            docker("exec", "-i", app, "python", "-c", REQUESTS_SCRIPT, input=json.dumps(requests))
        )

    try:
        docker(
            "run",
            "-d",
            "--pull=never",
            "--name",
            app,
            "--network",
            "none",
            "--mount",
            f"type=bind,source={directory / 'backend.py'},target=/backend.py,readonly",
            "python:3.14-alpine@sha256:c6ead215bfd31f1e433d968853b7a769989117115b728874824e6c0a27cb96fc",
            "python",
            "/backend.py",
        )
        proxy_args = [
            "--network",
            f"container:{app}",
            "--user",
            "0:0",
            "--mount",
            f"type=bind,source={directory},target=/usr/local/etc/haproxy,readonly",
            proxy_image,
        ]
        # 실행 전에 운영 이미지의 실제 parser로 설정을 검사한다.
        docker(
            "run",
            "--rm",
            "--pull=never",
            *proxy_args,
            "haproxy",
            "-c",
            "-f",
            "/usr/local/etc/haproxy/haproxy.cfg",
        )
        docker("run", "-d", "--pull=never", "--name", proxy, *proxy_args)
        wait_for(lambda: send([request("GET", "/")])[0]["backend"] == "prod-blue")
        wait_for(lambda: send([request("GET", "/", port=18081)])[0]["backend"] == "test-blue")
        yield SimpleNamespace(app=app, send=send, control=control)
    finally:
        for container in (proxy, app):
            subprocess.run(["docker", "rm", "--force", container], capture_output=True, timeout=30)


@pytest.mark.parametrize(
    "authorization", [AUTHORIZATION, None, "Bearer wrong-test-only", "Basic test"]
)
def test_prod_collection_forwards_to_synthetic_authentication(haproxy, authorization):
    requests = [
        request(method, path, authorization=authorization) for method, path in COLLECTION_REQUESTS
    ]
    # query는 허용 경로의 일부가 아니며 본문과 함께 원문으로 전달해야 한다.
    requests.append(
        request(
            "GET",
            f"{PREFIX}/range-collection/attempts/23/notices"
            "?requestId=1&targetId=2&limit=1000&afterBidNoticeId=3",
            authorization=authorization,
        )
    )
    responses = haproxy.send(requests)
    for sent, received in zip(requests, responses, strict=True):
        assert received["status"] == (200 if authorization == AUTHORIZATION else 401), sent["path"]
        assert received["backend"] == "prod-blue", sent["path"]
        assert received["body"] == {
            "slot": "prod-blue",
            **{key: sent[key] for key in ("method", "path", "body")},
        }


def test_prod_rejects_wrong_methods_and_noncanonical_collection_paths(haproxy):
    requests = []
    for method, path in COLLECTION_REQUESTS:
        # collection-runs 등 같은 리소스의 다른 메서드도 자동 허용하지 않는다.
        requests.extend(
            request(other, path)
            for other in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
            if other != method
        )
        requests.extend(
            request(method, variant)
            for variant in (
                path + "/",
                path + "/admin",
                path + "-extra",
                path + ";parameter=1",
                path.replace("/nara/", "/nara-extra/"),
                path.replace("/nara/", "/NARA/"),
                path.replace("/nara/", "/nara//"),
                path.replace("/nara/", "/nara/./"),
                path.replace("/nara/", "/nara/../"),
                path.replace("/nara/", "/nara/%2e%2e/"),
                path.replace("/nara/", "/nara%2f"),
                path.replace("/nara/", "/nar%61/"),
                path.replace("/internal/", "/%69nternal/"),
                "/" + path,
            )
        )
    for sent, received in zip(requests, haproxy.send(requests), strict=True):
        assert received["status"] == 404, (sent["method"], sent["path"])
        assert received["backend"] is None, sent["path"]


def test_other_internal_and_management_routes_stay_blocked(haproxy):
    paths = [
        "/internal",
        "/internal/",
        "/internal/admin",
        "/internal/%",
        "/internal/%ZZ",
        "/internal/%00/admin",
        "/internal/v1/other/source-payloads",
        "/internal/v1/nara",
        "/internal/v1/nara/",
        "/internal/v1/narax/source-payloads",
        f"{PREFIX}/a-value-component-definitions",
        f"{PREFIX}/a-value-component-definitions/41/approval",
        f"{PREFIX}/a-value-component-definitions/41/rejection",
        f"{PREFIX}/future-management-endpoint",
        f"{PREFIX}/bid-notices/base-amount-collection-targets",
        f"{PREFIX}/collection-runs/17/operations/UNKNOWN/readiness",
        f"{PREFIX}/range-collection/attempts/23/initial-targets/UNKNOWN",
        *(
            f"{PREFIX}/collection-runs/{identifier}/operations/BID_NOTICE_LIST/readiness"
            for identifier in ("0", "-1", "01", "abc", "%31")
        ),
        "/actuator",
        "/actuator/health",
        "/actuator/health/readiness",
        "/ACTUATOR/env",
        "/api/internal/nara/source-payloads",
        "/api/v1/internal/nara/source-payloads",
    ]
    requests = [
        request(method, path, port=port)
        for port in (18080, 18081)
        for method in ("GET", "POST")
        for path in paths
    ]
    for sent, received in zip(requests, haproxy.send(requests), strict=True):
        assert received["status"] == 404, sent["path"]
        assert received["backend"] is None, sent["path"]


def test_test_frontend_keeps_collection_blocked_even_with_service_token(haproxy):
    requests = [request(method, path, port=18081) for method, path in COLLECTION_REQUESTS]
    for sent, received in zip(requests, haproxy.send(requests), strict=True):
        assert received["status"] == 404, sent["path"]
        assert received["backend"] is None, sent["path"]


def test_sync_runs_allow_only_three_canonical_method_paths(haproxy):
    paths = [
        f"{PREFIX}/industry-master/sync-runs/{identifier}{suffix}"
        for identifier in ("0", "-1", "01", "+1", "1.0", "abc", "%31", "1%2f2")
        for suffix in ("", "/completion")
    ]
    canonical = f"{PREFIX}/industry-master/sync-runs/17"
    paths.extend(
        [
            "/." + canonical,
            "/x/.." + canonical,
            "/%2e" + canonical,
            "/x/%2e%2e" + canonical,
            canonical.replace("industry-master", "industry%2dmaster"),
            canonical.replace("industry-master", "industry%252dmaster"),
            canonical + "/complete",
            canonical + "/completion/extra",
            canonical.replace("sync-runs", "sync-runs-extra"),
        ]
    )
    requests = [
        request(method, path, port=port)
        for port in (18080, 18081)
        for method in ("GET", "POST")
        for path in paths
    ]
    for sent, received in zip(requests, haproxy.send(requests), strict=True):
        assert received["status"] == 404, sent["path"]
        assert received["backend"] is None, sent["path"]


def test_collection_follows_active_map_without_cutting_inflight_request(haproxy):
    slow = None
    try:
        slow = subprocess.Popen(
            ["docker", "exec", "-i", haproxy.app, "python", "-c", REQUESTS_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        slow.stdin.write(json.dumps([request("POST", f"{PREFIX}/source-payloads?hold=1")]))
        slow.stdin.close()
        slow.stdin = None
        wait_for(
            lambda: (
                docker(
                    "exec",
                    haproxy.app,
                    "python",
                    "-c",
                    "from pathlib import Path; print(Path('/tmp/inflight-started').exists())",
                ).strip()
                == "True"
            )
        )
        assert backend_sessions(haproxy.control("show stat"), "prod_blue") >= 1
        assert not haproxy.control(
            "set map /usr/local/etc/haproxy/maps/routes.map prod prod_green"
        ).strip()
        requests = [request(method, path) for method, path in COLLECTION_REQUESTS]
        for received in haproxy.send(requests):
            assert received["status"] == 200
            assert received["backend"] == "prod-green"
        assert haproxy.send([request("GET", "/api/v1/public")])[0]["backend"] == "prod-green"
        assert (
            haproxy.send([request("GET", "/api/v1/public", port=18081)])[0]["backend"]
            == "test-blue"
        )
        assert (
            haproxy.send([request("POST", f"{PREFIX}/source-payloads", port=18081)])[0]["status"]
            == 404
        )
        assert slow.poll() is None
        docker(
            "exec",
            haproxy.app,
            "python",
            "-c",
            "from pathlib import Path; Path('/tmp/release-inflight').touch()",
        )
        output, error = slow.communicate(timeout=15)
        assert slow.returncode == 0, error
        assert json.loads(output)[0]["status"] == 200
        assert json.loads(output)[0]["backend"] == "prod-blue"
        wait_for(lambda: backend_sessions(haproxy.control("show stat"), "prod_blue") == 0)
        assert parse_routes(haproxy.control("show map /usr/local/etc/haproxy/maps/routes.map")) == {
            "prod": "prod_green",
            "test": "test_blue",
        }
    finally:
        if slow and slow.poll() is None:
            docker(
                "exec",
                haproxy.app,
                "python",
                "-c",
                "from pathlib import Path; Path('/tmp/release-inflight').touch()",
            )
            slow.communicate(timeout=15)
        assert not haproxy.control(
            "set map /usr/local/etc/haproxy/maps/routes.map prod prod_blue"
        ).strip()


def test_prod_drain_closes_websockets_after_requests_finish(haproxy, tmp_path):
    """처리 중인 일반 요청이 끝난 뒤 이전 슬롯의 알림 연결만 끊고, test의 연결은 그대로 둔다."""
    helper = SimpleNamespace(
        proxy_command=lambda command, root, timeout: haproxy.control(command),
        backend_sessions=backend_sessions,
    )
    production = Production(Deployment("prod", tmp_path), helper)

    def run(script, *args):
        return subprocess.Popen(
            ["docker", "exec", "-i", haproxy.app, "python", "-c", script, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

    def flag(action):
        docker("exec", haproxy.app, "sh", "-c", action)

    flag("rm -f /tmp/inflight-started /tmp/release-inflight")
    prod, test = run(WEBSOCKET_SCRIPT, "18080"), run(WEBSOCKET_SCRIPT, "18081")
    slow = run(REQUESTS_SCRIPT)
    try:
        assert prod.stdout.readline().startswith("HTTP/1.1 101")
        assert test.stdout.readline().startswith("HTTP/1.1 101")
        slow.stdin.write(json.dumps([request("POST", f"{PREFIX}/source-payloads?hold=1")]))
        slow.stdin.close()
        slow.stdin = None
        wait_for(lambda: backend_sessions(haproxy.control("show stat"), "prod_blue") == 2)

        assert production.http_drained("blue") is False
        assert backend_sessions(haproxy.control("show stat"), "prod_blue") == 2
        assert slow.poll() is None and prod.poll() is None

        flag("touch /tmp/release-inflight")
        output, _ = slow.communicate(timeout=15)
        assert json.loads(output)[0]["status"] == 200
        wait_for(lambda: production.http_drained("blue"))
        prod.wait(timeout=15)
        assert prod.stdout.read() == "closed\n"
        assert test.poll() is None
        assert backend_sessions(haproxy.control("show stat"), "test_blue") == 1
    finally:
        flag("touch /tmp/release-inflight")
        for process in (prod, test, slow):
            process.kill()
            process.wait(timeout=15)
        haproxy.control("shutdown sessions server test_blue/app")
