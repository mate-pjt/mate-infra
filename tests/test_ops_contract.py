"""VM 파일의 포트·인증·권한·이미지 고정 계약을 검사한다."""

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def compose(name):
    return yaml.safe_load((ROOT / f"ops/compose/{name}.yaml").read_text())


def test_vm_exposes_database_on_loopback_and_vpn_only():
    database = compose("test-database")["services"]["postgres"]
    assert database["ports"] == [
        "127.0.0.1:15432:5432",
        "10.60.0.2:15432:5432",
    ]
    assert "POSTGRES_PASSWORD" not in database["environment"]
    assert database["environment"]["POSTGRES_DB"] == "mate_test"
    assert "mate_test_postgres" in compose("test-database")["volumes"]
    backend = compose("backend")["services"]["backend"]
    assert backend["environment"]["SERVER_ADDRESS"] == "127.0.0.1"
    assert backend["user"] == "10001:10001"
    assert backend["read_only"] is True
    assert backend["cap_drop"] == ["ALL"]
    assert all("docker.sock" not in str(mount) for mount in backend["volumes"])
    assert not {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "DB_PASSWORD"}.intersection(
        backend["environment"]
    )


def test_prod_database_is_loopback_only_encrypted_and_archived():
    """운영 DB는 서버 안에서만 열리고, 암호화 연결만 받고, 변경 기록을 백업으로 보낸다."""
    document = compose("prod-database")
    database = document["services"]["postgres"]
    assert database["ports"] == ["127.0.0.1:25432:5432"]
    assert "POSTGRES_PASSWORD" not in database["environment"]
    assert database["environment"]["POSTGRES_DB"] == "mate_prod"
    assert set(document["volumes"]) == {"mate_prod_postgres", "mate_prod_postgres_backup"}
    settings = dict(value[2:].split("=", 1) for value in database["command"][1:])
    assert settings["ssl"] == "on"
    assert settings["archive_mode"] == "on"
    assert settings["archive_command"] == "pgbackrest --stanza=mate archive-push %p"
    assert int(settings["archive_timeout"]) <= 300
    # 서버에 없는 이미지를 다른 곳에서 받아 오지 않고, 이미지의 바탕은 테스트 DB와 같은 PostgreSQL로 고정한다.
    assert database["pull_policy"] == "never"
    base = compose("test-database")["services"]["postgres"]["image"]
    assert f"FROM {base}\n" in (ROOT / "ops/postgres/Dockerfile").read_text()


def test_prod_database_accepts_only_encrypted_app_and_readonly_logins():
    """TCP 접속은 암호화한 앱·읽기 전용 계정만 받고, 관리자는 컨테이너 안에서만 들어간다."""
    text = (ROOT / "ops/database/prod-local-pg_hba.conf").read_text()
    rules = [line.split() for line in text.splitlines() if line and not line.startswith("#")]
    assert rules == [
        ["local", "all", "mate_admin", "trust"],
        ["hostssl", "mate_prod", "mate_prod_app,mate_prod_readonly", "all", "scram-sha-256"],
    ]
    backup = (ROOT / "ops/database/prod-local-pgbackrest.conf").read_text()
    assert "repo1-cipher-type=aes-256-cbc" in backup
    assert "repo1-cipher-pass=@CIPHER@" in backup


def test_infrastructure_images_are_pinned_and_tunnel_token_is_file():
    for filename in ("proxy", "test-database", "test-mailpit"):
        for service in compose(filename)["services"].values():
            assert re.search(r"@sha256:[0-9a-f]{64}$", service["image"])
            assert service["logging"]["driver"] == "local"
    tunnel = compose("proxy")["services"]["tunnel"]
    assert "--token-file" in tunnel["command"]
    assert "--token" not in tunnel["command"]
    assert tunnel["profiles"] == ["edge"]


def test_mailpit_is_loopback_and_vpn_only_and_only_test_backend_trusts_it():
    document = compose("test-mailpit")
    mailpit = document["services"]["mailpit"]
    assert mailpit["ports"] == [
        "127.0.0.1:1025:1025",
        "127.0.0.1:8025:8025",
        "10.60.0.2:1025:1025",
        "10.60.0.2:8025:8025",
    ]
    # 기본 bridge 네트워크를 사용하여 명시한 주소의 포트 매핑을 생성한다.
    assert "networks" not in mailpit
    assert "networks" not in document
    assert mailpit["environment"] == {"MP_MAX_MESSAGES": "500", "MP_DATABASE": "/data/mailpit.db"}
    assert mailpit["volumes"] == ["mate_test_mailpit:/data"]
    assert mailpit["cap_drop"] == ["ALL"]
    assert mailpit["read_only"] is True
    assert compose("backend-test")["services"]["backend"]["environment"] == {
        "SPRING_FLYWAY_ENABLED": "true",
        "MATE_RUNTIME_MAILPIT_HOST": "10.60.0.2",
        "MATE_RUNTIME_MAILPIT_PORT": "1025",
        "MATE_RUNTIME_COMPANY_REGISTRATION_WORKERS_ENABLED": "true",
    }
    assert (
        "MATE_RUNTIME_COMPANY_REGISTRATION_WORKERS_ENABLED"
        not in (compose("backend")["services"]["backend"]["environment"])
    )
    assert not any(
        "MAILPIT" in key for key in compose("backend")["services"]["backend"]["environment"]
    )
    installer = (ROOT / "ops/install.py").read_text()
    assert '"compose/test-mailpit.yaml"' in installer
    assert '"compose/backend-test.yaml"' in installer


def test_runtime_executes_java_without_a_parameter_file_loader():
    dockerfile = (ROOT / "ops/runtime/Dockerfile").read_text()
    entrypoint = next(line for line in dockerfile.splitlines() if line.startswith("ENTRYPOINT "))
    assert json.loads(entrypoint.removeprefix("ENTRYPOINT ")) == [
        "java",
        "-XX:MaxRAMPercentage=65.0",
        "-XX:+ExitOnOutOfMemoryError",
        "-jar",
        "/app/app.jar",
    ]
    assert "python3" not in dockerfile
    assert "boto3" not in dockerfile
    assert "start.py" not in dockerfile
    assert "!start.py" not in (ROOT / "ops/runtime/.dockerignore").read_text()
    assert "USER 10001:10001" in dockerfile
    # Spring의 credential_process가 호출하므로 AWS helper는 계속 필요하다.
    assert "aws_signing_helper version" in dockerfile


def test_runtime_preserves_public_deployment_guards_and_aws_identity():
    backend = compose("backend")["services"]["backend"]
    assert backend["command"] == [
        "--spring.profiles.active=${BACKEND_SPRING_PROFILE:?}",
        "--logging.config=file:/run/mate/logback-spring.xml",
        "--server.shutdown=graceful",
        "--spring.lifecycle.timeout-per-shutdown-phase=5m",
        "--management.endpoints.web.exposure.include=health,info",
        r"--server.tomcat.remoteip.internal-proxies=127\.0\.0\.1",
        "--mate.auth.http.trusted-proxy-cidrs=127.0.0.1/32",
        "--mate.internal-api.token-required=true",
    ]
    assert "SPRING_CONFIG_ADDITIONAL_LOCATION" not in backend["environment"]
    assert "SPRING_CONFIG_IMPORT" not in backend["environment"]
    assert backend["tmpfs"] == ["/tmp:size=256m,uid=10001,gid=10001,mode=1777"]
    assert backend["init"] is True
    assert backend["stop_grace_period"] == "20m"
    assert backend["environment"]["AWS_PROFILE"] == "mate-${MATE_ENVIRONMENT}-runtime"
    assert backend["environment"]["AWS_CONFIG_FILE"] == "/run/identity/config"
    identity = next(mount for mount in backend["volumes"] if mount["target"] == "/run/identity")
    assert identity["source"] == "/etc/mate/${MATE_ENVIRONMENT}/identity"
    assert identity["read_only"] is True
    assert identity["bind"]["create_host_path"] is False


def test_container_logging_is_console_only_and_installed_read_only():
    import xml.etree.ElementTree as ET

    config = ET.parse(ROOT / "ops/runtime/logback-spring.xml").getroot()
    appenders = config.findall("appender")
    assert len(appenders) == 1
    assert appenders[0].attrib == {
        "name": "CONSOLE",
        "class": "ch.qos.logback.core.ConsoleAppender",
    }
    assert config.findall(".//file") == []
    assert {ref.attrib["ref"] for ref in config.findall(".//appender-ref")} == {"CONSOLE"}
    for profile, root_level, app_level in (("!prod", "INFO", "DEBUG"), ("prod", "WARN", "INFO")):
        node = config.find(f"springProfile[@name='{profile}']")
        assert node.find("root").attrib["level"] == root_level
        assert node.find("logger").attrib == {"name": "kr.co.mate", "level": app_level}
    backend = compose("backend")["services"]["backend"]
    assert backend["read_only"] is True
    mount = next(m for m in backend["volumes"] if m["target"] == "/run/mate/logback-spring.xml")
    assert mount["source"] == "/opt/mate/ops/runtime/logback-spring.xml"
    assert mount["read_only"] is True
    assert mount["bind"]["create_host_path"] is False
    assert '"runtime/logback-spring.xml"' in (ROOT / "ops/install.py").read_text()


def test_database_scripts_never_target_the_other_environment():
    for environment in ("test", "prod"):
        sql = (ROOT / f"ops/database/{environment}-roles.sql").read_text()
        other = "prod" if environment == "test" else "test"
        assert f"mate_{other}" not in sql
        assert f"current_database() = 'mate_{environment}'" in sql
        assert "REVOKE CREATE ON SCHEMA public FROM PUBLIC" in sql
        assert "PASSWORD '" not in sql


def test_test_database_uses_one_non_admin_role():
    sql = (ROOT / "ops/database/test-roles.sql").read_text()
    assert sql.count("CREATE ROLE") == 1
    assert "mate_test_owner" not in sql
    assert "mate_test_migrator" not in sql
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS" in sql
    assert "GRANT USAGE, CREATE ON SCHEMA public TO mate_test_app" in sql


def test_prod_database_app_can_run_flyway_without_admin_role():
    sql = (ROOT / "ops/database/prod-roles.sql").read_text()
    assert sql.count("CREATE ROLE") == 1
    assert (
        "CREATE ROLE mate_prod_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        in sql
    )
    assert "GRANT USAGE, CREATE ON SCHEMA public TO mate_prod_app" in sql
    assert "GRANT CONNECT, CREATE, TEMPORARY ON DATABASE mate_prod TO mate_prod_app" in sql
    assert "DROP ROLE" not in sql


def test_public_web_port_never_exposes_airflow():
    """화면을 공개하는 경로가 mate-service의 Airflow API(18082)를 함께 열지 않는다."""
    ops = Path(__file__).parents[1] / "ops"
    prod = (ops.parent / "Pulumi.prod.yaml").read_text()
    airflow_port = int(re.search(r"mate\.api\.airflow\.base-url: \S+:(\d+)", prod)[1])

    forwarded = re.search(r"for ports in ([\d: ]+); do", (ops / "caddy/vpn-forward.sh").read_text())
    ranges = [[int(p) for p in part.split(":")] for part in forwarded[1].split()]
    assert not any(r[0] <= airflow_port <= r[-1] for r in ranges)

    web_port = re.search(
        r"\nmate-bid\.com \{.*?reverse_proxy \S+:(\d+)",
        (ops / "caddy/mate.caddy").read_text(),
        re.S,
    )[1]
    assert int(web_port) in {r[0] for r in ranges}
    assert f"start mate-web {web_port} " in (ops / "web/deploy-web.sh").read_text()
