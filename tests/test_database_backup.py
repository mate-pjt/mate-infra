"""운영 DB 백업 버킷은 비공개이고, 백업 계정은 지난 버전을 지울 수 없다."""

import importlib.util
import json
from pathlib import Path

import pulumi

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
    """받다가 끊기면 COMMIT까지 가지 않아 서버 DB가 그대로 남아야 한다."""
    script = load("copy-prod-secrets").copy_script("db.example", ["accounts"])
    assert script.index("BEGIN;") < script.index("pg_dump") < script.index("COMMIT;")
    assert script.count(" && ") >= 3
    assert "PGPASSWORD=" not in script


def test_s3_settings_encrypt_backups():
    settings = load("connect-prod-backup").repo_settings("bucket", "key", "secret", "cipher")
    assert "repo2-cipher-type=aes-256-cbc\nrepo2-cipher-pass=cipher\n" in settings
    assert "repo2-s3-bucket=bucket\n" in settings
