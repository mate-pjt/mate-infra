-- 서버의 새 운영 DB에 컨테이너 안의 mate_admin으로 실행한다. prod-roles.sql 다음에 실행한다.
-- 비밀번호는 여기서 정하지 않는다. 앱 계정은 copy-prod-secrets.py가 맞춘다.
\set ON_ERROR_STOP on
SELECT 'CREATE ROLE mate_prod_readonly LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'mate_prod_readonly') \gexec
ALTER ROLE mate_prod_readonly SET default_transaction_read_only = on;
ALTER ROLE mate_prod_readonly SET statement_timeout = '60s';
GRANT CONNECT ON DATABASE mate_prod TO mate_prod_readonly;
GRANT USAGE ON SCHEMA public TO mate_prod_readonly;
CREATE EXTENSION IF NOT EXISTS btree_gist;
