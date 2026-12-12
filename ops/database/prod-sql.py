"""운영 DB를 읽기 전용 계정(mate_prod_readonly)으로 조회한다.

사용: python3 ops/database/prod-sql.py "select ..."   (SQL을 주지 않으면 Mac에서는 psql 대화형 창)

- Mac: mate-admin AWS 프로필로 DB 주소와 읽기 전용 비밀번호(SSM)를 받아 로컬 psql로 접속한다.
  CA는 공개 AWS RDS global bundle을 ~/.cache/mate/에 한 번 받아 둔다.
- mate-dev: readonly-prod.py --share-with-mate-dev가 넣은 ~/.config/mate/prod-readonly.env가 있으면
  mate-service를 거쳐 접속한다(mate-dev에는 AWS 자격증명과 DB 경로가 없다). 비밀번호는 ssh 표준 입력의
  첫 줄로만 넘기고, mate-service의 postgres 이미지 psql이 /etc/mate/rds-ca-bundle.pem으로 TLS를 검증한다.
- 비밀번호는 명령 인자·출력에 넣지 않는다. 쓰기는 계정 권한상 DB가 거절한다.
"""

import json
import os
import shlex
import subprocess
import sys
import urllib.request
from pathlib import Path

ROLE = "mate_prod_readonly"
DATABASE = "mate_prod"
PARAMETER = "/mate/prod/readonly/password"
MATE_DEV_ENV = Path("~/.config/mate/prod-readonly.env").expanduser()
CA_URL = "https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
CA_CACHE = Path("~/.cache/mate/rds-global-bundle.pem").expanduser()
REMOTE_IMAGE = "postgres:16"
REMOTE_CA = "/etc/mate/rds-ca-bundle.pem"


def read_env(path):
    """key=value 줄로 된 접속 정보 파일을 읽는다."""
    values = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    if not values.get("host") or not values.get("password"):
        raise RuntimeError(
            f"{path}에 host·password가 없습니다. readonly-prod.py를 다시 실행하세요."
        )
    return values


def remote_command(host):
    """mate-service에서 돌 명령. 표준 입력 첫 줄을 비밀번호로 읽고 나머지를 psql에 넘긴다."""
    docker = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--network",
        "host",
        "-e",
        "PGPASSWORD",
        "-e",
        f"PGHOST={host}",
        "-e",
        "PGPORT=5432",
        "-e",
        f"PGDATABASE={DATABASE}",
        "-e",
        f"PGUSER={ROLE}",
        "-e",
        "PGSSLMODE=verify-full",
        "-e",
        "PGSSLROOTCERT=/ca.pem",
        "-e",
        "PGCONNECT_TIMEOUT=10",
        "-e",
        "PGAPPNAME=mate-prod-sql",
        "-v",
        f"{REMOTE_CA}:/ca.pem:ro",
        REMOTE_IMAGE,
        "psql",
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
    ]
    return "IFS= read -r PGPASSWORD; export PGPASSWORD; exec " + shlex.join(docker)


def run_via_mate_service(sql):
    """mate-dev에서 mate-service를 거쳐 조회한다."""
    env = read_env(MATE_DEV_ENV)
    result = subprocess.run(
        ["ssh", "mate-service", remote_command(env["host"])],
        input=env["password"] + "\n" + sql + "\n",
        text=True,
        timeout=180,
    )
    return result.returncode


def aws(*args):
    result = subprocess.run(
        [
            "aws",
            "--profile",
            "mate-admin",
            "--region",
            "ap-northeast-2",
            *args,
            "--output",
            "json",
            "--no-cli-pager",
        ],
        capture_output=True,
        text=True,
        timeout=45,
    )
    if result.returncode:
        raise RuntimeError(
            "AWS 조회 실패. mate-admin 프로필 로그인을 확인하세요. 비밀 출력은 생략했습니다."
        )
    return json.loads(result.stdout)


def ca_bundle():
    """공개 RDS CA bundle을 처음 한 번 받아 둔다."""
    if not CA_CACHE.exists():
        CA_CACHE.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(CA_URL, timeout=30) as response:
            CA_CACHE.write_bytes(response.read())
    return CA_CACHE


def run_on_mac(sql):
    """Mac에서 AWS로 접속 정보를 받아 로컬 psql로 조회한다. SQL이 없으면 대화형으로 연다."""
    host = aws("rds", "describe-db-instances", "--db-instance-identifier", "mate-prod-postgres")[
        "DBInstances"
    ][0]["Endpoint"]["Address"]
    password = aws("ssm", "get-parameter", "--name", PARAMETER, "--with-decryption")["Parameter"][
        "Value"
    ]
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(
        PGHOST=host,
        PGPORT="5432",
        PGDATABASE=DATABASE,
        PGUSER=ROLE,
        PGPASSWORD=password,
        PGSSLMODE="verify-full",
        PGSSLROOTCERT=str(ca_bundle()),
        PGCONNECT_TIMEOUT="10",
        PGAPPNAME="mate-prod-sql",
    )
    command = ["psql", "-X", "-v", "ON_ERROR_STOP=1"] + (["-c", sql] if sql else [])
    return subprocess.run(command, env=env).returncode


def main(argv):
    sql = " ".join(argv).strip()
    if not sql and not sys.stdin.isatty():
        sql = sys.stdin.read().strip()
    if MATE_DEV_ENV.exists():
        if not sql:
            raise RuntimeError("mate-dev에서는 SQL을 인자나 표준 입력으로 주세요.")
        return run_via_mate_service(sql)
    return run_on_mac(sql)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except RuntimeError as error:
        sys.exit(str(error))
