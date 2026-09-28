-- A table lock closes the gap between the idle observation and trigger installation.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '10s';
LOCK TABLE public.dag_run, public.task_instance IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM public.dag_run WHERE state IS NULL OR state NOT IN ('success', 'failed'))
     OR EXISTS (SELECT 1 FROM public.task_instance WHERE state IS NULL OR state NOT IN
       ('success', 'failed', 'skipped', 'upstream_failed', 'removed')) THEN
    RAISE EXCEPTION 'Deployment deferred: metadata is not idle';
  END IF;
END $$;
CREATE SCHEMA IF NOT EXISTS mate_deployment AUTHORIZATION mate_airflow_admin;
REVOKE ALL ON SCHEMA mate_deployment FROM PUBLIC;
CREATE OR REPLACE FUNCTION mate_deployment.reject_admission() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  RAISE EXCEPTION 'Airflow deployment admission is closed' USING ERRCODE = '55000';
END $$;
DROP TRIGGER IF EXISTS mate_deployment_admission ON public.dag_run;
CREATE TRIGGER mate_deployment_admission BEFORE INSERT OR UPDATE OR DELETE ON public.dag_run
FOR EACH ROW EXECUTE FUNCTION mate_deployment.reject_admission();
ALTER TABLE public.dag_run ENABLE ALWAYS TRIGGER mate_deployment_admission;
DROP TRIGGER IF EXISTS mate_deployment_admission ON public.task_instance;
CREATE TRIGGER mate_deployment_admission BEFORE INSERT OR UPDATE OR DELETE ON public.task_instance
FOR EACH ROW EXECUTE FUNCTION mate_deployment.reject_admission();
ALTER TABLE public.task_instance ENABLE ALWAYS TRIGGER mate_deployment_admission;
COMMIT;
