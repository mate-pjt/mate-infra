"""root 설치 경로의 신뢰 경계와 파일 게시 권한을 검사한다."""

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops import install


def test_all_paths_are_validated_before_installation_mutates_anything(monkeypatch):
    monkeypatch.setattr(install.sys, "platform", "linux")
    monkeypatch.setattr(install.sys, "argv", ["install.py", "--update"])
    monkeypatch.setattr(install.os, "geteuid", lambda: 0)
    checked = []

    def validate(path, **kwargs):
        checked.append(str(path))
        if str(path) == "/usr/local/sbin/mate-deploy":
            raise ValueError("Unsafe installation path: wrapper")

    monkeypatch.setattr(install, "validate_path", validate)
    monkeypatch.setattr(
        install, "ensure_directory", lambda *args: pytest.fail("must validate before mutation")
    )
    with pytest.raises(SystemExit) as error:
        install.main()
    assert error.value.code == 2
    assert "/opt/mate/ops/runtime/logback-spring.xml" in checked
    assert "/opt/mate/proxy/maps/routes.map" in checked


@pytest.mark.parametrize("entry", ["/opt", "/opt/mate", "/opt/mate/ops", "/opt/mate/ops/runtime"])
@pytest.mark.parametrize("kind", ["owner", "group-write", "other-write", "symlink"])
def test_rejects_unsafe_ancestors(monkeypatch, entry, kind):
    def metadata(path):
        mode, uid = stat.S_IFDIR | 0o755, 0
        if str(path) == entry:
            if kind == "owner":
                uid = 1000
            elif kind == "symlink":
                mode = stat.S_IFLNK | 0o777
            else:
                mode |= 0o020 if kind == "group-write" else 0o002
        return SimpleNamespace(st_mode=mode, st_uid=uid, st_nlink=1)

    monkeypatch.setattr(Path, "lstat", metadata)
    with pytest.raises(ValueError, match="Unsafe installation path"):
        install.validate_path(Path("/opt/mate/ops/runtime"), directory=True)


@pytest.mark.parametrize(
    "mode,uid,links",
    [
        (stat.S_IFLNK | 0o777, 0, 1),
        (stat.S_IFREG | 0o755, 1000, 1),
        (stat.S_IFREG | 0o775, 0, 1),
        (stat.S_IFREG | 0o755, 0, 2),
    ],
)
def test_rejects_unsafe_wrapper(monkeypatch, mode, uid, links):
    wrapper = Path("/usr/local/sbin/mate-deploy")
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path: SimpleNamespace(
            st_mode=mode if path == wrapper else stat.S_IFDIR | 0o755,
            st_uid=uid if path == wrapper else 0,
            st_nlink=links if path == wrapper else 1,
        ),
    )
    with pytest.raises(ValueError):
        install.validate_path(wrapper, directory=False)


def test_accepts_root_owned_read_only_to_nonroot_paths(monkeypatch):
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path: SimpleNamespace(
            st_mode=stat.S_IFDIR | 0o750,
            st_uid=0,
            st_nlink=1,
        ),
    )
    install.validate_path(Path("/opt/mate/ops/runtime"), directory=True)


def test_install_publishes_safe_files_with_permissive_umask(tmp_path, monkeypatch):
    owners = []
    monkeypatch.setattr(install.os, "fchown", lambda fd, uid, gid: owners.append((uid, gid)))
    original_replace = os.replace

    def replace(source, target):
        assert Path(source).stat().st_mode & 0o777 == 0o755
        assert Path(source).read_bytes() == b"reviewed code"
        original_replace(source, target)

    monkeypatch.setattr(install.os, "replace", replace)
    previous = os.umask(0)
    try:
        parent = tmp_path / "ops/runtime"
        install.ensure_directory(parent)
        install.install_file(parent / "entry", b"reviewed code", 0o755)
    finally:
        os.umask(previous)
    assert owners == [(0, 0)]
    assert parent.stat().st_mode & 0o777 == 0o755
    assert parent.parent.stat().st_mode & 0o777 == 0o755
    assert list(parent.iterdir()) == [parent / "entry"]


@pytest.fixture
def guarded_installation(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "validate_path", lambda *a, **k: None)
    monkeypatch.setattr(install.os, "fchown", lambda *a: None)
    state, pipelines = tmp_path / "state", tmp_path / "pipelines"
    state.mkdir()
    pipelines.mkdir()
    (state / "deploy.lock").touch(mode=0o600)
    (pipelines / "deployment.lock").touch(mode=0o600)
    return state, pipelines


def test_install_locks_backend_before_pipeline_and_preserves_inodes(guarded_installation):
    import fcntl

    state, pipelines = guarded_installation
    locks = [state / "deploy.lock", pipelines / "deployment.lock"]
    inodes = [p.stat().st_ino for p in locks]
    with install.installation_guard(state, pipelines):
        for path in locks:
            with path.open("r+") as contender:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert [p.stat().st_ino for p in locks] == inodes


@pytest.mark.parametrize(
    "journal,phase",
    [("prod-maintenance.json", "old-term-intent"), ("ops-installation.json", "installing")],
)
def test_incomplete_operation_blocks_installation(guarded_installation, journal, phase):
    import json

    state, pipelines = guarded_installation
    (state / journal).write_text(json.dumps({"phase": phase}))
    with pytest.raises(RuntimeError, match="Incomplete"):
        with install.installation_guard(state, pipelines):
            pytest.fail("must not publish")


def test_install_failure_retains_both_fences_and_complete_restores_original(guarded_installation):
    import json

    state, pipelines = guarded_installation
    original = {"phase": "ready", "image": "fixture", "backup": {"preserve": "all fields"}}
    record = pipelines / "deployment.json"
    record.write_text(json.dumps(original))
    with pytest.raises(OSError):
        with install.installation_guard(state, pipelines):
            assert json.loads(record.read_text())["phase"] == "backend-tools-installing"
            raise OSError("failed publication")
    assert json.loads(record.read_text())["phase"] == "backend-tools-installing"
    assert json.loads((state / "ops-installation.json").read_text())["pipelines_before"] == original
