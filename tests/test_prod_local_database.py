"""서버 운영 DB를 준비하고 옮기는 스크립트의 안전장치를 확인한다."""

import importlib.util
import subprocess
from pathlib import Path

import pytest

DATABASE = Path(__file__).resolve().parents[1] / "ops/database"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), DATABASE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_copy_script_commits_only_after_a_complete_dump():
    """받다가 끊기면 COMMIT까지 가지 않고, 되돌릴 수 없는 번호표 변경은 그 안에 넣지 않는다."""
    module = load("copy-prod-secrets")
    script = module.copy_script("db.example", ["accounts"])
    assert script.index("BEGIN;") < script.index("pg_dump") < script.index("COMMIT;")
    # 항상 켜지는 트리거는 자료를 받기 전에 끄고 확정하기 전에 같은 상태로 되돌린다(2026-12-27 복사 실패).
    assert script.index("DISABLE TRIGGER") < script.index("pg_dump")
    assert script.index("pg_dump") < script.index("ENABLE ALWAYS TRIGGER") < script.index("COMMIT;")
    # 트리거와 검사 조건 함수는 관리자가 아니라 표 주인(앱 계정) 권한으로 돈다.
    assert script.index("SET LOCAL ROLE mate_prod_app") < script.index("DISABLE TRIGGER")
    assert "PGPASSWORD=" not in script
    assert "pg_sequences" not in script
    assert "pg_sequences" in module.sequence_script("db.example")


@pytest.mark.parametrize("names", [[], ["accounts; DROP TABLE accounts"], ['a"b']])
def test_copy_refuses_empty_or_unexpected_table_names(names):
    """목록이 비면 전체 DB를 받게 되고, 이상한 이름은 관리자 SQL이 될 수 있다."""
    with pytest.raises(RuntimeError):
        load("copy-prod-secrets").checked_tables(names)


def test_daily_backup_fails_when_no_repository_is_configured(tmp_path):
    """설정을 못 읽었는데 성공으로 끝나면 백업이 없는 것을 아무도 모른다."""
    script = (DATABASE / "backup-prod-local.sh").read_text()
    conf = tmp_path / "empty.conf"
    conf.write_text("[global]\n")
    for path in (conf, tmp_path / "missing.conf"):
        changed = script.replace("/etc/mate/prod/postgres/pgbackrest.conf", str(path))
        assert subprocess.run(["bash", "-c", changed], capture_output=True).returncode == 1


def test_readonly_grants_follow_the_given_tables():
    sql = load("share-prod-local-readonly").grant_sql("verifier", ["accounts"], "CHECK;")
    assert sql.index("GRANT SELECT") < sql.index("CHECK;") < sql.index("COMMIT;")
    assert sql.index("REVOKE ALL") < sql.index("GRANT SELECT ON public.accounts")
    assert sql.count("GRANT ") == 1


def test_readonly_precheck_keeps_every_condition_except_tls():
    verify = load("readonly-prod").VERIFY_SQL
    sql = load("share-prod-local-readonly").precheck_sql(verify)
    assert "IS NOT TRUE" in sql and "pg_stat_ssl" not in sql
    assert sql.count("has_table_privilege") == verify.count("has_table_privilege")


def test_copy_filter_drops_settings_but_keeps_table_rows():
    """번호표와 search_path 설정만 빼고, 표 자료 안의 같은 글자는 그대로 둔다(실제 셸로 실행)."""
    script = load("copy-prod-secrets").copy_script("db.example", ["accounts"])
    awk = script.split(" | ")[1].split(" && ")[0]
    dump = (
        "SELECT pg_catalog.set_config('search_path', '', false);\n"
        "COPY public.accounts (note) FROM stdin;\n"
        "SELECT pg_catalog.set_config('search_path'\n"
        "SELECT pg_catalog.setval('x', 1);\n"
        "\\.\n"
        "SELECT pg_catalog.setval('public.accounts_id_seq', 3, true);\n"
    )
    out = subprocess.run(
        ["bash", "-c", awk], input=dump, capture_output=True, text=True, check=True
    )
    assert out.stdout == (
        "COPY public.accounts (note) FROM stdin;\n"
        "SELECT pg_catalog.set_config('search_path'\n"
        "SELECT pg_catalog.setval('x', 1);\n"
        "\\.\n"
    )


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("ssh", 120), OSError("ssh")])
def test_readonly_login_is_blocked_on_any_ssh_failure(monkeypatch, error):
    """ssh 자체가 실행되지 않아도 계정을 막고, 막지 못하면 기존 연결 종료까지 직접 할 명령을 알려 준다."""
    module = load("share-prod-local-readonly")

    def ssh(command, text):
        raise error

    monkeypatch.setattr(module, "ssh", ssh)
    with pytest.raises(SystemExit, match="pg_terminate_backend"):
        module.confirm_login("login", "check")


def test_readonly_grant_explains_a_permission_mismatch(monkeypatch):
    """미리 검사에서 권한이 달라 취소되면 아무것도 바뀌지 않았다고 따로 알려 준다."""
    module = load("share-prod-local-readonly")
    failed = subprocess.CompletedProcess([], 3, "", "ERROR:  readonly check failed")
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: failed)
    with pytest.raises(SystemExit, match="아무것도 바꾸지 않았습니다"):
        module.ssh("psql", "sql")


@pytest.mark.parametrize("block_fails", [False, True])
def test_readonly_login_is_blocked_when_the_check_times_out(monkeypatch, block_fails):
    module = load("share-prod-local-readonly")
    calls = []

    def ssh(command, text):
        calls.append(text)
        if text == "check" or block_fails:
            raise subprocess.TimeoutExpired("ssh", 120)

    monkeypatch.setattr(module, "ssh", ssh)
    with pytest.raises(SystemExit, match="막지 못했습니다" if block_fails else "막았습니다"):
        module.confirm_login("login", "check")
    assert calls == ["check", module.BLOCK]


def test_schema_comparison_reparses_text_but_keeps_real_differences():
    """표기만 다른 식은 같다고 보고, 연산 순서가 다른 식이나 한쪽에만 있는 함수는 다르다고 본다."""
    module = load("compare-prod-schema")
    aws = {("check", "a.same"): "CHECK ((x))", ("check", "a.order"): "CHECK ((a OR b) AND c)"}
    local = {
        ("check", "a.same"): "CHECK (x)",
        ("check", "a.order"): "CHECK (a OR (b AND c))",
        ("fun", "extra()"): "CREATE FUNCTION",
    }

    def reparse(items):
        assert ("check", "a.same") in dict(items)
        return {("check", "a.same"): "CHECK (x)", ("check", "a.order"): "CHECK ((a OR b) AND c)"}

    assert module.differences(aws, local, reparse) == [("check", "a.order"), ("fun", "extra()")]


def test_schema_comparison_stops_when_nothing_was_read(monkeypatch):
    """조회가 끊겨 양쪽이 비면 같다고 하지 않고 멈춘다."""
    module = load("compare-prod-schema")
    empty = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: empty)
    with pytest.raises(SystemExit, match="비교하지 않았습니다"):
        module.query("command", "sql")


def test_index_on_another_table_is_a_difference():
    """조건 표기만 다른 색인은 같다고 보지만, 다른 표에 걸린 색인은 다르다고 본다."""
    module = load("compare-prod-schema")
    aws = {("idx", n): f"CREATE INDEX {n} ON public.a USING btree (id) WHERE ((x))" for n in "ij"}
    local = {
        ("idx", "i"): "CREATE INDEX i ON public.a USING btree (id) WHERE (x)",
        ("idx", "j"): "CREATE INDEX j ON public.b USING btree (id) WHERE (x)",
    }

    def reparse(items):
        return {
            key: f"CREATE INDEX {key[1]} ON pg_temp_3.t0 USING btree (id) WHERE (x)"
            for key, _ in items
        }

    assert module.differences(aws, local, reparse) == [("idx", "j")]


def test_reparse_builds_only_temporary_objects_and_rolls_back():
    module = load("compare-prod-schema")
    sql = module.reparse_sql(
        [
            (("check", "a.c1"), "CHECK ((x > 0))"),
            (("idx", "i"), "CREATE UNIQUE INDEX i ON public.a USING btree (id) WHERE (x > 0)"),
        ]
    )
    assert sql.startswith("BEGIN;") and sql.endswith("ROLLBACK;\n")
    assert "CREATE TEMP TABLE t0 (LIKE public.a);" in sql
    assert "ALTER TABLE t0 ADD CONSTRAINT c CHECK ((x > 0));" in sql
    assert "CREATE UNIQUE INDEX i ON t1 USING btree (id) WHERE (x > 0);" in sql
