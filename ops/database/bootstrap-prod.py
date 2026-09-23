"""새 운영 RDS의 앱 계정을 SSM 비밀번호와 연결하고 TLS/DDL을 검증한다.

관리자·앱 비밀번호는 메모리에서만 사용한다. 명령 인자/파일/출력에 넣지 않는다.
기존 DB 이전 도구가 아니다. 새 mate-prod-postgres의 빈 public 스키마에만 적용한다.
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import subprocess
from pathlib import Path


def aws(profile, *args):
    result = subprocess.run(
        [
            "aws",
            "--profile",
            profile,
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
        raise RuntimeError("AWS 조회 실패. 인증과 권한을 확인하세요. 비밀 출력은 생략했습니다.")
    return json.loads(result.stdout)


def scram_verifier(password):
    # ASCII만 허용하여 SASLprep 정규화의 모호함 없이 PostgreSQL SCRAM과 일치시킨다.
    if not password.isascii() or not password.isprintable() or len(password) < 16:
        raise RuntimeError("앱 비밀번호는 16자 이상 printable ASCII여야 합니다.")
    salt = secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 4096)
    client_key = hmac.digest(salted, b"Client Key", "sha256")
    stored = hashlib.sha256(client_key).digest()
    server = hmac.digest(salted, b"Server Key", "sha256")

    def b64(value):
        return base64.b64encode(value).decode("ascii")

    return f"SCRAM-SHA-256$4096:{b64(salt)}${b64(stored)}:{b64(server)}"


def psql(host, ca, user, password, sql):
    # 상속된 PG 옵션이 다른 DB/서비스/인증서를 선택하지 않도록 제외한다.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(
        PGHOST=host,
        PGPORT="5432",
        PGDATABASE="mate_prod",
        PGUSER=user,
        PGPASSWORD=password,
        PGSSLMODE="verify-full",
        PGSSLROOTCERT=str(ca),
        PGCONNECT_TIMEOUT="10",
        PGAPPNAME="mate-prod-bootstrap",
    )
    result = subprocess.run(
        ["psql", "-X", "-w", "-q", "-t", "-A", "-v", "ON_ERROR_STOP=1"],
        input=sql,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode:
        raise RuntimeError("DB 작업 실패. SQL/비밀값이 포함될 수 있어 상세 출력은 생략했습니다.")
    return result.stdout.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="mate-admin")
    parser.add_argument("--ca-bundle", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", required=True)
    args = parser.parse_args()
    ca = args.ca_bundle.resolve(strict=True)
    if aws(args.profile, "sts", "get-caller-identity")["Account"] != "777171525176":
        raise RuntimeError("Mate AWS 계정이 아닙니다.")
    db = aws(
        args.profile,
        "rds",
        "describe-db-instances",
        "--db-instance-identifier",
        "mate-prod-postgres",
    )["DBInstances"][0]
    if db["DBInstanceStatus"] != "available" or db["DBName"] != "mate_prod":
        raise RuntimeError("새 운영 DB가 준비되지 않았습니다.")
    if db["PubliclyAccessible"] or db["MasterUsername"] != "mate_admin":
        raise RuntimeError("예상한 비공개 운영 DB 구성이 아닙니다.")
    host = db["Endpoint"]["Address"]
    master = json.loads(
        aws(
            args.profile,
            "secretsmanager",
            "get-secret-value",
            "--secret-id",
            db["MasterUserSecret"]["SecretArn"],
        )["SecretString"]
    )
    if master["username"] != "mate_admin":
        raise RuntimeError("관리자 신원이 일치하지 않습니다.")
    count = psql(
        host,
        ca,
        "mate_admin",
        master["password"],
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','S','f');",
    )
    if count != "0":
        raise RuntimeError("빈 DB가 아닙니다. 기존 DB의 권한/비밀번호는 자동 변경하지 않습니다.")
    username = aws(
        args.profile,
        "ssm",
        "get-parameter",
        "--name",
        "/mate/prod/backend/spring.datasource.username",
    )["Parameter"]["Value"]
    if username != "mate_prod_app":
        raise RuntimeError("Parameter Store 앱 계정 이름이 일치하지 않습니다.")
    password = aws(
        args.profile,
        "ssm",
        "get-parameter",
        "--name",
        "/mate/prod/backend/spring.datasource.password",
        "--with-decryption",
    )["Parameter"]["Value"]
    verifier = scram_verifier(password)
    roles = Path(__file__).with_name("prod-roles.sql").read_text()
    psql(
        host,
        ca,
        "mate_admin",
        master["password"],
        "BEGIN;\nSET standard_conforming_strings=on;\n"
        + roles
        + f"\nALTER ROLE mate_prod_app PASSWORD '{verifier}';\nCOMMIT;\n",
    )
    # 앱 계정으로 실제 인증 후 객체 생성/변경/삭제를 검증하되 모두 롤백한다.
    result = psql(
        host,
        ca,
        username,
        password,
        """
BEGIN;
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE TABLE public.mate_bootstrap_probe (id bigint PRIMARY KEY);
ALTER TABLE public.mate_bootstrap_probe ADD COLUMN note text;
INSERT INTO public.mate_bootstrap_probe VALUES (1, 'probe');
UPDATE public.mate_bootstrap_probe SET note='verified' WHERE id=1;
DELETE FROM public.mate_bootstrap_probe WHERE id=1;
DROP TABLE public.mate_bootstrap_probe;
SELECT current_user = 'mate_prod_app'
  AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
  AND NOT rolreplication AND NOT rolbypassrls
  AND (SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid())
FROM pg_roles WHERE rolname=current_user;
ROLLBACK;
""",
    )
    if result != "t":
        raise RuntimeError("앱 계정 권한 또는 TLS 검증 실패.")
    print(
        "PASS: SSM 앱 비밀번호 인증, TLS verify-full, btree_gist, DDL/DML, 비관리자 권한. 검증 객체는 롤백했습니다."
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # 예외 traceback/하위 프로세스 출력에 인증정보를 노출하지 않는다.
        if isinstance(error, RuntimeError):
            raise SystemExit(str(error)) from None
        raise SystemExit(
            "운영 DB 준비 실패. 비밀값 보호를 위해 상세 오류를 생략했습니다."
        ) from None
