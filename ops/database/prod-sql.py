"""운영 DB를 읽기 전용 계정(mate_prod_readonly)으로 조회한다.

사용: python3 ops/database/prod-sql.py "select ..."   (SQL을 주지 않으면 Mac에서는 psql 대화형 창)

운영 DB는 mate-service 안의 mate-prod-postgres(127.0.0.1:25432)다. 밖에서는 바로 닿지 않아 mate-service를 거친다.

- Mac: mate-admin AWS 프로필로 읽기 전용 비밀번호(SSM)를 받고, mate-service로 SSH 터널을 열어 로컬 psql로
  접속한다. CA는 mate-service의 /etc/mate/rds-ca-bundle.pem(서버 DB CA 포함)을 ~/.cache/mate/에 받아 둔다.
- mate-dev: readonly-prod.py --share-with-mate-dev가 넣은 ~/.config/mate/prod-readonly.env가 있으면
  mate-service에서 psql을 돌린다(mate-dev에는 AWS 자격증명이 없다). 비밀번호는 ssh 표준 입력의
  첫 줄로만 넘기고, psql이 /etc/mate/rds-ca-bundle.pem으로 TLS를 검증한다.
- 비밀번호는 명령 인자·출력에 넣지 않는다. 쓰기는 계정 권한상 DB가 거절한다.
"""

import json
import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

ROLE = "mate_prod_readonly"
DATABASE = "mate_prod"
PARAMETER = "/mate/prod/readonly/password"
MATE_DEV_ENV = Path("~/.config/mate/prod-readonly.env").expanduser()
CA_CACHE = Path("~/.cache/mate/prod-db-ca.pem").expanduser()
REMOTE_IMAGE = "postgres:16"
# 서버 인증서의 이름(SAN)이 localhost라 이 이름으로 접속해야 verify-full을 통과한다.
DB_HOST = "localhost"
DB_PORT = 25432
REMOTE_CA = "/etc/mate/rds-ca-bundle.pem"


def read_env(path):
    """key=value 줄로 된 접속 정보 파일을 읽는다."""
    values = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    if not values.get("password"):
        raise RuntimeError(
            f"{path}에 password가 없습니다. docs/prod-readonly-sql.md의 비밀번호 바꾸기 두 단계를 따르세요."
        )
    return values


def remote_command(host=DB_HOST):
    """mate-service에서 돌 명령. 표준 입력 첫 줄을 비밀번호로 읽고 나머지를 psql에 넘긴다.

    host를 주지 않으면 서버 DB에 접속한다. 다른 주소(전환 전 AWS DB)는 5432 포트로 접속한다.
    """
    port = DB_PORT if host == DB_HOST else 5432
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
        f"PGPORT={port}",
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
        ["ssh", "mate-service", remote_command()],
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
    """mate-service의 CA 묶음을 받아 둔다. 서버 DB 인증서를 검증하는 데 쓴다."""
    CA_CACHE.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["ssh", "mate-service", f"cat {REMOTE_CA}"], capture_output=True, timeout=30
    )
    if result.returncode or b"BEGIN CERTIFICATE" not in result.stdout:
        raise RuntimeError("mate-service에서 DB 인증서를 받지 못했습니다. VPN과 SSH를 확인하세요.")
    CA_CACHE.write_bytes(result.stdout)
    return CA_CACHE


def free_port():
    """터널에 쓸 빈 로컬 포트를 고른다."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def open_tunnel(port):
    """mate-service의 DB 포트를 로컬 port로 잇는 SSH 터널을 열고, 연결될 때까지 기다린다."""
    tunnel = subprocess.Popen(
        ["ssh", "-N", "-o", "ExitOnForwardFailure=yes"]
        + ["-L", f"127.0.0.1:{port}:127.0.0.1:{DB_PORT}", "mate-service"]
    )
    for _ in range(50):
        if tunnel.poll() is not None:
            break
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return tunnel
        except OSError:
            time.sleep(0.2)
    tunnel.terminate()
    raise RuntimeError("mate-service로 터널을 열지 못했습니다. VPN과 SSH를 확인하세요.")


def run_on_mac(sql):
    """Mac에서 비밀번호를 SSM에서 받고 터널로 로컬 psql을 연다. SQL이 없으면 대화형으로 연다."""
    password = aws("ssm", "get-parameter", "--name", PARAMETER, "--with-decryption")["Parameter"][
        "Value"
    ]
    port = free_port()
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(
        PGHOST=DB_HOST,
        PGPORT=str(port),
        PGDATABASE=DATABASE,
        PGUSER=ROLE,
        PGPASSWORD=password,
        PGSSLMODE="verify-full",
        PGSSLROOTCERT=str(ca_bundle()),
        PGCONNECT_TIMEOUT="10",
        PGAPPNAME="mate-prod-sql",
    )
    command = ["psql", "-X", "-v", "ON_ERROR_STOP=1"] + (["-c", sql] if sql else [])
    tunnel = open_tunnel(port)
    try:
        return subprocess.run(command, env=env).returncode
    finally:
        tunnel.terminate()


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
