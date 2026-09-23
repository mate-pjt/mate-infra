"""운영 준비 도구의 대상 제한과 비밀 출력 방지를 합성 값으로 검사한다."""

import base64
import hashlib
import hmac
import importlib.util
import subprocess
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / "ops/database/bootstrap-prod.py"
spec = importlib.util.spec_from_file_location("prod_bootstrap", PATH)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


def test_scram_verifier_matches_password_and_has_random_salt():
    password = "synthetic-password-for-test-only"
    verifier = bootstrap.scram_verifier(password)
    assert verifier != bootstrap.scram_verifier(password)
    algorithm, parameters, keys = verifier.split("$")
    iterations, salt = parameters.split(":")
    stored_key, server_key = keys.split(":")
    assert algorithm == "SCRAM-SHA-256"
    salted = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), base64.b64decode(salt), int(iterations)
    )
    assert (
        base64.b64decode(stored_key)
        == hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
    )
    assert base64.b64decode(server_key) == hmac.digest(salted, b"Server Key", "sha256")
    assert password not in verifier


@pytest.mark.parametrize(
    "password", ["short", "non-ascii-비밀번호-long", "newline-password\nvalue"]
)
def test_rejects_unsupported_password_without_echo(password):
    with pytest.raises(RuntimeError) as error:
        bootstrap.scram_verifier(password)
    assert password not in str(error.value)


def test_psql_uses_verified_tls_and_does_not_echo_secret_errors(monkeypatch, tmp_path):
    monkeypatch.setenv("PGSERVICE", "unexpected-service")
    captured = {}

    def run(command, **kwargs):
        captured.update(command=command, **kwargs)
        return subprocess.CompletedProcess(
            command, 1, "synthetic-sensitive-output", "synthetic-sensitive-error"
        )

    monkeypatch.setattr(bootstrap.subprocess, "run", run)
    with pytest.raises(RuntimeError) as error:
        bootstrap.psql(
            "expected-host", tmp_path / "ca.pem", "mate_prod_app", "synthetic-password", "SELECT 1"
        )
    assert "synthetic-sensitive" not in str(error.value)
    assert "synthetic-password" not in " ".join(captured["command"])
    assert captured["env"]["PGSSLMODE"] == "verify-full"
    assert captured["env"]["PGDATABASE"] == "mate_prod"
    assert "PGSERVICE" not in captured["env"]


def test_wrong_account_is_rejected_before_credentials_are_read(monkeypatch, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.touch()
    monkeypatch.setattr("sys.argv", ["bootstrap-prod.py", "--ca-bundle", str(ca), "--apply"])
    calls = []

    def aws(profile, *args):
        calls.append(args)
        return {"Account": "000000000000"}

    monkeypatch.setattr(bootstrap, "aws", aws)
    with pytest.raises(RuntimeError, match="Mate AWS"):
        bootstrap.main()
    assert calls == [("sts", "get-caller-identity")]
