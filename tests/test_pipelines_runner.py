"""runner 설치의 최소 권한과 비밀/배포 비실행 계약을 검사한다."""

import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import prepare_pipelines_runner as runner


def test_only_fixed_root_command_is_granted():
    assert runner.sudoers_content().decode() == (
        "mate-pipelines-deploy ALL=(root:root) NOPASSWD:NOSETENV: /usr/local/sbin/mate-deploy-pipelines\n"
    )
    assert b"*" not in runner.sudoers_content()


def test_service_runs_as_private_account_and_does_not_stop_deployment_tree():
    text = (runner.SOURCE / f"systemd/{runner.SERVICE}").read_text()
    assert "User=mate-pipelines-deploy" in text and "Group=mate-pipelines-deploy" in text
    assert "KillMode=process" in text
    assert "ExecStart=/var/lib/mate-actions-pipelines/runner/runsvc.sh" in text
    assert "sudo " not in text and "docker " not in text


@pytest.mark.parametrize("problem", ["symlink", "writable", "owner", "hardlink"])
def test_unsafe_root_inputs_rejected(monkeypatch, problem):
    target = Path("/opt/mate/ops/deploy_pipelines.py")

    def metadata(path):
        mode = stat.S_IFREG | 0o644 if path == target else stat.S_IFDIR | 0o755
        info = SimpleNamespace(st_mode=mode, st_uid=0, st_nlink=1)
        if path == target:
            if problem == "symlink":
                info.st_mode = stat.S_IFLNK | 0o777
            if problem == "writable":
                info.st_mode |= 0o020
            if problem == "owner":
                info.st_uid = 1000
            if problem == "hardlink":
                info.st_nlink = 2
        return info

    monkeypatch.setattr(runner, "metadata", metadata)
    with pytest.raises(RuntimeError):
        runner.safe_path(target)


def test_preparation_commands_sanitize_environment_and_error(monkeypatch):
    def execute(args, **kwargs):
        assert kwargs["env"] == runner.ENV
        assert kwargs["timeout"] == 30
        return subprocess.CompletedProcess(args, 1, "secret", "secret")

    monkeypatch.setattr(runner.subprocess, "run", execute)
    with pytest.raises(RuntimeError) as error:
        runner.command("/usr/sbin/visudo", "--check")
    assert "secret" not in str(error.value)


def test_publish_never_overwrites_existing_file(tmp_path):
    target = tmp_path / "existing"
    target.write_text("original")
    with pytest.raises(RuntimeError):
        runner.publish(target, b"changed", 0o600)
    assert target.read_text() == "original"


def test_publish_creates_private_regular_file(tmp_path):
    target = tmp_path / "new"
    runner.publish(target, b"reviewed", 0o600)
    assert target.read_bytes() == b"reviewed"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.stat().st_nlink == 1


@pytest.mark.parametrize(
    "entry",
    [
        "(ALL) NOPASSWD: ALL",
        "(root : root) NOPASSWD: /usr/bin/bash",
        "(root : root) NOPASSWD: SETENV: /usr/local/sbin/mate-deploy-pipelines",
        "(root : root) NOPASSWD: NOSETENV: /usr/local/sbin/mate-deploy-pipelines\n /usr/bin/bash",
    ],
)
def test_broader_effective_sudo_is_rejected(monkeypatch, entry):
    text = "User mate-pipelines-deploy may run the following commands on fixture:\n    " + entry
    monkeypatch.setattr(
        runner.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, text, "")
    )
    with pytest.raises(RuntimeError):
        runner.validate_effective_sudo(granted=True)


@pytest.mark.parametrize("tags", ["NOPASSWD: NOSETENV:", "NOSETENV: NOPASSWD:"])
def test_exact_effective_sudo_is_accepted(monkeypatch, tags):
    text = (
        "User mate-pipelines-deploy may run the following commands on fixture:\n"
        f"    (root : root) {tags} /usr/local/sbin/mate-deploy-pipelines\n"
    )
    monkeypatch.setattr(
        runner.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, text, "")
    )
    runner.validate_effective_sudo(granted=True)


@pytest.mark.parametrize("returncode", [0, 1])
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize(
    "text",
    [
        "User mate-pipelines-deploy is not allowed to run sudo on mate-service.\n",
        "User mate-pipelines-deploy may not run sudo on fixture.example.\n",
    ],
)
def test_ungranted_account_must_have_no_sudo_rights(monkeypatch, returncode, stream, text):
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a, returncode, text if stream == "stdout" else "", text if stream == "stderr" else ""
        ),
    )
    runner.validate_effective_sudo(granted=False)
    with pytest.raises(RuntimeError):
        runner.validate_effective_sudo(granted=True)


@pytest.mark.parametrize("returncode", [0, 1, 2, 127, -9])
@pytest.mark.parametrize(
    "stdout,stderr",
    [
        ("", ""),
        ("", "sudo: authentication is required"),
        ("User other-runner is not allowed to run sudo on mate-service.", ""),
        ("User mate-pipelines-deploy is not allowed to run sudo on", ""),
        (
            "User mate-pipelines-deploy is not allowed to run sudo on mate-service.",
            "error",
        ),
        ("User mate-pipelines-deploy is not allowed to run sudo on ", "mate-service."),
        (
            "User mate-pipelines-deploy is not allowed to run sudo on mate-service.\n",
            "sudo: policy plugin failed",
        ),
        (
            "User mate-pipelines-deploy is not allowed to run sudo on mate-service.\n"
            "User mate-pipelines-deploy may run the following commands on mate-service:\n"
            "    (ALL) NOPASSWD: ALL\n",
            "",
        ),
        ("User mate-pipelines-deploy may run the following commands on mate-service:\n", ""),
    ],
)
def test_ungranted_sudo_unknown_or_mixed_output_is_rejected(
    monkeypatch, returncode, stdout, stderr
):
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, returncode, stdout, stderr),
    )
    with pytest.raises(RuntimeError):
        runner.validate_effective_sudo(granted=False)


@pytest.mark.parametrize("returncode", [2, 127, -9])
def test_ungranted_sudo_unexpected_exit_is_rejected_even_with_denial(monkeypatch, returncode):
    text = "User mate-pipelines-deploy is not allowed to run sudo on mate-service."
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, returncode, text, ""),
    )
    with pytest.raises(RuntimeError):
        runner.validate_effective_sudo(granted=False)


@pytest.mark.parametrize(
    "extra",
    [
        "DropInPaths=/etc/systemd/system/mate-pipelines-runner.service.d/root.conf",
        "FragmentPath=/tmp/foreign.service",
        "ActiveState=activating",
        "LoadState=masked",
    ],
)
def test_foreign_or_overridden_runner_service_is_rejected(monkeypatch, extra):
    values = {
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "FragmentPath": str(runner.UNIT),
        "DropInPaths": "",
    }
    name, value = extra.split("=", 1)
    values[name] = value
    monkeypatch.setattr(
        runner, "command", lambda *a: "\n".join(k + "=" + v for k, v in values.items())
    )
    with pytest.raises(RuntimeError):
        runner.service_active()


def test_exact_inactive_runner_service_is_accepted(monkeypatch):
    monkeypatch.setattr(
        runner,
        "command",
        lambda *a: (
            f"LoadState=loaded\nActiveState=inactive\nFragmentPath={runner.UNIT}\nDropInPaths=\n"
        ),
    )
    assert runner.service_active() is False
