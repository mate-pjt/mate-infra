"""테스트 문서는 비공개로 보관하고 로컬 브라우저 두 주소만 허용한다."""

import json

import pulumi
import pytest

from mate_infra.components.document_storage import DocumentStorage
from mate_infra.components.identity import runtime_permission_policy
from mate_infra.context import DeploymentContext

ORIGINS = ["http://localhost:3000", "http://localhost:5173"]


@pulumi.runtime.test
def deploy_documents():
    storage = DocumentStorage(
        "unit-documents",
        context=DeploymentContext(stack="test", region="ap-northeast-2"),
        origins=ORIGINS,
    )
    return storage.bucket_name


def test_private_bucket_and_cors(pulumi_mocks):
    deploy_documents()
    resources = {r.name: r.inputs for r in pulumi_mocks.resources}
    block = resources["unit-documents-public-access-block"]
    assert all(
        block[k] is True
        for k in (
            "blockPublicAcls",
            "ignorePublicAcls",
            "blockPublicPolicy",
            "restrictPublicBuckets",
        )
    )
    cors = resources["unit-documents-cors"]["corsRules"][0]
    assert cors["allowedOrigins"] == ORIGINS
    assert cors["allowedMethods"] == ["PUT", "GET", "HEAD"]
    assert resources["unit-documents-versioning"]["versioningConfiguration"]["status"] == "Enabled"
    assert (
        resources["unit-documents-encryption"]["rules"][0]["applyServerSideEncryptionByDefault"][
            "sseAlgorithm"
        ]
        == "AES256"
    )
    policy = json.loads(resources["unit-documents-policy"]["policy"])
    assert all(s["Effect"] == "Deny" for s in policy["Statement"])
    assert resources["unit-documents-bucket"]["forceDestroy"] is False


@pulumi.runtime.test
def deploy_invalid_origins(origins):
    storage = DocumentStorage(
        "invalid",
        context=DeploymentContext(stack="test", region="ap-northeast-2"),
        origins=origins,
    )
    return storage.bucket_name


@pytest.mark.parametrize(
    "origins",
    [
        [],
        ["*"],
        ["http://localhost:3000/path"],
        [123],
        ["https://user:password@example.com"],
        ["https://example.com?q=1"],
        ["https://example.com#fragment"],
        ["ftp://example.com"],
        ["https://*.example.com"],
        [" https://example.com"],
        ["https://example.com:invalid"],
        ["https://example.com:65536"],
        ["https://example.com?"],
        ["https://example.com#"],
        ["https://example.com/"],
    ],
)
def test_invalid_origins_rejected(pulumi_mocks, origins):
    with pytest.raises(ValueError):
        deploy_invalid_origins(origins)
    assert pulumi_mocks.resources == []


def test_document_permission_is_scoped_and_archive_is_not_required():
    policy = json.loads(
        runtime_permission_policy(
            environment="test",
            region="ap-northeast-2",
            account_id="123456789012",
            document_arn="arn:aws:s3:::test-documents",
        )
    )
    serialized = json.dumps(policy)
    assert "GLACIER" not in serialized
    assert "s3:DeleteObjectVersion" in serialized
    assert "s3:PutBucketPolicy" not in serialized
    assert "quarantine/company-documents/*" in serialized
    assert "managed/company-documents/*" in serialized
    assert "ses:" not in serialized
