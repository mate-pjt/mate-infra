"""운영 DB 읽기 전용 계정 도구가 권한을 좁게 주고 비밀번호를 인자·출력에 넣지 않는지 합성 값으로 검사한다."""

import importlib.util
import os
import signal
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "ops/database"


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


readonly = load("prod_readonly", "readonly-prod.py")
prod_sql = load("prod_sql", "prod-sql.py")
SECRET = "synthetic-readonly-password-for-test"


@pytest.fixture(autouse=True)
def isolated_tempdir(monkeypatch, tmp_path):
    """main()이 실제 임시 디렉터리의 잠금·요청 파일을 건드리지 않게 테스트마다 격리한다."""
    monkeypatch.setattr(readonly.tempfile, "gettempdir", lambda: str(tmp_path))
    return tmp_path


def test_grant_sql_grants_all_tables_except_login_secrets():
    sql = readonly.grant_sql()
    assert "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM mate_prod_readonly" in sql
    assert "GRANT SELECT ON public.%I TO mate_prod_readonly" in sql
    assert "c.relname <> ALL (ARRAY[" in sql
    for secret in (
        "admin_account_credentials",
        "account_login_sessions",
        "platform_operators",
        "admin_sessions",
    ):
        assert f"'{secret}'" in sql
    # 이름 비교는 정확히 일치로 한다(LIKE는 밑줄을 임의 한 글자로 본다).
    assert " LIKE " not in sql
    # 뷰는 비밀 표를 감쌀 수 있어 일반·파티션 표만 준다.
    assert "c.relkind IN ('r', 'p')" in sql and "'v'" not in sql


def test_role_sql_sets_read_only_defaults_and_uses_verifier_only():
    verifier = readonly.bootstrap.scram_verifier(SECRET)
    sql = readonly.role_sql(verifier)
    assert SECRET not in sql and verifier in sql
    assert "SET default_transaction_read_only = on" in sql
    assert "SET statement_timeout = '60s'" in sql
    assert "CREATE ROLE mate_prod_readonly LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE" in sql
    # RDS 관리자는 슈퍼유저가 아니라 ALTER ROLE에 SUPERUSER·REPLICATION·BYPASSRLS를 적으면 거절된다.
    alter = next(
        line for line in sql.splitlines() if line.startswith("ALTER ROLE") and "PASSWORD" in line
    )
    assert alter.startswith("ALTER ROLE mate_prod_readonly LOGIN NOCREATEDB NOCREATEROLE PASSWORD")
    assert not any(attr in alter for attr in ("SUPERUSER", "REPLICATION", "BYPASSRLS"))
    # 이미 있는 계정의 예상 밖 권한은 비밀번호를 바꾸기 전에 멈춘다.
    precheck = sql.index("RAISE EXCEPTION")
    assert precheck < sql.index(alter)
    for check in (
        "rolsuper",
        "rolbypassrls",
        "pg_auth_members",
        "has_database_privilege",
        "has_schema_privilege(r.oid, n.oid, 'CREATE')",
        # 계획기가 relkind 조건보다 먼저 평가해도 시퀀스가 아닌 표에서 오류가 나지 않게 CASE로 감싼다.
        "CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(r.oid, c.oid, 'USAGE,UPDATE') END",
    ):
        assert check in sql[:precheck]
    # 비밀번호를 바꾸면 기존 연결을 끊고, 끝나지 않은 연결 수를 마지막에 돌려준다.
    assert sql.rstrip().endswith("WHERE usename = 'mate_prod_readonly';")
    assert "FILTER (WHERE NOT pg_terminate_backend(pid, 5000))" in sql


def test_verify_sql_rejects_secret_table_and_write():
    assert "AND has_table_privilege('public.accounts', 'SELECT')" in readonly.VERIFY_SQL
    assert "NOT has_table_privilege('public.admin_account_credentials'" not in readonly.VERIFY_SQL
    # 운영에 아직 없는 비밀 표가 있어도 검증이 오류로 멈추지 않게, 있는 표만 검사한다.
    assert "to_regclass('public.' || t.name) IS NOT NULL" in readonly.VERIFY_SQL
    assert (
        "AND has_table_privilege(to_regclass('public.' || t.name), 'SELECT'))"
        in readonly.VERIFY_SQL
    )
    for secret in readonly.SECRET_TABLES:
        assert f"'{secret}'" in readonly.VERIFY_SQL
    assert "NOT has_table_privilege('public.bid_notices', 'INSERT')" in readonly.VERIFY_SQL
    assert "privilege_type <> 'SELECT'" in readonly.VERIFY_SQL
    assert "pg_auth_members" in readonly.VERIFY_SQL and "rolsuper" in readonly.VERIFY_SQL
    assert "NOT has_database_privilege(current_database(), 'CREATE')" in readonly.VERIFY_SQL
    assert "WHERE has_schema_privilege(n.oid, 'CREATE')" in readonly.VERIFY_SQL
    assert "THEN has_sequence_privilege(c.oid, 'USAGE,UPDATE') END" in readonly.VERIFY_SQL


def capture(monkeypatch, module, returncode=0):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, returncode, "", "synthetic-error")

    monkeypatch.setattr(module.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("returncode", [0, 1])
def test_put_parameter_sends_password_via_private_temp_file_only(monkeypatch, returncode):
    seen = {}

    def run(command, **kwargs):
        # Mac AWS CLI는 file:///dev/stdin을 읽지 못하므로 임시 파일 경로를 넘긴다.
        argument = command[command.index("--cli-input-json") + 1]
        assert argument.startswith("file://")
        path = Path(argument[len("file://") :])
        seen.update(path=path, mode=path.stat().st_mode & 0o777, body=path.read_text())
        seen.update(command=command, kwargs=kwargs)
        return subprocess.CompletedProcess(command, returncode, "", "synthetic-error")

    monkeypatch.setattr(readonly.subprocess, "run", run)
    if returncode:
        with pytest.raises(RuntimeError) as error:
            readonly.put_parameter("mate-admin", SECRET)
        assert SECRET not in str(error.value)
    else:
        readonly.put_parameter("mate-admin", SECRET)
    assert SECRET not in " ".join(seen["command"]) and "input" not in seen["kwargs"]
    assert seen["mode"] == 0o600
    assert SECRET in seen["body"] and "SecureString" in seen["body"]
    # 끝나면 임시 파일을 지운다.
    assert not seen["path"].exists()


def test_put_parameter_removes_temp_file_on_sigterm(monkeypatch):
    """AWS CLI 응답을 기다리다 SIGTERM을 받아도 비밀번호가 든 임시 파일을 지우고, 신호 처리기를 되돌린다."""
    seen = {}
    before = signal.getsignal(signal.SIGTERM)

    def run(command, **kwargs):
        argument = command[command.index("--cli-input-json") + 1]
        seen["path"] = Path(argument[len("file://") :])
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("SIGTERM이 예외로 바뀌어야 한다")

    monkeypatch.setattr(readonly.subprocess, "run", run)
    # main()의 '같은 명령을 다시 실행하세요' 안내를 거치도록 RuntimeError로 올린다.
    with pytest.raises(RuntimeError) as error:
        readonly.put_parameter("mate-admin", SECRET)
    assert SECRET not in str(error.value) and "신호" in str(error.value)
    assert not seen["path"].exists() and seen["path"].name.startswith("mate-readonly-ssm-")
    assert signal.getsignal(signal.SIGTERM) is before


def test_main_removes_leftover_ssm_requests_first(monkeypatch, tmp_path):
    """강제 종료로 남은 요청 파일은 다음 실행이 시작할 때 지우고, 다른 파일은 건드리지 않는다."""
    leftover = tmp_path / "mate-readonly-ssm-abc.json"
    leftover.write_text("synthetic")
    other = tmp_path / "other.json"
    other.write_text("keep")
    monkeypatch.setattr(
        "sys.argv", ["readonly-prod.py", "--ca-bundle", str(tmp_path / "missing.pem"), "--apply"]
    )
    with pytest.raises(FileNotFoundError):
        readonly.main()
    assert not leftover.exists() and other.exists()


def test_share_with_mate_dev_writes_private_file_via_stdin(monkeypatch):
    calls = capture(monkeypatch, readonly)
    readonly.share_with_mate_dev("db.example.internal", SECRET)
    command, kwargs = calls[0]
    assert command[:2] == ["ssh", "mate-dev"] and "umask 077" in command[2]
    # 처음부터 600인 임시 파일(mktemp)에 쓴 뒤 바꿔 끼워, 기존 파일 권한이 넓어도 새 값이 보이지 않게 한다.
    assert "tmp=$(mktemp ~/.config/mate/" in command[2]
    assert command[2].endswith('&& cat > "$tmp" && mv -f "$tmp" ~/.config/mate/prod-readonly.env')
    assert SECRET not in " ".join(command)
    assert kwargs["input"] == f"host=db.example.internal\npassword={SECRET}\n"


def test_mate_dev_route_reads_password_from_first_stdin_line(monkeypatch, tmp_path):
    env_file = tmp_path / "prod-readonly.env"
    env_file.write_text(f"host=db.example.internal\npassword={SECRET}\n")
    monkeypatch.setattr(prod_sql, "MATE_DEV_ENV", env_file)
    calls = capture(monkeypatch, prod_sql)
    assert prod_sql.main(["select 1"]) == 0
    command, kwargs = calls[0]
    assert command[:2] == ["ssh", "mate-service"]
    remote = command[2]
    assert remote.startswith("IFS= read -r PGPASSWORD; export PGPASSWORD; exec docker run")
    assert "PGSSLMODE=verify-full" in remote and "PGUSER=mate_prod_readonly" in remote
    # 운영 DB는 mate-service 안의 서버 DB다. 예전 RDS 주소로 가면 옛 자료를 본다.
    assert "PGHOST=localhost" in remote and "PGPORT=25432" in remote
    assert "db.example.internal" not in remote
    assert "/etc/mate/rds-ca-bundle.pem:/ca.pem:ro" in remote
    assert SECRET not in remote
    assert kwargs["input"] == f"{SECRET}\nselect 1\n"


def test_remote_command_keeps_host_argument_for_share_script():
    """#42의 share-prod-local-readonly.py는 AWS 주소와 localhost를 직접 넘겨 부른다."""
    assert "PGPORT=25432" in prod_sql.remote_command("localhost")
    old = prod_sql.remote_command("db.example.internal")
    assert "PGHOST=db.example.internal" in old and "PGPORT=5432" in old


def test_mate_dev_route_requires_sql(monkeypatch, tmp_path):
    env_file = tmp_path / "prod-readonly.env"
    env_file.write_text("host=h\npassword=p\n")
    monkeypatch.setattr(prod_sql, "MATE_DEV_ENV", env_file)
    monkeypatch.setattr(prod_sql.sys.stdin, "isatty", lambda: True, raising=False)
    with pytest.raises(RuntimeError):
        prod_sql.main([])


def test_mac_route_keeps_password_out_of_arguments(monkeypatch, tmp_path):
    monkeypatch.setattr(prod_sql, "MATE_DEV_ENV", tmp_path / "missing.env")
    monkeypatch.setattr(prod_sql, "ca_bundle", lambda: tmp_path / "ca.pem")
    monkeypatch.setenv("PGSERVICE", "unexpected-service")
    answers = {"ssm": {"Parameter": {"Value": SECRET}}}
    monkeypatch.setattr(prod_sql, "aws", lambda *args: answers[args[0]])
    monkeypatch.setattr(prod_sql, "free_port", lambda: 41234)
    tunnels = []

    class Tunnel:
        def terminate(self):
            tunnels.append("closed")

    monkeypatch.setattr(prod_sql, "open_tunnel", lambda port: tunnels.append(port) or Tunnel())
    calls = capture(monkeypatch, prod_sql)
    assert prod_sql.main(["select 1"]) == 0
    command, kwargs = calls[0]
    assert command == ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-c", "select 1"]
    env = kwargs["env"]
    assert env["PGPASSWORD"] == SECRET and env["PGUSER"] == "mate_prod_readonly"
    assert env["PGSSLMODE"] == "verify-full" and "PGSERVICE" not in env
    assert (env["PGHOST"], env["PGPORT"]) == ("localhost", "41234")
    assert tunnels == [41234, "closed"]


def test_failure_after_password_change_says_how_to_recover(monkeypatch, tmp_path):
    """비밀번호를 바꾼 뒤 실패하면 이전 접속 정보가 무효라는 것과 다시 실행하라는 안내를 준다."""
    ca = tmp_path / "ca.pem"
    ca.write_text("synthetic")
    answers = {
        "sts": {"Account": "777171525176"},
        "rds": {
            "DBInstances": [
                {
                    "DBInstanceStatus": "available",
                    "DBName": "mate_prod",
                    "Endpoint": {"Address": "db.example.internal"},
                    "MasterUserSecret": {"SecretArn": "arn:synthetic"},
                }
            ]
        },
        "secretsmanager": {"SecretString": '{"password": "synthetic-master"}'},
        "ssm": {"Parameter": {"Value": "synthetic-app"}},
    }
    monkeypatch.setattr(readonly.bootstrap, "aws", lambda profile, *args: answers[args[0]])
    monkeypatch.setattr(readonly.bootstrap, "psql", lambda host, ca, user, password, sql: "1")
    monkeypatch.setattr("sys.argv", ["readonly-prod.py", "--ca-bundle", str(ca), "--apply"])
    with pytest.raises(RuntimeError) as error:
        readonly.main()
    message = str(error.value)
    assert "기존 연결을 끊지 못했습니다" in message and "같은 명령을 다시 실행" in message


def test_timeout_after_password_change_also_says_how_to_recover(monkeypatch, tmp_path):
    """시간 초과처럼 RuntimeError가 아닌 실패도 다시 실행 안내를 주고, 하위 명령 상세는 감춘다."""
    ca = tmp_path / "ca.pem"
    ca.write_text("synthetic")
    answers = {
        "sts": {"Account": "777171525176"},
        "rds": {
            "DBInstances": [
                {
                    "DBInstanceStatus": "available",
                    "DBName": "mate_prod",
                    "Endpoint": {"Address": "db.example.internal"},
                    "MasterUserSecret": {"SecretArn": "arn:synthetic"},
                }
            ]
        },
        "secretsmanager": {"SecretString": '{"password": "synthetic-master"}'},
        "ssm": {"Parameter": {"Value": "synthetic-app"}},
    }

    def timeout(*args):
        raise subprocess.TimeoutExpired(["psql", "synthetic-detail"], 60)

    monkeypatch.setattr(readonly.bootstrap, "aws", lambda profile, *args: answers[args[0]])
    monkeypatch.setattr(readonly.bootstrap, "psql", timeout)
    monkeypatch.setattr("sys.argv", ["readonly-prod.py", "--ca-bundle", str(ca), "--apply"])
    with pytest.raises(RuntimeError) as error:
        readonly.main()
    message = str(error.value)
    assert "시간을 넘겼습니다" in message and "같은 명령을 다시 실행" in message
    assert "synthetic-detail" not in message


def test_second_run_stops_without_touching_first_runs_request(monkeypatch, tmp_path):
    """다른 실행이 잠금을 쥐고 있으면 그 실행의 요청 파일을 지우지 않고 바로 멈춘다."""
    first = readonly.hold_single_run_lock()
    in_use = tmp_path / "mate-readonly-ssm-inuse.json"
    in_use.write_text("synthetic")
    monkeypatch.setattr(
        "sys.argv", ["readonly-prod.py", "--ca-bundle", str(tmp_path / "missing.pem"), "--apply"]
    )
    with pytest.raises(RuntimeError) as error:
        readonly.main()
    assert "다른 readonly-prod.py 실행이 진행 중" in str(error.value)
    assert in_use.exists()
    os.close(first)


def test_lock_does_not_follow_symlink_or_truncate_target(tmp_path):
    """잠금 파일 자리에 심볼릭 링크가 있으면 대상 파일을 비우지 않고 멈춘다."""
    target = tmp_path / "operator-config"
    target.write_text("keep")
    (tmp_path / "mate-readonly-ssm-lock").symlink_to(target)
    with pytest.raises(RuntimeError) as error:
        readonly.hold_single_run_lock()
    assert "잠금 파일을 열 수 없습니다" in str(error.value)
    assert target.read_text() == "keep"


def test_lock_file_is_private_and_keeps_content(tmp_path):
    """잠금 파일은 권한 600으로 만들고, 이미 있던 내용을 비우지 않는다."""
    lock_path = tmp_path / "mate-readonly-ssm-lock"
    lock = readonly.hold_single_run_lock()
    assert lock_path.stat().st_mode & 0o777 == 0o600
    os.close(lock)
    lock_path.write_text("existing")
    os.close(readonly.hold_single_run_lock())
    assert lock_path.read_text() == "existing"
