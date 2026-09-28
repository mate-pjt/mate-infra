"""배포 Compose의 네트워크·GPU·모델 불변 경계를 검사한다."""

from pathlib import Path

import yaml

from ops import deploy_ai


def test_one_gpu_fixed_private_ports_and_no_named_model_cache():
    document = yaml.safe_load(Path("ops/compose/ai.yaml").read_text())
    assert set(document["services"]) == {"ai"}
    service = document["services"]["ai"]
    assert service["image"] == "${MATE_AI_IMAGE:?immutable image required}"
    assert service["ports"] == ["127.0.0.1:8100:8000", "10.60.0.2:8100:8000"]
    assert service["network_mode"] == "bridge"
    assert "volumes" not in document and "volumes" not in service
    assert service["tmpfs"] == list(deploy_ai.TMPFS)
    assert service["user"] == "10001:10001"
    assert service["read_only"]
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["mem_limit"] == "6g" and service["cpus"] == 4
    assert service["deploy"]["resources"]["reservations"]["devices"] == [
        {"driver": "nvidia", "device_ids": ["0"], "capabilities": ["gpu"]}
    ]
    assert service["environment"]["MATE_OCR_ALLOW_HTTP_DOWNLOAD"] == "false"
    assert service["environment"]["MATE_OCR_PROVIDER"] == "paddle"
    assert service["environment"]["MATE_OCR_ENVIRONMENT"] == "production"
    assert "build" not in service and "env_file" not in service


def test_runner_static_unit_is_unprivileged_but_can_use_fixed_sudo_command():
    text = Path("ops/systemd/mate-ai-runner.service").read_text()
    assert "User=mate-runner-ai\nGroup=mate-runner-ai" in text
    assert "ExecStart=/var/lib/mate-actions-ai/runner/runsvc.sh" in text
    assert "UMask=0077" in text and "KillMode=process" in text
    for forbidden in ("docker", "AWS_", "identity", "User=root", "NoNewPrivileges", "ExecStartPre"):
        assert forbidden not in text
