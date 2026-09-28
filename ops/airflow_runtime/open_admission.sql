-- Only the deployment engine restores a previously OPEN gate after all health checks.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '10s';
LOCK TABLE public.dag_run, public.task_instance IN ACCESS EXCLUSIVE MODE;
DROP TRIGGER mate_deployment_admission ON public.dag_run;
DROP TRIGGER mate_deployment_admission ON public.task_instance;
COMMIT;
