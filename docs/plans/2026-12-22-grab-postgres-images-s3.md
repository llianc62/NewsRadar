# grab-one postgresql 图片下载改走 resource S3 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `grab-one -o postgresql --images` 在抓取/落库前校验 `storage.resource` S3 四项配置齐全，图片经 `Crawler.update_images` 默认 `_resource_storage` 上传 S3；缺配置明确报错退出；无 `--images` 不下载图片。

**Architecture:** 在 `cli/grab.py` 的 `grab_one` 里加一个前置校验（`POSTGRESQL + with_image` 时检查 `config["storage"]["resource"]` 四键全非空，否则 stderr 报错 `typer.Exit(1)`，发生在 `Crawler` 构造之前）；`else` 分支里 `POSTGRESQL` 的 `update_images` 调用不传 `image_storage`（走 `Crawler._resource_storage`），其余分支保持传 `LocalStorage`。

**Tech Stack:** Python >=3.12、typer、pytest、uv。

**Spec:** `docs/specs/2026-12-22-grab-postgres-images-s3.md`

## Global Constraints

- 校验键与报错：`config.get("storage", {}).get("resource", {})` 的 `endpoint_url`、`bucket_name`、`access_key_id`、`secret_access_key` 四项必须全非空；缺失时打印含 `storage.resource` 的错误到 stderr（`print(..., file=sys.stderr)`）并 `raise typer.Exit(code=1)`，且必须在 `Crawler(...)` 构造之前（无副作用）。
- `POSTGRESQL + --images`：调 `crawler.update_images(article_urls=[clean_url(url)], force=True)`，**不得**传 `image_storage`。
- `MARKDOWN` / `HTML` + `--images`：行为不变，仍传 `image_storage=LocalStorage(data_path)` 给 `crawler.fetch_with_local_images`。
- `POSTGRESQL` 不传 `--images`：行为不变（只 `crawler.fetch(...)`，不调 `update_images`）。
- `SQLITE` 分支与 `Crawler.update_images` 签名/默认值、web `/media/` 都不改；不新增 CLI 开关。
- 不回显/不硬编码任何真实 S3 密钥；测试用假值。

## Review Focus

- S3 配置四项只配了部分（如缺 `secret_access_key`）也必须报错退出、不构造 `Crawler`。→ Task 1 测试 `test_postgres_with_images_partial_s3_config_fails` 钉住。
- 无 S3 配置时必须在抓取/落库前失败，不能先 `fetch()` 再报错（否则 DB 已被写入/更新）。→ `crawler_cls.assert_not_called()` 钉住。
- `POSTGRESQL + --images` 的 `update_images` 调用 kwargs 必须没有 `image_storage`（否则仍可能传成 LocalStorage）。→ Task 1 测试断言 `"image_storage" not in call_args.kwargs`。
- `MARKDOWN + --images` 仍必须传 `LocalStorage` 实例，不能误走 S3 分支。→ Task 1 测试 `isinstance(kwargs["image_storage"], LocalStorage)` 钉住。
- `POSTGRESQL` 不带 `--images` 不得调用 `update_images`。→ Task 1 测试 `update_images.assert_not_called()` 钉住。

---

### Task 1: grab-one postgresql 图片存储分流与前置校验

**Files:**
- Modify: `cli/grab.py:34-62`（`grab_one` 函数体）
- Test: `tests/test_cli_grab.py`（新建）

**Interfaces:**
- Consumes: 现有 `config.load_config`、`news.crawler.Crawler`、`news.crawler.OutputStyle`、`utils.clean_url`、`storage.files.LocalStorage`。
- Produces: 无新公共接口；`grab_one` CLI 行为变化（POSTGRESQL+`--images` 走 resource S3；缺配置 exit code 1）。

- [ ] **Step 1: Write the failing tests**

创建 `tests/test_cli_grab.py`：

```python
"""cli grab-one：postgresql 图片走 resource S3 分流与前置校验测试。"""

from __future__ import annotations

from unittest.mock import MagicMock

from typer.testing import CliRunner

from cli import app
import cli.grab as grab_mod
from storage.files import LocalStorage
from utils import clean_url

URL = "https://example.com/a"
S3_CFG = {
    "storage": {
        "local": {"data_path": "output"},
        "resource": {
            "endpoint_url": "http://localhost:9000",
            "bucket_name": "newsradar",
            "access_key_id": "ak",
            "secret_access_key": "sk",
        },
    }
}


def _patch(monkeypatch, cfg):
    monkeypatch.setattr(grab_mod, "load_config", lambda path: cfg)
    crawler_cls = MagicMock(name="Crawler")
    crawler = crawler_cls.return_value
    monkeypatch.setattr(grab_mod, "Crawler", crawler_cls)
    return crawler_cls, crawler


def test_postgres_with_images_uses_resource_storage(monkeypatch):
    crawler_cls, crawler = _patch(monkeypatch, S3_CFG)
    result = CliRunner().invoke(
        app, ["grab-one", URL, "-o", "postgresql", "--images"])
    assert result.exit_code == 0, result.output
    crawler.fetch.assert_called_once_with(
        URL, grab_mod.OutputStyle.POSTGRESQL, with_content=True)
    crawler.update_images.assert_called_once_with(
        article_urls=[clean_url(URL)], force=True)
    assert "image_storage" not in crawler.update_images.call_args.kwargs
    crawler.close.assert_called_once()


def test_postgres_with_images_without_s3_fails_fast(monkeypatch):
    cfg = {"storage": {"local": {"data_path": "output"}, "resource": {}}}
    crawler_cls, _ = _patch(monkeypatch, cfg)
    result = CliRunner().invoke(
        app, ["grab-one", URL, "-o", "postgresql", "--images"])
    assert result.exit_code == 1
    assert "storage.resource" in result.output
    crawler_cls.assert_not_called()


def test_postgres_with_images_partial_s3_config_fails(monkeypatch):
    cfg = {"storage": {
        "local": {"data_path": "output"},
        "resource": {
            "endpoint_url": "http://localhost:9000",
            "bucket_name": "newsradar",
            "access_key_id": "ak",
        },
    }}
    crawler_cls, _ = _patch(monkeypatch, cfg)
    result = CliRunner().invoke(
        app, ["grab-one", URL, "-o", "postgresql", "--images"])
    assert result.exit_code == 1
    assert "storage.resource" in result.output
    crawler_cls.assert_not_called()


def test_postgres_without_images_skips_image_download(monkeypatch):
    crawler_cls, crawler = _patch(monkeypatch, {})
    result = CliRunner().invoke(app, ["grab-one", URL, "-o", "postgresql"])
    assert result.exit_code == 0, result.output
    crawler.fetch.assert_called_once_with(
        URL, grab_mod.OutputStyle.POSTGRESQL, with_content=True)
    crawler.update_images.assert_not_called()


def test_markdown_with_images_keeps_local_storage(monkeypatch):
    crawler_cls, crawler = _patch(monkeypatch, S3_CFG)
    result = CliRunner().invoke(
        app, ["grab-one", URL, "-o", "markdown", "--images"])
    assert result.exit_code == 0, result.output
    crawler.fetch_with_local_images.assert_called_once()
    args, kwargs = crawler.fetch_with_local_images.call_args
    assert args[0] == URL
    assert args[1] == grab_mod.OutputStyle.MARKDOWN
    assert kwargs["with_content"] is True
    assert isinstance(kwargs["image_storage"], LocalStorage)
    crawler.fetch.assert_not_called()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest -q tests/test_cli_grab.py`
Expected: FAIL — `test_postgres_with_images_without_s3_fails_fast` / `..._partial_s3_config_fails` 因 `Crawler` 被构造且 exit_code 为 0 而失败；`test_postgres_with_images_uses_resource_storage` 因 `update_images` kwargs 里带了 `image_storage` 而失败。

- [ ] **Step 3: Implement in `cli/grab.py`**

1. 在 `config = load_config("config/config.yaml")` 之后、`storage = LocalStorage(data_path)` / `crawler = Crawler(config=config)` 之前加入：

```python
    if output_style == OutputStyle.POSTGRESQL and with_image:
        resource_cfg = config.get("storage", {}).get("resource", {})
        required = ("endpoint_url", "bucket_name",
                    "access_key_id", "secret_access_key")
        if not all(resource_cfg.get(k) for k in required):
            print(
                "抓取失败: output_style=postgresql 下载图片需要配置 "
                "storage.resource S3（RESOURCE_S3_ENDPOINT_URL / "
                "RESOURCE_S3_BUCKET_NAME / RESOURCE_S3_ACCESS_KEY_ID / "
                "RESOURCE_S3_SECRET_ACCESS_KEY）",
                file=sys.stderr,
            )
            raise typer.Exit(code=1)
```

2. 把 `else` 分支里的 `update_images` 调用按输出模式分流：

```python
            if with_image:
                if output_style == OutputStyle.POSTGRESQL:
                    crawler.update_images(
                        article_urls=[clean_url(url)], force=True)
                else:
                    crawler.update_images(
                        article_urls=[clean_url(url)], force=True,
                        image_storage=storage)
```

3. 更新 `--images` option help 文案为：`"Download article images (markdown/html: local images/xxx; postgresql: requires storage.resource S3)"`，以及 docstring 中 `--images` 一行同步说明。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest -q tests/test_cli_grab.py`
Expected: `5 passed`。

- [ ] **Step 5: Run regression suite and record actual output**

Run: `uv run pytest -q`
Expected: 全部通过（integration 按仓库配置 deselected）；把实际 passed/deselected 数字写进提交说明与报告，不得照抄预填数字。

- [ ] **Step 6: Commit**

```bash
git add cli/grab.py tests/test_cli_grab.py
git commit -m "fix(cli): grab-one postgresql images go to resource S3, fail fast without S3 config"
```
