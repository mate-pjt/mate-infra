"""운영 DB 읽기 전용 계정 도구가 권한을 좁게 주고 비밀번호를 인자·출력에 넣지 않는지 합성 값으로 검사한다."""

import importlib.util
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


def test_role_sql_sets_read_only_defaults_and_uses_verifier_only():
    verifier = readonly.bootstrap.scram_verifier(SECRET)
    sql = readonly.role_sql(verifier)
    assert SECRET not in sql and verifier in sql
    assert "SET default_transaction_read_only = on" in sql
    assert "SET statement_timeout = '60s'" in sql
    assert "NOSUPERUSER NOCREATEDB NOCREATEROLE" in sql
    # 이미 있는 계정도 권한 제한을 다시 걸고, 비밀번호를 바꾸면 기존 연결을 끊는다.
    assert (
        "ALTER ROLE mate_prod_readonly LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        in sql
    )
    assert "pg_terminate_backend(pid)" in sql


def test_verify_sql_rejects_secret_table_and_write():
    assert "AND has_table_privilege('public.accounts', 'SELECT')" in readonly.VERIFY_SQL
    assert (
        "NOT has_table_privilege('public.admin_account_credentials', 'SELECT')"
        in readonly.VERIFY_SQL
    )
    assert "NOT has_table_privilege('public.bid_notices', 'INSERT')" in readonly.VERIFY_SQL
    assert "privilege_type <> 'SELECT'" in readonly.VERIFY_SQL
    assert "pg_auth_members" in readonly.VERIFY_SQL and "rolsuper" in readonly.VERIFY_SQL


def capture(monkeypatch, module, returncode=0):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, returncode, "", "synthetic-error")

    monkeypatch.setattr(module.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("returncode", [0, 1])
def test_put_parameter_sends_password_on_stdin_only(monkeypatch, returncode):
    calls = capture(monkeypatch, readonly, returncode)
    if returncode:
        with pytest.raises(RuntimeError) as error:
            readonly.put_parameter("mate-admin", SECRET)
        assert SECRET not in str(error.value)
    else:
        readonly.put_parameter("mate-admin", SECRET)
    command, kwargs = calls[0]
    assert SECRET not in " ".join(command)
    assert SECRET in kwargs["input"] and "SecureString" in kwargs["input"]


def test_share_with_mate_dev_writes_private_file_via_stdin(monkeypatch):
    calls = capture(monkeypatch, readonly)
    readonly.share_with_mate_dev("db.example.internal", SECRET)
    command, kwargs = calls[0]
    assert command[:2] == ["ssh", "mate-dev"] and "umask 077" in command[2]
    # 기존 파일을 덮어써도 권한이 600이 되게 한다.
    assert command[2].endswith("&& chmod 600 ~/.config/mate/prod-readonly.env")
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
    assert "/etc/mate/rds-ca-bundle.pem:/ca.pem:ro" in remote
    assert SECRET not in remote
    assert kwargs["input"] == f"{SECRET}\nselect 1\n"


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
    answers = {
        "rds": {"DBInstances": [{"Endpoint": {"Address": "db.example.internal"}}]},
        "ssm": {"Parameter": {"Value": SECRET}},
    }
    monkeypatch.setattr(prod_sql, "aws", lambda *args: answers[args[0]])
    calls = capture(monkeypatch, prod_sql)
    assert prod_sql.main(["select 1"]) == 0
    command, kwargs = calls[0]
    assert command == ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-c", "select 1"]
    env = kwargs["env"]
    assert env["PGPASSWORD"] == SECRET and env["PGUSER"] == "mate_prod_readonly"
    assert env["PGSSLMODE"] == "verify-full" and "PGSERVICE" not in env
