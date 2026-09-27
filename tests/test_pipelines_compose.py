"""운영 Compose 경계: prod만 연결하고 고정 이미지·별도 metadata·private API를 유지한다."""

from pathlib import Path

import yaml


def compose():
    return yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "ops/compose/pipelines.yaml").read_text()
    )


def test_runtime_roles_have_one_image_and_no_source_mounts():
    services = compose()["services"]
    for name in ("api", "scheduler", "processor", "admin"):
        service = services[name]
        assert service["image"] == "${PIPELINES_IMAGE:?An approved digest is required}"
        assert service["read_only"] is True and service["user"] == "50000:0"
        assert service["cap_drop"] == ["ALL"]
        assert [v["target"] for v in service["volumes"]] == ["/opt/airflow/logs"]
        environment = service["environment"]
        assert environment["MATE_BACKEND_BASE_URL"] == "https://api.mate-bid.com"
        assert environment["AIRFLOW__CORE__EXECUTOR"] == "LocalExecutor"
        assert environment["AIRFLOW__CORE__DAGS_ARE_PAUSED_AT_CREATION"] == "true"
        assert environment["AIRFLOW__CORE__AUTH_MANAGER"].endswith("FabAuthManager")
        assert "_AIRFLOW_DB_MIGRATE" not in environment
        assert "_PIP_ADDITIONAL_REQUIREMENTS" not in environment
        assert environment["AIRFLOW__API_AUTH__JWT_EXPIRATION_TIME"] == "3600"


def test_private_api_separate_database_and_persistent_storage():
    data = compose()
    assert data["services"]["api"]["ports"] == ["127.0.0.1:18082:8080"]
    metadata = data["services"]["metadata"]
    assert "ports" not in metadata
    assert "@sha256:" in metadata["image"]
    assert metadata["environment"]["POSTGRES_DB"] == "mate_airflow"
    assert data["volumes"]["mate_pipelines_metadata"]["name"] == "mate_pipelines_metadata"
    assert "profiles" in data["services"]["admin"]


def test_spawn_only_scheduler():
    for name in ("api", "scheduler", "processor", "admin"):
        value = compose()["services"][name]["environment"].get(
            "MATE_AIRFLOW_LOCAL_EXECUTOR_START_METHOD"
        )
        assert value == ("spawn" if name == "scheduler" else None)
