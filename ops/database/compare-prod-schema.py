"""AWS 운영 DB와 서버 운영 DB의 구조를 비교한다. mate-dev에서 실행하고, 다르면 실패로 끝난다.

자료를 옮기기 전에는 --before-data를 붙인다. 아직 걸지 않은 외래키만 빼고 비교한다.

PostgreSQL은 덤프를 거친 CHECK·색인 조건의 괄호와 형 변환 표기를 조금 다르게 보여 준다. 글자를 지워 맞추면 진짜 차이를
놓칠 수 있다. 그래서 글자가 다르면 AWS의 식을 서버 DB의 빈 임시 표에 넣어, 서버 DB의 식과 똑같이 해석되는지 본다.
"""

import argparse
import importlib.util
import json
import re
import subprocess
from pathlib import Path

HERE = Path(__file__).parent
LOCAL = (
    "docker exec -i mate-prod-postgres psql -X -q -At -v ON_ERROR_STOP=1 -U mate_admin -d mate_prod"
)


def query(command, text):
    """mate-service에서 조회하고 '@' 뒤의 JSON 줄만 모은다. 실패나 빈 결과는 같음으로 보지 않고 멈춘다."""
    result = subprocess.run(
        ["ssh", "mate-service", command], input=text, capture_output=True, text=True, timeout=180
    )
    rows = [json.loads(line[1:]) for line in result.stdout.splitlines() if line.startswith("@")]
    if result.returncode or not rows:
        raise SystemExit("구조를 읽지 못해 비교하지 않았습니다.")
    return rows


def without_table(body):
    """색인 정의에서 표 이름을 뺀다. 임시 표에 만든 색인과 표 이름만 다르기 때문이다. CHECK 식은 그대로다."""
    return re.sub(r"^(CREATE (?:UNIQUE )?INDEX \S+ ON )\S+( USING )", r"\1표\2", body)


def reparse_sql(items):
    """AWS의 CHECK·색인을 빈 임시 표에 만들고, 서버 DB가 해석한 정의를 돌려주는 SQL. 모두 되돌린다."""
    sql = "BEGIN;\n"
    for number, ((kind, name), body) in enumerate(items):
        temp = f"t{number}"
        if kind == "check":
            table = f"public.{name.split('.')[0]}"
            create = f"ALTER TABLE {temp} ADD CONSTRAINT c {body}"
            read = f"pg_get_constraintdef(oid)) FROM pg_constraint WHERE conrelid = '{temp}'::regclass AND conname = 'c'"
        else:
            table = re.search(r" ON (\S+) USING ", body).group(1)
            create = body.replace(f" ON {table} USING ", f" ON {temp} USING ", 1)
            read = f"pg_get_indexdef(indexrelid)) FROM pg_index WHERE indrelid = '{temp}'::regclass"
        sql += (
            f"CREATE TEMP TABLE {temp} (LIKE {table});\n{create};\n"
            f"SELECT '@' || json_build_array('{kind}', '{name}', {read};\n"
        )
    return sql + "ROLLBACK;\n"


def differences(aws, local, reparse):
    """두 구조에서 다른 항목을 돌려준다. reparse는 정의를 서버 DB로 다시 해석하는 함수다."""
    different = {key for key in aws.keys() | local.keys() if aws.get(key) != local.get(key)}
    texts = [k for k in different if k[0] in ("check", "idx") and k in aws and k in local]
    if texts:
        parsed = reparse([(key, aws[key]) for key in sorted(texts)])
        different -= {
            key for key in texts if without_table(parsed.get(key, "")) == without_table(local[key])
        }
    return sorted(different)


def as_dict(rows, before_data=False):
    """(종류, 이름) → 정의."""
    return {(kind, name): body for kind, name, body in rows if not (before_data and kind == "fk")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before-data", action="store_true")
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location("prod_sql", HERE / "prod-sql.py")
    prod_sql = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prod_sql)
    env = prod_sql.read_env(prod_sql.MATE_DEV_ENV)
    sql = (HERE / "schema-fingerprint.sql").read_text()
    remote = prod_sql.remote_command(env["host"]) + " -q -At"
    aws = as_dict(query(remote, f"{env['password']}\n{sql}"), args.before_data)
    local = as_dict(query(LOCAL, sql), args.before_data)
    found = differences(aws, local, lambda items: as_dict(query(LOCAL, reparse_sql(items))))
    if found:
        lines = "\n".join(f"  {kind} {name}" for kind, name in found)
        raise SystemExit(f"구조가 {len(found)}곳 다릅니다. 전환하지 마세요.\n{lines}")
    print(f"PASS: 구조 {len(aws)}개 항목이 같습니다.")


if __name__ == "__main__":
    main()
