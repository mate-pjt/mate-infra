"""AWS 운영 DB에서 읽기 전용 계정이 못 읽는 표와 번호표(sequence)를 서버의 운영 DB로 옮긴다.

사용자 Mac에서 mate-admin AWS 프로필로 실행한다. 여러 번 실행해도 된다(그때마다 AWS 내용으로 다시 맞춘다).

- 앱 비밀번호를 SSM에서 받아 서버 DB의 앱 계정에도 같은 비밀번호를 건다. 앱 설정의 비밀번호는 바꾸지 않아도 된다.
- 비밀번호는 ssh 표준 입력으로만 넘기고 화면·파일·명령 인자에 남기지 않는다.
- AWS DB는 읽기만 한다. 서버 DB는 한 번에 바꾸므로, 중간에 실패하면 아무것도 바뀌지 않는다.
- 이미 서버 DB로 전환했으면 새 자료를 AWS의 옛 자료로 덮지 않도록 멈춘다.
"""

import argparse
import importlib.util
import shlex
import subprocess
from pathlib import Path

HOST = "mate-service"
IMAGE = "mate-prod-postgres:16.15-pgbackrest2.60.2"
LOCAL = (
    "docker exec -i mate-prod-postgres psql -X -q -At -v ON_ERROR_STOP=1 -U mate_admin -d mate_prod"
)
HIDDEN_TABLES = (
    "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' "
    "AND NOT has_table_privilege('mate_prod_readonly', oid, 'SELECT') ORDER BY 1"
)
SEQUENCES = (
    "SELECT format('SELECT setval(%L, %s);', 'public.' || quote_ident(sequencename), last_value) "
    "FROM pg_sequences WHERE schemaname = 'public' AND last_value IS NOT NULL"
)

_spec = importlib.util.spec_from_file_location(
    "prod_bootstrap", Path(__file__).with_name("bootstrap-prod.py")
)
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)


def rds_command(host, *command):
    """mate-service에서 앱 계정으로 AWS DB에 접속하는 명령. 비밀번호는 PGPASSWORD로 받는다."""
    settings = {
        "PGHOST": host,
        "PGPORT": "5432",
        "PGDATABASE": "mate_prod",
        "PGUSER": "mate_prod_app",
        "PGSSLMODE": "verify-full",
        "PGSSLROOTCERT": "/ca.pem",
        "PGCONNECT_TIMEOUT": "10",
        "PGOPTIONS": "-c default_transaction_read_only=on",
        "PGAPPNAME": "mate-prod-copy",
    }
    docker = ["docker", "run", "--rm", "-i", "--network", "host", "-e", "PGPASSWORD"]
    for key, value in settings.items():
        docker += ["-e", f"{key}={value}"]
    docker += ["-v", "/etc/mate/rds-ca-bundle.pem:/ca.pem:ro", IMAGE, *command]
    return shlex.join(docker)


def copy_script(host, tables):
    """표를 비우고 다시 채우는 일을 한 번에 하는 셸 스크립트. 다 받지 못하면 COMMIT을 보내지 않는다."""
    begin = "BEGIN; SET LOCAL session_replication_role = replica; SET LOCAL lock_timeout = '30s';\n"
    begin += "".join(f"DELETE FROM public.{table};\n" for table in tables)
    dump = rds_command(
        host, "pg_dump", "--data-only", "--no-owner", *(f"--table=public.{t}" for t in tables)
    )
    sequences = rds_command(host, "psql", "-X", "-At", "-c", SEQUENCES)
    return (
        f"{{ printf %s {shlex.quote(begin)} && {dump} </dev/null && {sequences} </dev/null"
        f" && echo 'COMMIT;'; }} | {LOCAL} >/dev/null"
    )


def checksum_sql(tables):
    """표마다 행 수와 내용의 합을 한 줄씩 낸다. 두 DB의 값이 같아야 한다."""
    settings = "SET TimeZone = 'UTC'; SET extra_float_digits = 1; SET bytea_output = 'hex';\n"
    return settings + "".join(
        f"SELECT '{t}', count(*), coalesce(sum(hashtextextended(t::text, 0)::numeric), 0) FROM public.{t} t;\n"
        for t in tables
    )


def remote(script, password, sql=""):
    """mate-service에서 셸 스크립트를 실행하고 출력을 돌려준다. 표준 입력 첫 줄이 비밀번호다."""
    result = subprocess.run(
        [
            "ssh",
            HOST,
            "bash -c "
            + shlex.quote(
                f"set -euo pipefail; IFS= read -r PGPASSWORD; export PGPASSWORD; {script}"
            ),
        ],
        input=f"{password}\n{sql}",
        capture_output=True,
        text=True,
        timeout=3600,
    )
    if result.returncode:
        raise RuntimeError(
            "서버 작업 실패. 서버 DB는 바뀌지 않았습니다. 비밀값 보호를 위해 상세 출력은 생략했습니다."
        )
    return [line for line in result.stdout.splitlines() if line and line != "SET"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="mate-admin")
    parser.add_argument("--apply", action="store_true", required=True)
    args = parser.parse_args()
    aws = bootstrap.aws
    if aws(args.profile, "sts", "get-caller-identity")["Account"] != "777171525176":
        raise RuntimeError("Mate AWS 계정이 아닙니다.")
    url = aws(
        args.profile, "ssm", "get-parameter", "--name", "/mate/prod/backend/spring.datasource.url"
    )["Parameter"]["Value"]
    host = aws(
        args.profile,
        "rds",
        "describe-db-instances",
        "--db-instance-identifier",
        "mate-prod-postgres",
    )["DBInstances"][0]["Endpoint"]["Address"]
    if f"//{host}:" not in url:
        raise RuntimeError("앱이 이미 AWS DB를 쓰지 않습니다. 옛 자료로 덮지 않도록 멈춥니다.")
    password = aws(
        args.profile,
        "ssm",
        "get-parameter",
        "--name",
        "/mate/prod/backend/spring.datasource.password",
        "--with-decryption",
    )["Parameter"]["Value"]
    tables = remote(rds_command(host, "psql", "-X", "-At", "-c", HIDDEN_TABLES), password)
    print(f"옮길 표 {len(tables)}개", flush=True)
    remote(copy_script(host, tables), password)
    source = remote(rds_command(host, "psql", "-X", "-q", "-At"), password, checksum_sql(tables))
    copied = remote(LOCAL, password, checksum_sql(tables))
    changed = [a.split("|")[0] for a, b in zip(source, copied) if a != b]
    if len(source) != len(copied):
        raise RuntimeError("두 DB의 표 수가 다릅니다.")
    verifier = bootstrap.scram_verifier(password)
    remote(
        LOCAL,
        password,
        "SET standard_conforming_strings = on; SET log_min_duration_statement = -1;\n"
        f"ALTER ROLE mate_prod_app PASSWORD '{verifier}';\n",
    )
    print(f"PASS: 표 {len(tables)}개와 번호표를 옮기고 앱 계정 비밀번호를 맞췄습니다.")
    if changed:
        print(f"복사하는 사이에 AWS에서 바뀐 표(전환 때 다시 맞춥니다): {', '.join(changed)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # 예외 traceback·하위 명령 출력에 비밀값이 섞이지 않게 한다.
        if isinstance(error, RuntimeError):
            raise SystemExit(str(error)) from None
        raise SystemExit("작업 실패. 비밀값 보호를 위해 상세 오류를 생략했습니다.") from None
