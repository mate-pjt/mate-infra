"""prod runner 준비 정책과 부작용 경계를 실제 VM 변경 없이 검증한다."""

import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import prepare_prod_runner as runner


def user(**changes):
    values = {
        "pw_name": runner.USER,
        "pw_uid": 901,
        "pw_gid": 902,
        "pw_dir": str(runner.HOME),
        "pw_shell": "/usr/sbin/nologin",
    }
    values.update(changes)
    return SimpleNamespace(**values)


def group(**changes):
    values = {"gr_name": runner.USER, "gr_gid": 902, "gr_mem": []}
    values.update(changes)
    return SimpleNamespace(**values)


def info(*, directory=False, uid=0, gid=0, mode=None, links=1):
    return SimpleNamespace(
        st_mode=(stat.S_IFDIR if directory else stat.S_IFREG)
        | (mode if mode is not None else (0o755 if directory else 0o644)),
        st_uid=uid,
        st_gid=gid,
        st_nlink=links,
    )


def test_sudoers_grants_one_fixed_environment_command_and_no_other_capability():
    content = runner.sudoers_content().decode()
    lines = [line for line in content.splitlines() if not line.startswith("#")]
    assert len(lines) == 1
    assert lines == [
        f"{runner.USER} ALL=(root:root) NOPASSWD:NOSETENV: /usr/local/sbin/mate-deploy-prod"
    ]
    assert "*" not in content
    assert "[" not in content
    assert str(runner.WRAPPER) + " " not in content


def test_prod_wrapper_installation_uses_the_reviewed_standalone_source():
    content = runner.prod_wrapper_content()
    assert content == (runner.SOURCE_OPS / "deploy_prod.py").read_bytes()
    assert content.startswith(b"#!/usr/bin/python3 -I\n")


@pytest.mark.parametrize("problem", ["missing", "symlink", "hardlink", "shebang"])
def test_prod_wrapper_source_must_be_regular_and_use_isolated_python(monkeypatch, problem):
    value = info(links=2 if problem == "hardlink" else 1)
    if problem == "symlink":
        value.st_mode = stat.S_IFLNK | 0o777
    monkeypatch.setattr(runner, "metadata", lambda _: None if problem == "missing" else value)
    monkeypatch.setattr(Path, "read_bytes", lambda _: b"#!/usr/bin/env python3\n")
    with pytest.raises(RuntimeError, match="regular file|isolated Python"):
        runner.prod_wrapper_content()


def test_static_service_runs_only_under_private_account_without_credential_inputs():
    content = runner.unit_content().decode()
    assert f"User={runner.USER}\nGroup={runner.USER}\n" in content
    assert f"WorkingDirectory={runner.RUNNER}\nEnvironment=HOME={runner.HOME}\n" in content
    assert f"ExecStart={runner.RUNNER}/runsvc.sh\n" in content
    assert "UMask=0077\n" in content
    assert "KillMode=process\n" in content
    for forbidden in ("svc.sh install", "NoNewPrivileges", "ProtectHome", "sudo", "docker", "AWS"):
        assert forbidden not in content


def test_commands_receive_fixed_environment_and_hide_failure_output(monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic-secret")
    calls = []

    def execute(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 1, "synthetic-output", "synthetic-secret")

    monkeypatch.setattr(runner.subprocess, "run", execute)
    with pytest.raises(RuntimeError) as error:
        runner.command("/usr/sbin/visudo", "--check", input_text="synthetic-policy")
    assert "synthetic" not in str(error.value)
    assert calls[0][1] == {
        "input": "synthetic-policy",
        "capture_output": True,
        "text": True,
        "env": runner.COMMAND_ENV,
        "timeout": 30,
    }
    assert "AWS_SECRET_ACCESS_KEY" not in calls[0][1]["env"]


@pytest.mark.parametrize(
    "error", [OSError("synthetic-secret"), subprocess.TimeoutExpired("cmd", 30)]
)
def test_command_launch_failure_is_sanitized(monkeypatch, error):
    def execute(*args, **kwargs):
        raise error

    monkeypatch.setattr(runner.subprocess, "run", execute)
    with pytest.raises(RuntimeError, match="Required command could not run") as failure:
        runner.command("/usr/sbin/visudo")
    assert "synthetic" not in str(failure.value)


@pytest.mark.parametrize(
    "version", ["sudo-rs 0.2.14\n", "sudo-rs 0.2.12\n", "sudo 1.9.17\n", "", "unknown\n"]
)
def test_unsupported_sudo_is_rejected_even_if_sudoers_might_parse(monkeypatch, version):
    calls = []

    def command(*args):
        calls.append(args)
        return version

    monkeypatch.setattr(runner, "command", command)
    with pytest.raises(RuntimeError, match="Unsupported sudo implementation"):
        runner.validate_sudo_implementation()
    assert calls == [("/usr/bin/sudo", "--version")]


@pytest.mark.parametrize(
    "version",
    [
        "Sudo version 1.9.17p2\n",
        "Sudo version 1.9.16\nother info\n",
        "sudo-rs 0.2.13\n",
        "sudo-rs 0.2.13-0ubuntu1.2\n",
    ],
)
def test_verified_sudo_implementations_proceed_to_separate_policy_checks(monkeypatch, version):
    monkeypatch.setattr(runner, "command", lambda *args: version)
    runner.validate_sudo_implementation()


@pytest.mark.parametrize("problem", ["owner", "group-write", "other-write", "symlink", "missing"])
def test_root_path_rejects_unsafe_ancestors(monkeypatch, problem):
    def metadata(path):
        value = info(directory=path != runner.WRAPPER)
        if path == Path("/usr/local"):
            if problem == "owner":
                value.st_uid = 1000
            elif problem == "group-write":
                value.st_mode |= 0o020
            elif problem == "other-write":
                value.st_mode |= 0o002
            elif problem == "symlink":
                value.st_mode = stat.S_IFLNK | 0o777
            else:
                return None
        return value

    monkeypatch.setattr(runner, "metadata", metadata)
    with pytest.raises(RuntimeError, match="root path"):
        runner.validate_root_path(runner.WRAPPER, directory=False)


def test_root_path_allows_only_missing_leaf_and_rejects_hardlink(monkeypatch):
    monkeypatch.setattr(
        runner,
        "metadata",
        lambda path: None if path == runner.SUDOERS else info(directory=True),
    )
    assert not runner.validate_root_path(runner.SUDOERS, directory=False, required=False)
    with pytest.raises(RuntimeError, match="missing"):
        runner.validate_root_path(runner.SUDOERS, directory=False)
    monkeypatch.setattr(
        runner,
        "metadata",
        lambda path: info(links=2) if path == runner.SUDOERS else info(directory=True),
    )
    with pytest.raises(RuntimeError, match="Unsafe"):
        runner.validate_root_path(runner.SUDOERS, directory=False)


@pytest.fixture
def private_account(monkeypatch):
    state = {"users": [user()], "groups": [group()], "extra_groups": [902], "status": "L"}
    monkeypatch.setattr(runner.pwd, "getpwall", lambda: state["users"])
    monkeypatch.setattr(runner.grp, "getgrall", lambda: state["groups"])
    monkeypatch.setattr(runner.os, "getgrouplist", lambda *args: state["extra_groups"])
    monkeypatch.setattr(
        runner,
        "command",
        lambda *args: f"{runner.USER} {state['status']} 2026-09-27 0 99999 7 -1\n",
    )
    return state


def test_accepts_locked_private_account_and_absent_account(private_account):
    assert runner.account().pw_uid == 901
    private_account.update(users=[], groups=[])
    assert runner.account() is None


@pytest.mark.parametrize(
    "changes",
    [
        {"pw_uid": 0},
        {"pw_uid": 10001},
        {"pw_gid": 10001},
        {"pw_dir": "/home/test-runner"},
        {"pw_shell": "/bin/bash"},
    ],
)
def test_account_mismatch_is_rejected(private_account, changes):
    private_account["users"] = [user(**changes)]
    with pytest.raises(RuntimeError, match="private policy"):
        runner.account()


@pytest.mark.parametrize(
    "changes",
    [
        {"groups": []},
        {"users": []},
        {"groups": [group(gr_gid=10001)]},
        {"groups": [group(gr_mem=["test-runner"])]},
        {"users": [user(), user(pw_name="test-runner", pw_uid=901, pw_gid=998)]},
        {"users": [user(), user(pw_name="test-runner", pw_uid=998, pw_gid=902)]},
        {"groups": [group(), group(gr_name="docker", gr_gid=999, gr_mem=[runner.USER])]},
        {"groups": [group(), group(gr_name="another-group", gr_gid=902)]},
        {"extra_groups": [902, 999]},
        {"status": "P"},
    ],
)
def test_partial_shared_or_privileged_accounts_are_rejected(private_account, changes):
    private_account.update(changes)
    with pytest.raises(RuntimeError):
        runner.account()


@pytest.mark.parametrize("problem", ["owner", "group", "mode", "symlink", "missing-runner"])
def test_existing_runner_directories_are_never_repaired(monkeypatch, problem):
    monkeypatch.setattr(runner, "validate_root_path", lambda *args, **kwargs: True)

    def metadata(path):
        value = info(directory=True, uid=901, gid=902, mode=0o700)
        if path == runner.RUNNER:
            if problem == "owner":
                value.st_uid = 0
            elif problem == "group":
                value.st_gid = 10001
            elif problem == "mode":
                value.st_mode |= 0o050
            elif problem == "symlink":
                value.st_mode = stat.S_IFLNK | 0o777
            else:
                return None
        return value

    monkeypatch.setattr(runner, "metadata", metadata)
    with pytest.raises(RuntimeError, match="no ownership repair"):
        runner.validate_runner_home(user())


def test_existing_runner_home_does_not_read_registration_or_credentials(monkeypatch):
    monkeypatch.setattr(runner, "validate_root_path", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        runner, "metadata", lambda _: info(directory=True, uid=901, gid=902, mode=0o700)
    )
    monkeypatch.setattr(Path, "read_bytes", lambda _: pytest.fail("must not inspect runner files"))
    assert runner.validate_runner_home(user())
    with pytest.raises(RuntimeError, match="without the expected account"):
        runner.validate_runner_home(None)


@pytest.fixture
def deployment_files(monkeypatch):
    paths = []
    contents = {runner.WRAPPER: runner.WRAPPER_CONTENT}
    for relative in runner.DEPENDENCIES:
        contents[runner.SOURCE_OPS / relative] = contents[runner.INSTALLED_OPS / relative] = (
            b"reviewed"
        )
    monkeypatch.setattr(
        runner, "validate_root_path", lambda path, **kwargs: paths.append(path) or True
    )
    monkeypatch.setattr(runner, "metadata", lambda _: info())
    monkeypatch.setattr(Path, "read_bytes", lambda path: contents[path])
    monkeypatch.setattr(Path, "stat", lambda _: info(mode=0o755))
    return contents, paths


def test_deployment_wrapper_engine_and_compose_are_all_validated(deployment_files):
    _, paths = deployment_files
    runner.validate_deployment()
    assert runner.WRAPPER in paths
    assert {runner.INSTALLED_OPS / name for name in runner.DEPENDENCIES} <= set(paths)
    assert not any("identity" in str(path) or ".docker" in str(path) for path in paths)


@pytest.mark.parametrize("relative", [None, *runner.DEPENDENCIES])
def test_different_installed_deployment_code_is_rejected(deployment_files, relative):
    contents, _ = deployment_files
    contents[runner.WRAPPER if relative is None else runner.INSTALLED_OPS / relative] = b"different"
    with pytest.raises(RuntimeError, match="does not match|differs"):
        runner.validate_deployment()


@pytest.mark.parametrize("problem", ["group", "mode", "content"])
def test_existing_managed_files_must_be_exact(monkeypatch, problem):
    monkeypatch.setattr(runner, "validate_root_path", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda _: info(
            gid=902 if problem == "group" else 0, mode=0o644 if problem == "mode" else 0o440
        ),
    )
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda _: b"unexpected" if problem == "content" else runner.sudoers_content(),
    )
    with pytest.raises(RuntimeError, match="Existing managed file differs"):
        runner.validate_managed_file(runner.SUDOERS, runner.sudoers_content(), 0o440)


@pytest.mark.parametrize(
    "active", ["active", "activating", "deactivating", "reloading", "inactive"]
)
def test_service_state_inspection_is_read_only(monkeypatch, active):
    calls = []

    def command(*args):
        calls.append(args)
        return f"LoadState=loaded\nActiveState={active}\nFragmentPath={runner.UNIT}\nDropInPaths=\n"

    monkeypatch.setattr(runner, "command", command)
    assert runner.service_active() is (active != "inactive")
    assert calls[0][1] == "show"
    assert runner.SERVICE in calls[0]


@pytest.mark.parametrize(
    "properties",
    [
        "LoadState=masked\nActiveState=inactive\nFragmentPath=\nDropInPaths=\n",
        "LoadState=loaded\nActiveState=active\nFragmentPath=/tmp/other.service\nDropInPaths=\n",
        f"LoadState=loaded\nActiveState=active\nFragmentPath={runner.UNIT}\nDropInPaths=/etc/override.conf\n",
        "LoadState=not-found\nActiveState=unknown\nFragmentPath=\nDropInPaths=\n",
        "LoadState=loaded\nActiveState=active\nFragmentPath=\nDropInPaths=\n",
        "LoadState=not-found\nActiveState=active\nFragmentPath=\nDropInPaths=\n",
        "LoadState=not-found\nLoadState=loaded\n",
    ],
)
def test_unexpected_service_or_overrides_are_rejected(monkeypatch, properties):
    monkeypatch.setattr(runner, "command", lambda *args: properties)
    with pytest.raises(RuntimeError):
        runner.service_active()


@pytest.fixture
def preparation(monkeypatch):
    events = []
    state = {"account": None, "home": False, "files": False, "active": False}
    monkeypatch.setattr(runner.sys, "platform", "linux")
    monkeypatch.setattr(runner.os, "geteuid", lambda: 0)
    monkeypatch.setattr(runner, "validate_sudo_implementation", lambda: None)
    monkeypatch.setattr(runner, "validate_deployment", lambda: events.append("deployment-check"))
    monkeypatch.setattr(runner, "account", lambda: state["account"])
    monkeypatch.setattr(runner, "validate_runner_home", lambda _: state["home"])
    monkeypatch.setattr(runner, "validate_managed_file", lambda *args: state["files"])
    monkeypatch.setattr(runner, "service_active", lambda: state["active"])
    monkeypatch.setattr(runner, "create_home", lambda _: events.append("create-home"))
    monkeypatch.setattr(
        runner, "publish_file", lambda path, content, mode: events.append(("publish", path, mode))
    )

    def command(*args, **kwargs):
        events.append(("command", args, kwargs))
        if args[0] == "/usr/sbin/useradd":
            state["account"] = user()
        return ""

    monkeypatch.setattr(runner, "command", command)
    return state, events


def test_default_preparation_is_read_only(preparation):
    _, events = preparation
    runner.prepare(apply=False)
    assert events == [
        "deployment-check",
        ("command", ("/usr/sbin/visudo", "--check"), {}),
        (
            "command",
            ("/usr/sbin/visudo", "--check", "--file=-"),
            {"input_text": runner.sudoers_content().decode()},
        ),
    ]


def test_apply_validates_sudoers_before_account_or_files_and_grants_sudo_last(preparation):
    _, events = preparation
    runner.prepare(apply=True)
    assert events[1][1] == ("/usr/sbin/visudo", "--check")
    assert events[2][1] == ("/usr/sbin/visudo", "--check", "--file=-")
    assert events[3][1] == (
        "/usr/sbin/useradd",
        "--system",
        "--user-group",
        "--no-create-home",
        "--home-dir",
        str(runner.HOME),
        "--shell",
        "/usr/sbin/nologin",
        "--password",
        "!",
        runner.USER,
    )
    assert events[4:] == [
        "create-home",
        ("publish", runner.UNIT, 0o644),
        ("publish", runner.PROD_WRAPPER, 0o755),
        ("publish", runner.SUDOERS, 0o440),
    ]
    assert not any("start" in str(event) or "register" in str(event) for event in events)


def test_invalid_sudoers_never_mutates_account_or_files(preparation, monkeypatch):
    _, events = preparation

    def reject(*args, **kwargs):
        raise RuntimeError("unsupported sudo policy")

    monkeypatch.setattr(runner, "command", reject)
    with pytest.raises(RuntimeError, match="unsupported"):
        runner.prepare(apply=True)
    assert events == ["deployment-check"]


def test_existing_prod_wrapper_is_checked_before_any_mutation(preparation, monkeypatch):
    _, events = preparation
    checked = []

    def check(path, content, mode):
        checked.append((path, content, mode))
        if path == runner.PROD_WRAPPER:
            raise RuntimeError("Existing managed file differs")
        return False

    monkeypatch.setattr(runner, "validate_managed_file", check)
    with pytest.raises(RuntimeError, match="differs"):
        runner.prepare(apply=True)
    assert checked[-1] == (runner.PROD_WRAPPER, runner.prod_wrapper_content(), 0o755)
    assert events == ["deployment-check"]


def test_unsupported_sudo_prevents_even_other_preparation_checks(preparation, monkeypatch):
    _, events = preparation

    def reject():
        raise RuntimeError("Unsupported sudo implementation")

    monkeypatch.setattr(runner, "validate_sudo_implementation", reject)
    with pytest.raises(RuntimeError, match="Unsupported sudo"):
        runner.prepare(apply=True)
    assert events == []


def test_idempotent_apply_preserves_registered_active_runner(preparation):
    state, events = preparation
    state.update(account=user(), home=True, files=True, active=True)
    runner.prepare(apply=True)
    assert len(events) == 3
    assert all(event[1][0] == "/usr/sbin/visudo" for event in events[1:])


def test_active_service_with_incomplete_preparation_is_rejected(preparation):
    state, events = preparation
    state.update(account=user(), home=True, active=True)
    with pytest.raises(RuntimeError, match="active"):
        runner.prepare(apply=True)
    assert events == ["deployment-check"]


def test_existing_files_without_account_are_rejected(preparation):
    state, events = preparation
    state["files"] = True
    with pytest.raises(RuntimeError, match="without the expected account"):
        runner.prepare(apply=True)
    assert events == ["deployment-check"]


@pytest.mark.parametrize("platform,euid", [("darwin", 0), ("linux", 1000)])
def test_wrong_platform_or_nonroot_is_rejected(preparation, monkeypatch, platform, euid):
    _, events = preparation
    monkeypatch.setattr(runner.sys, "platform", platform)
    monkeypatch.setattr(runner.os, "geteuid", lambda: euid)
    with pytest.raises(RuntimeError, match="Linux VM"):
        runner.prepare(apply=True)
    assert events == []


def test_cli_defaults_to_check_only(monkeypatch):
    calls = []
    monkeypatch.setattr(runner.sys, "argv", ["prepare_prod_runner.py"])
    monkeypatch.setattr(runner, "prepare", lambda **kwargs: calls.append(kwargs))
    runner.main()
    assert calls == [{"apply": False}]


@pytest.mark.parametrize("umask", [0, 0o777])
def test_new_home_is_private_before_ownership_is_given_to_runner(tmp_path, monkeypatch, umask):
    home = tmp_path / "mate-actions-prod"
    monkeypatch.setattr(runner, "HOME", home)
    monkeypatch.setattr(runner, "RUNNER", home / "runner")
    calls = []

    def chown(path, uid, gid):
        assert home.stat().st_mode & 0o777 == 0o700
        assert runner.RUNNER.stat().st_mode & 0o777 == 0o700
        calls.append((path, uid, gid))

    monkeypatch.setattr(runner.os, "chown", chown)
    previous_umask = runner.os.umask(umask)
    try:
        runner.create_home(user())
    finally:
        runner.os.umask(previous_umask)
    assert calls == [(runner.RUNNER, 901, 902), (home, 901, 902)]
    with pytest.raises(FileExistsError):
        runner.create_home(user())
    assert len(calls) == 2


def test_atomic_policy_publication_sets_permissions_before_replace(tmp_path, monkeypatch):
    owners = []
    monkeypatch.setattr(runner.os, "fchown", lambda fd, uid, gid: owners.append((uid, gid)))
    target = tmp_path / "policy"
    runner.publish_file(target, runner.sudoers_content(), 0o440)
    assert target.read_bytes() == runner.sudoers_content()
    assert target.stat().st_mode & 0o777 == 0o440
    assert owners == [(0, 0)]
    assert list(tmp_path.iterdir()) == [target]
