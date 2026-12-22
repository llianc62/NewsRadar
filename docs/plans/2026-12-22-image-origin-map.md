# 图片原始 URL 映射表与自动补图（image_origins）实施文档

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 按设计文档实现 `image_origins` 映射表：文章落库时登记远程图片 URL、图片 job 消费待下载队列并每轮 S3 对账自愈、详情页渲染时查表把远程图换成 `/media/{storage_key}`，全程不改 `news_articles.content` / `updated_at` / `content_hash`。

**Architecture:** 共享 `news/image_urls.py` 提供归一化/hash/锚定提取与替换；`storage/postgres.py` 新增 `image_origins` 表、写入登记（`save_news_data` 逐页同事务 + `update_article_*`）与读写方法；`Crawler.update_images` 从“扫正文改写”改为“对账 + 消费 `storage_key IS NULL` 队列 + 限定调用”；`web/news.py` 详情路由在现有 `_resolve_image_paths` 前查表替换。

**Tech Stack:** Python >=3.12、psycopg2、boto3/S3（MinIO）、FastAPI/Jinja2、Typer、pytest、uv。

**Spec:** `docs/specs/2026-12-22-image-origin-map.md`（两份文档一起读）

## Global Constraints

- 不新增第三方依赖；测试命令 `uv run pytest -q`（`pyproject.toml` 默认 `-m 'not integration'`）；不得新增 skip/xfail。
- 命名写死：表 `image_origins`，列 `original_url_hash CHAR(64) PRIMARY KEY`、`original_url TEXT NOT NULL`、`storage_key TEXT NULL`、`referer TEXT NOT NULL DEFAULT ''`、`created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`、`updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`；索引 `idx_image_origins_pending ON image_origins (created_at) WHERE storage_key IS NULL`、`idx_image_origins_storage_key ON image_origins (storage_key)`。
- URL 工具函数名：`normalize_image_url`、`image_url_hash`、`extract_remote_image_urls`、`replace_remote_image_urls`，统一在 `news/image_urls.py` 定义；登记、渲染替换、`failed_tasks` 比对三处必须 import 同一函数，禁止任何一处内联重写。
- 归一规则：strip 首尾空白 → `html.unescape`（`&amp;`→`&`）→ `//host/...` 补 `https://` → 丢弃 `#fragment`；query 原样保留（不排序、不删参数、不改编码）；`http://` 与 `https://` 不合并；host 不做大小写归一。
- 共享提取/替换都跳过 ``` 围栏代码块（复用 `news.parser.quality.strip_fenced_blocks` 语义）且只在图片目标位置匹配；HTML 属性用 `(?<![-\w])src=`（禁止 `\bsrc=`）；Markdown 只匹配 `![...](url)` 图片语法，不碰普通链接。
- 正文零改动：图片 job（含对账、下载成功/失败）不得 UPDATE `news_articles` 任何列（`content`、`updated_at`、`content_hash`），不得调用 `apply_image_updates`、`rewrite_article_image_content`、`find_articles_by_image_urls`、`_scan_image_articles`；旧函数保留不删。
- 登记事务：`save_news_data` 必须与**那一页**正文 INSERT 在同一个 `with conn:` 块内登记（psycopg2 `with conn:` 是整事务提交/回滚，不是 savepoint）；登记异常包装为 `ImageOriginRegistrationError`（非 `psycopg2.Error` 子类）重抛，不得被 `except psycopg2.Error` 的 100→10→1 降级吞掉；该页正文随异常回滚。
- 登记只针对本次实际写入正文的行（插入 / hotlist 与 RSS 旧正文为空的回填 / manual 覆盖）；RSS 旧正文非空（即使新旧内容相同）不登记，不能靠 `content` 相等判定。
- 下载：`Referer` 取首次登记行的 `referer`（空串不发头）；`failed_tasks(image_download)` 的 `context.url` 写归一化 URL，context 含 `url`、`article_url`（=referer）、`target_dir`、`error`、`error_kind`；历史未归一化 `failed_tasks` 先 `normalize_image_url` 再比对；同一归一 URL 多条历史 pending/failed 行成功后全部标 completed；到期任务对应行已有 `storage_key` 直接标 completed 不下载；无对应 `image_origins` 行的到期任务忽略、等 7 天清理。
- S3 对账只在完整周期轮次（`article_urls is None`）执行：全量分页 LIST（不截断）；LIST 返回失败（`None`）必须跳过对账不清任何 `storage_key`；storage 没有 `list_all_keys`（如 `LocalStorage`）跳过并记日志；对健康行不写库；缺失行 `UPDATE image_origins SET storage_key = NULL, updated_at = NOW()`。
- `update_images(article_urls=None, force=False, image_storage=None)` 签名保持；限定调用跳过对账，先从限定文章已落库 `content` 对 URL 做幂等登记再加队列/消费；`force=True` 时无视已有 `storage_key` 重下并更新。**`force` 仅在限定调用（`article_urls` 非 None）生效；完整周期轮次传 `force=True` 时忽略并记日志（不解除 blocked、不重下已映射行）。**
- 日志约定：`web/news.py` 新增 `logger = logging.getLogger(__name__)` 并用 `logger.warning`；`news/crawler.py` 已有 `logger`（:26），对账/跳过等告警用 `logger.warning`。
- `update_images` 返回四键：`scanned`=本轮选中的候选行数，`downloaded`=下载保存成功数，`failed`=下载或保存失败数，`applied`=成功写入/更新 `storage_key` 的行数（≤downloaded）；对账数量只记日志。
- 详情页：查映射异常只记 warning 原样渲染（不 500）；正文无远程图片 URL 不发查询；现有 `_resolve_image_paths` 逻辑不改，执行顺序是先映射替换再 `_resolve_image_paths`。
- 首次种子 CLI 只登记 `updated_at >= NOW() - make_interval(days => %s)` 且 `content <> ''` 的文章，幂等 `ON CONFLICT DO NOTHING`，不挂每轮 job。
- 不改前端模板/CSS/JS、不改 SQLite、不改 `cli/grab.py` 调用参数、不改 `config/config.yaml` 周期配置；`docs/crawler.md`、`docs/storage.md`、`docs/web.md`、`CLAUDE.md` 在 Task 8 同步。

## Review Focus

- **逐页登记失败**：mock 登记插入抛 `psycopg2.Error` 时，该页正文 INSERT 一起回滚、`save_news_data` 抛出 `ImageOriginRegistrationError`，不得走 100→10→1 降级被计成 `skipped`（Task 3 测试用记录型 fake conn 断言 `__exit__` 收到异常且 `execute_values` 只调一次）。
- **RSS 冲突分支**：旧 `content` 非空且本次新内容恰好相同（重抓 RSS 常态）不登记；旧 `content` 为空/NULL 的冲突回填必须登记（Task 3 参数化矩阵与 `_query_rss_old_content_state` 测试）。
- **S3 对账失败**：`list_all_keys` 返回 `None` 时不得清空任何 `storage_key`；`LocalStorage` 无列举能力跳过不报错（Task 5 测试）。
- **渲染查表失败**：`db.get_image_local_keys` 抛异常时详情页返回 200 且保留远程 `<img src="https://...">`（Task 6 测试 + `_apply_image_origin_map` 单测）。
- **限定 `grab --images`**：映射表里没有该文章 URL 的行时先幂等登记再下载；且不得触发全量 S3 LIST（Task 5 测试断言 `list_all_keys` 未被调用）。

---

### Task 1: 共享 URL 工具模块与提取委托

**Files:**
- Create: `news/image_urls.py`
- Modify: `news/crawler.py:29`（imports）、`news/crawler.py:1311-1329`（`_extract_image_urls` 改为委托 `extract_remote_image_urls`）
- Test: `tests/test_image_urls.py`（新建）；回归 `tests/test_crawler_images.py`

**Interfaces:**
- Consumes: `news.parser.quality.is_valid_media_url`、`strip_fenced_blocks`。
- Produces:
  - `normalize_image_url(raw: str) -> str`
  - `image_url_hash(canonical_url: str) -> str`（`hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()`）
  - `extract_remote_image_urls(content: str) -> List[str]`（按出现顺序、保留重复、只含远程 `http(s)://`/`//`，跳过围栏代码块，HTML 用 `(?<![-\w])src=`）
  - `replace_remote_image_urls(content: str, replacements: Dict[str, str]) -> str`（仅替换图片目标位置里**精确等于** `replacements` 键的原始 URL；保留 Markdown 标题后缀、引号、HTML 其他属性；围栏内不替换；普通 Markdown 链接不替换）

- [ ] **Step 1: Write failing tests**

```python
# tests/test_image_urls.py
from news.image_urls import (
    normalize_image_url, image_url_hash,
    extract_remote_image_urls, replace_remote_image_urls,
)

def test_normalize_keeps_query_and_drops_fragment():
    raw = "  //cdn.x/a.png?imageView2/2/w/1000&q=85#frag "
    assert normalize_image_url(raw) == "https://cdn.x/a.png?imageView2/2/w/1000&q=85"

def test_normalize_unescapes_html_entity():
    assert normalize_image_url("https://x/a.png?a=1&amp;b=2") == "https://x/a.png?a=1&b=2"

def test_hash_distinguishes_scheme_and_matches_protocol_relative():
    a = image_url_hash(normalize_image_url("http://x/a.jpg"))
    b = image_url_hash(normalize_image_url("https://x/a.jpg"))
    c = image_url_hash(normalize_image_url("//x/a.jpg"))
    assert len(c) == 64 and a != b and b == c

def test_extract_remote_image_urls_skips_fences_and_data_src():
    md = ('![](https://x/b.jpg)\n```html\n<img src="https://x/a.jpg">\n```\n'
          '<img data-src="https://x/d.jpg" src="//x/c.png">')
    assert extract_remote_image_urls(md) == ["https://x/b.jpg", "//x/c.png"]

def test_replace_remote_image_urls_anchored_and_fence_safe():
    md = ('<img data-src="https://x/a.jpg" src="https://x/a.jpg">\n'
          '![t](https://x/a.jpg "title")\n[link](https://x/a.jpg)\n'
          '```\n![f](https://x/a.jpg)\n```')
    out = replace_remote_image_urls(
        md, {"https://x/a.jpg": "/media/news/2026-12-22/images/a.jpg"})
    assert '<img data-src="https://x/a.jpg" src="/media/news/2026-12-22/images/a.jpg">' in out
    assert '![t](/media/news/2026-12-22/images/a.jpg "title")' in out
    assert '[link](https://x/a.jpg)' in out
    assert '```\n![f](https://x/a.jpg)\n```' in out
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_image_urls.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'news.image_urls'`

- [ ] **Step 3: Implement `news/image_urls.py` and delegate `Crawler._extract_image_urls`**

`Crawler._extract_image_urls` 保留为 `@staticmethod` 包装并直接 `return extract_remote_image_urls(markdown)`；`tests/test_crawler_images.py`、`tests/test_image_update.py::test_extract_image_urls_skips_fenced_code_and_invalid` 结果不变。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_image_urls.py tests/test_crawler_images.py -q`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add news/image_urls.py news/crawler.py tests/test_image_urls.py
git commit -m "feat(image-urls): add shared normalize/extract/replace helpers"
```

---

### Task 2: `image_origins` 表迁移与 PostgreSQL 读写方法

**Files:**
- Modify: `storage/postgres.sql`（`news_articles` 后追加 `image_origins` DDL + 索引）
- Modify: `storage/postgres.py:331-610`（`_run_migrations` 末尾新增 Migration 012）、`storage/postgres.py` 失败任务区附近新增方法
- Test: `tests/test_postgres_image_origins.py`（新建）；修改 `tests/test_postgres_lifecycle.py:70-235`（**4 处** `fetchone.side_effect` 列表——`:79`、`:107`、`:152`、`:228` 的 `mock_cur2`——末尾各追加一个 `[True]`，并新增 Migration 012 用例）

**Interfaces:**
- Consumes: `news.image_urls.normalize_image_url`、`image_url_hash`、`is_valid_media_url`。
- Produces on `PostgreSQL`:
  - `record_image_urls(self, items: Sequence[Tuple[str, str]]) -> int`（items=(raw_url, referer)，内部归一/去重/跳过空与非法；返回新插入行数）
  - `_insert_image_origins(cur, items: Sequence[Tuple[str, str]]) -> int`（`@staticmethod`；空 items 直接返回 0 不访问 DB；用 `execute_values` 执行 `INSERT INTO image_origins (original_url_hash, original_url, referer) VALUES %s ON CONFLICT (original_url_hash) DO NOTHING RETURNING original_url_hash`，返回插入行数）
  - 以下所有方法内的 SQL 参数一律用元组/列表传参，空列表的 `ANY(%s)` 查询直接返回空结果不访问 DB（`clear_missing_image_origins` / `mark_failures_completed` / `get_image_local_keys` / `get_image_origins_by_hashes` 同此约定）。
  - `get_image_local_keys(self, url_hashes: Sequence[str]) -> Dict[str, str]`（`SELECT original_url_hash, storage_key FROM image_origins WHERE original_url_hash = ANY(%s) AND storage_key IS NOT NULL`）
  - `get_pending_image_origins(self) -> List[Dict[str, Any]]`（`WHERE storage_key IS NULL ORDER BY created_at`，键 `original_url_hash`/`original_url`/`referer`）
  - `get_image_origins_by_hashes(self, url_hashes: Sequence[str]) -> List[Dict[str, Any]]`（键含 `original_url_hash`/`original_url`/`referer`/`storage_key`）
  - `set_image_origin_storage_key(self, url_hash: str, storage_key: str) -> bool`（`UPDATE ... SET storage_key=%s, updated_at=NOW() WHERE original_url_hash=%s`；写前在同一事务查 `SELECT original_url_hash FROM image_origins WHERE storage_key = %s AND original_url_hash <> %s LIMIT 1`，命中则 `logger.warning` 记录撞键，再 UPDATE；`storage/postgres.py` 已有 `logger`（:26）直接使用）
  - `clear_missing_image_origins(self, url_hashes: Sequence[str]) -> int`（空列表直接返回 0；`UPDATE ... SET storage_key=NULL, updated_at=NOW() WHERE original_url_hash = ANY(%s) AND storage_key IS NOT NULL`）
  - `list_mapped_image_origins(self) -> List[Tuple[str, str]]`（`SELECT original_url_hash, storage_key ... WHERE storage_key IS NOT NULL`）
  - `get_article_contents_by_urls(self, urls: Sequence[str]) -> List[Tuple[str, str]]`（`SELECT url, content FROM news_articles WHERE url = ANY(%s)`）
  - `get_article_contents_for_image_seed(self, days: int) -> List[Tuple[str, str]]`（`SELECT url, content FROM news_articles WHERE updated_at >= NOW() - make_interval(days => %s) AND content IS NOT NULL AND content <> ''`）
  - `list_failure_contexts(self, task_type: str, statuses: Tuple[str, ...] = ("pending", "failed")) -> List[Dict[str, Any]]`（`SELECT id, context FROM failed_tasks WHERE task_type=%s AND status = ANY(%s)`，返回 `[{"id", "context"}]`）
  - `mark_failures_completed(self, task_ids: Sequence[int]) -> None`（空列表 no-op；`UPDATE failed_tasks SET status='completed', updated_at=NOW() WHERE id = ANY(%s) AND status IN ('pending','failed')`）

- [ ] **Step 1: Write failing storage tests**

```python
# tests/test_postgres_image_origins.py
from unittest.mock import patch
from storage.postgres import PostgreSQL

def test_insert_image_origins_dedupes_and_returns_inserted(db, mock_cursor, mock_conn):
    mock_cursor.fetchall.return_value = [("h1",), ("h2",)]
    pg = db
    with patch("storage.postgres.psycopg2.extras.execute_values",
               return_value=[("h1",), ("h2",)]) as ev:
        n = pg.record_image_urls([
            ("https://x/a.jpg?w=1", "https://e/1"),
            ("//x/b.png", "https://e/2"),
            ("https://x/a.jpg?w=1#frag", "https://e/3"),
        ])
    assert n == 2
    sql, rows = ev.call_args[0][1], ev.call_args[0][2]
    assert "ON CONFLICT (original_url_hash) DO NOTHING" in sql
    assert "RETURNING original_url_hash" in sql
    assert len(rows) == 2
    assert rows[0][1] == "https://x/a.jpg?w=1" and rows[0][2] == "https://e/1"
    assert rows[1][1] == "https://x/b.png"

def test_get_image_local_keys_filters_null(db, mock_cursor):
    mock_cursor.fetchall.return_value = [("h1", "news/2026-12-22/images/a.jpg")]
    out = db.get_image_local_keys(["h1", "h2"])
    assert out == {"h1": "news/2026-12-22/images/a.jpg"}
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "storage_key IS NOT NULL" in sql and params == (["h1", "h2"],)

def test_clear_missing_image_origins_updates_timestamp(db, mock_cursor):
    mock_cursor.rowcount = 2
    assert db.clear_missing_image_origins(["h1", "h2"]) == 2
    sql = mock_cursor.execute.call_args[0][0]
    assert "storage_key=NULL" in sql and "updated_at=NOW()" in sql
    assert db.clear_missing_image_origins([]) == 0

def test_mark_failures_completed_updates_pending_and_failed(db, mock_cursor):
    db.mark_failures_completed([1, 2])
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "status IN ('pending','failed')" in sql and params == ([1, 2],)

def test_set_storage_key_warns_on_collision(db, mock_cursor, caplog):
    mock_cursor.rowcount = 1
    mock_cursor.fetchone.return_value = ("other_hash",)
    assert db.set_image_origin_storage_key("h1", "news/2026-12-22/images/x.jpg") is True
    assert any("storage_key" in r.message for r in caplog.records)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_postgres_image_origins.py -q`
Expected: FAIL with `AttributeError: 'PostgreSQL' object has no attribute 'record_image_urls'`

- [ ] **Step 3: Implement migration 012 + methods; update lifecycle test side_effect and add migration test**

Migration 012 放在 `_run_migrations` 末尾（Migration 011 游标种子之后）：

```sql
SELECT EXISTS (SELECT 1 FROM information_schema.tables
               WHERE table_schema='public' AND table_name='image_origins')
```
不存在时执行建表 + 两个索引并 `conn.commit()`。`tests/test_postgres_lifecycle.py` **全部 4 处** `fetchone.side_effect` 末尾追加 `[True]`（含 `test_migrations_idempotent` 的 `mock_cur2`）；新增用例：把 `_setup_pg_for_migration` 返回列表最后一项改为 `[False]` 后运行 `_run_migrations`，断言 `execute` 调用中出现 `CREATE TABLE IF NOT EXISTS image_origins` 与 `idx_image_origins_pending`。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_postgres_image_origins.py tests/test_postgres_lifecycle.py -q`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py storage/postgres.sql tests/test_postgres_image_origins.py tests/test_postgres_lifecycle.py
git commit -m "feat(storage): add image_origins table, migration and accessors"
```

---

### Task 3: 写入登记钩子（逐页事务 + 四模板分支矩阵）

**Files:**
- Modify: `storage/postgres.py:136-198`（四个 INSERT SQL 模板加 RETURNING）、`:1431-1560`（`save_news_data` 登记）、`:1562-1633`（`_execute_batch`/`_execute_batch_retry` 支持 `on_page_success` 回调）、`:2807-2870`（`update_article_content`/`update_article_full` 同事务登记）
- Test: `tests/test_postgres_image_registration.py`（新建）、更新 `tests/test_postgres_write.py`、`tests/test_postgres_batch.py`

**Interfaces:**
- Consumes: Task 1 `extract_remote_image_urls`、Task 2 `_insert_image_origins`。
- Produces:
  - `class ImageOriginRegistrationError(Exception)`（模块级）
  - `PostgreSQL._query_rss_old_content_state(cur, rows: List[Tuple]) -> Dict[Tuple[str, str], bool]`（**`@staticmethod`**；对 RSS 批次行查 `news_articles` 旧行，谓词与 RSS 冲突谓词对齐：`WHERE source_id = ANY(%s) AND guid = ANY(%s) AND source_type = 'rss' AND guid != ''`；两个 `ANY` 是交叉组合可能多查行，按返回的 `(source_id, guid)` 组合键字典化取值即可、不要逐行查；返回已存在键→旧 content 是否为空；缺失键=不存在。`_build_row` 元组下标：`row[1]=source_id`、`row[9]=guid`）
  - `PostgreSQL._origin_registration_contents(partition: str, rows: List[Tuple], old_rss_state: Dict[Tuple[str, str], bool]) -> List[Tuple[str, str]]`（**`@staticmethod`** 纯函数，返回要登记的 `(referer, content)` 列表；“partition” ∈ `hotlist/rss/manual/fallback`；`rows` 为各模板 RETURNING 行形状：hotlist/manual/fallback 为 `(url, content)`，rss 为 `(source_id, guid, url, content)`）
  - `PostgreSQL._register_rows(cur, partition: str, rows: List[Tuple], old_rss_state: Dict[...]) -> None`（提取 URL 并调 `_insert_image_origins`；任何异常包装成 `ImageOriginRegistrationError`；无远程图片 URL 时不调用 `_insert_image_origins`）
  - `_execute_batch(..., on_page_success: Optional[Callable[[Any, List[Tuple]], None]] = None)` 与 `_execute_batch_retry(..., on_page_success=None)`：传 callback 时 `execute_values(..., fetch=True)` 取返回行，在同一个 `with conn:` 块内先 INSERT 再调 `on_page_success(cur, rows)`（**两参回调**）；`ImageOriginRegistrationError` 直接重抛不进 `except psycopg2.Error` 分支；顺手把 `_execute_batch_retry` docstring 里的“savepoint”改写成真实语义（`with conn:` 整事务提交/回滚，每页独立事务）。

RETURNING 形状：`_HOTLIST_INSERT_SQL`/`_MANUAL_INSERT_SQL`/`_FALLBACK_INSERT_SQL` 追加 `RETURNING url, content`；`_RSS_INSERT_SQL` 追加 `RETURNING source_id, guid, url, content`；两个 `_SKIP_SQL`（DO NOTHING）不加 RETURNING、不传 callback。

- [ ] **Step 1: 红步保护——先跑通现有批量写入/失败重试测试（CTO 提醒 1）**

Run: `uv run pytest tests/test_postgres_write.py tests/test_postgres_batch.py tests/test_news_distill_db.py -q`
Expected: 全部通过（记录为改前基线；不是绿则先报告，不得动刀）

- [ ] **Step 2: Write failing tests**

```python
# tests/test_postgres_image_registration.py
import psycopg2
import pytest
from storage.postgres import PostgreSQL, ImageOriginRegistrationError

@pytest.mark.parametrize("partition,rows,old_state,expected", [
    ("hotlist", [("https://e/1", "![x](https://img/a.jpg)")], {},
     [("https://e/1", "![x](https://img/a.jpg)")]),
    ("rss", [("s", "g", "https://e/1", "new")], {},
     [("https://e/1", "new")]),
    ("rss", [("s", "g", "https://e/1", "new")], {("s", "g"): True},
     [("https://e/1", "new")]),
    ("rss", [("s", "g", "https://e/1", "same old")], {("s", "g"): False}, []),
    ("manual", [("https://e/1", "manual")], {}, [("https://e/1", "manual")]),
    ("fallback", [("https://e/1", "fb")], {}, [("https://e/1", "fb")]),
    ("rss", [], {}, []),
])
def test_origin_registration_contents_matrix(partition, rows, old_state, expected):
    assert PostgreSQL._origin_registration_contents(partition, rows, old_state) == expected

class _RecordingConn:
    def __init__(self, page_rows): self.page_rows = page_rows; self.exited = []
    def __enter__(self): return self
    def __exit__(self, et, ev, tb): self.exited.append(et); return False

def test_registration_failure_rolls_back_page_and_is_not_retried(monkeypatch):
    import storage.postgres as mod
    cur = object()
    calls = {"insert": 0}
    def fake_ev(cur, sql, batch, page_size=100, fetch=False):
        calls["insert"] += 1
        return [("https://e/1", "![x](https://img/a.jpg)")]
    def failing_register(cur, rows):
        raise ImageOriginRegistrationError("boom")
    monkeypatch.setattr(mod.psycopg2.extras, "execute_values", fake_ev)
    pg = PostgreSQL({"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p"})
    conn = _RecordingConn([])
    with pytest.raises(ImageOriginRegistrationError):
        pg._execute_batch_retry(cur, conn, "INSERT ... RETURNING url, content",
                                [("https://e/1",)], 100,
                                on_page_success=failing_register)
    assert calls["insert"] == 1
    assert conn.exited == [ImageOriginRegistrationError]

def test_update_article_content_registers_urls(db, mock_cursor, monkeypatch):
    mock_cursor.rowcount = 1
    mock_cursor.fetchone.return_value = ("https://e/1",)
    captured = []
    monkeypatch.setattr(db, "_insert_image_origins",
                        lambda cur, items: captured.extend(items) or len(items))
    assert db.update_article_content(1, "![x](https://img/a.jpg)") is True
    assert captured == [("https://img/a.jpg", "https://e/1")]
```

另在 `tests/test_postgres_write.py` 补分支级用例，**必须同时 patch `storage.postgres.psycopg2.extras.execute_values`（return_value 为对应 RETURNING 行列表）**（MagicMock cursor 过不了 `execute_values` 的 `cur.connection.encoding`，否则 `KeyError`）：hotlist/RSS 旧正文空回填登记、RSS 旧正文非空不登记、manual 覆盖登记、`skip_existing` 不登记（mock `_insert_image_origins` 记录 items，断言 SQL 含 RETURNING 与值）；`_query_rss_old_content_state` 覆盖旧空→True、旧非空→False、不存在键缺失及 SQL 谓词含 `source_type = 'rss' AND guid != ''`；`update_article_full` 成功时同样登记（参考 `test_update_article_content_registers_urls`，`mock_cursor.fetchone.return_value = ("https://e/2",)`）。`save_news_data` 的 `_execute_batch` 调用若不 patch `_execute_batch` 本身，则走真实 `_execute_batch_retry`，同样需要 patch `execute_values`。

- [ ] **Step 3: Run tests to verify they fail**

Run: `uv run pytest tests/test_postgres_image_registration.py -q`
Expected: FAIL with `ImportError: cannot import name 'ImageOriginRegistrationError'`

- [ ] **Step 4: Implement hooks**

`save_news_data` 每个分区：RSS 在执行前用同一 cursor 调 `_query_rss_old_content_state`；回调为 `lambda cur, rows: self._register_rows(cur, partition, rows, old_state)`；`skip_existing` 分支传 `None` 且无 RETURNING。`update_article_content` / `update_article_full` 的 `UPDATE` 追加 `RETURNING url`，`rowcount > 0` 时再取 `cur.fetchone()`：**返回 None 时 referer 按 `""` 处理（不直接下标访问）；无远程图片 URL 时不调 `_insert_image_origins`**；在同一 `with self.get_conn()` 块内登记，异常包装 `ImageOriginRegistrationError` 抛出，不吞。`tests/test_postgres_write.py` 现有 5 个相关用例（`TestUpdateArticleContent.test_update_existing_article`/`test_update_nonexistent_article`、`TestUpdateArticleFull.test_update_all_fields`/`test_empty_title_preserves_old`/`test_none_tags_preserves_old`）按此补齐 `mock_cursor.fetchone.return_value = ("https://e/1",)`（`content` 无远程图时可为 None）。

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_postgres_image_registration.py tests/test_postgres_write.py tests/test_postgres_batch.py tests/test_news_distill_db.py -q`
Expected: all pass

- [ ] **Step 6: Commit**

```bash
git add storage/postgres.py tests/test_postgres_image_registration.py tests/test_postgres_write.py tests/test_postgres_batch.py
git commit -m "feat(storage): register image origins atomically with article writes"
```

---

### Task 4: S3 全量列举能力

**Files:**
- Modify: `storage/s3.py:174-199`（`S3Client` 新增 `list_all_objects`）、`storage/files.py:102-137`（`S3Storage` 新增 `list_all_keys`）
- Test: `tests/test_s3_list_all.py`（新建）

**Interfaces:**
- Consumes: `boto3` `list_objects_v2` paginator。
- Produces:
  - `S3Client.list_all_objects(self, prefix: str = "") -> Optional[List[str]]`（无 `MaxItems` 截断；成功返回全部 key；异常记 `logger.error` 并返回 `None`）
  - `S3Storage.list_all_keys(self, prefix: str = "") -> Optional[List[str]]`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_s3_list_all.py
from unittest.mock import MagicMock
from storage.s3 import S3Client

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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_s3_list_all.py -q`
Expected: FAIL with `AttributeError: ... 'list_all_objects'`

- [ ] **Step 3: Implement both methods; existing `list_objects` unchanged**

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_s3_list_all.py -q`
Expected: pass

- [ ] **Step 5: Commit**

```bash
git add storage/s3.py storage/files.py tests/test_s3_list_all.py
git commit -m "feat(storage): add untruncated S3 key listing for image reconciliation"
```

---

### Task 5: `Crawler.update_images` 改为对账 + 队列消费

**Files:**
- Modify: `news/crawler.py:1520-1810`（重写 `update_images`，新增 `_reconcile_image_origins(self, pg, storage) -> int`）
- Test: `tests/test_image_update.py`（重写 update_images 相关用例，**保留** `test_web_resolve_anchored_single_pass_idempotent`、`test_web_resolve_html_src_and_datetime`、`test_get_image_downloader_config_and_http_channel`、`test_fetch_with_local_images_replaces_with_relative_paths`、`test_fetch_with_local_images_failure_writes_no_failure_record` 原样不动）；更新 `tests/test_failure_retry.py`（`grep -n update_images` 相关旧断言 + `:1333` 的 integration `test_update_images_flow`）、`tests/test_crawler_stop.py:176-190`

**Interfaces:**
- Consumes: Task 2 `get_pending_image_origins`/`get_image_origins_by_hashes`/`get_article_contents_by_urls`/`set_image_origin_storage_key`/`clear_missing_image_origins`/`list_mapped_image_origins`/`record_image_urls`/`list_failure_contexts`/`mark_failures_completed`；Task 3 `ImageOriginRegistrationError`；Task 4 `list_all_keys`；现有 `get_pending_failures`/`mark_failure_completed`/`mark_failure_retried`/`record_failure`/`_save_image_response`/`get_configured_time`/`clean_url`。
- Produces: `Crawler._reconcile_image_origins(pg, storage) -> int`；`update_images(article_urls=None, force=False, image_storage=None) -> dict`。

行为写死：
1. `not self.download_images or self._stopping()` → 空四键字典（不触 DB/存储）。
2. 完整轮次（`article_urls is None`）先 `_reconcile_image_origins`：无 `list_all_keys` 属性或返回 `None` → 记日志返回 0（不调 `clear_missing_image_origins`）；否则过滤含 `/images/` 的 key 集合，比对 `list_mapped_image_origins()`，`missing` 非空才调 `clear_missing_image_origins(missing_hashes)` 并记日志。**完整轮次忽略 `force=True`（记一条 warning，不解除 blocked、不重下已映射行）**。
3. 限定轮次（`article_urls` 非 None）：跳过对账；`pg.get_article_contents_by_urls([clean_url(u)...])` → 对每篇 `content` 用 `extract_remote_image_urls` 收集 `(raw, article_url)` → `pg.record_image_urls(items)` 幂等登记 → 用这些 raw 归一/hash 得到 hashes → `pg.get_image_origins_by_hashes(hashes)` 作为候选（`force=False` 时丢掉 `storage_key` 非空行；`force=True` 全部保留），不 claim failed_tasks、不算 blocked。
4. 完整轮次候选：
   - 失败任务：`due_tasks = pg.get_pending_failures("image_download", limit=self.retry_batch_size, backoff_base_minutes=self.retry_backoff_base_minutes)`；`failure_rows = pg.list_failure_contexts("image_download")`；对每条 `failure_rows` 用 `norm = normalize_image_url(context.get("url") or "")` 归一，建 `failure_ids_by_norm: Dict[str, Set[int]]`；due 任务按 `norm` 建 `due_ids_by_norm`；
   - 非法 URL（归一后空或非 `is_valid_media_url`）的 due task 逐条调 `pg.mark_failure_completed(id)`；
   - `pending = pg.get_pending_image_origins()`（本身 `storage_key IS NULL`），按 `original_url`（已归一）建 `pending_by_url`，过滤非 `is_valid_media_url` 的行；
   - 对全部 due 的合法 norm 计算 hash 去重后**调一次 `pg.get_image_origins_by_hashes(due_hashes)`** 得 `row_by_hash`；逐个 due norm：
     - 若在 `pending_by_url` 中（行存在且 `storage_key` 为 NULL）→ 作为候选；
     - 否则若 `row_by_hash` 中有该行：`storage_key` 非空 → 对 `due_ids_by_norm[norm]` 逐个调 `pg.mark_failure_completed(id)`，不下载；`storage_key` 仍为 NULL（理论上已在上一步 pending，防御处理）→ 作为候选；
     - 否则（`image_origins` 无对应行）→ 忽略，不下载、不标完成（由 7 天清理）；
   - `blocked = {norm for failure_rows 的合法 norm} - set(due_ids_by_norm)`；`pending_by_url` 中 norm 不在 blocked 且未作为 due 候选的行也入候选；
   - 每个候选 entry：`hash`、`original_url`、`referer`（**只取行里的 `referer`**，空则不发 Referer 头，不用 failed_tasks 的 article_url 兜底）、`due_ids = due_ids_by_norm.get(norm, set())`、`failure_ids = failure_ids_by_norm.get(norm, set())`。
5. 下载：single-flight key `(id(storage), target_dir, canonical_url)`（`target_dir = news/{today}/images`），`DownloadRequest(url=canonical_url, kind="image", referer=referer or "", priority=PRIORITY_LOW)`；成功后 `_save_image_response`；取消（`_stopping()`）时不更新映射、不标 completed/retried。
6. 结果落库：
   - 成功行：`pg.set_image_origin_storage_key(hash, saved_path)` 成功才 `applied += 1`；调 `pg.mark_failures_completed(sorted(due_ids | failure_ids))`（非空时）；写映射失败/抛异常 → 不标 completed、applied 不计，记日志。
   - 失败行：`due_ids` 非空时逐个 `pg.mark_failure_retried(task_id, error, error_kind)`；`due_ids` 为空且 `failure_ids` 为空时才 `pg.record_failure("image_download", {"url": canonical_url, "article_url": referer, "target_dir": target_dir, "error": error, "error_kind": kind}, self.max_retry)`。
7. 返回 `{"scanned": len(candidates), "downloaded": len(saved), "failed": len(failed), "applied": applied}`；早退（无候选/停止）按同口径。

- [ ] **Step 1: Write failing tests (rewrite only update_images-related cases in `tests/test_image_update.py`)**

```python
# 关键断言示例（其余用例按下面清单补齐）
def test_update_images_pending_row_download_success(monkeypatch):
    pg = FakeImagePg(pending=[{
        "original_url_hash": "h1", "original_url": "https://cdn/x.jpg?a=1",
        "referer": "https://e/a1"}],
        failure_contexts=[], due=[])
    c = _crawler(pg)
    storage = RecordingStorage()
    fake = FakeImageDownloader({"https://cdn/x.jpg?a=1": DownloadResponse(
        ok=True, content=b"b", content_type="image/png")})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert res == {"scanned": 1, "downloaded": 1, "failed": 0, "applied": 1}
    assert fake.requests[0].url == "https://cdn/x.jpg?a=1"
    assert fake.requests[0].referer == "https://e/a1"
    saved = next(iter(storage.saved))
    assert pg.storage_key_updates == [("h1", saved)]
    assert saved.startswith("news/") and "/images/x.jpg" in saved
    c.stop()

def test_update_images_reconcile_missing_then_redownload(monkeypatch):
    # list_all_keys 缺少 mapped 行的 key -> clear_missing 收到 hash；该行回到 pending 并下载
    ...

def test_update_images_scoped_grab_registers_and_skips_reconcile(monkeypatch):
    # article_urls=[article]; get_article_contents_by_urls -> [(article, "![x](//cdn/x.jpg)")]
    # record_image_urls 收到 [("//cdn/x.jpg", article)]；storage.list_all_keys 未被调用
    ...
```

`FakeImagePg` 需实现：`get_pending_failures`、`list_failure_contexts`、`get_pending_image_origins`、`get_image_origins_by_hashes`（记录调用参数，测试断言 due hash 查询）、`get_article_contents_by_urls`、`record_image_urls`、`set_image_origin_storage_key`、`clear_missing_image_origins`、`list_mapped_image_origins`、`mark_failure_completed`、`mark_failure_retried`、`mark_failures_completed`、`record_failure`；**不定义**旧方法 `find_articles_by_image_urls`/`apply_image_updates`（误调用直接 `AttributeError`，防回归调用；不给任何 article UPDATE 能力证明正文不被写）。`RecordingStorage` 带 `save/exists/list_all_keys`（默认 `list_all_keys` 返回 `[]` 或按需给 key 集合）。

必须覆盖的用例清单：
- `download_images=False` / `stop` 置位 → 空字典且 `get_pending_image_origins`/`list_all_keys` 均未调用；
- 待下载成功（上例）、保存失败记 `record_failure` 且 context.url 为归一化 URL、下载失败同；
- 成功时 `mark_failures_completed` 收到同一归一 URL 的多条历史 pending/failed id 且仅下载一次；
- 未归一化历史失败 URL（`//cdn/x.jpg` 或 `&amp;` 形态）正确阻塞归一后的 pending（不发请求），到期后放行；
- 到期任务：`get_image_origins_by_hashes` 被调用；对应行 `storage_key` 非空 → `mark_failure_completed`、不发请求；无对应行 → 忽略、不发请求、不标完成；
- 非法 URL 到期任务 → `mark_failure_completed`；
- 写映射失败（`set_image_origin_storage_key` 抛异常）→ `applied` 不增、不标 completed；
- 对账：缺对象 → `clear_missing_image_origins` 后被下载；健康映射行（key 存在）不调 `clear_missing`、不重下；`list_all_keys` 返回 `None` → 不清空；无 `list_all_keys` 的 storage → 跳过不报错；
- 完整轮次 `force=True`：已映射行不重下、blocked 不解除（记 warning）；
- 限定调用：先 `record_image_urls` 再消费；`force=True` 重下已有 `storage_key` 行并更新；跳过对账；未落库/无远程 URL 不发请求；
- `update_images` 返回四键与 `applied <= downloaded`。

同时更新 `tests/test_failure_retry.py` 中依赖旧扫描/`apply_image_updates`/`find_articles_by_image_urls` 的 `update_images` 测试，删除对已移除行为的断言；保留 `get_pending_failures` 退避/record 测试；更新 `:1333` integration `test_update_images_flow` 断言：执行后 `news_articles.content` 仍等于原始 `![img](image_url)`（未改写）、`image_origins.storage_key` 非空且对象存在、返回四键 `downloaded/applied >= 1`。`tests/test_crawler_stop.py` 的 stop noop 用例按新空返回路径断言。

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_image_update.py -q`
Expected: FAIL（新 FakeImagePg 不存在 / 旧实现调扫描方法）

- [ ] **Step 3: Implement `_reconcile_image_origins` and new `update_images`**

保留 `_scan_image_articles`、`apply_image_updates` 等旧函数不删；`update_images` 不再调用它们。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_image_update.py tests/test_failure_retry.py tests/test_crawler_stop.py tests/test_cli_grab.py -q`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py tests/test_image_update.py tests/test_failure_retry.py tests/test_crawler_stop.py
git commit -m "feat(crawler): consume image_origins queue with S3 reconciliation"
```

---

### Task 6: 详情页渲染时查表替换

**Files:**
- Modify: `web/news.py:1-57`（补 `import logging` 与 `logger = logging.getLogger(__name__)`）、`web/news.py:58-90` 附近新增 `_apply_image_origin_map(content, db)`；`:436-448` 详情路由调用
- Test: `tests/test_web_image_map.py`（新建）

**Interfaces:**
- Consumes: `news.image_urls.extract_remote_image_urls`、`normalize_image_url`、`image_url_hash`、`replace_remote_image_urls`；`PostgreSQL.get_image_local_keys(url_hashes) -> Dict[str,str]`。
- Produces: `web.news._apply_image_origin_map(content: str, db: Any) -> str`：
  - 空 content 或 extract 结果为空 → 原样返回且不调 `db`；
  - 对 raw 列表算 `{raw: hash}`，去重 hashes 调 `db.get_image_local_keys(sorted(hashes))`；异常时 `logger.warning(...)`（需新增模块 `logger`）并返回原 content；
  - 构造 `{raw: f"/media/{key}"}` 交 `replace_remote_image_urls`；未命中保留原样。

详情路由 `news_detail`：`content = _apply_image_origin_map(content, db)` 后再 `_resolve_image_paths(content, updated_at)`。

- [ ] **Step 1: Write failing tests**

```python
# tests/test_web_image_map.py
import hashlib
from unittest.mock import MagicMock
from web.news import _apply_image_origin_map

def _h(u): return hashlib.sha256(u.encode()).hexdigest()

def test_apply_image_origin_map_replaces_matched_remote_only():
    md = '<img src="https://cdn/x.jpg?w=1000#f"> ![a](https://cdn/y.jpg)'
    db = MagicMock()
    db.get_image_local_keys.return_value = {
        _h("https://cdn/x.jpg?w=1000"): "news/2026-12-22/images/x.jpg"}
    out = _apply_image_origin_map(md, db)
    assert '/media/news/2026-12-22/images/x.jpg' in out
    assert 'https://cdn/y.jpg' in out
    db.get_image_local_keys.assert_called_once_with(
        sorted([_h("https://cdn/x.jpg?w=1000"), _h("https://cdn/y.jpg")]))

def test_apply_image_origin_map_no_remote_urls_skips_db():
    db = MagicMock()
    md = "![a](images/old.jpg) 正文"
    assert _apply_image_origin_map(md, db) == md
    db.get_image_local_keys.assert_not_called()

def test_apply_image_origin_map_db_error_degrades():
    db = MagicMock()
    db.get_image_local_keys.side_effect = RuntimeError("db down")
    md = '<img src="https://cdn/x.jpg">'
    assert _apply_image_origin_map(md, db) == md
```

另加路由级用例：`create_app(MagicMock db, {}, agent_config={})`，`db.get_news_by_id.return_value={"id":1,"title":"t","content":'<img src="https://cdn/x.jpg">',"updated_at":None,...}`、`get_image_local_keys` 返回命中；`client.get("/news/1")` 返回 200 且断言响应 HTML 中出现 `/media/news/...`；DB 查询抛异常时仍 200 且保留 `https://cdn/x.jpg`。补齐模板渲染所需字段（参考 `tests/test_refetch.py:12` mock article 字段）。

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_web_image_map.py -q`
Expected: FAIL with `ImportError: cannot import name '_apply_image_origin_map'`

- [ ] **Step 3: Implement `_apply_image_origin_map` + route wiring**

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_web_image_map.py tests/test_web_routes.py tests/test_refetch.py -q`
Expected: all pass

- [ ] **Step 5: Commit**

```bash
git add web/news.py tests/test_web_image_map.py
git commit -m "feat(web): resolve remote image URLs to local media via image_origins"
```

---

### Task 7: 种子 CLI（近 7 天登记）

**Files:**
- Create: `cli/image_origins.py`
- Modify: `cli/__init__.py`（import `cli.image_origins` 注册命令）
- Test: `tests/test_cli_image_origins.py`（新建）

**Interfaces:**
- Consumes: `load_config`、`PostgreSQL`、`extract_remote_image_urls`、`PostgreSQL.get_article_contents_for_image_seed`、`record_image_urls`。
- Produces: `run_backfill_image_origins(pg: Any, days: int) -> dict`（返回 `{"articles": 文章数, "urls": 候选 URL 条数, "inserted": 新插入行数}`）；Typer 命令 `backfill-image-origins`（`--days` 默认 7，`min=0`），构造 `PostgreSQL(cfg.get("postgresql", {}))` → `connect()` → `pg.init_schema()`（与 `cli/distill.py:53-55` 写命令模式一致，确保 migration 012 先建表）→ `run_backfill_image_origins` → `finally: close()`，打印结果。

- [ ] **Step 1: Write failing tests**

```python
# tests/test_cli_image_origins.py
from cli.image_origins import run_backfill_image_origins

class FakeSeedPg:
    def __init__(self):
        self.recorded = None
    def get_article_contents_for_image_seed(self, days):
        assert days == 7
        return [("https://e/1", "![x](https://cdn/a.jpg?w=1) ![y](images/local.jpg)"),
                ("https://e/2", '<img src="//cdn/b.png">')]
    def record_image_urls(self, items):
        self.recorded = list(items)
        return 2

def test_run_backfill_extracts_remote_urls_and_idempotent_payload():
    pg = FakeSeedPg()
    out = run_backfill_image_origins(pg, 7)
    assert out == {"articles": 2, "urls": 2, "inserted": 2}
    assert pg.recorded == [
        ("https://cdn/a.jpg?w=1", "https://e/1"),
        ("//cdn/b.png", "https://e/2"),
    ]
```

另用 `typer.testing.CliRunner` mock `load_config`/`PostgreSQL` 测命令接线（connect/init_schema/close 调用顺序、`--days` 透传）。

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_cli_image_origins.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'cli.image_origins'`

- [ ] **Step 3: Implement CLI module and register import**

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_cli_image_origins.py -q`
Expected: pass

- [ ] **Step 5: Commit**

```bash
git add cli/image_origins.py cli/__init__.py tests/test_cli_image_origins.py
git commit -m "feat(cli): add backfill-image-origins seed command"
```

---

### Task 8: 文档同步与全量回归

**Files:**
- Modify: `docs/crawler.md`、`docs/storage.md`、`docs/web.md`、`CLAUDE.md`
- Test: 全量 `uv run pytest -q`；核对 `docs/specs/2026-12-22-image-origin-map.md` §8/§9

**Interfaces:**
- Consumes: 前序全部产出。
- Produces: 文档与代码一致。

- [ ] **Step 1: 更新四份文档**

`docs/crawler.md`：图片更新 pipeline 改为队列消费（`image_origins` 登记/待下载/对账自愈/限定调用/返回四键/种子命令），删除“扫正文改写 + 刷新 `content_hash`”描述。`docs/storage.md`：`image_origins` DDL/字段/索引、URL 归一与 sha256 主键、读写方法。`docs/web.md`：详情页渲染查表替换与降级说明。`CLAUDE.md`：同步图片管线、`update_images`、web 详情页渲染行与 `storage` 方法描述，删除旧行为描述。

- [ ] **Step 2: 检查无旧行为残留断言/描述**

Run: `grep -rn "apply_image_updates\|find_articles_by_image_urls\|scanned.*downloaded.*failed.*applied" news/crawler.py docs/crawler.md docs/web.md CLAUDE.md | head -40`
Expected: 代码中旧函数仅定义/暂停调用注释；文档里不再把“扫描正文改写”写成现状。

- [ ] **Step 3: 跑全量测试**

Run: `uv run pytest -q`
Expected: all pass（无 skip/xfail 新增；将输出摘要写入完成报告）。专项核对回归面：`tests/test_storage_image_updates.py`（旧 `apply_image_updates` 等保留函数应保持全绿）、`tests/test_cli_grab.py`、`tests/test_main_daemon.py`、`tests/test_image_update.py` 保留的 5 个用例、`tests/test_crawler_images.py`、`tests/test_failure_retry.py` 改写后的用例均绿。

- [ ] **Step 4: 可选集成验证（不可用则报告未验证）**

Run: `uv run pytest -q -m integration`（若无本地 PG/S3 或该 marker 无相关用例则报告未验证）
另按 spec §9 第 1、3 条可在本地手动验证：插入含远程图片的测试文章 → `update_images()` 前后比对 `content`/`updated_at`/`content_hash` 不变 → `image_origins.storage_key` 非空 → 详情页 `/media/news/...`。

- [ ] **Step 5: Commit**

```bash
git add docs/crawler.md docs/storage.md docs/web.md CLAUDE.md
git commit -m "docs: sync image origin mapping pipeline docs"
```
