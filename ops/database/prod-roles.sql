-- RDS mate_prod에 관리자로 접속해서 실행한다. 비밀번호는 \password로 별도 지정한다.
-- 애플리케이션은 mate_admin(Secrets Manager master)을 사용하지 않는다.
\set ON_ERROR_STOP on
DO $$ BEGIN
    IF NOT (current_database() = 'mate_prod') THEN
        RAISE EXCEPTION 'Wrong database: expected mate_prod';
    END IF;
END $$;
SELECT 'CREATE ROLE mate_prod_owner NOLOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mate_prod_owner') \gexec
SELECT 'CREATE ROLE mate_prod_migrator LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mate_prod_migrator') \gexec
SELECT 'CREATE ROLE mate_prod_app LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mate_prod_app') \gexec
GRANT mate_prod_owner TO mate_prod_migrator;
GRANT mate_prod_owner TO CURRENT_USER;
REVOKE CONNECT, TEMPORARY ON DATABASE mate_prod FROM PUBLIC;
GRANT CONNECT ON DATABASE mate_prod TO mate_prod_app, mate_prod_migrator;
GRANT CREATE ON DATABASE mate_prod TO mate_prod_owner;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO mate_prod_owner;
GRANT USAGE ON SCHEMA public TO mate_prod_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO mate_prod_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO mate_prod_app;
ALTER DEFAULT PRIVILEGES FOR ROLE mate_prod_owner IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO mate_prod_app;
ALTER DEFAULT PRIVILEGES FOR ROLE mate_prod_owner IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO mate_prod_app;
-- Flyway는 mate_prod_migrator로 접속하고 init-sqls=SET ROLE mate_prod_owner 사용.
-- \password mate_prod_migrator
-- \password mate_prod_app
