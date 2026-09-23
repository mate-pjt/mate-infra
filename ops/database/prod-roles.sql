-- 새 RDS mate_prod에 관리자로 접속해서 실행한다.
-- 합의한 단순 배포: 앱 계정이 시작 시 Flyway도 수행한다.
-- 기존 테이블 소유권 이전이나 기존 migrator 역할 삭제는 하지 않는다.
\set ON_ERROR_STOP on
DO $$ BEGIN
    IF NOT (current_database() = 'mate_prod') THEN
        RAISE EXCEPTION 'Wrong database: expected mate_prod';
    END IF;
END $$;
SELECT 'CREATE ROLE mate_prod_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mate_prod_app') \gexec
REVOKE CONNECT, TEMPORARY ON DATABASE mate_prod FROM PUBLIC;
GRANT CONNECT, CREATE, TEMPORARY ON DATABASE mate_prod TO mate_prod_app;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO mate_prod_app;
-- 새 테이블은 mate_prod_app이 소유한다. 관리자 권한은 부여하지 않는다.
-- \password mate_prod_app
