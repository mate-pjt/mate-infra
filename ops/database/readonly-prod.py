"""운영 DB 분석용 읽기 전용 계정(mate_prod_readonly)을 만들거나 비밀번호를 바꾼다.

사용자 Mac에서 mate-admin AWS 프로필과 WireGuard 연결로 실행한다. 다시 실행하면 비밀번호와
SELECT 권한을 새로 맞춘다(새 수집 표가 생겼을 때도 다시 실행한다).

- 모든 표를 읽을 수 있다. 다만 로그인 비밀(비밀번호 해시·세션·인증 토큰)이 든 표(SECRET_TABLES)는 주지 않는다.
  분석에 필요 없고, 새어 나가면 실제 로그인에 쓰일 수 있는 값이라서다(2026-12-12 사용자 결정: Claude도 다른 표를 본다).
- 계정 기본값으로 읽기 전용 트랜잭션과 60초 statement_timeout을 건다. SELECT 외 권한이 없어 쓰기는 DB가 거절한다.
- 비밀번호는 새로 만들어 SSM SecureString(READONLY_PARAMETER)에만 저장하고 출력하지 않는다.
- --share-with-mate-dev를 주면 같은 비밀번호를 mate-dev의 ~/.config/mate/prod-readonly.env(권한 600)에 넣어
  mate-dev의 Claude 세션도 ops/bin/mate-prod-sql로 조회할 수 있게 한다(2026-12-12 사용자 결정).
"""

import argparse
import importlib.util
import json
import secrets
import subprocess
from pathlib import Path

READONLY_ROLE = "mate_prod_readonly"
READONLY_PARAMETER = "/mate/prod/readonly/password"
APP_PASSWORD_PARAMETER = "/mate/prod/backend/spring.datasource.password"
# 공고·나라장터 수집·업종·지역 같은 공개 조달 데이터만 읽게 한다.
SECRET_TABLES = (
    "account_login_sessions",  # refresh token digest
    "admin_account_credentials",  # 관리자 비밀번호 해시
    "admin_sessions",  # 관리자 세션 token digest
    "matched_bid_email_attempts",  # 메일 링크 token
    "notification_email_verification_challenges",  # 이메일 인증 코드
    "oauth_authorization_transactions",  # PKCE verifier, nonce
    "platform_operators",  # 운영자 비밀번호 해시
    "social_signup_transactions",  # 가입 token digest
)
MATE_DEV_ENV = "~/.config/mate/prod-readonly.env"

_spec = importlib.util.spec_from_file_location(
    "prod_bootstrap", Path(__file__).with_name("bootstrap-prod.py")
)
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)


def role_sql(verifier):
    """관리자로 실행할 계정 생성·비밀번호·기본 설정 SQL."""
    return f"""BEGIN;
SET standard_conforming_strings=on;
SELECT 'CREATE ROLE {READONLY_ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{READONLY_ROLE}') \\gexec
ALTER ROLE {READONLY_ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    PASSWORD '{verifier}';
ALTER ROLE {READONLY_ROLE} SET default_transaction_read_only = on;
ALTER ROLE {READONLY_ROLE} SET statement_timeout = '60s';
GRANT CONNECT ON DATABASE mate_prod TO {READONLY_ROLE};
GRANT USAGE ON SCHEMA public TO {READONLY_ROLE};
COMMIT;
-- 비밀번호를 바꿔도 이미 인증된 연결은 남으므로 기존 연결을 끊는다.
SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE usename = '{READONLY_ROLE}';
"""


def grant_sql():
    """표 소유자(앱 계정)로 실행할 SELECT 권한 SQL. 로그인 비밀 표를 뺀 모든 표를 주고 나머지 권한은 거둔다."""
    excluded = ", ".join(f"'{t}'" for t in SECRET_TABLES)
    return f"""BEGIN;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {READONLY_ROLE};
DO $$
DECLARE t record; granted int := 0;
BEGIN
  FOR t IN SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm')
             AND pg_get_userbyid(c.relowner) = current_user
             AND c.relname <> ALL (ARRAY[{excluded}])
  LOOP
    EXECUTE format('GRANT SELECT ON public.%I TO {READONLY_ROLE}', t.relname);
    granted := granted + 1;
  END LOOP;
  RAISE NOTICE 'granted=%', granted;
END $$;
SELECT count(*) FROM information_schema.role_table_grants
WHERE grantee = '{READONLY_ROLE}' AND privilege_type = 'SELECT';
COMMIT;
"""


VERIFY_SQL = f"""SELECT current_user = '{READONLY_ROLE}'
  AND current_setting('transaction_read_only') = 'on'
  AND has_table_privilege('public.bid_notices', 'SELECT')
  AND has_table_privilege('public.accounts', 'SELECT')
  AND NOT has_table_privilege('public.admin_account_credentials', 'SELECT')
  AND NOT has_table_privilege('public.account_login_sessions', 'SELECT')
  AND NOT has_table_privilege('public.bid_notices', 'INSERT')
  AND NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants
                  WHERE grantee = current_user AND privilege_type <> 'SELECT')
  AND NOT EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
                  WHERE r.rolname = current_user)
  AND (SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
       FROM pg_roles WHERE rolname = current_user)
  AND (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid());
"""


def put_parameter(profile, password):
    """비밀번호를 명령 인자 대신 표준 입력으로 넘겨 SSM SecureString에 덮어쓴다."""
    body = json.dumps(
        {
            "Name": READONLY_PARAMETER,
            "Value": password,
            "Type": "SecureString",
            "Overwrite": True,
            "Description": "운영 DB 분석용 읽기 전용 계정 비밀번호 (ops/database/readonly-prod.py)",
        }
    )
    result = subprocess.run(
        [
            "aws",
            "--profile",
            profile,
            "--region",
            "ap-northeast-2",
            "ssm",
            "put-parameter",
            "--cli-input-json",
            "file:///dev/stdin",
            "--output",
            "json",
            "--no-cli-pager",
        ],
        input=body,
        capture_output=True,
        text=True,
        timeout=45,
    )
    if result.returncode:
        raise RuntimeError("SSM 저장 실패. 인증과 권한을 확인하세요. 비밀 출력은 생략했습니다.")


def share_with_mate_dev(host, password):
    """mate-dev에 접속 정보를 권한 600 파일로 쓴다. 값은 표준 입력으로만 넘긴다."""
    result = subprocess.run(
        [
            "ssh",
            "mate-dev",
            f"umask 077 && mkdir -p ~/.config/mate && cat > {MATE_DEV_ENV} && chmod 600 {MATE_DEV_ENV}",
        ],
        input=f"host={host}\npassword={password}\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError(
            "mate-dev에 접속 정보를 쓰지 못했습니다. ssh mate-dev 연결을 확인하세요."
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="mate-admin")
    parser.add_argument("--ca-bundle", type=Path, required=True)
    parser.add_argument("--share-with-mate-dev", action="store_true")
    parser.add_argument("--apply", action="store_true", required=True)
    args = parser.parse_args()
    ca = args.ca_bundle.resolve(strict=True)
    aws = bootstrap.aws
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
        raise RuntimeError("운영 DB가 준비되지 않았습니다.")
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
    app_password = aws(
        args.profile, "ssm", "get-parameter", "--name", APP_PASSWORD_PARAMETER, "--with-decryption"
    )["Parameter"]["Value"]
    password = secrets.token_urlsafe(32)
    bootstrap.psql(
        host, ca, "mate_admin", master["password"], role_sql(bootstrap.scram_verifier(password))
    )
    granted = bootstrap.psql(host, ca, "mate_prod_app", app_password, grant_sql())
    if bootstrap.psql(host, ca, READONLY_ROLE, password, VERIFY_SQL) != "t":
        raise RuntimeError("읽기 전용 계정 검증 실패(읽기 전용·표 권한·TLS).")
    put_parameter(args.profile, password)
    if args.share_with_mate_dev:
        share_with_mate_dev(host, password)
    print(
        f"PASS: {READONLY_ROLE} 준비. SELECT 가능한 표 {granted.splitlines()[-1]}개, 읽기 전용·TLS 확인."
        + (" mate-dev에도 접속 정보를 넣었습니다." if args.share_with_mate_dev else "")
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # 예외 traceback/하위 프로세스 출력에 인증정보를 노출하지 않는다.
        if isinstance(error, RuntimeError):
            raise SystemExit(str(error)) from None
        raise SystemExit(
            "읽기 전용 계정 준비 실패. 비밀값 보호를 위해 상세 오류를 생략했습니다."
        ) from None
