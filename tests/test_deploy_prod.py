"""전용 prod 진입점은 검증한 digest 하나만 고정 배포 엔진에 전달한다."""

from pathlib import Path

import pytest

from ops import deploy_prod as prod

IMAGE = "ghcr.io/mate-pjt/mate-backend@sha256:" + "0123456789abcdef" * 4


@pytest.fixture
def invocation(monkeypatch):
    calls = []
    monkeypatch.setattr(prod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(prod.sys, "argv", ["/usr/local/sbin/mate-deploy-prod", IMAGE])
    monkeypatch.setattr(prod.os, "chdir", lambda path: calls.append(("chdir", path)))
    monkeypatch.setattr(
        prod.os,
        "execve",
        lambda executable, args, env: calls.append(("exec", executable, args, env)),
    )
    return calls


def test_valid_digest_executes_only_prod_under_isolated_python(invocation):
    prod.main()
    assert invocation == [
        ("chdir", "/"),
        (
            "exec",
            "/usr/bin/python3",
            ["/usr/bin/python3", "-I", "/opt/mate/ops/deploy.py", "prod", IMAGE],
            {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C"},
        ),
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["prod", IMAGE],
        ["test", IMAGE],
        [IMAGE, "--finish-drain"],
        [IMAGE, IMAGE],
        ["--finish-drain"],
        ["--", IMAGE],
        ["--help"],
        ["HOME=/tmp", IMAGE],
        ["DOCKER_HOST=tcp://unexpected:2375", IMAGE],
        ["PYTHONPATH=/tmp", IMAGE],
        ["ghcr.io/mate-pjt/mate-backend:latest"],
        [IMAGE.replace("mate-backend", "other-backend")],
        [IMAGE.replace("ghcr.io", "ghcrXio")],
        [IMAGE[:-1]],
        [IMAGE + "a"],
        [IMAGE[:-64] + "A" * 64],
        [IMAGE[:-64] + "ａ" * 64],
        [IMAGE + "\n"],
        [" " + IMAGE],
        [IMAGE + "\x00"],
        [IMAGE + ";id"],
        [IMAGE + " $(id)"],
    ],
)
def test_invalid_arguments_fail_before_cwd_or_engine_execution(invocation, monkeypatch, arguments):
    monkeypatch.setattr(prod.sys, "argv", ["mate-deploy-prod", *arguments])
    with pytest.raises(SystemExit, match="exactly one immutable") as error:
        prod.main()
    assert IMAGE not in str(error.value)
    assert invocation == []


def test_nonroot_cannot_start_the_engine(invocation, monkeypatch):
    monkeypatch.setattr(prod.os, "geteuid", lambda: 1000)
    with pytest.raises(SystemExit, match="through sudo"):
        prod.main()
    assert invocation == []


def test_inherited_environment_cannot_change_target_or_child_environment(invocation, monkeypatch):
    for variable in (
        "PATH",
        "HOME",
        "LC_ALL",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "DOCKER_HOST",
        "DOCKER_CONFIG",
        "AWS_PROFILE",
        "AWS_CONFIG_FILE",
        "AWS_SECRET_ACCESS_KEY",
        "MATE_ENVIRONMENT",
        "BACKEND_IMAGE",
        "SUDO_COMMAND",
        "SPRING_APPLICATION_JSON",
        "BASH_ENV",
        "LD_PRELOAD",
    ):
        monkeypatch.setenv(variable, "synthetic-hostile-value")
    prod.main()
    assert invocation[0] == ("chdir", "/")
    _, executable, args, environment = invocation[1]
    assert executable == "/usr/bin/python3"
    assert args == ["/usr/bin/python3", "-I", "/opt/mate/ops/deploy.py", "prod", IMAGE]
    assert environment == {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root", "LC_ALL": "C"}
    assert "synthetic-hostile-value" not in str(invocation)
    assert environment is not prod.ENVIRONMENT


@pytest.mark.parametrize("failed_call", ["chdir", "execve"])
def test_os_errors_never_echo_sensitive_details(invocation, monkeypatch, failed_call):
    def fail(*args):
        raise OSError("synthetic-secret")

    monkeypatch.setattr(prod.os, failed_call, fail)
    with pytest.raises(SystemExit, match="details suppressed") as error:
        prod.main()
    assert "synthetic-secret" not in str(error.value)
    assert not any(call[0] == "exec" for call in invocation)


def test_installed_source_uses_absolute_python_with_isolation_at_startup():
    assert Path(prod.__file__).read_bytes().splitlines()[0] == b"#!/usr/bin/python3 -I"
