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
