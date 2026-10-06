"""Airflow 3.2.1 / FAB 3.6.1 전용. root 관리 도구가 검토한 코드만 전달한다."""

import json
import os
import sys
from contextlib import contextmanager
from importlib.metadata import version

USERNAME = "mate-backend-dispatch"
ROLE = "MateBackendDispatcher"
FIRST_NAME = "Mate"
LAST_NAME = "Backend Dispatcher"
EMAIL = "mate-backend-dispatch@localhost.invalid"
MANUAL_DAGS = ("mate-base-amount-manual", "nara_bid_notice_purchase_item_manual")
RANGE_DAG = "nara_bid_backfill_sync"
DAGS = (*MANUAL_DAGS, RANGE_DAG)
PERMISSIONS = frozenset(
    [("can_edit", "DAG:" + dag) for dag in DAGS]
    + [("can_create", "DAG Run:" + dag) for dag in DAGS]
    + [("can_read", "DAG:" + RANGE_DAG), ("can_read", "DAG Run:" + RANGE_DAG)]
)
AUTH_MANAGER = "airflow.providers.fab.auth_manager.fab_auth_manager.FabAuthManager"
# python -I ignores PYTHONPATH. Only immutable image paths may supply Mate's logging config.
sys.path.extend(["/opt/mate/components", "/opt/mate/config"])


@contextmanager
def security_manager():
    """FAB 자동 schema/role 동기화와 사용자 webserver_config 로드를 배제한다."""
    if (
        version("apache-airflow-core") != "3.2.1"
        or version("apache-airflow-providers-fab") != "3.6.1"
    ):
        raise RuntimeError("Unsupported runtime version.")
    # Only this short-lived management process; does not change the running API config.
    os.environ["AIRFLOW__FAB__UPDATE_FAB_PERMS"] = "False"
    from airflow import settings
    from airflow.configuration import conf
    from airflow.providers.fab.www.extensions.init_appbuilder import AirflowAppBuilder
    from flask import Flask

    if conf.get("core", "auth_manager") != AUTH_MANAGER:
        raise RuntimeError("FAB auth manager required.")
    app = Flask("mate_backend_auth")
    app.config.update(FAB_CREATE_DB=False, AUTH_TYPE=1, SECRET_KEY=os.urandom(32))
    with app.app_context():
        builder = AirflowAppBuilder(app, session=settings.Session, enable_plugins=False)
        try:
            yield builder.sm
        finally:
            settings.Session.remove()


def paused_snapshot(session):
    """실행 gate를 건드리지 않고 모든 DAG paused·idle·admission closed를 요구한다."""
    from sqlalchemy import text

    gates = session.execute(
        text("""
            SELECT tgenabled, tgtype, tgrelid::regclass::text,
                   n.nspname = 'mate_deployment' AND p.proname = 'reject_admission'
                   AND pg_get_userbyid(p.proowner) = 'mate_airflow_admin'
            FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE tgname='mate_deployment_admission'
    """)
    ).all()
    if (
        set(map(tuple, gates)) != {("A", 31, "dag_run", True), ("A", 31, "task_instance", True)}
        or len(gates) != 2
    ):
        raise RuntimeError("Closed admission required.")
    busy = session.scalar(
        text("""
        SELECT (SELECT count(*) FROM public.dag_run WHERE state IS NULL
          OR state NOT IN ('success','failed')) +
          (SELECT count(*) FROM public.task_instance WHERE state IS NULL
          OR state NOT IN ('success','failed','skipped','upstream_failed','removed'))
    """)
    )
    dags = tuple(session.execute(text("SELECT dag_id, is_paused FROM public.dag ORDER BY dag_id")))
    if (
        busy != 0
        or not set(DAGS) <= {row[0] for row in dags}
        or any(row[1] is not True for row in dags)
    ):
        raise RuntimeError("All DAGs must remain paused and idle.")
    return dags


def permission_pairs(role):
    return {(p.action.name, p.resource.name) for p in role.permissions}


def matching_user(user, password):
    """로그인 통계/비밀번호 변경 없이 저장된 해시와 정확한 단일 역할을 확인한다."""
    from werkzeug.security import check_password_hash

    return (
        user.username == USERNAME
        and user.first_name == FIRST_NAME
        and user.last_name == LAST_NAME
        and user.email == EMAIL
        and user.active is True
        and [r.name for r in user.roles] == [ROLE]
        and not getattr(user, "groups", ())
        and bool(user.password)
        and check_password_hash(user.password, password)
    )


def prepare(sm, password, *, apply):
    """기존 불일치를 변경하지 않는다. FAB API의 중간 commit 실패는 incomplete로 남긴다."""
    from sqlalchemy import func, select

    snapshot = paused_snapshot(sm.session)
    role = (
        sm.session.scalars(select(sm.role_model).where(sm.role_model.name == ROLE))
        .unique()
        .one_or_none()
    )
    # find_user swallows DB errors; direct ORM lookup must fail closed instead.
    user = (
        sm.session.scalars(
            select(sm.user_model).where(func.lower(sm.user_model.username) == USERNAME)
        )
        .unique()
        .one_or_none()
    )
    email_owner = (
        sm.session.scalars(select(sm.user_model).where(func.lower(sm.user_model.email) == EMAIL))
        .unique()
        .one_or_none()
    )
    if (
        (
            role is not None
            and (
                permission_pairs(role) != PERMISSIONS
                or any(member.username != USERNAME for member in role.user)
            )
        )
        or (email_owner is not None and email_owner is not user)
        or (user is not None and (role is None or not matching_user(user, password)))
    ):
        return "refused"
    if user is not None:
        return "verified"
    if not apply:
        return "missing"
    try:
        if role is None:
            permissions = [sm.create_permission(*pair) for pair in sorted(PERMISSIONS)]
            if any(permission is None for permission in permissions):
                raise RuntimeError("Permission preparation incomplete.")
            # FAB add_role upserts after a uniqueness race. Insert its ORM model instead:
            # a concurrent role name must fail, never acquire grants implicitly.
            role = sm.role_model(name=ROLE, permissions=permissions)
            sm.session.add(role)
            sm.session.commit()
        if permission_pairs(role) != PERMISSIONS:
            raise RuntimeError("Role preparation incomplete.")
        user = sm.add_user(USERNAME, FIRST_NAME, LAST_NAME, EMAIL, role=role, password=password)
        if not matching_user(user, password) or permission_pairs(role) != PERMISSIONS:
            raise RuntimeError("Account preparation incomplete.")
        if paused_snapshot(sm.session) != snapshot:
            raise RuntimeError("Runtime gate state changed.")
        return "created"
    except Exception:
        sm.session.rollback()
        return "incomplete"


def main():
    """라이브러리 로그/traceback을 fd 단계에서 숨기고 고정 상태 하나만 반환한다."""
    output = os.dup(1)
    with open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    status = "refused"
    try:
        if sys.argv[1:] not in (["--check"], ["--apply"]) or sys.stdin.isatty():
            raise RuntimeError("Unsupported invocation.")
        password = sys.stdin.buffer.read(1026)
        if not 32 <= len(password) <= 1024 or any(c < 32 or c > 126 for c in password):
            raise RuntimeError("Invalid password input.")
        with security_manager() as sm:
            status = "incomplete" if sys.argv[1:] == ["--apply"] else "refused"
            status = prepare(sm, password.decode("ascii"), apply=sys.argv[1:] == ["--apply"])
    except Exception:
        # No exception text, causes, SQL parameters, credentials or child output.
        pass
    with os.fdopen(output, "w") as stream:
        stream.write(json.dumps({"status": status}) + "\n")


if __name__ == "__main__":
    main()
