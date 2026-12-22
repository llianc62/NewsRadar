"""storage.resource.public_endpoint_url 配置读取与 presigned URL public host 测试。"""

from __future__ import annotations

import pytest

from config import _load_storage_config


def test_public_endpoint_from_env_overrides_yaml(monkeypatch):
    monkeypatch.setenv("RESOURCE_S3_PUBLIC_ENDPOINT_URL", "http://127.0.0.1:9000")
    raw = {"storage": {"resource": {"public_endpoint_url": "https://ignored.example"}}}
    cfg = _load_storage_config(raw)
    assert cfg["resource"]["public_endpoint_url"] == "http://127.0.0.1:9000"


def test_public_endpoint_from_yaml_when_env_empty(monkeypatch):
    monkeypatch.setenv("RESOURCE_S3_PUBLIC_ENDPOINT_URL", "")
    raw = {"storage": {"resource": {"public_endpoint_url": "https://img.example.com"}}}
    cfg = _load_storage_config(raw)
    assert cfg["resource"]["public_endpoint_url"] == "https://img.example.com"


def test_public_endpoint_defaults_to_empty(monkeypatch):
    monkeypatch.delenv("RESOURCE_S3_PUBLIC_ENDPOINT_URL", raising=False)
    cfg = _load_storage_config({})
    assert cfg["resource"]["public_endpoint_url"] == ""


from unittest.mock import MagicMock, patch

from storage.files import S3Storage
from storage.s3 import S3Client


def _mock_boto_factory(created, presigned_url="http://127.0.0.1:9000/signed"):
    def _factory(*args, **kwargs):
        c = MagicMock()
        c.head_bucket.return_value = {}
        c.generate_presigned_url.return_value = presigned_url
        created.append((kwargs, c))
        return c
    return _factory


def test_public_endpoint_used_for_presign_only():
    created = []
    with patch("storage.s3.boto3.client", side_effect=_mock_boto_factory(created)):
        client = S3Client(
            "http://localhost:9000", "newsradar", "ak", "sk",
            public_endpoint_url="http://127.0.0.1:9000",
        )
        url = client.presigned_get_url("news/x.png")
        client.object_exists("news/x.png")
        client.upload(b"data", "news/x.png")
    assert [k["endpoint_url"] for k, _ in created] == [
        "http://localhost:9000", "http://127.0.0.1:9000",
    ]
    internal, public = created[0][1], created[1][1]
    assert url == "http://127.0.0.1:9000/signed"
    public.generate_presigned_url.assert_called_once_with(
        "get_object", Params={"Bucket": "newsradar", "Key": "news/x.png"}, ExpiresIn=604800,
    )
    internal.generate_presigned_url.assert_not_called()
    internal.head_object.assert_called_once_with(Bucket="newsradar", Key="news/x.png")
    public.head_object.assert_not_called()
    internal.put_object.assert_called_once()
    public.put_object.assert_not_called()


def test_no_public_endpoint_reuses_internal_client():
    created = []
    with patch("storage.s3.boto3.client", side_effect=_mock_boto_factory(created)):
        client = S3Client("http://localhost:9000", "newsradar", "ak", "sk")
        url = client.presigned_get_url("k")
    assert len(created) == 1
    assert url == "http://127.0.0.1:9000/signed"


def test_same_public_endpoint_reuses_internal_client():
    created = []
    with patch("storage.s3.boto3.client", side_effect=_mock_boto_factory(created)):
        S3Client(
            "http://localhost:9000", "newsradar", "ak", "sk",
            public_endpoint_url="http://localhost:9000",
        )
    assert len(created) == 1


def test_public_endpoint_scheme_normalized():
    created = []
    with patch("storage.s3.boto3.client", side_effect=_mock_boto_factory(created)):
        S3Client(
            "http://localhost:9000", "newsradar", "ak", "sk",
            public_endpoint_url="127.0.0.1:9000",
        )
    assert created[1][0]["endpoint_url"] == "https://127.0.0.1:9000"


def test_presign_failure_returns_none():
    created = []
    with patch("storage.s3.boto3.client", side_effect=_mock_boto_factory(created)):
        client = S3Client(
            "http://localhost:9000", "newsradar", "ak", "sk",
            public_endpoint_url="http://127.0.0.1:9000",
        )
        created[1][1].generate_presigned_url.side_effect = Exception("boom")
        assert client.presigned_get_url("k") is None


def test_s3storage_get_returns_public_host_url():
    created = []
    cfg = {
        "endpoint_url": "http://localhost:9000",
        "public_endpoint_url": "http://127.0.0.1:9000",
        "bucket_name": "newsradar",
        "access_key_id": "ak",
        "secret_access_key": "sk",
    }
    with patch("storage.s3.boto3.client", side_effect=_mock_boto_factory(created)):
        url = S3Storage(cfg).get("news/x.png")
    assert url == "http://127.0.0.1:9000/signed"
    assert created[1][0]["endpoint_url"] == "http://127.0.0.1:9000"
