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


def connect_with_failures(
    monkeypatch,
    failing,
    connected=False,
    running=False,
    existing_key=False,
    error="InvalidAccessKeyId",
):
    """failing에 든 글자가 있는 서버 명령만 실패시키며 S3 연결을 실행하고, 호출 순서를 돌려준다."""
    module = load("connect-prod-backup")
    calls = []

    def aws(profile, *command):
        calls.append(command[1])
        return {
            "get-caller-identity": {"Account": "777171525176"},
            "list-buckets": {"Buckets": [{"Name": "mate-prod-database-backup-bucket-1"}]},
            "list-access-keys": {
                "AccessKeyMetadata": [{"AccessKeyId": "orphan"}] if existing_key else []
            },
            "list-users": {"Users": [{"UserName": "mate-prod-database-backup-user-1"}]},
            "create-access-key": {"AccessKey": {"AccessKeyId": "id", "SecretAccessKey": "secret"}},
        }[command[1]]

    def remote(script, text="", timeout=600):
        calls.append(script)
        if any(word in script for word in failing):
            raise RuntimeError("서버 실패")
        if script.endswith("--output=json info") and "--repo=2" not in script:
            return json.dumps([{"status": {"lock": {"backup": {"held": running}}}}])
        if "info" in script:
            return json.dumps([{"backup": [{"type": "full", "error": False}]}])
        repo2 = "repo2-type=s3\n" if connected else ""
        return (
            f"[global]\nrepo1-cipher-pass=x\n{repo2}\n[mate]\n"
            if script.endswith("pgbackrest.conf")
            else ""
        )

    def run_remote(script, text="", timeout=600):
        try:
            return SimpleNamespace(returncode=0, stdout=module.remote(script, text), stderr="")
        except RuntimeError:
            return SimpleNamespace(returncode=1, stdout="", stderr=error)

    def run(command, **kwargs):
        calls.append(f"{command[4]} {command[-1]}")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module.readonly.bootstrap, "aws", aws)
    monkeypatch.setattr(module.readonly, "put_parameter", lambda *a: calls.append("ssm " + a[1]))
    monkeypatch.setattr(module.readonly, "hold_single_run_lock", lambda: None)
    monkeypatch.setattr(module.readonly, "remove_leftover_requests", lambda: None)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(module, "remote", remote)
    monkeypatch.setattr(module, "run_remote", run_remote)
    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr("sys.argv", ["connect", "--apply"])
    return module, calls


def test_s3_connection_ends_with_a_full_backup_in_s3(monkeypatch):
    module, calls = connect_with_failures(monkeypatch, [])
    module.main()
    assert any("--repo=2 --type=full backup" in call for call in calls)
    assert "delete-access-key id" not in calls


def test_s3_failure_deletes_key_even_when_config_cannot_be_restored(monkeypatch):
    module, calls = connect_with_failures(monkeypatch, ["sha256sum"])
    with pytest.raises(RuntimeError, match="접근 키 삭제: 완료.*되돌리기: 실패"):
        module.main()
    assert "delete-access-key id" in calls


def test_failed_first_backup_can_be_retried_without_reconnecting(monkeypatch):
    """연결 뒤 백업만 실패하면 키를 새로 만들지 않고 백업부터 다시 한다."""
    module, calls = connect_with_failures(monkeypatch, ["backup"])
    with pytest.raises(RuntimeError, match="다시 실행"):
        module.main()
    assert "delete-access-key id" not in calls


def test_rollback_leaves_a_config_another_run_connected(monkeypatch):
    """다른 실행이 먼저 연결해 되돌리기를 건너뛰면, 그 설정을 지우라고 안내하지 않는다."""
    module, calls = connect_with_failures(monkeypatch, [])
    changed = SimpleNamespace(returncode=42, stdout="", stderr="")
    original, writes = module.run_remote, []

    def run_remote(script, *args, **kwargs):
        if "sha256sum" in script:
            writes.append(script)
            return changed
        return original(script, *args, **kwargs)

    monkeypatch.setattr(module, "run_remote", run_remote)
    with pytest.raises(RuntimeError, match="되돌리기: 하지 않음") as error:
        module.main()
    assert "repo2 줄을 지우세요" not in str(error.value)
    assert "delete-access-key id" in calls
    # 처음 쓰기가 거부됐으면 되돌리기 쓰기를 다시 시도하지 않는다.
    assert len(writes) == 1


def test_config_is_restored_even_when_key_deletion_times_out(monkeypatch):
    module, calls = connect_with_failures(monkeypatch, ["stanza-create"])

    def timeout(command, **kwargs):
        if command[-1] == "id":
            raise module.subprocess.TimeoutExpired("aws", 45)

    monkeypatch.setattr(module.subprocess, "run", timeout)
    with pytest.raises(RuntimeError, match="접근 키 삭제: 실패.*되돌리기: 완료"):
        module.main()


def test_s3_settings_encrypt_backups():
    settings = load("connect-prod-backup").repo_settings("bucket", "key", "secret", "cipher")
    assert "repo2-cipher-type=aes-256-cbc\nrepo2-cipher-pass=cipher\n" in settings
    assert "repo2-s3-bucket=bucket\n" in settings


def test_interrupted_connection_finishes_the_check_before_backup(monkeypatch):
    """설정만 쓰고 끊겼으면, 다시 실행할 때 저장소 준비와 확인을 마친 뒤 백업한다."""
    module, calls = connect_with_failures(monkeypatch, [], connected=True)
    module.main()
    assert "create-access-key" not in calls
    assert "ssm x" in calls
    order = [
        next(i for i, c in enumerate(calls) if word in c)
        for word in ("stanza-create", "full backup")
    ]
    assert order == sorted(order)


def test_existing_key_is_never_deleted(monkeypatch):
    """이미 있는 키는 다른 Mac이나 다른 곳에서 쓰는 중일 수 있어 지우지 않고 멈춘다."""
    module, calls = connect_with_failures(monkeypatch, [], existing_key=True)
    with pytest.raises(RuntimeError, match="접근 키가 이미 있습니다"):
        module.main()
    assert not any(c.startswith("delete-access-key") or c == "create-access-key" for c in calls)


@pytest.mark.parametrize("connected", [False, True])
def test_failed_connection_keeps_the_saved_passphrase(monkeypatch, connected):
    """서버 암호로 S3를 열지 못하면 SSM의 암호를 바꾸지 않는다. 재실행은 오래 기다리지 않는다."""
    module, calls = connect_with_failures(monkeypatch, ["stanza-create"], connected=connected)
    with pytest.raises(RuntimeError):
        module.main()
    assert not any(call.startswith("ssm") for call in calls)
    assert sum("stanza-create" in call for call in calls) == (1 if connected else 12)


def test_wrong_settings_are_not_retried_like_a_new_key(monkeypatch):
    """새 키가 퍼지지 않은 오류가 아니면 기다리지 않고 바로 되돌린다."""
    module, calls = connect_with_failures(monkeypatch, ["stanza-create"], error="cipher mismatch")
    with pytest.raises(RuntimeError, match="접근 키 삭제: 완료"):
        module.main()
    assert sum("stanza-create" in call for call in calls) == 1
    # pgBackRest는 오류를 표준 출력에 쓰므로 버리지 않아야 오류 종류를 알 수 있다.
    assert not any("stanza-create" in call and "/dev/null" in call for call in calls)


def test_running_backup_is_reported_before_anything_changes(monkeypatch):
    module, calls = connect_with_failures(monkeypatch, [], connected=True, running=True)
    with pytest.raises(RuntimeError, match="아직 돌고 있습니다"):
        module.main()
    assert not any("stanza-create" in call or call.startswith("ssm") for call in calls)


def test_new_key_gets_time_to_become_usable(monkeypatch):
    """새 키가 처음 두 번 거절돼도 되돌리지 않고 연결한다."""
    module, calls = connect_with_failures(monkeypatch, [])
    original, rejected = module.remote, []

    def remote(script, *args, **kwargs):
        if "stanza-create" in script and len(rejected) < 2:
            rejected.append(script)
            raise RuntimeError("거절")
        return original(script, *args, **kwargs)

    monkeypatch.setattr(module, "remote", remote)
    module.main()
    assert "delete-access-key id" not in calls


def test_partial_transfer_keeps_the_existing_config(monkeypatch, tmp_path):
    """실제 셸로 돌려, 일부만 도착하거나 다른 실행이 먼저 바꿨으면 설정을 덮지 않는지 본다."""
    module = load("connect-prod-backup")
    conf = tmp_path / "pgbackrest.conf"
    previous = tmp_path / "pgbackrest.conf.previous"
    conf.write_text("original")
    scripts = []
    monkeypatch.setattr(module, "remote", lambda script, text="": scripts.append(script))
    monkeypatch.setattr(
        module,
        "run_remote",
        lambda script, text="": scripts.append(script) or SimpleNamespace(returncode=0),
    )
    module.write_conf("complete new text", "original")
    module.read_conf()
    write, read = (
        [
            "bash",
            "-c",
            "set -euo pipefail; " + script.replace("/etc/mate/prod/postgres", str(tmp_path)),
        ]
        for script in scripts
    )

    def files():
        return sorted(path.name for path in tmp_path.iterdir() if path.name != ".connect.lock")

    def run(text):
        return subprocess.run(write, input=text, capture_output=True).returncode

    assert run(b"complete") != 0 and conf.read_text() == "original"
    assert run(b"complete new text") == 0 and conf.read_text() == "complete new text"
    assert files() == [conf.name]
    # 다른 실행이 먼저 연결했으면 그 설정을 덮지 않는다.
    conf.write_text("other run")
    assert run(b"complete new text") == 42 and conf.read_text() == "other run"
    # 설정 파일을 읽지 못하면 다른 실행 탓으로 보지 않는다(종료 코드 42가 아님).
    conf.unlink()
    assert run(b"complete new text") not in (0, 42)
    # 덮어쓰는 도중 서버가 꺼진 상태: 설정은 반쯤 쓰였고 원본 사본만 남아 있다.
    conf.write_text("half")
    previous.write_text("original")
    assert run(b"complete") != 0 and previous.read_text() == "original"
    # 사본이 남은 채로 다시 쓰면, 사본으로 먼저 되살려야만 읽은 내용과 같아져 쓸 수 있다.
    assert run(b"complete new text") == 0
    assert conf.read_text() == "complete new text" and files() == [conf.name]
    conf.write_text("half")
    previous.write_text("original")
    result = subprocess.run(read, capture_output=True, text=True)
    assert result.stdout == conf.read_text() == "original"
    assert files() == [conf.name]
