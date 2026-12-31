from io import BytesIO
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from storage.files import LocalStorage, S3Storage
from storage.s3 import S3Client


def test_local_storage_round_trip_bytes(tmp_path):
    st = LocalStorage(str(tmp_path))
    st.save(b"secret-bytes", "agent/owner/1/x/tool_result.txt")
    assert st.get_bytes("agent/owner/1/x/tool_result.txt") == b"secret-bytes"
    assert st.delete("agent/owner/1/x/tool_result.txt") is True
    assert st.exists("agent/owner/1/x/tool_result.txt") is False
    assert st.delete("agent/owner/1/x/tool_result.txt") is False
    with pytest.raises(FileNotFoundError):
        st.get_bytes("agent/owner/1/x/missing.txt")


def test_s3_client_get_bytes_and_delete_object():
    client = object.__new__(S3Client)
    client.bucket_name = "newsradar"
    client._client = MagicMock()
    client._client.get_object.return_value = {"Body": BytesIO(b"payload")}
    assert client.get_bytes("agent/owner/1/x.txt") == b"payload"
    client._client.get_object.assert_called_once_with(
        Bucket="newsradar", Key="agent/owner/1/x.txt")

    assert client.delete_object("agent/owner/1/x.txt") is True
    client._client.delete_object.assert_called_once_with(
        Bucket="newsradar", Key="agent/owner/1/x.txt")


def test_s3_client_delete_missing_returns_false():
    client = object.__new__(S3Client)
    client.bucket_name = "newsradar"
    client._client = MagicMock()
    client._client.delete_object.side_effect = ClientError(
        {"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "DeleteObject")
    assert client.delete_object("missing") is False


def test_s3_storage_delegates_get_bytes_and_delete():
    storage = object.__new__(S3Storage)
    storage._s3 = MagicMock()
    storage._s3.get_bytes.return_value = b"data"
    storage._s3.delete_object.return_value = True
    assert storage.get_bytes("agent/a.txt") == b"data"
    assert storage.delete("agent/a.txt") is True
    storage._s3.get_bytes.assert_called_once_with("agent/a.txt")
    storage._s3.delete_object.assert_called_once_with("agent/a.txt")
