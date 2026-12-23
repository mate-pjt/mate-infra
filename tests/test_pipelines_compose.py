"""운영 Compose 경계: prod만 연결하고 고정 이미지·별도 metadata·private API를 유지한다."""

import json
from pathlib import Path

import yaml


def compose():
    return yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "ops/compose/pipelines.yaml").read_text()
    )


def test_runtime_roles_have_one_image_and_only_read_released_code():
    services = compose()["services"]
    for name in ("api", "scheduler", "processor", "admin"):
        service = services[name]
        assert service["image"] == "${PIPELINES_IMAGE:?An approved digest is required}"
        assert service["read_only"] is True and service["user"] == "50000:0"
        assert service["cap_drop"] == ["ALL"]
        logs, code = service["volumes"]
        assert logs["target"] == "/opt/airflow/logs"
        assert code == {
            "type": "bind",
            "source": "/var/lib/mate-pipelines/releases",
            "target": "/opt/mate/releases",
            "read_only": True,
            "bind": {"create_host_path": False},
        }
        environment = service["environment"]
        assert environment["MATE_BACKEND_BASE_URL"] == "https://api.mate-bid.com"
        assert environment["AIRFLOW__CORE__EXECUTOR"] == "LocalExecutor"
        assert environment["AIRFLOW__CORE__DAGS_ARE_PAUSED_AT_CREATION"] == "true"
        assert environment["AIRFLOW__CORE__AUTH_MANAGER"].endswith("FabAuthManager")
        assert "_AIRFLOW_DB_MIGRATE" not in environment
        assert "_PIP_ADDITIONAL_REQUIREMENTS" not in environment
        assert environment["AIRFLOW__API_AUTH__JWT_EXPIRATION_TIME"] == "3600"


def test_runs_read_versioned_releases_and_airflow_never_cleans_them():
    for name in ("api", "scheduler", "processor", "admin"):
        environment = compose()["services"][name]["environment"]
        assert json.loads(environment["AIRFLOW__DAG_PROCESSOR__DAG_BUNDLE_CONFIG_LIST"]) == [
            {
                "name": "dags-folder",
                "classpath": "release_bundle.ReleaseBundle",
                "kwargs": {"root": "/opt/mate/releases"},
            }
        ]
        # 켜 두면 릴리스가 쌓인 뒤 scheduler가 FileNotFoundError로 종료된다(2026-12-22 실험).
        assert environment["AIRFLOW__DAG_PROCESSOR__STALE_BUNDLE_CLEANUP_INTERVAL"] == "0"
        # 이미지 안의 components가 남으면 실행마다 고정한 릴리스 대신 이미지 코드를 읽는다.
        assert "/opt/mate/components" not in environment["PYTHONPATH"]
        assert "/opt/mate/config" in environment["PYTHONPATH"].split(":")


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


def test_scheduler_limits_parallelism_and_purchase_item_timeout():
    # scheduler 컨테이너 한도(3g) 안에 실행기 worker와 실행 중 task가 들어가도록 동시 실행을 10으로 묶는다.
    # 구매대상물품 나라장터 API가 업무 시작 시간대에 10초를 넘겨 30초까지 기다린다.
    services = compose()["services"]
    scheduler = services["scheduler"]["environment"]
    assert scheduler["AIRFLOW__CORE__PARALLELISM"] == "10"
    assert scheduler["NARA_PURCHASE_ITEM_TIMEOUT_SECONDS"] == "30"
    assert scheduler["MATE_BACKEND_HTTP_TIMEOUT_SECONDS"] == "30"
    assert services["scheduler"]["mem_limit"] == "3g"
    for name in ("api", "processor", "admin"):
        environment = services[name]["environment"]
        assert "AIRFLOW__CORE__PARALLELISM" not in environment
        assert "NARA_PURCHASE_ITEM_TIMEOUT_SECONDS" not in environment
        assert "MATE_BACKEND_HTTP_TIMEOUT_SECONDS" not in environment


def test_tmpfs_mounts_keep_their_options_together():
    # YAML flow 목록([a,b])은 쉼표마다 항목을 나눠 마운트 옵션이 따로 떨어진다.
    for name in ("api", "scheduler", "processor", "admin"):
        assert compose()["services"][name]["tmpfs"] == [
            "/tmp:rw,nosuid,size=512m,mode=1777",
            "/opt/airflow:rw,nosuid,size=64m,uid=50000,gid=0",
        ]
