# refetch 失败记录修复与 failed task 强制重抓

- 日期：2026-12-25
- 状态：待 CTO 评审 / 主人已选方案
- 关联 Item：#95（虎嗅视频页正文噪音修复的存量清理前置）
- 规模：小改（短设计）

## 1. 背景与痛点

item 95 合并后，8 条存量虎嗅视频页（511276、511279、511309、515318、517275、545189、555960、45692）refetch 全部失败：抓取阶段被虎嗅 Aliyun WAF 挑战拦截，`_run_refetch` 报「正文抓取失败,已保留原正文」。调查另发现两个既有问题：

1. **失败记录 datetime 序列化 bug**：`web/news.py::_run_refetch` 把 DB 行（`published_at` 为 `datetime`）交给 `enrich_content`；下载失败后 `news/crawler.py:1339` `_record_content_fetch_failure` 把 `published_at` 原样放进 context，`storage/postgres.py::record_failure` 的 `json.dumps(context)` 抛 `TypeError`，被 `crawler.py:1350` 吞掉 → `failed_tasks` 未落库，既有重试机制收不到失败任务。
2. **重试会跳过已有正文的文章**：`news/crawler.py:1380` `_retry_content_fetch_failures` 用 `pg.article_has_content(url)` 判断，这 8 条旧噪音正文仍在库 → 即使进了 `failed_tasks`，重试也只 `mark_failure_completed` 跳过，不重抓。

主人已定（item 95 回答）：修 datetime bug + 重试对 refetch 失败项强制重抓；不绕 WAF、不做额外抓取入口。

## 2. 目标 / 非目标 / anti-goals

### 目标

- refetch 失败能正常写入 `failed_tasks`（context 可 JSON 序列化）。
- 来自 `/api/news/{id}/refetch` 的失败任务在既有重试循环（`Crawler.crawl_cycle → retry_failed_tasks`，60 分钟一轮，也可 `POST /api/trigger/crawl`）中被重抓，成功时按 refetch 语义更新对应 `news_articles` 行正文。
- 普通主批次 / backfill / cloud 失败任务的「已有正文即跳过」语义不变。
- 单测覆盖 datetime 序列化、标记写入、强制重抓成功/失败分支。

### 非目标

- 不绕过虎嗅 Aliyun WAF、不解决反爬（WAF 仍在时重试继续失败并保留旧正文）。
- 不改重试间隔/次数（沿用 `max_retry=3`、`60min*2^retry_times` 退避）。
- 不改 `HuxiuParser` 与已合并的 item 95 解析逻辑；不改前端/DB schema/CLI。
- 不手工改 8 条存量正文。

### anti-goals（出现即算失败）

- 带 refetch 标记的失败项重试成功后，旧正文未被替换（仍指向旧内容或 `save_news_data` UPSERT 保留旧正文）。
- 普通主批次/backfill/cloud 失败项开始重抓已有正文文章（误伤跳过语义）。
- context 无标记时出现 `refetch_article_id` 键。
- 解析失败或 `update_article_full` 失败时写入半截正文或标记 completed。
- datetime 仍导致 `record_failure` 抛序列化异常。

## 3. 总体技术结构

1. **标记传递**：`web/news.py:228` 调 `crawler.enrich_content(article, refetch_article_id=article_id)`；`news/crawler.py:1024` `enrich_content` 新增 keyword-only 参数 `refetch_article_id: int | None = None`，建好 item 后设 `item.refetch_article_id`；`news/models.py:30` 附近给 `NewsItem` 加非持久化路由字段 `refetch_article_id: Optional[int] = None`（不改 `_retry_content_fetch_failures` 既有 2-tuple 契约）。
2. **失败记录**：`_record_content_fetch_failure`（crawler.py:1339）`published_at` 用 `str(...)`；item 带 `refetch_article_id` 时才写入 context 同名键，普通主批次不带该键。
3. **重试豁免与重抓**：`_retry_content_fetch_failures:1380` 读 `ctx.get("refetch_article_id")`，有值时跳过 `pg.article_has_content` 检查并构造带 `refetch_article_id` 的 NewsItem；无值完全保持原逻辑。重抓仍进 `_run_main_batch(analyze=False, POSTGRESQL, is_retry=True)`，复用现有下载/浏览器升级/WAF 拦截/新 parser。
4. **回写**：`_finish_parsed_article:956` 前加分支：`item.refetch_article_id` 非空时不走 persist / `_persist_settled`（避免 UPSERT 保留旧正文与旧正文让 settled 校验恒真），改调与 `_run_refetch` 相同的 `pg.update_article_full(refetch_article_id, ...)`；成功 `mark_failure_completed`，失败按 `persist_failed` 调 `mark_failure_retried`、不改库。

## 4. 备选与取舍

| 方案 | 说明 | 结论 |
|---|---|---|
| 修 datetime + 失败 context 带 `refetch_article_id` 标记，重试分支直接 `update_article_full` | 复用现有重试循环与下载管线；标记仅 refetch 失败才有，不影响主批次跳过语义 | **主人已定**（推荐） |
| 只修 datetime `str()` | 最小但 8 条仍被 `article_has_content` 跳过，不会自动重抓 | 否（需人工恢复后重发 refetch） |
| 独立 refetch 重试循环 | 需另写调度、捕获 error_kind，改动更大 | 否 |

## 5. 技术上下文

- `web/news.py:228` `_run_refetch` 调 `crawler.enrich_content(article)`；`_run_refetch` 成功路径用 `pg.update_article_full`。
- `news/crawler.py:1339` `_record_content_fetch_failure` 构造 context → `storage/postgres.py:3091` `record_failure` `json.dumps(context)`；`crawler.py:1350` 吞序列化异常。
- `news/crawler.py:1380` `_retry_content_fetch_failures` 跳过已有正文；`crawler.py:2603-2610` `crawl_cycle → retry_failed_tasks`；`main.py:222-225` 60 分钟 job；`POST /api/trigger/crawl` 可手动触发。
- `news/crawler.py:934-1003` `_finish_parsed_article`（persist/`_persist_settled`）；`mark_failure_retried` 只 merge error/error_kind，标记在重试间保留。
- 测试：`tests/test_failure_retry.py`、`tests/test_refetch.py::TestRefetchInterrupted`（现有 mock 缺 `published_at`）。

## 6. 边界与错误处理

| 场景 | 预期 |
|---|---|
| 无标记失败（主批次/backfill/cloud） | context 不含 `refetch_article_id`，重试跳过语义不变 |
| 带标记失败重试遇到 WAF/下载失败 | 走 `_handle_main_failure(is_retry=True)` → `mark_failure_retried`，保留标记与旧正文 |
| 带标记失败重试解析为空 | `mark_failure_retried`（`parse_empty`），不改库，不标 completed |
| `update_article_full` 抛异常或返回 False | `mark_failure_retried`（`persist_failed`），不改库，不标 completed |
| 带标记重试成功 | `update_article_full(refetch_article_id, ...)` 一次、`mark_failure_completed`、`content_success=1` |
| 重试达 `max_retry=3` | 状态 `failed` 不再领取（沿用现有） |
| 同 URL 已有无标记 pending 失败项 | `record_failure` 冲突丢弃会写不进新标记；当前 8 条因原 bug 无记录，不受影响 |
| `published_at` 为 `datetime` 或空 | context 中均为 `str`，`json.dumps` 成功 |

## 7. 风险与遗留

- WAF 仍拦截时，8 条会进入 `failed_tasks` 并按退避重试，失败期间保留旧噪音正文；抗爬恢复后需等重试窗口或手动 `POST /api/trigger/crawl`（不影响手动 `POST /api/news/{id}/refetch`）。
- `_dict_to_newsitem` 的 `published_at`/`crawled_at` 类型仍可能保留 datetime（当前不进 JSON），不在本单范围。
- 8 条存量清理验收依赖 WAF 是否放行；若持续拦截，item 95 在 failed_tasks 里挂着，不视作清理完成。
