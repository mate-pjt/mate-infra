"""명시적으로 켠 경우에만 임시 Docker 컨테이너에서 실동작을 검사한다."""

import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import pytest
import yaml

from ops.deploy import Deployment, backend_sessions, parse_routes

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    os.environ.get("MATE_DOCKER_TESTS") != "1",
    reason="Set MATE_DOCKER_TESTS=1 for isolated Docker integration tests",
)


def docker(*args, **kwargs):
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=True, timeout=180, **kwargs
    ).stdout


def wait_for(predicate, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except subprocess.CalledProcessError, ValueError:
            pass
        time.sleep(0.2)
    pytest.fail("Docker integration condition timed out")


def test_real_haproxy_switch_preserves_inflight_request(tmp_path):
    identifier = uuid.uuid4().hex[:12]
    app, proxy = f"mate-infra-app-{identifier}", f"mate-infra-proxy-{identifier}"
    proxy_image = yaml.safe_load((ROOT / "ops/compose/proxy.yaml").read_text())["services"][
        "proxy"
    ]["image"]
    # 컨테이너 안의 loopback에서만 관리 포트를 열어 호스트에 공개하지 않는다.
    config = (
        (ROOT / "ops/haproxy/haproxy.cfg")
        .read_text()
        .replace(
            "stats socket /run/haproxy/admin.sock mode 600 level admin",
            "stats socket ipv4@127.0.0.1:19999 level admin",
        )
    )
    (tmp_path / "haproxy.cfg").write_text(config)
    (tmp_path / "maps").mkdir()
    (tmp_path / "maps/routes.map").write_text("prod prod_blue\ntest test_blue\n")

    def control(command):
        script = (
            "import socket; s=socket.create_connection(('127.0.0.1',19999)); s.sendall(("
            + repr(command + "\n")
            + ").encode()); s.shutdown(socket.SHUT_WR); data=b''\nwhile chunk:=s.recv(65536): data+=chunk\nprint(data.decode())"
        )
        return docker("exec", app, "python", "-c", script)

    def get(path):
        return docker(
            "exec",
            app,
            "python",
            "-c",
            "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:18080"
            + path
            + "',timeout=10).read().decode())",
        )

    slow = None
    try:
        docker(
            "run",
            "-d",
            "--name",
            app,
            "--network",
            "none",
            "--mount",
            f"type=bind,source={ROOT / 'tests/docker_backend.py'},target=/app.py,readonly",
            "python:3.14-alpine@sha256:c6ead215bfd31f1e433d968853b7a769989117115b728874824e6c0a27cb96fc",
            "python",
            "/app.py",
        )
        docker(
            "run",
            "-d",
            "--name",
            proxy,
            "--network",
            f"container:{app}",
            "--user",
            "0:0",
            "--mount",
            f"type=bind,source={tmp_path},target=/usr/local/etc/haproxy,readonly",
            proxy_image,
        )
        wait_for(lambda: '"slot": "blue"' in get("/"))
        slow_script = "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:18080/slow',timeout=10).read().decode())"
        slow = subprocess.Popen(
            ["docker", "exec", app, "python", "-c", slow_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        wait_for(lambda: backend_sessions(control("show stat"), "prod_blue") >= 1)
        assert not control("set map /usr/local/etc/haproxy/maps/routes.map prod prod_green").strip()
        assert json.loads(get("/"))["slot"] == "green"
        output, error = slow.communicate(timeout=15)
        assert slow.returncode == 0, error
        assert json.loads(output)["slot"] == "blue"
        assert (
            parse_routes(control("show map /usr/local/etc/haproxy/maps/routes.map"))["prod"]
            == "prod_green"
        )
        wait_for(lambda: backend_sessions(control("show stat"), "prod_blue") == 0)
        # 외부 프론트엔드를 통하는 관리 endpoint 접근은 거절한다.
        assert "404" in docker(
            "exec",
            app,
            "python",
            "-c",
            "import urllib.request,urllib.error\ntry: urllib.request.urlopen('http://127.0.0.1:18080/actuator/health')\nexcept urllib.error.HTTPError as e: print(e.code)",
        )
    finally:
        if slow and slow.poll() is None:
            slow.terminate()
            slow.wait(timeout=10)
        for container in (proxy, app):
            subprocess.run(["docker", "rm", "--force", container], capture_output=True, timeout=30)


def test_maintenance_empty_slot_returns_503_then_new_backend_recovers(tmp_path):
    """Actual HAProxy and independently stopped writers, in one network-none namespace."""
    prefix = "mate269-http-" + uuid.uuid4().hex[:12]
    names = [prefix + suffix for suffix in ("-net", "-old", "-test", "-proxy", "-new")]
    namespace, old, test, proxy, new = names
    python_image = (
        "python:3.14-alpine@sha256:c6ead215bfd31f1e433d968853b7a769989117115b728874824e6c0a27cb96fc"
    )
    proxy_image = yaml.safe_load((ROOT / "ops/compose/proxy.yaml").read_text())["services"][
        "proxy"
    ]["image"]
    config = (
        (ROOT / "ops/haproxy/haproxy.cfg")
        .read_text()
        .replace(
            "stats socket /run/haproxy/admin.sock mode 600 level admin",
            "stats socket ipv4@127.0.0.1:19999 level admin",
        )
    )
    proxy_root = tmp_path / "proxy"
    (proxy_root / "maps").mkdir(parents=True)
    (proxy_root / "haproxy.cfg").write_text(config)
    (proxy_root / "maps/routes.map").write_text("prod prod_blue\ntest test_blue\n")
    server = """import sys,time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
class H(BaseHTTPRequestHandler):
 def do_GET(self):
  if self.path=='/slow':time.sleep(3)
  body=sys.argv[2].encode();self.send_response(200)
  self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
 def log_message(self,*a):pass
ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1])),H).serve_forever()
"""

    def start(name, port, body):
        return docker(
            "run",
            "-d",
            "--name",
            name,
            "--pull",
            "never",
            "--init",
            "--network",
            "container:" + namespace,
            python_image,
            "python",
            "-c",
            server,
            str(port),
            body,
        ).strip()

    def control(command):
        script = (
            "import socket;s=socket.create_connection(('127.0.0.1',19999));s.sendall("
            + repr((command + "\n").encode())
            + ");s.shutdown(socket.SHUT_WR);data=b''\nwhile c:=s.recv(65536):data+=c\nprint(data.decode())"
        )
        return docker("exec", namespace, "python", "-c", script)

    def request(port=18080, path="/"):
        return """import urllib.request,urllib.error,json
try:
 r=urllib.request.urlopen(%r,timeout=15);print(json.dumps([r.status,r.read().decode()]))
except urllib.error.HTTPError as e:print(json.dumps([e.code,'']))
""" % (f"http://127.0.0.1:{port}{path}",)

    def get(port=18080):
        return json.loads(docker("exec", namespace, "python", "-c", request(port)))

    slow = None
    try:
        docker(
            "run",
            "-d",
            "--name",
            namespace,
            "--pull",
            "never",
            "--network",
            "none",
            python_image,
            "sleep",
            "300",
        )
        old_id = start(old, 18200, "old")
        start(test, 18210, "test")
        docker(
            "run",
            "-d",
            "--name",
            proxy,
            "--pull",
            "never",
            "--network",
            "container:" + namespace,
            "--user",
            "0:0",
            "--mount",
            f"type=bind,source={proxy_root},target=/usr/local/etc/haproxy,readonly",
            proxy_image,
        )
        wait_for(lambda: get() == [200, "old"] and get(18081) == [200, "test"])
        slow = subprocess.Popen(
            ["docker", "exec", namespace, "python", "-c", request(path="/slow")],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        wait_for(lambda: backend_sessions(control("show stat"), "prod_blue") > 0)
        deployment = Deployment("prod", tmp_path)
        deployment.proxy = control
        deployment.switch("green", recover=False)
        assert get()[0] == 503 and get(18081) == [200, "test"]
        output, error = slow.communicate(timeout=20)
        assert slow.returncode == 0, error
        assert json.loads(output) == [200, "old"]
        wait_for(lambda: backend_sessions(control("show stat"), "prod_blue") == 0)
        docker("kill", "--signal=TERM", old_id)
        wait_for(lambda: json.loads(docker("inspect", old_id))[0]["State"]["Pid"] == 0)
        assert get()[0] == 503
        start(new, 18201, "new")
        wait_for(lambda: get() == [200, "new"])
        assert get(18081) == [200, "test"]
        assert parse_routes(control("show map /usr/local/etc/haproxy/maps/routes.map")) == {
            "prod": "prod_green",
            "test": "test_blue",
        }
        assert parse_routes((proxy_root / "maps/routes.map").read_text()) == deployment.routes()
    finally:
        if slow and slow.poll() is None:
            slow.terminate()
            slow.wait(timeout=10)
        for name in reversed(names):
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)


def test_postgres_role_scripts_allow_app_migrations_without_admin_privileges():
    name = f"mate-infra-postgres-{uuid.uuid4().hex[:12]}"
    image = yaml.safe_load((ROOT / "ops/compose/test-database.yaml").read_text())["services"][
        "postgres"
    ]["image"]

    def sql(database, text, check=True):
        return subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                name,
                "psql",
                "-X",
                "-U",
                "postgres",
                "-v",
                "ON_ERROR_STOP=1",
                "-d",
                database,
            ],
            input=text,
            text=True,
            capture_output=True,
            check=check,
            timeout=30,
        )

    try:
        # 네트워크·호스트 포트·영속 volume 없이 테스트 컨테이너만 생성한다.
        docker(
            "run",
            "-d",
            "--name",
            name,
            "--network",
            "none",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            image,
        )
        wait_for(
            lambda: (
                "accepting connections"
                in docker("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
            )
        )
        sql("postgres", "CREATE ROLE infra_admin LOGIN CREATEROLE CREATEDB;")
        for environment in ("test", "prod"):
            database = f"mate_{environment}"
            sql("postgres", f"CREATE DATABASE {database} OWNER infra_admin;")
            script = (ROOT / f"ops/database/{environment}-roles.sql").read_text()
            # RDS master와 유사하게 superuser가 아닌 DB 소유자로 실행한다.
            sql(database, "SET SESSION AUTHORIZATION infra_admin;\n" + script)
            sql(database, "SET SESSION AUTHORIZATION infra_admin;\n" + script)
            owner = f"mate_{environment}_app"
            sql(
                database,
                f"SET ROLE {owner}; CREATE TABLE infra_probe(id int); INSERT INTO infra_probe VALUES (1);",
            )
            assert (
                sql(
                    database,
                    f"SET ROLE mate_{environment}_app; SELECT * FROM infra_probe; INSERT INTO infra_probe VALUES(2);",
                ).returncode
                == 0
            )
            create_result = sql(
                database,
                f"SET ROLE mate_{environment}_app; CREATE TABLE migration_probe(id int); ALTER TABLE migration_probe ADD COLUMN label text; DROP TABLE migration_probe;",
                check=False,
            )
            assert create_result.returncode == 0, create_result.stderr
            # Flyway DDL does not grant cluster-level administration.
            flags = sql(
                database,
                f"SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname = '{owner}';",
            )
            assert flags.stdout.splitlines()[2].strip() == "f"
            for forbidden in (
                "CREATE ROLE forbidden_role;",
                "CREATE DATABASE forbidden_database;",
                f"ALTER ROLE {owner} SUPERUSER;",
                "SET ROLE infra_admin;",
            ):
                result = sql(
                    database, f"SET SESSION AUTHORIZATION {owner}; " + forbidden, check=False
                )
                assert result.returncode != 0
            denied_schema = sql(
                database,
                f"SET SESSION AUTHORIZATION {owner}; CREATE TABLE pg_catalog.forbidden(id int);",
                check=False,
            )
            assert denied_schema.returncode != 0
        assert (
            sql(
                "mate_prod",
                "SELECT has_database_privilege('mate_test_app', 'mate_prod', 'CONNECT');",
            )
            .stdout.splitlines()[2]
            .strip()
            == "f"
        )
        assert (
            sql(
                "mate_test", (ROOT / "ops/database/prod-roles.sql").read_text(), check=False
            ).returncode
            != 0
        )
    finally:
        subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=30)
