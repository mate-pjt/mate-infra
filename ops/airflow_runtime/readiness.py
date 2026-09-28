"""컨테이너 안에서 호출하는 읽기 전용 readiness 검사. 수집/API trigger는 하지 않는다."""

import json
import sys
from urllib.request import urlopen


def check_api():
    """HTTP 200만으로 성공하지 않고 metadata/scheduler/processor heartbeat를 함께 확인한다."""
    with urlopen("http://127.0.0.1:8080/api/v2/monitor/health", timeout=5) as response:
        result = json.load(response)
    return all(
        result.get(name, {}).get("status") == "healthy"
        for name in ("metadatabase", "scheduler", "dag_processor")
    )


if __name__ == "__main__":
    try:
        healthy = check_api()
    except Exception:
        healthy = False
    sys.exit(0 if healthy else 1)
