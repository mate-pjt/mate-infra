"""AWS 운영 DB에서 읽기 전용 계정이 못 읽는 표와 번호표(sequence)를 서버의 운영 DB로 옮긴다.

사용자 Mac에서 mate-admin AWS 프로필로 실행한다. 여러 번 실행해도 된다(그때마다 AWS 내용으로 다시 맞춘다).

- 앱 비밀번호를 SSM에서 받아 서버 DB의 앱 계정에도 같은 비밀번호를 건다. 앱 설정의 비밀번호는 바꾸지 않아도 된다.
- 비밀번호는 ssh 표준 입력으로만 넘기고 화면·파일·명령 인자에 남기지 않는다.
- AWS DB는 읽기만 한다. 표는 한 번에 바꾸므로 받다가 끊기면 표 내용은 그대로다. 번호표는 표를 바꾼 뒤에 맞춘다.
- 옮긴 내용이 AWS와 모두 같을 때만 PASS를 낸다. 앱이 켜져 있으면 그 사이 바뀐 표가 있을 수 있다.
- 이미 서버 DB로 전환했으면 새 자료를 AWS의 옛 자료로 덮지 않도록 멈춘다.
"""

import argparse
import importlib.util
import re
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


def checked_tables(names):
    """관리자 SQL에 넣어도 되는 표 이름만 통과시킨다. 비어 있으면 pg_dump가 전체를 받으므로 멈춘다."""
    if not names:
        raise RuntimeError("옮길 표가 없습니다. 읽기 전용 계정의 권한을 확인하세요.")
    if not all(re.fullmatch(r"[a-z_][a-z0-9_]*", name) for name in names):
        raise RuntimeError("예상하지 못한 표 이름이 있어 멈춥니다.")
    return names


# 항상 켜지는(ENABLE ALWAYS) 트리거는 session_replication_role로 꺼지지 않는다. 복사하는 동안만 끄고 같은 상태로 되돌린다.
TRIGGERS_OFF = """CREATE TEMP TABLE always_triggers ON COMMIT DROP AS
  SELECT tgrelid::regclass AS owner, tgname FROM pg_trigger WHERE tgenabled = 'A' AND NOT tgisinternal;
DO $$ DECLARE t record; BEGIN
  FOR t IN SELECT * FROM pg_temp.always_triggers LOOP
    EXECUTE format('ALTER TABLE %s DISABLE TRIGGER %I', t.owner, t.tgname);
  END LOOP;
END $$;
"""
TRIGGERS_ON = """DO $$ DECLARE t record; BEGIN
  FOR t IN SELECT * FROM pg_temp.always_triggers LOOP
    EXECUTE format('ALTER TABLE %s ENABLE ALWAYS TRIGGER %I', t.owner, t.tgname);
  END LOOP;
END $$;
"""


def copy_script(host, tables):
    """표를 비우고 다시 채우는 일을 한 번에 하는 셸 스크립트. 다 받지 못하면 COMMIT을 보내지 않는다."""
    # 자동 동작과 검사 조건 함수가 관리자 권한으로 돌지 않게 표 주인(앱 계정)으로 넣는다.
    begin = "BEGIN; SET LOCAL session_replication_role = replica; SET LOCAL lock_timeout = '30s';\n"
    begin += "SET LOCAL ROLE mate_prod_app;\n"
    begin += TRIGGERS_OFF
    begin += "".join(f"DELETE FROM public.{table};\n" for table in tables)
    dump = rds_command(
        host, "pg_dump", "--data-only", "--no-owner", *(f"--table=public.{t}" for t in tables)
    )
    # 번호표(setval)는 되돌릴 수 없으므로 빼고, 표가 확정된 뒤에 맞춘다. pg_dump가 비우는 search_path도
    # 빼야 검사 조건 함수가 public의 다른 함수를 찾는다. 표 자료(COPY ... \\.) 안의 줄은 건드리지 않는다.
    skip = r"""awk '/^COPY .* FROM stdin;$/{c=1} c{print; if (/^\\\.$/) c=0; next} /^SELECT pg_catalog\.(setval|set_config)\(/{next} {print}'"""
    return (
        f"{{ printf %s {shlex.quote(begin)} && {dump} </dev/null | {skip}"
        f" && printf %s {shlex.quote(TRIGGERS_ON + 'COMMIT;')}; }} | {LOCAL} >/dev/null"
    )


def sequence_script(host):
    """AWS의 번호표 값을 서버 DB에 그대로 맞추는 셸 스크립트."""
    return (
        f"{rds_command(host, 'psql', '-X', '-At', '-c', SEQUENCES)} </dev/null | {LOCAL} >/dev/null"
    )


def checksum_sql(tables):
    """표마다 행 수와 내용의 합을 한 줄씩 낸다. 두 DB의 값이 같아야 한다."""
    settings = "SET TimeZone = 'UTC'; SET extra_float_digits = 1; SET bytea_output = 'hex';\n"
    return settings + "".join(
        f"SELECT '{t}', count(*), coalesce(sum(hashtextextended(t::text, 0)::numeric), 0) FROM public.{t} t;\n"
        for t in tables
    )


def remote(step, script, password, sql=""):
    """mate-service에서 셸 스크립트를 실행하고 출력을 돌려준다. 표준 입력 첫 줄이 비밀번호다.

    step은 어느 단계에서 실패했는지 알려 줄 때 쓴다.
    """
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
            f"'{step}' 단계에서 실패했습니다. 원인을 고친 뒤 처음부터 다시 실행하면 됩니다."
            " 비밀값 보호를 위해 상세 출력은 생략했습니다."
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
    names = remote("표 목록", rds_command(host, "psql", "-X", "-At", "-c", HIDDEN_TABLES), password)
    tables = checked_tables(names)
    print(f"옮길 표 {len(tables)}개", flush=True)
    remote("표 복사(표 내용은 그대로입니다)", copy_script(host, tables), password)
    remote("번호표 맞추기(표는 이미 옮겼습니다)", sequence_script(host), password)
    verifier = bootstrap.scram_verifier(password)
    remote(
        "앱 계정 비밀번호 맞추기(표는 이미 옮겼습니다)",
        LOCAL,
        password,
        "SET standard_conforming_strings = on; SET log_min_duration_statement = -1;\n"
        "SET log_min_error_statement = panic;\n"
        f"ALTER ROLE mate_prod_app PASSWORD '{verifier}';\n",
    )
    check = checksum_sql(tables)
    source = remote("비교", rds_command(host, "psql", "-X", "-q", "-At"), password, check)
    copied = remote("비교", LOCAL, password, check)
    changed = sorted({line.split("|")[0] for line in set(source) ^ set(copied)})
    if changed:
        raise RuntimeError(
            f"옮기기는 끝났지만 AWS와 내용이 다른 표가 있습니다: {', '.join(changed)}\n"
            "앱이 켜져 있으면 그 사이 바뀌었을 수 있습니다. 전환할 때 앱을 멈추고 다시 실행해 PASS를 확인하세요."
        )
    print(f"PASS: 표 {len(tables)}개가 AWS와 모두 같고, 번호표와 앱 계정 비밀번호를 맞췄습니다.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # 예외 traceback·하위 명령 출력에 비밀값이 섞이지 않게 한다.
        if isinstance(error, RuntimeError):
            raise SystemExit(str(error)) from None
        raise SystemExit("작업 실패. 비밀값 보호를 위해 상세 오류를 생략했습니다.") from None
