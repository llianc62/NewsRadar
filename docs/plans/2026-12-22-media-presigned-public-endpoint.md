# 图片 presigned URL 增加浏览器可达 public endpoint 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `storage.resource` 新增 `public_endpoint_url`（env `RESOURCE_S3_PUBLIC_ENDPOINT_URL`，未配回退 `endpoint_url`），让 `/media/` 307 跳转的 presigned URL 用浏览器可达 host 签名，服务端其余 S3 操作仍走内部 endpoint。

**Architecture:** 配置层新增一个可选键；`S3Client` 构造时保持内部 client 不动，若 public endpoint 非空且与内部 endpoint 不同则另建一个仅用于 `generate_presigned_url` 的 boto3 client，`presigned_get_url` 改用该 client。`S3Storage`/`web/news.py` 无需改动，自动生效。

**Tech Stack:** Python >=3.12、boto3 / botocore、pytest、uv。

**Spec:** `docs/specs/2026-12-22-media-presigned-public-endpoint.md`

## Global Constraints

- 新增配置：`storage.resource.public_endpoint_url`，环境变量 `RESOURCE_S3_PUBLIC_ENDPOINT_URL`，优先级 env > YAML（写法与现有 resource 键一致：`_get_env_str("RESOURCE_S3_PUBLIC_ENDPOINT_URL") or resource.get("public_endpoint_url", "")`）。
- 非目标：不改 `web/news.py` 的 `/media/{path}` 路由与 307 行为；不改 `storage/files.py`；不改 `cli/grab.py`；不支持 public endpoint 相对路径或路径前缀。
- endpoint URL 规范化与现有 `endpoint_url` 相同：`strip()` 后无 `http://`/`https://` 前缀则补 `https://`。
- 回退语义：`public_endpoint_url` 为空，或规范化后与内部 `endpoint_url` 相同 → 不新建 client，复用内部 client，行为与现状完全一致。
- 构造失败 fail fast（不静默回退）。
- 本机部署值（部署时由协调者写入主 checkout 未跟踪的 `.env`，不进代码）：`RESOURCE_S3_PUBLIC_ENDPOINT_URL="http://127.0.0.1:9000"`。

## Review Focus

- `RESOURCE_S3_PUBLIC_ENDPOINT_URL=""`（空串）不得覆盖 YAML 里的 `public_endpoint_url`，两者都空时结果为 `""`。→ Task 1 配置测试覆盖。
- `public_endpoint_url` 与 `endpoint_url` 相同（或为空）时只能构造一个 boto3 client，不得额外 `head_bucket`。→ Task 2 测试覆盖。
- 非 presign 操作（`upload`/`object_exists`/`download`/`list_objects`）必须继续走内部 endpoint client，不能误用 public client。→ Task 2 测试断言 `upload`/`object_exists` 调用内部 mock。
- `public_endpoint_url` 不带 scheme 时按 `endpoint_url` 同规则补 `https://` 再用于签名/建 client。→ Task 2 测试覆盖。
- presign 失败时 `presigned_get_url` 仍返回 `None`（`S3Storage.get` 回退返回 path），错误处理不回退成内部 client 或抛异常。→ Task 2 测试覆盖。

---

### Task 1: 配置层新增 public_endpoint_url

**Files:**
- Modify: `config.py:222-233`（`_load_storage_config` 的 `resource` 分支）
- Modify: `config/config.yaml:315-321`（`storage.resource` 增加 `public_endpoint_url: ""`）
- Modify: `env.example`（`RESOURCE_S3_*` 段增加 `export RESOURCE_S3_PUBLIC_ENDPOINT_URL=""`）
- Test: `tests/test_storage_s3_public_endpoint.py`（新建）

**Interfaces:**
- Consumes: 现有 `config._get_env_str(key) -> str`、`config._load_storage_config(raw: Dict) -> Dict`。
- Produces: `_load_storage_config(raw)["resource"]["public_endpoint_url"]`（`str`，未配置为 `""`；该函数返回顶层即 `cloud`/`resource`，`["storage"]` 只是 `load_config` 的外层包装），供 Task 2 的 `init_by_config` 读取。

- [ ] **Step 1: Write the failing tests**

创建 `tests/test_storage_s3_public_endpoint.py`：

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest -q tests/test_storage_s3_public_endpoint.py -k public_endpoint`
Expected: FAIL — `KeyError: 'public_endpoint_url'`。

- [ ] **Step 3: Implement config key**

`config.py` `_load_storage_config` 的 `"resource": { ... }` 字典内新增（放在 `endpoint_url` 之后）：

```python
            "public_endpoint_url": _get_env_str("RESOURCE_S3_PUBLIC_ENDPOINT_URL")
            or resource.get("public_endpoint_url", ""),
```

`config/config.yaml` 的 `storage.resource` 在 `endpoint_url: ""` 下一行加：

```yaml
    public_endpoint_url: ""
```

`env.example` 在 `export RESOURCE_S3_ENDPOINT_URL=""` 下一行加：

```bash
export RESOURCE_S3_PUBLIC_ENDPOINT_URL=""
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest -q tests/test_storage_s3_public_endpoint.py -k public_endpoint`
Expected: `3 passed`。

- [ ] **Step 5: Commit**

```bash
git add config.py config/config.yaml env.example tests/test_storage_s3_public_endpoint.py
git commit -m "feat(storage): add resource.public_endpoint_url config"
```

---

### Task 2: S3Client presign 使用 public endpoint client

**Files:**
- Modify: `storage/s3.py:43-94`（`S3Client.__init__` 拆 client 构造 helper + 新增 `public_endpoint_url` 参数 + 选择 `_presign_client`）
- Modify: `storage/s3.py:267-291`（`presigned_get_url` 改用 `self._presign_client`）
- Modify: `storage/s3.py:292-310`（`init_by_config` 传入 `public_endpoint_url`）
- Test: `tests/test_storage_s3_public_endpoint.py`（追加）

**Interfaces:**
- Consumes: `_load_storage_config(raw)["resource"]["public_endpoint_url"]`（Task 1，`str`）。
- Produces:
  - `S3Client.__init__(endpoint_url: str, bucket_name: str, access_key_id: str, secret_access_key: str, region: str = "", max_connections: int = 8, public_endpoint_url: str = "")`
  - `S3Client.init_by_config(config: dict) -> Optional[S3Client]`（读取 `config.get("public_endpoint_url", "")`，必填校验只保留原 4 键）
  - `S3Client.presigned_get_url(key: str, expires_in: int = 604800) -> Optional[str]` 走 `_presign_client`
  - `S3Storage.get(path: str, expires_in: int = 604800) -> str` 行为自动改用 public host 签名 URL（`storage/files.py` 不改）

- [ ] **Step 1: Write the failing tests**

在 `tests/test_storage_s3_public_endpoint.py` 追加：

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest -q tests/test_storage_s3_public_endpoint.py -k "public_endpoint or presign or s3storage"`
Expected: FAIL — `TypeError: S3Client.__init__() got an unexpected keyword argument 'public_endpoint_url'`。

- [ ] **Step 3: Implement public presign client in `storage/s3.py`**

`S3Client.__init__` 签名末尾新增 `public_endpoint_url: str = ""`。拆出私有方法 `_build_client(self, endpoint_url: str, access_key_id: str, secret_access_key: str, region: str, max_connections: int, signature_version: str) -> Any`：按现有 `is_local` 逻辑（按传入的 endpoint host 判断）构造 `BotoConfig` 并返回 `boto3.client("s3", **client_kwargs)`。`__init__` 中：

1. 按现有规则规范化 `endpoint_url`；`self._client = self._build_client(endpoint_url, ...)`，`self._ensure_bucket()`。
2. 规范化 `public_endpoint_url`（非空时 `strip()` + 无 scheme 补 `https://`）；若非空且与内部 `endpoint_url` 不同，则 `self._presign_client = self._build_client(public_endpoint_url, ...)`，否则 `self._presign_client = self._client`。不 do `_ensure_bucket` on presign client。
3. 签名版本 `signature_version` 仍按内部 endpoint 现有规则判定一次并复用给两个 client；两个 client 用同一套 creds/region/addressing_style。在复用该值的代码处加一行注释：`# signature_version 按内部 endpoint 判定后复用；内部 http + public https 混合部署是已知边界，本次不改行为。`

`presigned_get_url` 中 `self._client.generate_presigned_url(...)` 改为 `self._presign_client.generate_presigned_url(...)`；其余错误处理不动。

`init_by_config` 的 `cls(...)` 调用追加 `public_endpoint_url=config.get("public_endpoint_url", "")`；`required` 列表保持原 4 键不变。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest -q tests/test_storage_s3_public_endpoint.py`
Expected: 全部 passed（9 passed）。

再跑相关既有测试回归：

Run: `uv run pytest -q tests/test_web_routes.py tests/test_delete.py tests/test_refetch.py tests/test_cloud_sync.py tests/test_crawler_stop.py`
Expected: 全部 passed。

- [ ] **Step 5: Commit**

```bash
git add storage/s3.py tests/test_storage_s3_public_endpoint.py
git commit -m "feat(storage): sign presigned media URLs with public endpoint"
```
