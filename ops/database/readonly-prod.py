"""운영 DB 분석용 읽기 전용 계정(mate_prod_readonly)을 만들거나 비밀번호를 바꾼다.

사용자 Mac에서 mate-admin AWS 프로필과 WireGuard 연결로 실행한다. 다시 실행하면 비밀번호와
SELECT 권한을 새로 맞춘다(새 수집 표가 생겼을 때도 다시 실행한다).

- 모든 표를 읽을 수 있다. 다만 로그인 비밀(비밀번호 해시·세션·인증 토큰)이 든 표(SECRET_TABLES)는 주지 않는다.
  분석에 필요 없고, 새어 나가면 실제 로그인에 쓰일 수 있는 값이라서다(2026-12-12 사용자 결정: Claude도 다른 표를 본다).
- 계정 기본값으로 읽기 전용 트랜잭션과 60초 statement_timeout을 건다. SELECT 외 권한이 없어 쓰기는 DB가 거절한다.
- 비밀번호는 새로 만들어 SSM SecureString(READONLY_PARAMETER)에만 저장하고 출력하지 않는다.
- --share-with-mate-dev를 주면 같은 비밀번호를 mate-dev의 ~/.config/mate/prod-readonly.env(권한 600)에 넣어
  mate-dev의 Claude 세션도 ops/database/prod-sql.py로 조회할 수 있게 한다(2026-12-12 사용자 결정).
"""

import argparse
import fcntl
import importlib.util
import json
import os
import secrets
import signal
import subprocess
import tempfile
from pathlib import Path

READONLY_ROLE = "mate_prod_readonly"
READONLY_PARAMETER = "/mate/prod/readonly/password"
APP_PASSWORD_PARAMETER = "/mate/prod/backend/spring.datasource.password"
# 로그인 비밀이 든 표. 이 표들만 SELECT 권한에서 뺀다.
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
SSM_REQUEST_PREFIX = "mate-readonly-ssm-"

_spec = importlib.util.spec_from_file_location(
    "prod_bootstrap", Path(__file__).with_name("bootstrap-prod.py")
)
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)


def role_sql(verifier):
    """관리자로 실행할 계정 생성·비밀번호·기본 설정 SQL. 마지막 출력은 끊지 못한 기존 연결 수다(0이어야 한다).

    RDS 관리자는 슈퍼유저가 아니어서 SUPERUSER·REPLICATION·BYPASSRLS 속성을 ALTER ROLE에 적으면 거절된다.
    그래서 새로 만들 때만 지정하고, 이미 있는 계정은 그 속성·다른 역할 소속·DB/스키마 CREATE 권한·
    시퀀스 사용 권한이 있으면 비밀번호를 바꾸기 전에 멈춘다(표 권한만 거둬서는 이 권한들이 남는다).
    """
    return f"""BEGIN;
SET standard_conforming_strings=on;
SELECT 'CREATE ROLE {READONLY_ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{READONLY_ROLE}') \\gexec
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles r WHERE r.rolname = '{READONLY_ROLE}'
             AND (r.rolsuper OR r.rolreplication OR r.rolbypassrls
                  OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
                  OR has_database_privilege(r.oid, current_database(), 'CREATE')
                  OR EXISTS (SELECT 1 FROM pg_namespace n
                             WHERE has_schema_privilege(r.oid, n.oid, 'CREATE'))
                  OR EXISTS (SELECT 1 FROM pg_class c WHERE c.relkind = 'S'
                             AND CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(r.oid, c.oid, 'USAGE,UPDATE') END))) THEN
    RAISE EXCEPTION '{READONLY_ROLE}에 예상 밖 권한이 있어 멈춘다';
  END IF;
END $$;
ALTER ROLE {READONLY_ROLE} LOGIN NOCREATEDB NOCREATEROLE PASSWORD '{verifier}';
ALTER ROLE {READONLY_ROLE} SET default_transaction_read_only = on;
ALTER ROLE {READONLY_ROLE} SET statement_timeout = '60s';
GRANT CONNECT ON DATABASE mate_prod TO {READONLY_ROLE};
GRANT USAGE ON SCHEMA public TO {READONLY_ROLE};
COMMIT;
-- 비밀번호를 바꿔도 이미 인증된 연결은 남으므로 기존 연결을 끊고, 5초 안에 끝나지 않은 연결 수를 센다.
SELECT count(*) FILTER (WHERE NOT pg_terminate_backend(pid, 5000))
FROM pg_stat_activity WHERE usename = '{READONLY_ROLE}';
"""


def grant_sql():
    """표 소유자(앱 계정)로 실행할 SELECT 권한 SQL. 로그인 비밀 표를 뺀 모든 표를 주고 나머지 권한은 거둔다.

    뷰는 이름만 보고는 비밀 표를 감싸는지 알 수 없어 주지 않는다(일반·파티션 표만).
    """
    excluded = ", ".join(f"'{t}'" for t in SECRET_TABLES)
    return f"""BEGIN;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {READONLY_ROLE};
DO $$
DECLARE t record; granted int := 0;
BEGIN
  FOR t IN SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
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
  -- 비밀 표 중 이 DB에 있는 것은 하나도 읽을 수 없어야 한다. 운영에 아직 배포되지 않은 표도 있어서
  -- 없는 표는 건너뛴다(to_regclass가 NULL을 돌려준다. has_table_privilege에 이름을 직접 넣으면 오류가 난다).
  AND NOT EXISTS (SELECT 1 FROM unnest(ARRAY[{", ".join(f"'{t}'" for t in SECRET_TABLES)}]) AS t(name)
                  WHERE to_regclass('public.' || t.name) IS NOT NULL
                    AND has_table_privilege(to_regclass('public.' || t.name), 'SELECT'))
  AND NOT has_table_privilege('public.bid_notices', 'INSERT')
  AND NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants
                  WHERE grantee = current_user AND privilege_type <> 'SELECT')
  AND NOT EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
                  WHERE r.rolname = current_user)
  AND (SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
       FROM pg_roles WHERE rolname = current_user)
  AND NOT has_database_privilege(current_database(), 'CREATE')
  AND NOT EXISTS (SELECT 1 FROM pg_namespace n WHERE has_schema_privilege(n.oid, 'CREATE'))
  AND NOT EXISTS (SELECT 1 FROM pg_class c WHERE c.relkind = 'S'
                  AND CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(c.oid, 'USAGE,UPDATE') END)
  AND (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid());
"""


def put_parameter(
    profile,
    password,
    name=READONLY_PARAMETER,
    description="운영 DB 분석용 읽기 전용 계정 비밀번호 (ops/database/readonly-prod.py)",
):
    """비밀번호를 명령 인자 대신 권한 600 임시 파일로 넘겨 SSM SecureString에 덮어쓴다.

    Mac의 AWS CLI는 file:///dev/stdin이나 file:///dev/fd/N 입력을 읽지 못해(Invalid JSON) 임시 파일을 쓴다.
    NamedTemporaryFile은 처음부터 소유자만 읽을 수 있게 만들고, 끝나면 지운다. SIGTERM·SIGHUP도 예외로 바꿔
    파일을 지운 뒤 기존 복구 안내와 함께 끝낸다. SIGKILL로 파일이 남으면 다음 실행이 시작할 때 지우고
    (remove_leftover_requests) 비밀번호도 바꾸므로 남은 값은 쓸 수 없게 된다.
    """
    body = json.dumps(
        {
            "Name": name,
            "Value": password,
            "Type": "SecureString",
            "Overwrite": True,
            "Description": description,
        }
    )

    def stop(signum, frame):
        # RuntimeError로 올려 main()의 '같은 명령을 다시 실행하세요' 안내를 거치게 한다.
        raise RuntimeError(f"신호 {signum}를 받아 중단했습니다. SSM 저장 임시 파일은 지웠습니다.")

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        _put_parameter_file(profile, body)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _put_parameter_file(profile, body):
    """요청 JSON을 권한 600 임시 파일에 써서 aws ssm put-parameter에 넘긴다."""
    with tempfile.NamedTemporaryFile("w", prefix=SSM_REQUEST_PREFIX, suffix=".json") as request:
        request.write(body)
        request.flush()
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
                f"file://{request.name}",
                "--output",
                "json",
                "--no-cli-pager",
            ],
            capture_output=True,
            text=True,
            timeout=45,
        )
    if result.returncode:
        raise RuntimeError("SSM 저장 실패. 인증과 권한을 확인하세요. 비밀 출력은 생략했습니다.")


def hold_single_run_lock():
    """이 스크립트가 한 번에 하나만 돌게 잠근다. 동시에 돌면 비밀번호를 서로 덮어쓰고 요청 파일 정리도 엉킨다.

    돌려준 파일 디스크립터를 프로세스가 끝날 때까지 열어 두어야 잠금이 유지된다.
    """
    path = Path(tempfile.gettempdir()) / f"{SSM_REQUEST_PREFIX}lock"
    try:
        # 심볼릭 링크를 따라가지 않고(O_NOFOLLOW), 내용을 비우지 않는다(O_TRUNC 없음).
        lock = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise RuntimeError(
            f"잠금 파일을 열 수 없습니다(심볼릭 링크인지 확인하세요): {path}"
        ) from None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock)
        raise RuntimeError(
            "다른 readonly-prod.py 실행이 진행 중입니다. 끝난 뒤 다시 실행하세요."
        ) from None
    return lock


def remove_leftover_requests():
    """강제 종료(SIGKILL 등)로 남았을 수 있는 SSM 요청 임시 파일을 지운다. 그 안의 비밀번호는 이번 실행이 바꾼다.

    hold_single_run_lock을 얻은 뒤에만 부른다. 그래야 다른 실행이 쓰는 파일을 지우지 않는다.
    """
    for leftover in Path(tempfile.gettempdir()).glob(f"{SSM_REQUEST_PREFIX}*.json"):
        leftover.unlink(missing_ok=True)


def share_with_mate_dev(host, password):
    """mate-dev에 접속 정보를 권한 600 파일로 쓴다. 값은 표준 입력으로만 넘긴다."""
    result = subprocess.run(
        [
            "ssh",
            "mate-dev",
            # 처음부터 600인 임시 파일에 쓴 뒤 바꿔 끼워, 기존 파일 권한이 넓어도 새 값이 노출되지 않게 한다.
            "umask 077 && mkdir -p ~/.config/mate"
            " && tmp=$(mktemp ~/.config/mate/.prod-readonly.XXXXXX)"
            f' && cat > "$tmp" && mv -f "$tmp" {MATE_DEV_ENV}',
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
    lock = hold_single_run_lock()  # noqa: F841 - 프로세스가 끝날 때까지 잠금을 쥔다.
    remove_leftover_requests()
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
    # role_sql이 COMMIT까지 가면 DB 비밀번호가 바뀐다. 그 뒤 어디서 실패하든(시간 초과 포함) 같은 명령을
    # 다시 실행하면 새 비밀번호로 처음부터 다시 맞추므로, 그 안내를 붙인다.
    try:
        remaining = bootstrap.psql(
            host, ca, "mate_admin", master["password"], role_sql(bootstrap.scram_verifier(password))
        )
        if remaining.splitlines()[-1] != "0":
            raise RuntimeError("기존 연결을 끊지 못했습니다.")
        granted = bootstrap.psql(host, ca, "mate_prod_app", app_password, grant_sql())
        if bootstrap.psql(host, ca, READONLY_ROLE, password, VERIFY_SQL) != "t":
            raise RuntimeError("읽기 전용 계정 검증 실패(읽기 전용·표 권한·TLS).")
        put_parameter(args.profile, password)
        if args.share_with_mate_dev:
            share_with_mate_dev(host, password)
    except Exception as error:
        # RuntimeError 문구는 비밀값을 넣지 않게 직접 쓴 것이다. 다른 예외(시간 초과 등)는 상세를 감춘다.
        reason = (
            str(error)
            if isinstance(error, RuntimeError)
            else "하위 명령이 실패했거나 시간을 넘겼습니다."
        )
        raise RuntimeError(
            f"{reason} DB 비밀번호가 이미 바뀌었을 수 있어 이전 접속 정보는 쓰지 못할 수 있습니다."
            " 원인을 고친 뒤 같은 명령을 다시 실행하세요."
        ) from None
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
