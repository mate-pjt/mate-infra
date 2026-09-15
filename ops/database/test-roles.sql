-- VM mate_test만 대상으로 한다. 운영 역할 이름·비밀번호를 복사하지 않는다.
\set ON_ERROR_STOP on
DO $$ BEGIN
    IF NOT (current_database() = 'mate_test') THEN
        RAISE EXCEPTION 'Wrong database: expected mate_test';
    END IF;
END $$;
-- 테스트는 앱 실행과 마이그레이션을 같은 계정으로 수행한다.
SELECT 'CREATE ROLE mate_test_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mate_test_app') \gexec
REVOKE CONNECT, TEMPORARY ON DATABASE mate_test FROM PUBLIC;
GRANT CONNECT, CREATE, TEMPORARY ON DATABASE mate_test TO mate_test_app;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO mate_test_app;
-- 빈 DB에서 시작하며 테이블은 이 계정으로 생성한다. 기존 객체 소유권은 변경하지 않는다.
-- \password mate_test_app
