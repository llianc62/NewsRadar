# 图片映射定时对账改 CLI 手动检查 实施文档

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 移除 `update_images` 每轮 60 分钟的 S3 全量对账自愈，改由新 CLI 命令 `reconcile-image-origins`（默认最近 7 天、可传 `--days`）手动检查已映射图片是否在 S3 缺失并回置待下载。

**Architecture:** `news/crawler.py` 删 `_reconcile_image_origins` 与调用点；`storage/postgres.py` 的 `list_mapped_image_origins` 加可选 `days` 过滤；`cli/image_origins.py` 复用 `S3Storage.list_all_keys` 与现有 `clear_missing_image_origins`，新增 helper 与 Typer 命令。

**Tech Stack:** Python >=3.12、psycopg2、boto3/S3、Typer、pytest、uv。

**Spec:** `docs/specs/2026-12-23-image-origin-reconcile-cli.md`（两份文档一起读；取代 `docs/specs/2026-12-22-image-origin-map.md` 中定时对账条款）

## Global Constraints

- 不新增第三方依赖；测试命令 `uv run pytest -q`；不新增 skip/xfail。
- 定时 `update_images` 不得做任何 S3 列举/对账；`/media/` 路由不加检查、不改前端/模板；不改下载队列/失败退避/详情页渲染/正文零改动语义；不改 60 分钟 `ImageUpdate` 周期；不改 `backfill-image-origins`。
- 删除 `Crawler._reconcile_image_origins` 方法及 `update_images` 内调用那一行，grep `_reconcile_image_origins` 无残留引用。
- `PostgreSQL.list_mapped_image_origins(self, days: Optional[int] = None) -> List[Tuple[str, str]]`：`days is None` 不加时间过滤（向后兼容）；传入 `days` 时 SQL 追加 `AND updated_at >= NOW() - make_interval(days => %s)`，参数为 `days`；返回 `(original_url_hash, storage_key)`。
- 新 CLI 命令名 `reconcile-image-origins`；`--days` 默认 `7`、最小 `1`；help 文案必须写明过滤的是 `image_origins.updated_at`（最近一次写映射/回置时间），不是图片首次下载时间，老图需传更大 `--days`。
- CLI 流程：加载 `config/config.yaml`；`S3Storage(cfg.get("storage", {}).get("resource", {}))` 构造失败（`ValueError` 或缺配置）→ 打印错误并 `typer.Exit(code=1)`（不构造/不连接 PG）；`PostgreSQL(cfg.get("postgresql", {}))` → `pg.connect()` → `pg.init_schema()` → `run_reconcile_image_origins(pg, storage, days)`；异常打印错误并 `typer.Exit(code=1)`；`finally: pg.close()`；成功打印 `检查 N 行，缺失 M 行，回置待下载 K 行`。
- `run_reconcile_image_origins(pg: Any, storage: Any, days: int) -> dict`：`list_all_keys` 不存在 → 抛 `RuntimeError("storage 不支持列举对象: <类名>")`；`list_all_keys("news/")` 返回 `None` 或抛异常 → 抛 `RuntimeError("S3 对象列举失败")`；均不得调用 `clear_missing_image_origins`。成功返回 `{"checked": len(mapped), "missing": len(missing), "cleared": cleared}`，其中 `existing = {k for k in keys if "/images/" in k}`，`mapped = pg.list_mapped_image_origins(days) or []`，`missing = [h for h, k in mapped if k not in existing]`，`missing` 非空才调 `pg.clear_missing_image_origins(missing)`（否则 `cleared = 0`）。
- CLI 不立即下载、不碰 `news_articles`；回置行由下一轮 60 分钟 job 重下。
- 同步文档：`docs/crawler.md`、`docs/storage.md`、`CLAUDE.md`（如提及对账），并在 `docs/specs/2026-12-22-image-origin-map.md` 顶部加一行修订说明指向 `docs/specs/2026-12-23-image-origin-reconcile-cli.md`。

## Review Focus

- **定时不再 LIST**：`update_images` 完整轮次即使 storage 提供 `list_all_keys` 也不得调用，且无 `list_all_keys` 的 storage 仍正常下载待下载行（Task 1 测试断言 `list_calls == []`）。
- **CLI 失败不清映射**：`list_all_keys` 返回 `None`/抛异常/storage 无该方法时 `clear_missing_image_origins` 不被调用、命令退出码 1、`pg.close()` 仍执行（Task 1 测试）。
- **时间窗口口径**：`--days` 默认 7 且过滤 `image_origins.updated_at`；`list_mapped_image_origins(days=30)` SQL 精确带 `make_interval(days => %s)` 且参数 30；无参调用不带该过滤（Task 1 测试）。
- **S3 缺配置**：`resource` 不可用时 `S3Storage` 抛 `ValueError` → 退出码 1 且不连接 PG（Task 1 测试）。
- **include 帮助文案**：`reconcile-image-origins --help` 输出含 `updated_at` 窗口语义说明（Task 1 测试）。

---

### Task 1: 移除定时对账 + 新增 CLI 手动检查

**Files:**
- Modify: `news/crawler.py:1509-1542`（删除 `_reconcile_image_origins` 方法）、`:1625`（删除调用行）、`:1550` docstring（去掉 reconcile 字样）
- Modify: `storage/postgres.py:3500-3508`（`list_mapped_image_origins` 加 `days` 可选过滤）
- Modify: `cli/image_origins.py`（新增 `run_reconcile_image_origins` 与 `@app.command("reconcile-image-origins")`）
- Test: `tests/test_image_update.py`（删除 4 个 reconcile 用例、调整 scoped 用例、新增完整轮次不 LIST 用例）、`tests/test_postgres_image_origins.py`、`tests/test_cli_image_origins.py`

**Interfaces:**
- Consumes: `S3Storage.list_all_keys(prefix) -> Optional[List[str]]`、`PostgreSQL.list_mapped_image_origins(days=None)`、`PostgreSQL.clear_missing_image_origins(hashes)`、`load_config`、`PostgreSQL.init_schema/connect/close`。
- Produces: `cli.image_origins.run_reconcile_image_origins(pg: Any, storage: Any, days: int) -> dict`；命令 `reconcile-image-origins`。

- [ ] **Step 1: Write failing tests**

```python
# tests/test_image_update.py（替换原 4 个 reconcile 用例；其它用例保留）
def test_update_images_full_round_never_lists_s3(monkeypatch):
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    pg = FakeImagePg(pending=[{"original_url_hash": h, "original_url": url,
                               "referer": "https://e/1"}],
                     mapped=[(h, "news/2026-12-22/images/x.jpg")])
    storage = RecordingStorage(keys=["news/2026-12-22/images/x.jpg"])
    fake = FakeImageDownloader({url: _ok()})
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert storage.list_calls == []
    assert pg.cleared == []
    assert res["downloaded"] == 1 and res["applied"] == 1
    c.stop()

def test_update_images_full_round_works_without_list_all_keys(monkeypatch):
    url = "https://cdn/y.jpg"
    pg = FakeImagePg(pending=[{"original_url_hash": image_url_hash(url),
                               "original_url": url, "referer": "https://e/1"}])
    storage = NoListStorage()
    fake = FakeImageDownloader({url: _ok()})
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert res["downloaded"] == 1 and res["applied"] == 1
    c.stop()
```

```python
# tests/test_postgres_image_origins.py（追加）
def test_list_mapped_image_origins_days_filter(db, mock_cursor):
    mock_cursor.fetchall.return_value = [("h1", "news/2026-12-22/images/a.jpg")]
    assert db.list_mapped_image_origins(30) == [("h1", "news/2026-12-22/images/a.jpg")]
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "updated_at >= NOW() - make_interval(days => %s)" in sql
    assert params == (30,)
    db.list_mapped_image_origins()
    sql2 = mock_cursor.execute.call_args[0][0]
    assert "updated_at" not in sql2
```

```python
# tests/test_cli_image_origins.py（追加）
from cli.image_origins import run_reconcile_image_origins

class FakeReconcilePg:
    def __init__(self): self.cleared = []
    def list_mapped_image_origins(self, days):
        assert days == 7
        return [("h1", "news/2026-12-22/images/a.jpg"),
                ("h2", "news/2026-12-22/images/b.jpg")]
    def clear_missing_image_origins(self, hashes):
        self.cleared.append(list(hashes)); return len(hashes)

class FakeReconcileStorage:
    def __init__(self, keys=None, fail=False, raise_exc=False):
        self.keys = keys; self.fail = fail; self.raise_exc = raise_exc; self.calls = []
    def list_all_keys(self, prefix=""):
        self.calls.append(prefix)
        if self.raise_exc: raise RuntimeError("boom")
        if self.fail: return None
        return self.keys

def test_run_reconcile_resets_only_missing_rows():
    pg = FakeReconcilePg()
    storage = FakeReconcileStorage(keys=["news/2026-12-22/images/a.jpg"])
    out = run_reconcile_image_origins(pg, storage, 7)
    assert out == {"checked": 2, "missing": 1, "cleared": 1}
    assert pg.cleared == [["h2"]]
    assert storage.calls == ["news/"]

def test_run_reconcile_list_none_or_error_does_not_clear(monkeypatch):
    pg = FakeReconcilePg()
    for storage in (FakeReconcileStorage(fail=True), FakeReconcileStorage(raise_exc=True)):
        try:
            run_reconcile_image_origins(pg, storage, 7)
            raise AssertionError("should raise")
        except RuntimeError:
            pass
    assert pg.cleared == []
    class NoList: pass
    try:
        run_reconcile_image_origins(pg, NoList(), 7); raise AssertionError("should raise")
    except RuntimeError:
        pass
    assert pg.cleared == []
```

命令接线测试用 `CliRunner().invoke(app, ["reconcile-image-origins"])`，patch `storage.postgres.PostgreSQL`、`storage.files.S3Storage`、`cli.image_origins.load_config`（返回 `{"postgresql": {"host": "h"}, "storage": {"resource": {"endpoint_url": "e"}}}`）；断言：`list_mapped_image_origins` 收到 `7`；`connect`→`init_schema`→`close` 顺序；exit 0 且输出含 `检查 2 行` 等；`--days 30` 传 30；`S3Storage` 构造抛 `ValueError` 时 exit 1 且 PG 未被构造；`list_all_keys` 抛错时 exit 1、`close` 已调用；`reconcile-image-origins --help` 输出含 `updated_at`。

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_image_update.py tests/test_postgres_image_origins.py tests/test_cli_image_origins.py -q`
Expected: FAIL（新用例引用未实现 helper / 旧 reconcile 测试仍过但新断言失败）

- [ ] **Step 3: Implement**

1. `news/crawler.py` 删除 `_reconcile_image_origins` 方法与 `update_images` 内调用行；更新 docstring。
2. `storage/postgres.py` 改 `list_mapped_image_origins` 加 `days: Optional[int] = None` 与 SQL 过滤。
3. `cli/image_origins.py` 新增 helper 与命令（按 Global Constraints 流程；import 用函数内 `from storage.files import S3Storage` / `from storage.postgres import PostgreSQL`，便于测试 patch `storage.files.S3Storage` / `storage.postgres.PostgreSQL`）。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_image_update.py tests/test_postgres_image_origins.py tests/test_cli_image_origins.py -q`
Expected: all pass

- [ ] **Step 5: 检查无残留引用**

Run: `grep -rn "_reconcile_image_origins" news storage cli tests docs | head`
Expected: 无输出（旧 plan/spec 历史文档若提及需用 grep 复核：仅允许不涉及代码引用的说明；`news/crawler.py` 必须无残留）

- [ ] **Step 6: Commit**

```bash
git add news/crawler.py storage/postgres.py cli/image_origins.py tests/test_image_update.py tests/test_postgres_image_origins.py tests/test_cli_image_origins.py
git commit -m "refactor(image-origins): move S3 reconcile from scheduled job to CLI"
```

---

### Task 2: 文档同步与全量回归

**Files:**
- Modify: `docs/crawler.md`、`docs/storage.md`、`CLAUDE.md`（如提及定时对账）、`docs/specs/2026-12-22-image-origin-map.md`（顶部修订说明）
- Test: 全量 `uv run pytest -q`

**Interfaces:**
- Consumes: Task 1 产出。
- Produces: 文档与代码一致。

- [ ] **Step 1: 更新文档**

`docs/crawler.md`：删除每轮 60 分钟 S3 对账/自愈描述；写明定时只消费待下载队列；新增 `python -m cli reconcile-image-origins [--days N]` 手动检查说明（默认 7 天、按 `image_origins.updated_at`、缺失回置待下载由下轮 job 重下）。`docs/storage.md`：`list_mapped_image_origins(days=None)` 可选过滤说明。`CLAUDE.md`：如有“每轮对账”描述同步。`docs/specs/2026-12-22-image-origin-map.md` 顶部加：`> 2026-12-23 修订：定时 S3 全量对账自愈已移除，改为 CLI 手动检查；以 docs/specs/2026-12-23-image-origin-reconcile-cli.md 为准。`

- [ ] **Step 2: 全量测试**

Run: `uv run pytest -q`
Expected: all pass（无新增 skip/xfail；输出摘要写进完成报告）

- [ ] **Step 3: Commit**

```bash
git add docs/crawler.md docs/storage.md CLAUDE.md docs/specs/2026-12-22-image-origin-map.md
git commit -m "docs: document image-origins CLI reconcile and remove periodic reconcile"
```
