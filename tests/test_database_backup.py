"""운영 DB 백업 버킷은 비공개이고, 백업 계정은 지난 버전을 지울 수 없다."""

import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pulumi
import pytest

from mate_infra.components.database_backup import DatabaseBackup
from mate_infra.context import DeploymentContext

DATABASE = Path(__file__).resolve().parents[1] / "ops/database"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), DATABASE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pulumi.runtime.test
def deploy():
    context = DeploymentContext(stack="prod", region="ap-northeast-2")
    return DatabaseBackup("unit-backup", context=context).bucket_name


def test_backup_bucket_is_private_and_keeps_deleted_versions(pulumi_mocks):
    deploy()
    resources = {r.name: r.inputs for r in pulumi_mocks.resources}
    block = resources["unit-backup-public-access-block"]
    assert block["blockPublicAcls"] and block["ignorePublicAcls"]
    assert block["blockPublicPolicy"] and block["restrictPublicBuckets"]
    assert resources["unit-backup-bucket"]["forceDestroy"] is False
    assert resources["unit-backup-versioning"]["versioningConfiguration"]["status"] == "Enabled"
    rule = resources["unit-backup-lifecycle"]["rules"][0]
    assert rule["noncurrentVersionExpiration"]["noncurrentDays"] == 14
    actions = set()
    for statement in json.loads(resources["unit-backup-user-policy"]["policy"])["Statement"]:
        assert statement["Resource"] != "*"
        action = statement["Action"]
        actions.update([action] if isinstance(action, str) else action)
    assert actions == {"s3:ListBucket", "s3:GetObject", "s3:PutObject", "s3:DeleteObject"}


def test_copy_script_commits_only_after_a_complete_dump():
    """받다가 끊기면 COMMIT까지 가지 않고, 되돌릴 수 없는 번호표 변경은 그 안에 넣지 않는다."""
    module = load("copy-prod-secrets")
    script = module.copy_script("db.example", ["accounts"])
    assert script.index("BEGIN;") < script.index("pg_dump") < script.index("COMMIT;")
    assert "PGPASSWORD=" not in script
    assert "pg_sequences" not in script
    assert "pg_sequences" in module.sequence_script("db.example")


@pytest.mark.parametrize("names", [[], ["accounts; DROP TABLE accounts"], ['a"b']])
def test_copy_refuses_empty_or_unexpected_table_names(names):
    """목록이 비면 전체 DB를 받게 되고, 이상한 이름은 관리자 SQL이 될 수 있다."""
    with pytest.raises(RuntimeError):
        load("copy-prod-secrets").checked_tables(names)


def connect_with_failures(monkeypatch, failing):
    """failing에 든 글자가 있는 서버 명령만 실패시키며 S3 연결을 실행하고, 호출 순서를 돌려준다."""
    module = load("connect-prod-backup")
    calls = []

    def aws(profile, *command):
        calls.append(command[1])
        return {
            "get-caller-identity": {"Account": "777171525176"},
            "list-buckets": {"Buckets": [{"Name": "mate-prod-database-backup-bucket-1"}]},
            "list-users": {"Users": [{"UserName": "mate-prod-database-backup-user-1"}]},
            "create-access-key": {"AccessKey": {"AccessKeyId": "id", "SecretAccessKey": "secret"}},
        }[command[1]]

    def remote(script, text="", timeout=600):
        calls.append(script)
        if any(word in script for word in failing):
            raise RuntimeError("서버 실패")
        if "info" in script:
            return json.dumps([{"backup": [{"type": "full", "error": False}]}])
        return "[global]\nrepo1-cipher-pass=x\n\n[mate]\n" if script.startswith("cat /") else ""

    def run(command, **kwargs):
        calls.append(command[4])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module.readonly.bootstrap, "aws", aws)
    monkeypatch.setattr(module.readonly, "_put_parameter_file", lambda *a: None)
    monkeypatch.setattr(module, "remote", remote)
    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr("sys.argv", ["connect", "--apply"])
    return module, calls


def test_s3_connection_ends_with_a_full_backup_in_s3(monkeypatch):
    module, calls = connect_with_failures(monkeypatch, [])
    module.main()
    assert any("--repo=2 --type=full backup" in call for call in calls)
    assert "delete-access-key" not in calls


def test_s3_failure_deletes_key_even_when_config_cannot_be_restored(monkeypatch):
    module, calls = connect_with_failures(monkeypatch, ["cat >"])
    with pytest.raises(RuntimeError, match="접근 키 삭제: 완료.*되돌리기: 실패"):
        module.main()
    assert "delete-access-key" in calls


def test_failed_first_backup_can_be_retried_without_reconnecting(monkeypatch):
    """연결 뒤 백업만 실패하면 키를 새로 만들지 않고 백업부터 다시 한다."""
    module, calls = connect_with_failures(monkeypatch, ["backup"])
    with pytest.raises(RuntimeError, match="다시 실행"):
        module.main()
    assert "delete-access-key" not in calls

    module, calls = connect_with_failures(monkeypatch, [])
    original = module.remote
    connected = "[global]\nrepo2-type=s3\n\n[mate]\n"
    monkeypatch.setattr(
        module,
        "remote",
        lambda s, *a, **k: (
            original(s, *a, **k) and connected if s.startswith("cat /") else original(s, *a, **k)
        ),
    )
    module.main()
    assert "create-access-key" not in calls


def test_config_is_restored_even_when_key_deletion_times_out(monkeypatch):
    module, calls = connect_with_failures(monkeypatch, ["stanza-create"])

    def timeout(*args, **kwargs):
        raise module.subprocess.TimeoutExpired("aws", 45)

    monkeypatch.setattr(module.subprocess, "run", timeout)
    with pytest.raises(RuntimeError, match="접근 키 삭제: 실패.*되돌리기: 완료"):
        module.main()


def test_daily_backup_fails_when_no_repository_is_configured(tmp_path):
    """설정을 못 읽었는데 성공으로 끝나면 백업이 없는 것을 아무도 모른다."""
    script = (DATABASE / "backup-prod-local.sh").read_text()
    conf = tmp_path / "empty.conf"
    conf.write_text("[global]\n")
    for path in (conf, tmp_path / "missing.conf"):
        changed = script.replace("/etc/mate/prod/postgres/pgbackrest.conf", str(path))
        assert subprocess.run(["bash", "-c", changed], capture_output=True).returncode == 1


def test_readonly_grants_follow_the_given_tables():
    sql = load("share-prod-local-readonly").grant_sql("verifier", ["accounts"])
    assert sql.index("REVOKE ALL") < sql.index("GRANT SELECT ON public.accounts")
    assert sql.count("GRANT ") == 1


def test_s3_settings_encrypt_backups():
    settings = load("connect-prod-backup").repo_settings("bucket", "key", "secret", "cipher")
    assert "repo2-cipher-type=aes-256-cbc\nrepo2-cipher-pass=cipher\n" in settings
    assert "repo2-s3-bucket=bucket\n" in settings
