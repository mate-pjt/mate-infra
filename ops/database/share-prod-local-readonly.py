"""서버의 새 운영 DB에서도 읽기 전용 계정을 AWS와 같은 비밀번호·같은 표 권한으로 쓰게 한다.

mate-dev에서 실행한다. 이미 있는 ~/.config/mate/prod-readonly.env를 쓰고 비밀번호를 출력하지 않는다.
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


def load(name):
    """파일 이름에 '-'가 있는 옆 스크립트를 불러온다."""
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def grant_sql(verifier, tables):
    """비밀번호와 표 권한을 한 번에 맞춘다. 목록에 없는 표의 권한은 거둔다."""
    return (
        "BEGIN;\nSET LOCAL standard_conforming_strings = on;\n"
        f"ALTER ROLE mate_prod_readonly PASSWORD '{verifier}';\nSET LOCAL ROLE mate_prod_app;\n"
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM mate_prod_readonly;\n"
        + "".join(f"GRANT SELECT ON public.{table} TO mate_prod_readonly;\n" for table in tables)
        + "COMMIT;\n"
    )


def ssh(command, text):
    result = subprocess.run(
        ["ssh", "mate-service", command], input=text, capture_output=True, text=True, timeout=120
    )
    if result.returncode:
        raise SystemExit("실패했습니다. 비밀값 보호를 위해 상세 출력은 생략했습니다.")
    return result.stdout


def main():
    prod_sql = load("prod-sql")
    env = prod_sql.read_env(prod_sql.MATE_DEV_ENV)
    output = ssh(prod_sql.remote_command(env["host"]) + " -q -At", f"{env['password']}\n{READABLE}")
    names = [line[2:] for line in output.splitlines() if line.startswith("T|")]
    tables = load("copy-prod-secrets").checked_tables(names)
    ssh(LOCAL, grant_sql(load("bootstrap-prod").scram_verifier(env["password"]), tables))
    print(f"PASS: 읽기 전용 계정에 표 {len(tables)}개의 조회 권한을 줬습니다.")


if __name__ == "__main__":
    main()
