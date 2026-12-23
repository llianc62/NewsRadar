# 存量旧图片裸路径全量迁移实施文档

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 新增一次性 CLI `python -m cli migrate-legacy-image-paths [--apply] [--batch-size N] [--limit N]`：默认 dry-run，`--apply` 时把 `news_articles.content` 中所有可解析的旧裸图片目标 `images/<file>` 改写为 S3 实际存在的 `news/YYYY-MM-DD/images/<file>`，不改 `updated_at`；对改写前后 `content_hash` 变化的文章，按 `UPDATE news_distilled ... WHERE url=%s AND content_hash=old_hash` 原子守卫刷新原本新鲜的提炼行。

**Architecture:** 纯路径规则放 `news/image_paths.py`；`storage/postgres.py` 提供主键分页读取（5 字段，无 distilled JOIN）与带旧正文乐观锁的批量更新；`cli/image_origins.py` 复用 `S3Storage.list_all_keys("news/")` 构建文件名→日期集合索引并驱动迁移。默认每批 500 行单事务提交，可 `--limit` 小批量验证。

**Tech Stack:** Python >=3.12、psycopg2、boto3/S3、Typer、pytest、uv。

**Spec:** `docs/specs/2026-12-23-legacy-image-path-migration.md`（两份文档一起读；关联 Item #92）

## Global Constraints

- 不新增第三方依赖；测试命令 `uv run pytest -q`；不新增 skip/xfail。
- 只做一次性 CLI 迁移，不下载/删除图片、不改 `image_origins`、不改 `web/news.py` 渲染、不改下载队列/失败退避、不改 `content_hash` 公式、不新增表/迁移/定时任务。
- `news/image_paths.py` 必须导出：
  - `build_image_object_dates(keys: Iterable[str]) -> Dict[str, Set[str]]`，只收匹配 `^news/(\d{4}-\d{2}-\d{2})/images/(.+)$` 的 key，返回 `文件名 -> {日期字符串}`。
  - `choose_legacy_image_date(dates: Set[str], created_at: datetime, updated_at: datetime) -> Optional[str]`，优先级固定：`updated_at` 日期 → `created_at` 日期 → `created_at - 1 天` → `created_at + 1 天` → `None`。
  - `rewrite_legacy_image_paths(content: str, dates_by_name: Mapping[str, Set[str]], created_at: datetime, updated_at: datetime) -> Tuple[str, int, int]`，返回 `(new_content, rewritten_refs, unresolved_refs)`。
  - `created_at`/`updated_at` 列均 `TIMESTAMPTZ NOT NULL`，函数不做 NULL 分支。
- 锚定正则与详情页一致：Markdown 用 `r'(!\[[^\]]*\]\()([^\s)]+)([^)]*\))'`（目标 group(2)）；HTML 用 `r'(<img\b[^>]*?\bsrc=)(["\'])([^"\']+)(\2)'`（`re.IGNORECASE`，目标 group(3)）。HTML 的 `\bsrc=` 与渲染层逐字一致（会匹配 `data-src=`）是有意选择；改渲染正则时必须同步改 `rewrite_legacy_image_paths`。日期切分统一 `strftime("%Y-%m-%d")`（依赖 psycopg2 连接 `timezone=Asia/Shanghai`，与渲染层一致，不转 UTC）。只处理 target 以 `images/` 开头的图片目标；文件名是 `images/` 之后部分；命中替换 `news/{date}/images/{filename}`；未命中原样保留并累计 `unresolved_refs`；远程 URL、`/media/...`、已带日期 `news/...`、普通正文中的 `images/` 字符串不动。
- `storage/postgres.py` 新增：
  - `get_legacy_image_articles(self, after_id: int, limit: int) -> List[Tuple[int, str, datetime, datetime, str]]`，SQL `SELECT a.id, a.url, a.created_at, a.updated_at, a.content FROM news_articles a WHERE a.id > %s AND a.content LIKE %s ORDER BY a.id LIMIT %s`，参数 `(after_id, "%images/%", limit)`，返回 `(id, url, created_at, updated_at, content)`。
  - `apply_legacy_image_updates(self, updates: List[Tuple[int, str, str, Optional[str], Optional[str], Optional[str]]]) -> Tuple[int, int, List[int]]`；每项 `(article_id, old_content, new_content, url, old_hash, new_hash)`，`old_hash`/`new_hash` 为 `None` 时不更新 hash；同事务逐条 `UPDATE news_articles SET content = %s WHERE id = %s AND content = %s`（参数 `new_content, article_id, old_content`，SQL 绝不出现 `updated_at`）；仅当 `cur.rowcount == 1` 且 `old_hash is not None` 时执行 `UPDATE news_distilled SET content_hash = %s WHERE url = %s AND content_hash = %s`（参数 `new_hash, url, old_hash`）；文章 rowcount 为 0 时不更新 hash 并把 article_id 放入冲突列表；返回 `(articles_updated, hashes_updated, conflict_ids)`；空列表返回 `(0, 0, [])` 且不执行 SQL。**不做读时 distilled 存在/新鲜判断**（写时 `content_hash = old_hash` 原子守卫）。
- `cli/image_origins.py` 新增 `run_migrate_legacy_image_paths(pg: Any, storage: Any, apply: bool, batch_size: int = 500, limit: Optional[int] = None) -> dict` 与 Typer 命令 `migrate-legacy-image-paths`：
  - 先校验 `storage.list_all_keys` 可调用（否则 `RuntimeError(f"storage 不支持列举对象: {type(storage).__name__}")`），调用 `storage.list_all_keys("news/")`（抛异常或返回 `None` → `RuntimeError("S3 对象列举失败")`），`build_image_object_dates(keys)` 为空 → `RuntimeError("S3 未发现图片对象")`；任一情况都不得访问/写入 `pg`。
  - 从 `after_id=0` 循环；每轮 `take = batch_size if limit is None else min(batch_size, limit - scanned)`；若 `limit is not None and scanned >= limit` 结束；`rows = pg.get_legacy_image_articles(after_id, take)`；空列表结束；处理每批后 `after_id = rows[-1][0]`。
  - 每篇调用 `rewrite_legacy_image_paths`，累计 `scanned`、`unresolved_refs`；`new_content != content` 时构造更新项 `(id, content, new_content, url, old_hash, new_hash)`（`url` 取该行原 url）：若 `url` 非空，`old_hash = sha256((content or "")[:4000].encode("utf-8")).hexdigest()`、`new_hash = sha256(new_content[:4000].encode("utf-8")).hexdigest()`，仅当 `new_hash != old_hash` 时填这两个 hash，否则两个 hash 字段置 `None`；`url` 为空或 hash 不变同样两个 hash 字段置 `None`（`url` 字段保留原值）。
  - `apply=False`（dry-run）：不调用 `apply_legacy_image_updates`；`changed_articles += len(updates)`、`rewritten_refs += rewritten`、`hash_updates += sum(1 for u in updates if u[4] is not None)`、`conflicts = 0`、`applied = False`。
  - `apply=True`：仅当本批 `updates` 非空时调用 `pg.apply_legacy_image_updates(updates)` 得 `(articles_updated, hashes_updated, conflict_ids)`；`changed_articles += articles_updated`、`hash_updates += hashes_updated`、`conflicts += len(conflict_ids)`；`rewritten_refs` 只累加 article_id 不在 `conflict_ids` 中的文章的 `rewritten`；`applied = True`。
  - 返回 `{"scanned": int, "changed_articles": int, "rewritten_refs": int, "unresolved_refs": int, "hash_updates": int, "conflicts": int, "applied": bool}`。
  - 命令选项：`--apply` 布尔默认 `False`（不传只演练、传了才写库）；`--batch-size` int 默认 `500`、`min=1`；`--limit` Optional[int] 默认 `None`、`min=1`。流程 `load_config("config/config.yaml")` → 构造 `S3Storage(cfg.get("storage", {}).get("resource", {}))`（异常打印 `[LegacyImagePaths] S3 配置不可用: {e}` 并 `typer.Exit(code=1)`，不构造 PG）→ `PostgreSQL(cfg.get("postgresql", {}))` → `connect()` → `init_schema()` → `run_migrate_legacy_image_paths(pg, storage, apply=apply, batch_size=batch_size, limit=limit)` → 异常打印 `[LegacyImagePaths] 迁移失败: {e}` 并 `typer.Exit(code=1)` → `finally: pg.close()`。
  - 成功输出（`scanned` 为 `content LIKE '%images/%'` 超集口径，包含已带日期/远程 URL 等文章；改写与未解析只统计旧裸图片目标）：
    - dry-run：`[LegacyImagePaths] 演练：扫描 {scanned} 篇（LIKE 超集），待改写 {changed_articles} 篇，共 {rewritten_refs} 处，未解析 {unresolved_refs} 处，将尝试更新提炼 hash {hash_updates} 条（仅命中当前 hash 匹配的提炼行）（未写库，加 --apply 执行）`
    - apply：`[LegacyImagePaths] 已迁移：扫描 {scanned} 篇（LIKE 超集），改写 {changed_articles} 篇，共 {rewritten_refs} 处，未解析 {unresolved_refs} 处，实际更新提炼 hash {hash_updates} 行`
    - apply 且 `conflicts > 0` 再打印：`[LegacyImagePaths] 并发冲突 {conflicts} 篇，未覆盖新正文；可重跑补齐`（退出码仍 0）。
- 不连接真实 PostgreSQL/S3 做写入性操作（worker worktree 无 `.env`）；只跑单元测试。真实 dry-run/apply 与备份硬前置（spec §7：`pg_dump` 两表并验证 `pg_restore` 可恢复，先 `--limit 500` 再全量）由协调者合并后执行。
- 文档同步：`docs/crawler.md`、`docs/storage.md`、`CLAUDE.md` 写明 `migrate-legacy-image-paths` 命令与规则（含默认 dry-run、`--batch-size`/`--limit`、备份硬前置）。

## Review Focus

- **并发覆盖保护**：文章读取后被 crawler/同步改写时，`UPDATE ... WHERE id=%s AND content=%s` 命中 0 行，该文章与 hash 更新都跳过并计入 `conflicts`；测试钉在 Task 2（`rowcount=0`）与 Task 3（conflict 统计、`rewritten_refs` 不计冲突文章）。
- **stale 提炼行不被伪装新鲜**：迁移不读时预检，始终带 `old_hash = sha256(旧正文[:4000])`；`UPDATE news_distilled ... WHERE content_hash = old_hash` 在原本 stale 的行上 rowcount 0；测试钉在 Task 2（hash rowcount 0 不计入 `hashes_updated`）与 Task 3（apply 统计以返回 rowcount 为准）。
- **锚定改写不误伤**：正文散文里的 `images/a.jpg`、远程 URL 中 `/images/` 路径、已带日期路径保持原样，Markdown title/HTML 引号保留；测试钉在 Task 1。
- **S3 失败不写库**：`list_all_keys` 缺失/抛异常/返回 `None`/仅有非图片 key 时抛错，不调用 PG 读取/写入，CLI 退出码 1 且仍 `close()`；测试钉在 Task 3。
- **4000 字符 hash 边界**：图片引用位于第 4000 字符之后时正文改写但 hash 不变，更新项不携带 hash 更新；测试钉在 Task 3。

---

### Task 1: 纯函数：S3 key 日期索引与旧裸路径改写

**Files:**
- Create: `news/image_paths.py`
- Test: `tests/test_image_paths.py`

**Interfaces:**
- Consumes: 无（标准库 `re`、`datetime`、`typing`）
- Produces:
  - `build_image_object_dates(keys: Iterable[str]) -> Dict[str, Set[str]]`
  - `choose_legacy_image_date(dates: Set[str], created_at: datetime, updated_at: datetime) -> Optional[str]`
  - `rewrite_legacy_image_paths(content: str, dates_by_name: Mapping[str, Set[str]], created_at: datetime, updated_at: datetime) -> Tuple[str, int, int]`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_image_paths.py
from datetime import datetime
from news.image_paths import (
    build_image_object_dates,
    choose_legacy_image_date,
    rewrite_legacy_image_paths,
)


def test_build_image_object_dates_filters_and_groups():
    keys = [
        "news/2026-12-10/images/a.jpg",
        "news/2026-12-11/images/a.jpg",
        "news/2026-12-11/images/b.png",
        "news/other/images/c.jpg",
        "videos/2026-12-10/images/d.jpg",
        "news/2026-12-10/images/sub/e.png",
    ]
    assert build_image_object_dates(keys) == {
        "a.jpg": {"2026-12-10", "2026-12-11"},
        "b.png": {"2026-12-11"},
        "sub/e.png": {"2026-12-10"},
    }


def test_choose_legacy_image_date_priority():
    created = datetime(2026, 12, 10, 12, 0)
    updated = datetime(2026, 12, 11, 12, 0)
    assert choose_legacy_image_date(
        {"2026-12-09", "2026-12-10", "2026-12-11"}, created, updated
    ) == "2026-12-11"
    assert choose_legacy_image_date(
        {"2026-12-09", "2026-12-10"}, created, updated
    ) == "2026-12-10"
    assert choose_legacy_image_date(
        {"2026-12-09"}, created, updated
    ) == "2026-12-09"
    assert choose_legacy_image_date(
        {"2026-12-11"}, created, updated
    ) == "2026-12-11"
    assert choose_legacy_image_date(
        {"2026-12-11"}, created, datetime(2026, 12, 13, 12, 0)
    ) == "2026-12-11"
    assert choose_legacy_image_date({"2026-01-01"}, created, updated) is None
    assert choose_legacy_image_date(set(), created, updated) is None


def test_rewrite_legacy_image_paths_anchors_preserves_and_counts():
    created = datetime(2026, 12, 10)
    updated = datetime(2026, 12, 12)
    dates = {
        "a.jpg": {"2026-12-10"},
        "b.png": {"2026-12-12"},
        "c.jpg": {"2026-12-09"},
    }
    content = (
        '![a](images/a.jpg "title")\n'
        '<img alt="b" src="images/b.png">\n'
        "![c](images/c.jpg)\n"
        "![missing](images/missing.jpg)\n"
        "text images/a.jpg prose\n"
        "![remote](https://cdn/x/images/a.jpg)\n"
        "![dated](news/2026-12-10/images/a.jpg)\n"
        "![dup](images/a.jpg) ![dup2](images/a.jpg)"
    )
    new, rewritten, unresolved = rewrite_legacy_image_paths(
        content, dates, created, updated
    )
    assert '![a](news/2026-12-10/images/a.jpg "title")' in new
    assert '![c](news/2026-12-09/images/c.jpg)' in new
    assert '<img alt="b" src="news/2026-12-12/images/b.png">' in new
    assert "![missing](images/missing.jpg)" in new
    assert "text images/a.jpg prose" in new
    assert "![remote](https://cdn/x/images/a.jpg)" in new
    assert "![dated](news/2026-12-10/images/a.jpg)" in new
    assert "![dup](news/2026-12-10/images/a.jpg) ![dup2](news/2026-12-10/images/a.jpg)" in new
    assert rewritten == 5 and unresolved == 1
    assert rewrite_legacy_image_paths("plain", dates, created, updated) == ("plain", 0, 0)


def test_rewrite_legacy_image_paths_single_quote_html():
    dates = {"b.png": {"2026-12-12"}}
    created = datetime(2026, 12, 12)
    out = rewrite_legacy_image_paths(
        "<img src='images/b.png'>", dates, created, created
    )
    assert out == ("<img src='news/2026-12-12/images/b.png'>", 1, 0)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_image_paths.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'news.image_paths'`

- [ ] **Step 3: Implement `news/image_paths.py`**

实现三个签名（见 Interfaces）及模块级锚定正则（见 Global Constraints）。`choose_legacy_image_date` 将 `datetime` 转 `YYYY-MM-DD` 字符串后按优先级比较；`created_at` 前后 1 天用 `datetime.date + timedelta(days=...)` 计算。`rewrite_legacy_image_paths` 对 Markdown 目标 group(2)、HTML 目标 group(3) 做相同目标处理并保持其余分组原样，统计实际替换与未解析出现次数。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_image_paths.py -q`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add news/image_paths.py tests/test_image_paths.py
git commit -m "feat(image-paths): add legacy image path date resolver"
```

---

### Task 2: PostgreSQL 批量读取与乐观锁更新方法

**Files:**
- Modify: `storage/postgres.py`（在 `get_article_contents_for_image_seed` 之后、`list_failure_contexts` 之前插入两个方法，约 `:3543`）
- Test: `tests/test_postgres_legacy_image_migration.py`

**Interfaces:**
- Consumes: `PostgreSQL.get_conn()`（现有 context manager，自动 commit/rollback）
- Produces:
  - `PostgreSQL.get_legacy_image_articles(self, after_id: int, limit: int) -> List[Tuple[int, str, datetime, datetime, str]]`
  - `PostgreSQL.apply_legacy_image_updates(self, updates: List[Tuple[int, str, str, Optional[str], Optional[str], Optional[str]]]) -> Tuple[int, int, List[int]]`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_postgres_legacy_image_migration.py
from datetime import datetime


def test_get_legacy_image_articles_pages_by_id(db, mock_cursor):
    c_at = datetime(2026, 12, 10, 8, 0)
    u_at = datetime(2026, 12, 15, 8, 0)
    mock_cursor.fetchall.return_value = [
        (7, "https://e/1", c_at, u_at, "![x](images/a.jpg)")
    ]
    rows = db.get_legacy_image_articles(6, 500)
    assert rows == [
        (7, "https://e/1", c_at, u_at, "![x](images/a.jpg)")
    ]
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "SELECT a.id, a.url, a.created_at, a.updated_at, a.content" in sql
    assert "LEFT JOIN news_distilled" not in sql
    assert "a.id > %s" in sql and "a.content LIKE %s" in sql
    assert "ORDER BY a.id" in sql and "LIMIT %s" in sql
    assert params == (6, "%images/%", 500)


def test_apply_legacy_image_updates_optimistic_and_hash_guard(
    db, mock_pool, mock_conn, mock_cursor
):
    counts = iter([1, 1, 1, 0])  # art1 ok, hash1 ok, art2 ok, art3 conflict
    mock_cursor.execute.side_effect = lambda *a, **k: setattr(
        mock_cursor, "rowcount", next(counts)
    )
    ret = db.apply_legacy_image_updates([
        (1, "old1", "new1", "https://e/1", "old_h", "new_h"),
        (2, "old2", "new2", None, None, None),
        (3, "old3", "new3", "https://e/3", "old_h3", "new_h3"),
    ])
    assert ret == (2, 1, [3])
    calls = mock_cursor.execute.call_args_list
    assert calls[0].args == (
        "UPDATE news_articles SET content = %s WHERE id = %s AND content = %s",
        ("new1", 1, "old1"),
    )
    assert calls[1].args == (
        "UPDATE news_distilled SET content_hash = %s WHERE url = %s AND content_hash = %s",
        ("new_h", "https://e/1", "old_h"),
    )
    assert calls[2].args == (
        "UPDATE news_articles SET content = %s WHERE id = %s AND content = %s",
        ("new2", 2, "old2"),
    )
    assert calls[3].args == (
        "UPDATE news_articles SET content = %s WHERE id = %s AND content = %s",
        ("new3", 3, "old3"),
    )
    assert len(calls) == 4
    assert all("updated_at" not in c.args[0] for c in calls)
    assert mock_pool.getconn.call_count == 1
    assert mock_conn.commit.call_count == 1


def test_apply_legacy_image_updates_stale_hash_rowcount_zero(db, mock_cursor):
    counts = iter([1, 0])  # article updated, distilled hash row already stale
    mock_cursor.execute.side_effect = lambda *a, **k: setattr(
        mock_cursor, "rowcount", next(counts)
    )
    ret = db.apply_legacy_image_updates([
        (1, "old1", "new1", "https://e/1", "old_h", "new_h"),
    ])
    assert ret == (1, 0, [])
    sqls = [c.args[0] for c in mock_cursor.execute.call_args_list]
    assert sqls[1] == (
        "UPDATE news_distilled SET content_hash = %s WHERE url = %s AND content_hash = %s"
    )


def test_apply_legacy_image_updates_empty_is_noop(db, mock_cursor):
    assert db.apply_legacy_image_updates([]) == (0, 0, [])
    mock_cursor.execute.assert_not_called()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_postgres_legacy_image_migration.py -q`
Expected: FAIL with `AttributeError: 'PostgreSQL' object has no attribute 'get_legacy_image_articles'`

- [ ] **Step 3: Implement methods in `storage/postgres.py`**

按 Global Constraints 的签名、SQL 与参数顺序实现；两个 UPDATE 的 SQL 字符串必须按 Global Constraints 的单行原串写（测试为整串等值，勿照仓库其它处用三引号多行缩进）。`get_legacy_image_articles` 使用 `with self.get_conn()` + cursor，返回 list；`apply_legacy_image_updates` 空输入立即返回 `(0, 0, [])`，非空在单个 `with self.get_conn():` 的 cursor 循环内执行并用 `cur.rowcount` 累计，冲突 id 按输入顺序收集；hash UPDATE 的 `cur.rowcount==0` 不计入 `hashes_updated`（stale 守卫）；整个 batch 只开一次连接、只 commit 一次。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_postgres_legacy_image_migration.py -q`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py tests/test_postgres_legacy_image_migration.py
git commit -m "feat(storage): add legacy image migration batch queries"
```

---

### Task 3: CLI 迁移 helper 与 `migrate-legacy-image-paths` 命令

**Files:**
- Modify: `cli/image_origins.py`（顶部 import 增补；在文件末尾追加 helper 与命令）
- Test: `tests/test_cli_image_origins.py`（追加测试）

**Interfaces:**
- Consumes:
  - `news.image_paths.build_image_object_dates(keys) -> Dict[str, Set[str]]`
  - `news.image_paths.rewrite_legacy_image_paths(content, dates_by_name, created_at, updated_at) -> Tuple[str, int, int]`
  - `PostgreSQL.get_legacy_image_articles(after_id, limit)`、`PostgreSQL.apply_legacy_image_updates(updates)`
  - `S3Storage.list_all_keys(prefix)`、`load_config("config/config.yaml")`
- Produces:
  - `cli.image_origins.run_migrate_legacy_image_paths(pg: Any, storage: Any, apply: bool, batch_size: int = 500, limit: Optional[int] = None) -> dict`
  - Typer 命令 `migrate-legacy-image-paths --apply --batch-size N --limit N`

- [ ] **Step 1: Write failing tests**

```python
# 追加到 tests/test_cli_image_origins.py
import hashlib
from datetime import datetime
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner
from cli import app
from cli.image_origins import run_migrate_legacy_image_paths

def _h(s):
    return hashlib.sha256(s[:4000].encode("utf-8")).hexdigest()

C1 = "![a](images/a.jpg)"
C1N = "![a](news/2026-12-10/images/a.jpg)"
C2 = "![b](images/b.png)"
C2N = "![b](news/2026-12-12/images/b.png)"
C3 = "![r](https://cdn/x/images/q.jpg)"
C4 = "![m](images/missing.jpg)"
D10 = datetime(2026, 12, 10, 8, 0)
D12 = datetime(2026, 12, 12, 8, 0)
D15 = datetime(2026, 12, 15, 8, 0)
KEYS = ["news/2026-12-10/images/a.jpg", "news/2026-12-12/images/b.png"]
ROWS = [
    (1, "https://e/1", D10, D10, C1),
    (2, "https://e/2", D12, D15, C2),
    (3, "https://e/3", D10, D10, C3),
    (4, "https://e/4", D10, D10, C4),
]

class FakeMigratePg:
    def __init__(self, rows, conflict_ids=(), stale_urls=()):
        self.rows = list(rows)
        self.conflict_ids = set(conflict_ids)
        self.stale_urls = set(stale_urls)
        self.applied = []
        self.get_calls = []

    def get_legacy_image_articles(self, after_id, limit):
        self.get_calls.append((after_id, limit))
        return [r for r in self.rows if r[0] > after_id][:limit]

    def apply_legacy_image_updates(self, updates):
        self.applied.append(list(updates))
        conflicts = [u[0] for u in updates if u[0] in self.conflict_ids]
        ok = [u for u in updates if u[0] not in self.conflict_ids]
        hashes = sum(
            1 for u in ok
            if u[4] is not None and u[3] not in self.stale_urls
        )
        return len(ok), hashes, conflicts

def test_run_migrate_dry_run_counts_and_no_writes():
    pg = FakeMigratePg(ROWS)
    storage = FakeReconcileStorage(keys=KEYS)
    out = run_migrate_legacy_image_paths(pg, storage, apply=False, batch_size=2)
    assert out == {"scanned": 4, "changed_articles": 2, "rewritten_refs": 2,
                   "unresolved_refs": 1, "hash_updates": 2, "conflicts": 0,
                   "applied": False}
    assert pg.applied == []
    assert pg.get_calls == [(0, 2), (2, 2), (4, 2)]
    assert storage.calls == ["news/"]

def test_run_migrate_apply_payload_and_stale_hash_guard():
    pg = FakeMigratePg(ROWS, stale_urls={"https://e/2"})
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True, batch_size=2
    )
    assert out == {"scanned": 4, "changed_articles": 2, "rewritten_refs": 2,
                   "unresolved_refs": 1, "hash_updates": 1, "conflicts": 0,
                   "applied": True}
    assert len(pg.applied) == 1
    assert pg.applied[0] == [
        (1, C1, C1N, "https://e/1", _h(C1), _h(C1N)),
        (2, C2, C2N, "https://e/2", _h(C2), _h(C2N)),
    ]

def test_run_migrate_hash_boundary_after_4000_chars():
    content = "x" * 4000 + " ![a](images/a.jpg)"
    row = (1, "https://e/1", D10, D10, content)
    pg = FakeMigratePg([row])
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True
    )
    assert out["changed_articles"] == 1 and out["rewritten_refs"] == 1
    assert out["hash_updates"] == 0
    new_content = "x" * 4000 + " ![a](news/2026-12-10/images/a.jpg)"
    assert pg.applied == [[(1, content, new_content, "https://e/1", None, None)]]

def test_run_migrate_conflict_counts_skip_refs_and_conflicts():
    pg = FakeMigratePg(ROWS[:2], conflict_ids={2})
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True, batch_size=2
    )
    assert out == {"scanned": 2, "changed_articles": 1, "rewritten_refs": 1,
                   "unresolved_refs": 0, "hash_updates": 1, "conflicts": 1,
                   "applied": True}

def test_run_migrate_conflict_article_keeps_unresolved_count():
    content = C1 + " ![m](images/missing.jpg)"
    pg = FakeMigratePg(
        [(1, "https://e/1", D10, D10, content)], conflict_ids={1}
    )
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True
    )
    assert out == {"scanned": 1, "changed_articles": 0, "rewritten_refs": 0,
                   "unresolved_refs": 1, "hash_updates": 0, "conflicts": 1,
                   "applied": True}

def test_run_migrate_second_run_is_idempotent():
    rows2 = [
        (1, "https://e/1", D10, D10, C1N),
        (2, "https://e/2", D12, D15, C2N),
        (3, "https://e/3", D10, D10, C3),
        (4, "https://e/4", D10, D10, C4),
    ]
    pg = FakeMigratePg(rows2)
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=True
    )
    assert out == {"scanned": 4, "changed_articles": 0, "rewritten_refs": 0,
                   "unresolved_refs": 1, "hash_updates": 0, "conflicts": 0,
                   "applied": True}
    assert pg.applied == []

def test_run_migrate_limit_stops_pagination():
    pg = FakeMigratePg(ROWS)
    out = run_migrate_legacy_image_paths(
        pg, FakeReconcileStorage(keys=KEYS), apply=False,
        batch_size=2, limit=3,
    )
    assert pg.get_calls == [(0, 2), (2, 1)]
    assert out == {"scanned": 3, "changed_articles": 2, "rewritten_refs": 2,
                   "unresolved_refs": 0, "hash_updates": 2, "conflicts": 0,
                   "applied": False}

def test_run_migrate_storage_failures_raise_without_pg_calls():
    class NoList:
        pass
    cases = [
        (NoList(), "storage 不支持列举对象: NoList"),
        (FakeReconcileStorage(fail=True), "S3 对象列举失败"),
        (FakeReconcileStorage(raise_exc=True), "S3 对象列举失败"),
        (FakeReconcileStorage(keys=["news/notes.txt"]), "S3 未发现图片对象"),
    ]
    for storage, msg in cases:
        pg = FakeMigratePg(ROWS)
        try:
            run_migrate_legacy_image_paths(pg, storage, apply=True)
            raise AssertionError("should raise")
        except RuntimeError as e:
            assert str(e) == msg
        assert pg.get_calls == [] and pg.applied == []
```

CLI 接线与命令测试追加（复用 `patch`、`CliRunner`、`app`）：

```python
def test_migrate_command_default_dry_run_wiring():
    order = []
    pg = MagicMock()
    pg.connect.side_effect = lambda: order.append("connect")
    pg.init_schema.side_effect = lambda: order.append("init_schema")
    pg.close.side_effect = lambda: order.append("close")
    pg.get_legacy_image_articles.return_value = []
    storage = MagicMock()
    storage.list_all_keys.return_value = ["news/2026-12-10/images/a.jpg"]
    cfg = {"postgresql": {"host": "h"}, "storage": {"resource": {"endpoint_url": "e"}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg) as pg_cls, \
         patch("storage.files.S3Storage", return_value=storage) as s_cls, \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths"])
    assert result.exit_code == 0, result.output
    pg_cls.assert_called_once_with({"host": "h"})
    s_cls.assert_called_once_with({"endpoint_url": "e"})
    storage.list_all_keys.assert_called_once_with("news/")
    pg.get_legacy_image_articles.assert_called_once_with(0, 500)
    pg.apply_legacy_image_updates.assert_not_called()
    assert order == ["connect", "init_schema", "close"]
    assert "[LegacyImagePaths] 演练：扫描 0 篇（LIKE 超集）" in result.output
    assert "将尝试更新提炼 hash 0 条" in result.output

def test_migrate_command_apply_wiring_and_output():
    pg = MagicMock()
    row = (1, "https://e/1", D10, D10, C1)
    pg.get_legacy_image_articles.side_effect = [[row], []]
    pg.apply_legacy_image_updates.return_value = (1, 1, [])
    storage = MagicMock()
    storage.list_all_keys.return_value = KEYS
    cfg = {"postgresql": {"host": "h"}, "storage": {"resource": {"endpoint_url": "e"}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths", "--apply"])
    assert result.exit_code == 0, result.output
    pg.apply_legacy_image_updates.assert_called_once_with(
        [(1, C1, C1N, "https://e/1", _h(C1), _h(C1N))]
    )
    assert "[LegacyImagePaths] 已迁移：扫描 1 篇（LIKE 超集），改写 1 篇" in result.output
    assert "实际更新提炼 hash 1 行" in result.output

def test_migrate_command_passes_batch_size_and_limit():
    pg = MagicMock()
    pg.get_legacy_image_articles.return_value = []
    storage = MagicMock()
    storage.list_all_keys.return_value = KEYS
    cfg = {"postgresql": {"host": "h"}, "storage": {"resource": {"endpoint_url": "e"}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(
            app, ["migrate-legacy-image-paths", "--batch-size", "100", "--limit", "10"])
    assert result.exit_code == 0, result.output
    pg.get_legacy_image_articles.assert_called_once_with(0, 10)

def test_migrate_command_conflict_line():
    pg = MagicMock()
    pg.get_legacy_image_articles.side_effect = [
        [(1, "https://e/1", D10, D10, C1)], []]
    pg.apply_legacy_image_updates.return_value = (0, 0, [1])
    storage = MagicMock()
    storage.list_all_keys.return_value = KEYS
    cfg = {"postgresql": {}, "storage": {"resource": {}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths", "--apply"])
    assert result.exit_code == 0, result.output
    assert "[LegacyImagePaths] 并发冲突 1 篇" in result.output

def test_migrate_command_s3_config_error_and_list_failure():
    with patch("storage.files.S3Storage", side_effect=ValueError("missing")), \
         patch("storage.postgres.PostgreSQL") as pg_cls, \
         patch("cli.image_origins.load_config",
               return_value={"postgresql": {}, "storage": {}}):
        r = CliRunner().invoke(app, ["migrate-legacy-image-paths"])
    assert r.exit_code == 1 and "S3 配置不可用" in r.output
    pg_cls.assert_not_called()

    pg = MagicMock()
    storage = FakeReconcileStorage(raise_exc=True)
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config",
               return_value={"postgresql": {}, "storage": {"resource": {}}}):
        r = CliRunner().invoke(app, ["migrate-legacy-image-paths"])
    assert r.exit_code == 1 and "迁移失败" in r.output
    pg.close.assert_called_once()

def test_migrate_command_help():
    result = CliRunner().invoke(app, ["migrate-legacy-image-paths", "--help"])
    assert result.exit_code == 0
    assert "--apply" in result.output and "演练" in result.output
    assert "--limit" in result.output and "--batch-size" in result.output

def test_migrate_command_connect_failure_closes():
    pg = MagicMock()
    pg.connect.side_effect = RuntimeError("db down")
    storage = MagicMock()
    storage.list_all_keys.return_value = KEYS
    cfg = {"postgresql": {}, "storage": {"resource": {}}}
    with patch("storage.postgres.PostgreSQL", return_value=pg), \
         patch("storage.files.S3Storage", return_value=storage), \
         patch("cli.image_origins.load_config", return_value=cfg):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths"])
    assert result.exit_code == 1 and "迁移失败" in result.output
    pg.init_schema.assert_not_called()
    pg.close.assert_called_once()

def test_migrate_command_rejects_nonpositive_limits():
    for args in (["--limit", "0"], ["--batch-size", "0"]):
        result = CliRunner().invoke(app, ["migrate-legacy-image-paths", *args])
        assert result.exit_code != 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_cli_image_origins.py -q`
Expected: FAIL with `ImportError: cannot import name 'run_migrate_legacy_image_paths'`

- [ ] **Step 3: Implement in `cli/image_origins.py`**

顶部补 `import hashlib`、`from typing import Any, Dict, List, Optional, Set, Tuple`（按需）、`from news.image_paths import build_image_object_dates, rewrite_legacy_image_paths`。按 Global Constraints/Interfaces 实现 helper 与 Typer 命令；异常信息与输出文案逐字照抄。助手不做读时 `stored_hash` 预检，hash 候选仅据 `url` 非空且 `new_hash != old_hash`；`apply=False` 时 `hash_updates` 为候选条数、不调用 `apply_legacy_image_updates`；`apply=True` 时统计返回的实际 `articles_updated`/`hashes_updated`/冲突 id，记录每篇 `rewritten` 数并从 `rewritten_refs` 中扣除冲突文章；`limit` 截断逻辑按 Global Constraints。`from storage.files import S3Storage` 与 `from storage.postgres import PostgreSQL` 必须留在命令函数体内 import（别提到模块顶层，否则 patch 目标不生效）；`try:` 必须在 `pg.connect()` 之前开始，确保连接异常也走 `[LegacyImagePaths] 迁移失败` + `typer.Exit(code=1)` 且 `finally: pg.close()` 仍执行。命令选项：`apply: bool = typer.Option(False, "--apply", help="真正写入数据库；默认只演练(不写库)")`（文案需短，Typer/Rich help 在窄终端会截断）、`batch_size: int = typer.Option(500, "--batch-size", min=1, help="每批读取/提交行数")`、`limit: Optional[int] = typer.Option(None, "--limit", min=1, help="只扫描前 N 篇文章用于小批量验证")`，并透传给 helper。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_image_paths.py tests/test_postgres_legacy_image_migration.py tests/test_cli_image_origins.py -q`
Expected: all passed

- [ ] **Step 5: Commit**

```bash
git add cli/image_origins.py tests/test_cli_image_origins.py
git commit -m "feat(cli): add migrate-legacy-image-paths command"
```

---

### Task 4: 文档同步与全量回归

**Files:**
- Modify: `docs/crawler.md`（图片 pipeline 命令段，约 `:85-86`）
- Modify: `docs/storage.md`（约 `:66`、`:77`）
- Modify: `CLAUDE.md`（CLI 清单约 `:34`、命令示例约 `:95-100`、图片 pipeline 说明约 `:188-189`/`:234`）
- Test: 全量 `uv run pytest -q`

**Interfaces:**
- Consumes: Task 1-3 实现的命令与规则
- Produces: 文档与代码一致

- [ ] **Step 1: Update docs**

在 `docs/crawler.md` 图片 pipeline 命令段新增一条：`python -m cli migrate-legacy-image-paths [--apply] [--batch-size N] [--limit N]` 一次性把正文旧裸 `images/<file>` 改写为 S3 实际存在的 `news/YYYY-MM-DD/images/<file>`；不传 `--apply` 仅演练；`--limit` 可小批量验证；日期优先级 `updated_at`、`created_at`、`created_at - 1 天`、`created_at + 1 天`；S3 不存在的保持原样并报未解析数（动态口径，具体见 CLI 输出）；只改 `content`、不改 `updated_at`；对改写前后 `content_hash` 变化的文章按 `WHERE content_hash = old_hash` 原子守卫刷新 `news_distilled.content_hash`（不做读时预检）；旧正文乐观锁冲突跳过并报告；可重跑幂等；执行前必须完成 `news_articles`/`news_distilled` 备份并验证可恢复（`pg_dump -Fc`、`pg_restore` 到临时库核对）。同时在 `docs/crawler.md:82` 与 `CLAUDE.md:185` 的“不改写 content/updated_at/content_hash”处加半句“（一次性 `migrate-legacy-image-paths` 迁移 CLI 是存量旧正文的例外）”。

在 `docs/storage.md` 相关条目补充该 CLI 命令及“默认 dry-run、`--apply` 写库、按 `content` 旧值乐观锁、`content_hash = old_hash` 原子守卫、未解析保留、备份硬前置”的说明；在 `CLAUDE.md` 的 `image_origins.py` 命令注释、命令示例和图片 pipeline/旧路径说明中补上 `migrate-legacy-image-paths` 的入口与规则（与上面一致，不夸大；未解析数用动态口径，不写死 5）。

- [ ] **Step 2: Full test suite**

Run: `uv run pytest -q`
Expected: all pass（无 skip/xfail；记录输出摘要给报告）

- [ ] **Step 3: Commit**

```bash
git add docs/crawler.md docs/storage.md CLAUDE.md
git commit -m "docs: document legacy image path migration"
```

---

## 执行操作清单（合并后由协调者执行；worker 不连真实库，不执行）

- [ ] **Step 1: dry-run 与碰撞明细存档**
  - 先跑 `uv run python -m cli migrate-legacy-image-paths`，记录 `scanned / changed_articles / rewritten_refs / unresolved_refs / hash_updates`。
  - 另用只读核对脚本导出 **812 处同名碰撞明细**到文件（如 `/tmp/legacy-image-collision-YYYYMMDD.jsonl`）；必须在 `--apply` 之前完成，改写后无法再识别。CLI 不加此功能。具体只读步骤：
    1. DB 查询 `SELECT id, url, created_at, updated_at, content FROM news_articles WHERE content LIKE '%images/%';`，用与页面一致的 Markdown/HTML 目标正则提取旧裸 target，得到 `(article_id, created_at, updated_at, filename)`。
    2. 用 boto3 `list_objects_v2` paginator（`Prefix="news/"`，带 `Size`/`ETag`；`S3Storage.list_all_keys` 只有 key 不够）按正则 `^news/(\d{4}-\d{2}-\d{2})/images/(.+)$` 建 `filename -> [(date, size, etag)]`。
    3. 逐 target 计算：`updated_date` 日期目录 key 存在、`updated_date != created_date`、该 filename 的候选日期 ETag 去重数 `>= 2` → 884 处 / 696 篇；其中 `created_date` 目录存在且 ETag 与 `chosen (updated_date)` 不同 → 812 处 / 655 篇。
    4. 每行输出 JSON：`article_id, filename, created_date, updated_date, chosen_key, chosen_etag, created_key_or_null, created_etag_or_null, all_candidates[(date,size,etag)]`；落盘后报告计数并与基准 884/696/812/655 比对差异。
  - 独立 SQL 正则（不走 `rewrite_legacy_image_paths`）确认迁移前裸图片目标规模。

- [ ] **Step 2: 备份并验证可恢复（硬前置，未通过不得 apply）**
  - `pg_dump -h <host> -p <port> -U newsradar -d newsradar -Fc -t news_articles -t news_distilled -f /path/newsradar-image-migration-YYYYMMDD.dump`。
  - `pg_restore -l <dump>` 确认两表；`createdb newsradar_restore` 后 `pg_restore -h <host> -p <port> -U newsradar -d newsradar_restore -t news_articles -t news_distilled <dump>`，核对两张表行数与线上一致；确认磁盘余量（dump + WAL/表膨胀，GB 级）。
  - 建议离峰并暂停 daemon 或确认无抓取/同步写入。

- [ ] **Step 3: 小批量 apply**
  - `uv run python -m cli migrate-legacy-image-paths --limit 500 --apply`。
  - 核对输出计数、无冲突或冲突已报告；抽查受影响文章 `updated_at` 未变、正文路径 `news/YYYY-MM-DD/images/...`、详情页图片可开。

- [ ] **Step 4: 全量 apply 与验收**
  - `uv run python -m cli migrate-legacy-image-paths --apply`，记录输出。
  - 独立 SQL 正则验收：残留旧裸图片目标数与 dry-run 的 `unresolved_refs` 一致（当前基准 5 处/2 篇，以当次 dry-run 输出为准）；受影响文章 `updated_at` 未变；新鲜 `news_distilled.content_hash` 与新正文 `sha256(content[:4000])` 一致；抽查至少 2 篇原 404 文章 `/media/news/...` 返回 200。
  - 再跑 dry-run：`changed_articles == 0`、`hash_updates == 0`（`scanned` 仍为非 0，因 `LIKE '%images/%'` 超集）。
  - 回滚预案：暂停写入；**受影响 id 的来源 = 备份库 `newsradar_restore.news_articles` 与线上 `news_articles` 按 `id` join 后 `content` 不同且 `updated_at` 相同（相对备份未变）的行**（并取这些行 `url`）；只按这些 id 用备份的 `content` 回填并同步把对应 url 的 `news_distilled.content_hash` 恢复为备份值；不按文本反写迁移结果。
