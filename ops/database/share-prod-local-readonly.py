"""서버의 새 운영 DB에서도 읽기 전용 계정을 AWS와 같은 비밀번호·같은 표 권한으로 쓰게 한다.

mate-dev에서 실행한다. 이미 있는 ~/.config/mate/prod-readonly.env를 쓰고 비밀번호를 출력하지 않는다.
로그인 비밀이 든 표와 쓰기가 막혀 있는지 먼저 확인하고, 맞을 때만 로그인을 허용한다.
마지막에 그 계정으로 직접 접속해 한 번 더 확인한다.
"""

import importlib.util
import subprocess
from pathlib import Path

READABLE = (
    "SELECT 'T|' || relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
    "AND relkind = 'r' AND has_table_privilege(oid, 'SELECT') ORDER BY 1;\n"
)
LOCAL = (
    "docker exec -i mate-prod-postgres psql -X -q -At -v ON_ERROR_STOP=1 -U mate_admin -d mate_prod"
)


BLOCK = (
    "ALTER ROLE mate_prod_readonly NOLOGIN;\n"
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'mate_prod_readonly';\n"
)


def load(name):
    """파일 이름에 '-'가 있는 옆 스크립트를 불러온다."""
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def precheck_sql(verify):
    """확정하기 전에 읽기 전용 계정의 권한을 검사한다. 다르면 오류를 내 전부 취소되게 한다.

    서버 안의 소켓으로 접속하므로 TLS 조건만 빼고, 그것은 확정한 뒤 실제 접속으로 확인한다.
    """
    tls = "AND (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid());"
    if verify.count(tls) != 1:
        raise SystemExit("검증 SQL이 예상한 모양이 아닙니다.")
    condition = verify.replace(tls, "").strip().removeprefix("SELECT ")
    return (
        "SET LOCAL ROLE mate_prod_readonly;\nSET LOCAL transaction_read_only = on;\n"
        f"DO $check$ BEGIN IF ({condition}\n) IS NOT TRUE THEN\n"
        "RAISE EXCEPTION 'readonly check failed'; END IF; END $check$;\n"
    )


def grant_sql(verifier, tables, precheck):
    """비밀번호와 표 권한을 한 번에 맞춘다. 목록에 없는 표의 권한은 거두고, 검사를 통과해야 확정한다."""
    return (
        "BEGIN;\nSET LOCAL standard_conforming_strings = on;\n"
        # 비밀번호 검증값이 느린 SQL·오류 기록에 남지 않게 한다.
        "SET LOCAL log_min_duration_statement = -1;\nSET LOCAL log_min_error_statement = panic;\n"
        f"ALTER ROLE mate_prod_readonly LOGIN PASSWORD '{verifier}';\nSET LOCAL ROLE mate_prod_app;\n"
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM mate_prod_readonly;\n"
        + "".join(f"GRANT SELECT ON public.{table} TO mate_prod_readonly;\n" for table in tables)
        + precheck
        + "COMMIT;\n"
    )


def ssh(command, text):
    """mate-service에서 명령을 실행한다. 비밀값이 섞일 수 있어 실패 출력은 버린다."""
    result = subprocess.run(
        ["ssh", "mate-service", command], input=text, capture_output=True, text=True, timeout=120
    )
    if result.returncode:
        if "readonly check failed" in result.stderr:
            raise SystemExit("권한이 예상과 달라 아무것도 바꾸지 않았습니다.")
        raise SystemExit("실패했습니다. 비밀값 보호를 위해 상세 출력은 생략했습니다.")
    return result.stdout


def confirm_login(login, check):
    """실제로 접속해 확인한다. 틀리거나 시간을 넘기면 계정을 막고 열린 연결도 끊는다."""
    try:
        verified = ssh(login, check).strip() == "t"
    except (SystemExit, subprocess.SubprocessError, OSError):
        verified = False
    if verified:
        return
    try:
        ssh(LOCAL, BLOCK)
    except (SystemExit, subprocess.SubprocessError, OSError):
        raise SystemExit(
            "접속 확인에 실패했고 계정도 막지 못했습니다. mate-service에서 mate_admin으로 다음을 직접 실행하세요: "
            + " ".join(BLOCK.split())
        ) from None
    raise SystemExit("접속 확인에 실패해 서버 DB의 읽기 전용 계정을 막았습니다.")


def main():
    prod_sql = load("prod-sql")
    env = prod_sql.read_env(prod_sql.MATE_DEV_ENV)
    output = ssh(prod_sql.remote_command(env["host"]) + " -q -At", f"{env['password']}\n{READABLE}")
    names = [line[2:] for line in output.splitlines() if line.startswith("T|")]
    tables = load("copy-prod-secrets").checked_tables(names)
    verify = load("readonly-prod").VERIFY_SQL
    verifier = load("bootstrap-prod").scram_verifier(env["password"])
    ssh(LOCAL, grant_sql(verifier, tables, precheck_sql(verify)))
    login = prod_sql.remote_command("localhost").replace("PGPORT=5432", "PGPORT=25432")
    login = login.replace(prod_sql.REMOTE_CA, "/etc/mate/prod/postgres/ca.crt") + " -q -At"
    confirm_login(login, f"{env['password']}\n{verify}")
    print(f"PASS: 읽기 전용 계정에 표 {len(tables)}개의 조회 권한을 줬습니다.")


if __name__ == "__main__":
    main()
