# coding=utf-8
from unittest.mock import MagicMock
from storage.s3 import S3Client
from storage.files import S3Storage


def test_list_all_objects_concatenates_all_pages_and_returns_none_on_error():
    client = object.__new__(S3Client)
    client.bucket_name = "newsradar"
    paginator = MagicMock()
    paginator.paginate.return_value = [
        {"Contents": [{"Key": "news/2026-12-22/images/a.jpg"}]},
        {"Contents": [{"Key": "news/2026-12-22/images/b.jpg"}]},
    ]
    client._client = MagicMock()
    client._client.get_paginator.return_value = paginator
    assert client.list_all_objects("news/") == [
        "news/2026-12-22/images/a.jpg", "news/2026-12-22/images/b.jpg"]
    assert "MaxItems" not in str(paginator.paginate.call_args)
    client._client.get_paginator.side_effect = RuntimeError("list down")
    assert client.list_all_objects("news/") is None


def test_list_all_objects_mid_iteration_error_returns_none():
    client = object.__new__(S3Client)
    client.bucket_name = "newsradar"
    client._client = MagicMock()
    def gen():
        yield {"Contents": [{"Key": "news/2026-12-22/images/a.jpg"}]}
        raise RuntimeError("page 2 down")
    paginator = MagicMock()
    paginator.paginate.return_value = gen()
    client._client.get_paginator.return_value = paginator
    assert client.list_all_objects("news/") is None


def test_s3_storage_list_all_keys_delegates():
    storage = object.__new__(S3Storage)
    storage._s3 = MagicMock()
    storage._s3.list_all_objects.return_value = ["news/a/images/x.jpg"]
    assert storage.list_all_keys("news/") == ["news/a/images/x.jpg"]
    storage._s3.list_all_objects.assert_called_once_with("news/")
