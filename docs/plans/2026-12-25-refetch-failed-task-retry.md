# refetch Failed-Task Retry Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** refetch 失败可正常写入 `failed_tasks`，且既有 failed-task 重试对 refetch 来源失败强制重抓并按 refetch 语义更新对应文章正文。

**Architecture:** `enrich_content` 接收 `refetch_article_id` 并挂到 `NewsItem`；失败 context 写入该标记（同时 `published_at` 转 str）；`_retry_content_fetch_failures` 见标记跳过 `article_has_content` 检查，重抓经 `_run_main_batch`，解析完成后在 `_finish_parsed_article` 走 `update_article_full` 分支并结算 failed_task。

**Tech Stack:** Python 3.13、pytest（`uv run pytest`）、PostgreSQL（mock 于单测）。

**Spec:** `docs/specs/2026-12-25-refetch-failed-task-retry.md`

## Global Constraints

- 仅改 `web/news.py`、`news/models.py`、`news/crawler.py` 与 `tests/test_failure_retry.py`、`tests/test_refetch.py`。
- 标记键名固定 `refetch_article_id`（int）；无 refetch 标记的失败 context 不得出现该键。
- `published_at` 在失败 context 中一律 `str`（空则 `""`），`json.dumps(context)` 必须成功。
- 无标记失败项完全保持 `pg.article_has_content(url)` 跳过语义。
- 带标记重试成功只通过 `pg.update_article_full(refetch_article_id, ...)` 写库，不得调用 `save_news_data` / `_persist_settled`。
- 带标记重试解析失败或 `update_article_full` 失败：不改库、`mark_failure_completed` 不得调用、调 `mark_failure_retried`（`parse_empty` / `persist_failed` 沿用现有错误类型）。
- 沿用 `max_retry=3`、`60min*2^retry_times` 退避与 `mark_failure_retried` 只 merge error/error_kind 的行为；不改 `HuxiuParser`、不改前端/DB schema/CLI。
- 全量测试 `uv run pytest -q` 全绿（无新增 skip）。

## Review Focus

1. 无标记失败任务遇到 `article_has_content=True`：仍跳过、不重抓 — Task 2 `test_retry_without_marker_still_skips_existing_content` 钉住。
2. 带标记重试成功：`update_article_full` 用正确 article_id 与解析后 content 调用一次，`save_news_data`/`_persist_settled` 不调用，`mark_failure_completed` 调用 — Task 2 `test_retry_with_marker_forces_refetch_and_updates_article` 钉住。
3. 带标记重试解析为空：不写库、不 completed、`mark_failure_retried("parse_empty")` — Task 2 `test_retry_with_marker_parse_empty_keeps_old_content` 钉住。
4. 带标记重试 `update_article_full` 失败/抛异常：不标 completed、`mark_failure_retried("persist_failed")`、旧正文保留 — Task 2 `test_retry_with_marker_update_failure_retries` 钉住。
5. `published_at` 为 `datetime` 时 context 可 JSON 序列化且 `published_at` 为 str；无标记时不带 `refetch_article_id` — Task 1 `TestRecordFailureContext` 两个用例钉住。

---

### Task 1: datetime 序列化修复 + refetch 标记透传

**Files:**
- Modify: `news/models.py:30` 附近（`NewsItem` 字段）
- Modify: `web/news.py:228`（`_run_refetch` 调 `enrich_content`）
- Modify: `news/crawler.py:1024`（`enrich_content` 签名与赋值）、`news/crawler.py:1339`（`_record_content_fetch_failure`）
- Test: `tests/test_failure_retry.py`、`tests/test_refetch.py`

**Interfaces:**
- Consumes: 现有 `Crawler.enrich_content(self, *items)`、`_record_content_fetch_failure(...)`、`NewsItem`、`pg.record_failure(...)`。
- Produces: `NewsItem.refetch_article_id: Optional[int] = None`；`Crawler.enrich_content(self, *items: NewsItem | dict, refetch_article_id: int | None = None) -> None`；失败 context 在 item 带 `refetch_article_id` 时含同名 int 键，且 `published_at` 恒为 `str`。

- [ ] **Step 1: 写失败测试**

在 `tests/test_failure_retry.py::TestRecordFailureContext` 追加两个用例。注意 `_record_content_fetch_failure` 内部 try/except 会吞掉序列化异常，用例必须 mock `Crawler._get_pg_db().record_failure` 捕获其 context 参数后再断言（沿用该文件现有 fixture/mock 方式）：

```python
def test_failure_context_serializes_datetime_and_marker(self):
    from datetime import datetime
    import json
    # 构造 item（或 dict）含 published_at=datetime(2026, 12, 25, 1, 0, 0)、refetch_article_id=555960
    # mock pg.record_failure 捕获调用参数 context；调用 _record_content_fetch_failure
    assert isinstance(context["published_at"], str)
    assert context["published_at"] != ""
    assert context["refetch_article_id"] == 555960
    json.dumps(context)  # 不抛 TypeError

def test_failure_context_without_marker_has_no_refetch_key(self):
    from datetime import datetime
    # item 无 refetch_article_id，published_at=datetime(...)，同上 mock 捕获 context
    assert "refetch_article_id" not in context
    assert isinstance(context["published_at"], str)
```

在 `tests/test_refetch.py::TestRefetchInterrupted` 的 `test_empty_content_keeps_original_article` 追加断言：`enrich_content` 被调用时带 `refetch_article_id=1`（按该用例实际 article_id）。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_failure_retry.py -q -k "failure_context"`
Expected: FAIL（`published_at` 非 str / TypeError / 缺 `refetch_article_id`）。

- [ ] **Step 3: 实现**

- `news/models.py`：`NewsItem` 加非持久化字段 `refetch_article_id: Optional[int] = None`（放在现有可选字段旁，确保默认值使现有构造不破）。
- `news/crawler.py` `enrich_content`：签名加 keyword-only `refetch_article_id: int | None = None`；对每个构建出的 item 设置 `item.refetch_article_id = refetch_article_id`（dict 入口先转 NewsItem 后同样设置）。
- `news/crawler.py` `_record_content_fetch_failure`：`"published_at": str(_item_get(item, "published_at", "") or "")`；仅当 `_item_get(item, "refetch_article_id", None) is not None` 时加入 `"refetch_article_id": int(...)`。
- `web/news.py:228` `_run_refetch`：`crawler.enrich_content(article, refetch_article_id=article_id)`。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_failure_retry.py tests/test_refetch.py -q`
Expected: 全部 PASS。

- [ ] **Step 5: Commit**

```bash
git add news/models.py web/news.py news/crawler.py tests/test_failure_retry.py tests/test_refetch.py
git commit -m "fix(retry): record refetch failure context as JSON and carry refetch_article_id"
```

---

### Task 2: 重试对 refetch 标记强制重抓并回写正文

**Files:**
- Modify: `news/crawler.py:1380`（`_retry_content_fetch_failures`）、`news/crawler.py:934-1004`（`_finish_parsed_article` 加标记分支与 `_finish_refetch_retry` helper）
- Test: `tests/test_failure_retry.py`

**Interfaces:**
- Consumes: Task 1 的 `NewsItem.refetch_article_id`、失败 context `refetch_article_id`、现有 `_run_main_batch` / `_handle_main_failure` / `mark_failure_completed` / `mark_failure_retried` / `pg.update_article_full`（与 `_run_refetch` 同字段集：tags/author/summary/category/content/published_at）。
- Produces: `_retry_content_fetch_failures` 对有 `refetch_article_id` 的待重试项豁免 `article_has_content` 跳过；`Crawler._finish_refetch_retry(self, batch, art, is_retry: bool) -> None`（在 `_finish_parsed_article` 中 `newsitem.refetch_article_id` 非空时调用；成功设 `art.state = "persisted"` 并 `mark_failure_completed(art.task_id)`，失败设 `art.state = "failed"` 并 `mark_failure_retried(..., "persist_failed")`）。

- [ ] **Step 1: 写失败测试**

在 `tests/test_failure_retry.py` 追加四条（沿用该文件已有 fake db/pg/downloader 模式；断言精确到调用/参数/状态）：

```python
def test_retry_without_marker_still_skips_existing_content(self):
    # pending 失败项 context 无 refetch_article_id，pg.article_has_content 返回 True
    # 断言 update_article_full 未调用、无抓取发生、该失败项 mark_failure_completed 被调用

def test_retry_with_marker_forces_refetch_and_updates_article(self):
    # pending 失败项 context 含 refetch_article_id=555960，pg.article_has_content 返回 True
    # 下载/解析成功（新 HuxiuParser 输出干净 markdown）
    # 断言 pg.update_article_full 调用一次，第一参 == 555960，content 为解析后 markdown
    # 断言 save_news_data 未调用、_persist_settled 未调用
    # 断言 mark_failure_completed 以该 task_id 调用一次、content_success == 1

def test_retry_with_marker_parse_empty_keeps_old_content(self):
    # 带 refetch_article_id、article_has_content=True，下载成功但解析为空
    # 断言 pg.update_article_full 未调用、mark_failure_completed 未调用
    # 断言 mark_failure_retried 调用且错误类型为 parse_empty（沿用该文件现有断言方式）

def test_retry_with_marker_update_failure_retries(self):
    # 带 refetch_article_id、解析成功、pg.update_article_full 抛异常（另加返 False 参数化）
    # 断言 mark_failure_completed 未调用、mark_failure_retried 错误类型为 persist_failed
```

如现有测试对 `_handle_main_failure` 有统一断言模式，按其模式写，不新增全局 fixture。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_failure_retry.py -q -k "retry_with"`
Expected: 新用例 FAIL（带标记项被 `article_has_content` 跳过 / 未调 `update_article_full` / 缺 `_finish_refetch_retry` 分支）。

- [ ] **Step 3: 实现**

- `_retry_content_fetch_failures`：取 `refetch_id = ctx.get("refetch_article_id")`；`if refetch_id is None and pg.article_has_content(url):` 才按原逻辑跳过；构造 `NewsItem` 时 `refetch_article_id=refetch_id`（None 即默认）。
- `_finish_parsed_article`：在 `art.persist_attempted = True`（crawler.py:951）之后、persist 分支之前判断 `newsitem.refetch_article_id` 非空，不进入 persist / `_persist_settled`，调 `self._finish_refetch_retry(batch, art, is_retry)` 后返回；helper 内字段集与 `_run_refetch` 成功路径的 `pg.update_article_full` 调用对齐（`refetch_article_id` 作第一参，tags/author/summary/category/content/published_at 对齐），成功设 `art.state = "persisted"` 并 `mark_failure_completed(art.task_id)`（`content_success` 由 `retry_failed_tasks` 按 `art.state == "persisted"` 自动计，不手工加减）；`update_article_full` 抛异常或返回 False 时设 `art.state = "failed"`、调 `mark_failure_retried(..., "persist_failed")`、不标 completed、不改库。
- 不改 `news_distilled`：refetch 更新正文后其 `content_hash` 失配，由既有 `backfill_distilled` 在后续 crawl_cycle 自动重提炼（与 `_run_refetch` 既有语义一致）。
- 解析为空/下载失败路径自然落到现有 `_handle_main_failure(is_retry=True, ...)`，确认标记在 `mark_failure_retried` 后保留、错误类型为 `parse_empty` 等既有值。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_failure_retry.py tests/test_refetch.py tests/test_web_routes.py -q`
Expected: 全部 PASS。

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py tests/test_failure_retry.py
git commit -m "fix(retry): force refetch for refetch-origin failed tasks and write back via update_article_full"
```

---

### Task 3: 全量测试

**Files:** 无新增改动。

- [ ] **Step 1: 全量测试**

Run: `uv run pytest -q`
Expected: 全绿（`failed 0`，无新增 skip；记录 passed/deselected 数）。

- [ ] **Step 2: 确认工作区干净**

Run: `git status --short`
Expected: 只有已提交改动，无未跟踪临时文件。

---

### Task 4: 合并上线与重触发（阿梁执行，worker 不做）

**Files:** 无代码改动。

- [ ] **Step 1: PR 评审通过后 fast-forward 合并到 master 并重启 `com.newsradar.daemon`**
- [ ] **Step 2: 对 8 条（511276、511279、511309、515318、517275、545189、555960、45692）重发 `POST /api/news/{id}/refetch`**
  - WAF 放过：查库 8 条 `noisy=false`、`has_video=true`、`length(content) < 1000`、555960 含「热点救得了一时销量」，页面验收。
  - WAF 仍拦：确认 8 条在 `failed_tasks` 有记录（context 含 `refetch_article_id`、`published_at` 为 str）且旧正文保留；告知主人等重试/抗爬恢复，不视作清理完成。
