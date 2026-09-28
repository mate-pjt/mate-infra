"""전용 AI runner 준비는 root 권한·기존 계정·설치 실패를 보수적으로 처리한다."""

import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import prepare_ai_runner as runner


def user(**updates):
    data = {
        "pw_name": runner.USER,
        "pw_uid": 901,
        "pw_gid": 902,
        "pw_dir": str(runner.HOME),
        "pw_shell": "/usr/sbin/nologin",
    }
    return SimpleNamespace(**(data | updates))


def group(**updates):
    return SimpleNamespace(**({"gr_name": runner.USER, "gr_gid": 902, "gr_mem": []} | updates))


def info(*, mode=0o600, directory=False, owner=0, gid=0, links=1):
    return SimpleNamespace(
        st_mode=(stat.S_IFDIR if directory else stat.S_IFREG) | mode,
        st_uid=owner,
        st_gid=gid,
        st_nlink=links,
    )


def test_policy_only_allows_isolated_root_digest_entrypoint():
    text = runner.sudoers_content().decode()
    assert text.splitlines()[1:] == [
        "mate-runner-ai ALL=(root:root) NOPASSWD:NOSETENV: /usr/local/sbin/mate-deploy-ai"
    ]
    assert "*" not in text and "SETENV:" not in text.replace("NOSETENV:", "")
    assert Path("ops/deploy_ai.py").read_bytes().startswith(b"#!/usr/bin/python3 -I\n")


@pytest.mark.parametrize("problem", ["symlink", "parent_write", "owner", "hardlink", "missing"])
def test_root_source_and_installed_paths_refuse_unsafe_metadata(monkeypatch, problem):
    def metadata(path):
        leaf = path == Path("/var/lib/snapshot/deploy_ai.py")
        result = info(directory=not leaf, mode=0o755)
        if problem == "missing" and leaf:
            return None
        if problem == "symlink" and leaf:
            result.st_mode = stat.S_IFLNK | 0o777
        if problem == "parent_write" and str(path) == "/var/lib/snapshot":
            result.st_mode |= 0o020
        if problem == "owner" and leaf:
            result.st_uid = 901
        if problem == "hardlink" and leaf:
            result.st_nlink = 2
        return result

    monkeypatch.setattr(runner, "metadata", metadata)
    with pytest.raises(RuntimeError):
        runner.trusted(Path("/var/lib/snapshot/deploy_ai.py"))


def test_installation_is_self_contained_and_uses_only_verified_snapshot(monkeypatch):
    inspected = []
    monkeypatch.setattr(runner, "trusted", lambda path: inspected.append(path))
    files = runner.installation_files()
    assert [path for path, _, _ in files] == [
        runner.DEPLOY,
        runner.OPS / "compose/ai.yaml",
        runner.UNIT,
        runner.POLICY,
    ]
    assert files[0][1] == Path("ops/deploy_ai.py").read_bytes()
    assert b"deploy.py" not in files[0][1] and b"prepare_prod_runner" not in files[0][1]
    assert len(inspected) == 3
    assert files[-1][2] == 0o440


@pytest.fixture
def private_account(monkeypatch):
    data = {"users": [user()], "groups": [group()], "gids": [902], "locked": "L"}
    monkeypatch.setattr(runner.pwd, "getpwall", lambda: data["users"])
    monkeypatch.setattr(runner.grp, "getgrall", lambda: data["groups"])
    monkeypatch.setattr(runner.os, "getgrouplist", lambda *args: data["gids"])
    monkeypatch.setattr(
        runner, "command", lambda *args: f"{runner.USER} {data['locked']} 09/28/2026"
    )
    return data


def test_private_locked_account_is_reused(private_account):
    assert runner.account().pw_uid == 901


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d["users"].clear(),
        lambda d: d["groups"].clear(),
        lambda d: d["users"].append(user(pw_name="other")),
        lambda d: d["groups"].append(group(gr_name="docker", gr_gid=999, gr_mem=[runner.USER])),
        lambda d: d["gids"].append(999),
        lambda d: d.update(locked="P"),
        lambda d: d.update(users=[user(pw_shell="/bin/bash")]),
        lambda d: d.update(users=[user(pw_dir="/root")]),
        lambda d: d.update(users=[user(pw_uid=0)]),
        lambda d: d.update(users=[user(pw_uid=50000)]),
        lambda d: d.update(users=[user(pw_gid=50000)], groups=[group(gr_gid=50000)]),
        lambda d: d.update(groups=[group(gr_mem=["other"])]),
    ],
)
def test_unsafe_account_not_repaired(private_account, mutation):
    mutation(private_account)
    with pytest.raises(RuntimeError):
        runner.account()


def test_command_environment_is_fixed_and_sensitive_output_is_hidden(monkeypatch):
    calls = []

    def execute(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 1, "synthetic-secret", "synthetic-secret")

    monkeypatch.setattr(runner.subprocess, "run", execute)
    with pytest.raises(RuntimeError) as error:
        runner.command("/usr/sbin/visudo", "--check")
    assert "synthetic" not in str(error.value)
    assert calls[0][1]["env"] == runner.ENVIRONMENT


@pytest.fixture
def preparation(monkeypatch):
    state = {
        "exists": False,
        "user": None,
        "active": False,
        "sudo": "sudo-rs 0.2.13",
        "events": [],
        "failure": None,
    }
    monkeypatch.setattr(runner.sys, "platform", "linux")
    monkeypatch.setattr(runner.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        runner,
        "trusted",
        lambda path, **kwargs: state["exists"] if kwargs.get("optional") else True,
    )
    monkeypatch.setattr(runner, "managed", lambda *args: state["exists"])
    monkeypatch.setattr(runner, "account", lambda: state["user"])
    monkeypatch.setattr(runner, "runner_home", lambda _: state["exists"])
    monkeypatch.setattr(
        runner,
        "installation_files",
        lambda: [
            (runner.DEPLOY, b"script", 0o755),
            (runner.OPS / "compose/ai.yaml", b"compose", 0o644),
            (runner.UNIT, b"unit", 0o644),
            (runner.POLICY, b"policy", 0o440),
        ],
    )

    def execute(*args, **kwargs):
        state["events"].append(args)
        if state["failure"] == args[0]:
            raise RuntimeError("command failure")
        if args[:2] == ("/usr/bin/sudo", "--version"):
            return state["sudo"]
        if args[0] == "/usr/bin/systemctl":
            return (
                f"LoadState={'loaded' if state['exists'] else 'not-found'}\n"
                f"ActiveState={'active' if state['active'] else 'inactive'}\n"
                f"FragmentPath={runner.UNIT if state['exists'] else ''}\nDropInPaths=\n"
            )
        if args[0] == "/usr/sbin/useradd":
            state["user"] = user()
        return ""

    monkeypatch.setattr(runner, "command", execute)
    monkeypatch.setattr(Path, "exists", lambda _: state["exists"])
    monkeypatch.setattr(
        Path, "lstat", lambda p: info(mode=0o600 if p.name == "deployment.json" else 0o700)
    )
    monkeypatch.setattr(
        Path, "mkdir", lambda path, **kwargs: state["events"].append(("mkdir", path, kwargs))
    )
    monkeypatch.setattr(runner.os, "chown", lambda *args: state["events"].append(("chown", *args)))

    def publish(path, data, mode):
        state["events"].append(("publish", path, mode))
        if state["failure"] == path:
            raise OSError("disk full")

    monkeypatch.setattr(runner, "publish", publish)
    return state


def test_default_preparation_is_read_only(preparation):
    runner.prepare()
    assert all(
        event[0] in {"/usr/bin/sudo", "/usr/bin/systemctl", "/usr/sbin/visudo"}
        for event in preparation["events"]
    )


def test_apply_installs_privilege_last_and_never_registers_or_starts(preparation):
    runner.prepare(apply=True)
    events = preparation["events"]
    assert events[-1] == ("publish", runner.POLICY, 0o440)
    user_index = next(i for i, event in enumerate(events) if event[0] == "/usr/sbin/useradd")
    assert any(
        event[:3] == ("/usr/sbin/visudo", "--check", "--file=-") for event in events[:user_index]
    )
    assert all(
        not any(word in str(event) for word in ("curl", "registration-token", "docker.sock"))
        for event in events
    )
    assert not any(
        event[:2] in [("/usr/bin/systemctl", "start"), ("/usr/bin/systemctl", "restart")]
        for event in events
    )


@pytest.mark.parametrize("point", ["/usr/sbin/visudo", runner.DEPLOY, runner.UNIT])
def test_partial_failure_does_not_grant_sudo(preparation, point):
    preparation["failure"] = point
    with pytest.raises((RuntimeError, OSError)):
        runner.prepare(apply=True)
    assert ("publish", runner.POLICY, 0o440) not in preparation["events"]


def test_idempotent_apply_preserves_active_registered_runner(preparation):
    preparation.update(exists=True, active=True, user=user())
    runner.prepare(apply=True)
    assert all(
        event[0] in {"/usr/bin/sudo", "/usr/bin/systemctl", "/usr/sbin/visudo"}
        for event in preparation["events"]
    )


def test_existing_files_without_account_are_not_adopted(preparation):
    preparation["exists"] = True
    with pytest.raises(RuntimeError):
        runner.prepare(apply=True)
    assert not any(event[0] == "publish" for event in preparation["events"])


@pytest.mark.parametrize("version", ["sudo-rs 0.2.14", "unknown", ""])
def test_unknown_sudo_prevents_writes(preparation, version):
    preparation["sudo"] = version
    with pytest.raises(RuntimeError):
        runner.prepare(apply=True)
    assert preparation["events"] == [("/usr/bin/sudo", "--version")]


def test_managed_content_is_never_overwritten(monkeypatch):
    monkeypatch.setattr(runner, "trusted", lambda *args, **kwargs: True)
    monkeypatch.setattr(Path, "lstat", lambda _: info(mode=0o755))
    monkeypatch.setattr(Path, "read_bytes", lambda _: b"different")
    with pytest.raises(RuntimeError):
        runner.managed(runner.DEPLOY, b"expected", 0o755)


def test_cli_defaults_to_check(monkeypatch):
    calls = []
    monkeypatch.setattr(runner.sys, "argv", ["prepare_ai_runner.py"])
    monkeypatch.setattr(runner.os, "umask", lambda _: None)
    monkeypatch.setattr(runner, "prepare", lambda **kwargs: calls.append(kwargs))
    runner.main()
    assert calls == [{"apply": False}]
