"""실제 stack 파일이나 자격증명을 읽지 않는 진입점 실행 도우미."""

import json
import runpy
from pathlib import Path

import pulumi
import pulumi.config

ROOT = Path(__file__).resolve().parents[1]


def settings():
    return {
        "aws:region": "ap-northeast-2",
        "database:databaseName": "mate_prod",
        "database:engineVersion": "16.15",
        "database:instanceClass": "db.t4g.micro",
        "database:allocatedStorage": "20",
        "database:maxAllocatedStorage": "100",
        "database:backupRetentionDays": "7",
        "database:multiAz": "false",
        "database:deletionProtection": "true",
        "network:sharedStack": "unit/mate-infra/shared",
        "email:domain": "example.com",
        "edge:accountId": "a" * 32,
        "edge:zoneId": "b" * 32,
        "edge:domain": "example.com",
        "storage:documentAllowedOrigins": json.dumps(["http://localhost:3000"]),
        "backend:plainParameters": json.dumps({"spring.datasource.username": "mate_prod_app"}),
        "backend:secretParameterVersions": json.dumps({"spring.datasource.password": 1}),
        "backend:spring.datasource.password": "synthetic-unit-password",
        "runtime:sharedStack": "unit/mate-infra/shared",
        "runtime:sessionSeconds": "3600",
    }


@pulumi.runtime.test
def run_stack(monkeypatch, stack, values=None, preview=True, approved=None):
    values = settings() if values is None else values
    with monkeypatch.context() as patch:
        patch.setattr(pulumi, "get_stack", lambda: stack)
        patch.setattr(pulumi.runtime, "is_dry_run", lambda: preview)
        patch.setattr(pulumi.config, "get_config", values.get)
        patch.delenv("MATE_INFRA_APPROVED_APPLY", raising=False)
        if approved is not None:
            patch.setenv("MATE_INFRA_APPROVED_APPLY", approved)
        # Exports only contain mock outputs; never invoke the Pulumi CLI.
        patch.setattr(pulumi, "export", lambda *args, **kwargs: None)
        runpy.run_path(str(ROOT / "__main__.py"), run_name="infra_unit_test")
