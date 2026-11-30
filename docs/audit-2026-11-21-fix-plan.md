# 审计 #10-#20 修复执行方案

> 输入：`docs/audit-2026-11-21.md` 的 #10-#20。全部条目已于 2026-11-30 在 master 逐行复核成立，
> 下文行号即当前复核值。执行者：Orca worker（opencode / deepseek-v4.1-flash），
> 每个 task 一份 spec，spec 只需指向本文档对应小节。
>
> **本文件是唯一执行依据。文档没写的不要做；发现文档与代码不符，停下来报告，不要自行发挥。**

## 0. 通用约束（每个 worker 必读）

- 只改本 task「改动」小节列出的文件。不重构、不改无关代码、不加依赖、不加"为将来"的抽象。
- 动手前先 grep 被改函数/类的全部调用方，确认改动不会破坏它们。
- 遵守仓库现有模式：单测用 `tests/conftest_db.py` 的 mock 模式；集成测试标 `@pytest.mark.integration`（参考 `tests/test_agent_memory_integration.py`）。
- 完成后必须跑「验收」命令并全绿。有 skip、有失败、有没跑的，**必须如实写进报告，不许说"通过"**。
- 报告格式：① 改了什么（文件:行）② 跑了什么命令 + 实际输出摘要 ③ 遗留项/未验证项。
- `pytest` 默认排除 integration；跑指定文件时不需要额外参数。

## 0.1 分组与调度（派工时使用）

| 组 | Tasks | 共享文件，组内串行 |
|----|-------|--------------------|
| A | #10 → #12 → #13 → #18 | `storage/postgres.py` |
| B | #15 → #20 | `news/parser/` |
| C | #14 | 独立 |
| D | #16 → #17 | 独立（小任务合并派一个 worker） |
| E | #11 | 独立 |
| F | #19 | 独立 |

组间文件不相交，可并行 ≤4。

---

## Task 10 — 知识库向量维度双源不一致

**现状**：建表维度 `storage/postgres.py:40` 只读 env `KNOWLEDGE_EMBEDDING_DIM`（默认 1536）；
`config.py:280-281` 读 env **或** yaml `knowledge.embedding_dim`（默认 1536）。yaml 配 768 时表仍按 1536 建，
且 `config["knowledge"]["embedding_dim"]` 当前**没有任何消费方**——纯死配置。ingest 时向量长度
与表维度不符只会得到一条 PG 报错，无提前校验。

**改动**（两个文件）：

1. `config.py` `_load_knowledge_config`（:280-281）：`embedding_dim` 改为只读
   `KNOWLEDGE_EMBEDDING_DIM` env，删除 yaml 通道（env 无值时默认 1536 不变），加一行注释：
   单一来源与 `storage/postgres.py:40` 对齐，避免两处分叉。
2. `agent/knowledge/engine.py`：让 `KnowledgeEngine` 拿到配置维度（构造注入，来源
   `config["knowledge"]["embedding_dim"]`，`agent/factory.py` 装配处传入）。`ingest()` 对文档
   第一批 embedding 结果校验 `len(vec) == dim`，不符则抛 `ValueError`，报错文本必须写清：
   模型名、返回维度、配置/表维度、以及"换模型需同步改 KNOWLEDGE_EMBEDDING_DIM 并 DROP 重建 knowledge_chunks"。

**不做**：不改建表 DDL、不加启动时 information_schema 探测、不动 embedding.py 网络层。

**验收**：
- 新增单测（`tests/test_knowledge_engine.py`，用现有 mock embedding 模式）：向量长度不符 →
  抛 ValueError 且信息含两个维度数字；长度相符 → 正常入库。
- `pytest tests/test_knowledge_engine.py`

---

## Task 12 — Web 日期参数无校验 → 500

**现状**：`web/news.py:228-229` `date_from`/`date_to` 是裸 `str`，原样透传给
`get_recent_news` / `get_news_count` / `get_stats` / `get_sentiment_counts` /
`get_keyword_counts`（:248-267），这些查询用 `%s::date` 强转（如 `storage/postgres.py:1845`）。
`?date_from=abc` → PG `InvalidDatetimeFormat` → 未捕获 → 500。

**改动**（一个文件）：

`web/news.py` `hot_news` 路由开头（约 :233 取 db 之前）加校验：

```python
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")   # 模块级
if (date_from and not _DATE_RE.match(date_from)) \
        or (date_to and not _DATE_RE.match(date_to)):
    raise HTTPException(status_code=400, detail="invalid date, expect YYYY-MM-DD")
```

`HTTPException` 用 fastapi 的（看文件头部现有 import 方式）。只做格式校验（`\d{4}-\d{2}-\d{2}`），
不做日历合法性校验——`2026-13-99` 交给 PG 报错也走 500 可接受，不在本任务范围。

**验收**：
- 新增测试（放现有 web 路由测试文件，grep `hot-news` 找到它）：`date_from=abc` → 400；
  `date_from=2026-11-30` → 200。
- `pytest tests/test_web_routes.py`（以实际文件名为准，grep 确认）+ `pytest tests/test_agent_routes.py`

---

## Task 13 — failed_tasks 去重对无 url task 失效 + 死代码 + 并发重复重试

**现状**（`storage/postgres.py`）：
- :296-300 partial 唯一索引建在 `(task_type, (context->>'url'))` WHERE pending。`context->>'url'`
  为 NULL 时 PG 唯一索引视 NULL 互不相等 → 无 url 的 task 可重复插入，`record_failure` 的
  ON CONFLICT 永不命中。
- :2169-2200 `mark_failure_retried` 是 UPDATE，不修改 `(task_type, url)` 索引列，**不可能**
  撞唯一索引 → :2197 `except UniqueViolation` 是死分支。
- :2079 `get_pending_failures` 是纯 SELECT；daemon 与每小时 CLI 同时跑重试时是
  check-then-write，同一 task 被两边重复执行。

**改动**（一个文件，三处）：

1. **索引重建**（:296-300）：改为
   ```sql
   DROP INDEX IF EXISTS idx_failed_tasks_dedup;
   CREATE UNIQUE INDEX idx_failed_tasks_dedup
       ON failed_tasks (task_type, COALESCE(context->>'url', ''))
       WHERE status = 'pending';
   ```
   注意：必须先 DROP——`CREATE ... IF NOT EXISTS` 对已存在的旧索引是 no-op，不会更新表达式。
   DDL 放在原 CREATE 位置（init schema 内天然幂等）。
2. **删死分支**：`mark_failure_retried` 去掉 try/except `UniqueViolation`（:2180 与 :2197-2200），
   只留 UPDATE + docstring 里删掉对 unique violation 的描述。
3. **领取即占坑**：`get_pending_failures` 改为单事务 claim——
   ```sql
   UPDATE failed_tasks
   SET last_retry = NOW(), updated_at = NOW()
   WHERE id IN (
       SELECT id FROM failed_tasks
       WHERE status = 'pending'
         AND retry_times < max_retry
         AND COALESCE(last_retry, created_at)
             < NOW() - make_interval(mins => (%s * POWER(2, retry_times))::int)
       ORDER BY created_at DESC
       LIMIT %s
       FOR UPDATE SKIP LOCKED
   )
   RETURNING id, task_type, context, retry_times, max_retry,
             last_retry, status, created_at, updated_at;
   ```
   task_type 过滤条件如原样保留在子查询 WHERE。语义变化（写进 docstring）：领取即 bump
   `last_retry`，并发领取方因退避窗口被推后而不会重复领取；claim 后崩溃的 task 会在下一轮
   退避期满后重新可领取。**确认调用方**（`news/crawler.py` 两处调 `get_pending_failures`，
   grep 确认返回列 dict 的键没有变化）。

**验收**：
- 更新/新增 `tests/test_db_failed_tasks.py`（若无则放现有 failed_tasks 测试文件，grep 定位）：
  capture_sql 断言 ① 索引 DDL 含 `COALESCE(context->>'url', '')` 且前面有 DROP；
  ② claim SQL 含 `FOR UPDATE SKIP LOCKED`；③ `mark_failure_retried` 的 SQL 无 try/except 包装。
- `pytest tests/ -k failed_task`（以实际命中为准）+ `pytest tests/test_db.py`

---

## Task 18 — 写入路径真库冒烟（integration）

**现状**：`tests/conftest_db.py` 全 MockConnection/MockCursor；batch UPSERT 21 列对齐、
ON CONFLICT 仲裁、`::vector` INSERT、失败行路径从未对真 PG 执行过。

**改动**（新增一个测试文件）：

`tests/test_pg_smoke_integration.py`，全部标 `@pytest.mark.integration`。真库连接方式参考
`tests/test_agent_memory_integration.py` 的既有模式（env PG_* / newsradar_test 库）。覆盖三条：
1. `save_news_data`：构造 2-3 条 NewsData（hotlist + rss 各至少 1 条，字段齐、tier/heat/sentiment
   合法）→ 调用成功且 `get_news_count` 一致；同数据再调一次幂等（行数不变）。
2. 知识库 `::vector` 路径：用 `KnowledgeStore`/postgres 的 ingest 方法插一条 768 维假向量（维度取
   `KNOWLEDGE_EMBEDDING_DIM`，import `storage.postgres` 的常量，不要硬编码）→ semantic search
   能取回或至少不抛 SQL 错误。表若因维度不匹配不存在/报错，如实报告为 blocker。
3. 坏行路径：构造一条违反 CHECK（heat_score=999）的 NewsData → `save_news_data` 不崩溃，
   返回统计里该行计入 skipped/失败口径（按现有返回 dict 的真实键断言）。

**不做**：不修任何生产代码。冒烟发现真实 bug → 报告，由人决定后续，不在本 task 内修。

**验收**：`pytest tests/test_pg_smoke_integration.py -m integration`。PG/MinIO 不可达时：
报告里写明"环境不可用 + 具体报错"，**不许静默 skip，不许伪造通过**。

---

## Task 15 — 元数据提取跑在预处理后的片段上

**现状**：`news/parser/parser.py:72-83`——`_extract` 返回片段 → :78 `_preprocess` 清理 →
:81 `_extract_metadata(content_html, url)` 跑在**清理后的片段**上。ifanr/环球等站片段只有
`<article>`/`<html><body>`，无 `<meta>`/JSON-LD，trafilatura 取不到 author/date/summary → 恒空。

**改动**（一个文件）：

`parser.py` :81 改为对**原始入参** `html` 提取：
```python
metadata = self._extract_metadata(html, url)
```
:82-83 子类 `extracted_meta` 优先级不变（`metadata.update(extracted_meta)` 顺序保持）。
:80 的注释同步改掉（原文写着"用 _extract 返回的 HTML"）。

**风险与必做回归**：元数据来源变化可能改变部分站点的 author/date/summary 输出（比如子类片段
里被刻意保留的 meta 不再参与）。**必须全量跑 11 个站点 fixture 测试**，任何 fixture 断言失败
都要逐个核对：是"修复了恒空 bug"（更新断言为正确值）还是"破坏了原本正确的提取"（则该站点
需要在 `_extract` 的 extracted_meta 里补字段，不许全局回退）。把每个失败的处理决定写进报告。

**验收**：
- `pytest tests/parser_sites/ -v`（全量）
- `pytest tests/test_parser.py`

---

## Task 20 — 重复模板代码 + 死代码（约 -200 行）

**现状**：
- 9 处逐字拷贝的 meta-keywords 清理正则：`news/parser/sites/{fastbull,huxiu,ifeng,juejin,kr36,samrdprc,sspai,stcn,xueqiu}.py`。
- 4-6 处 lazy-image 处理（`data-src` 等）：`{cls,ifeng,ithome,thepaper,wallstreetcn,zaobao}.py`。
- `news/parser/sites/thepaper.py:194` `_build_image_markdown` 零调用方。
- `news/parser/sites/yicai.py` 空壳类（无任何 override），`__init__.py:22,61` 注册它。

**改动**（`news/parser/parser.py` + `news/parser/sites/`）：

1. `HtmlParser` 加两个 protected helper（名字沿用下述）：
   - `_strip_meta_keywords(html: str) -> str`：装那段共享的 meta-keywords 清理逻辑。
   - `_resolve_lazy_images(html: str) -> str`：装 lazy-image 处理。
   **只统一逐字相同（或仅差正则字面量且可参数化）的实现**；语义真不同的变体保持原样并在报告里列名。
2. 上述站点文件的 `_preprocess` 改调 helper；某站点逻辑与 helper 不完全一致 → 保留该站点原实现，不硬塞。
3. 删 `thepaper.py:194` `_build_image_markdown`（先 grep 确认零调用方）。
4. 删 `yicai.py` 空壳：`sites/__init__.py` 改为 `registry.register("yicai-news", HtmlParser(), domains=["yicai.com"])`
   （`HtmlParser` 已在该文件 import）；grep `YicaiParser` 全部引用（含 tests）一并清理。
   注意 CLAUDE.md 中解析器数量描述如有提及需同步（grep 确认）。

**验收**：
- `pytest tests/parser_sites/ -v`（全量，行为必须零变化——这是等价重构）
- `pytest tests/test_parser.py`
- 报告里给出净行数变化（`git diff --stat`）。

---

## Task 14 — 时区双重标准，热度与通知差 8 小时

**现状**：同一 naive `published_at`：`news/analyzer/analyzer.py:98-99` 按 UTC 算 age；
`news/notifier.py:232-234` 按已是 Asia/Shanghai 不转换。中国站点 naive 时间即本地时间 →
热度 age 系统性多算 8 小时，衰减过快。

**改动**（一个文件）：

`analyzer.py`：naive 的约定统一为**配置时区**（`config["app"]["timezone"]`，默认 Asia/Shanghai，
与 notifier 对齐）：
- `JiebaAnalyzer.__init__`（:21-22 持有 `self._config`）读出
  `self._tz_name = config.get("app", {}).get("timezone", "Asia/Shanghai")`。
- `_age_hours`（:92-101）加参数 `default_tz: str = "Asia/Shanghai"`，:98-99 的
  `dt.replace(tzinfo=timezone.utc)` 改为 `dt.replace(tzinfo=pytz.timezone(default_tz))`
  （pytz naive localize 注意：用 `pytz.timezone(tz).localize(dt)`，不要 `replace`——pytz 的
  replace 会拿错 offset）。调用方（`_calc_heat_score` 内对 `_age_hours` 的调用点，grep 定位）
  传 `default_tz=self._tz_name`；若调用点在 staticmethod 内无法拿 self，则把 tz 作为
  `_calc_heat_score` 的入参由实例侧传入，保持其纯函数性质（CLAUDE.md 声明它是 pure static）。
- 不改 notifier（它已按 Shanghai 约定）。

**验收**：
- 新增/更新单测：naive `"2026-11-30 12:00:00"`（当前上海时间 12:00 附近构造）算出的
  age ≈ 0 而非 -8 或 +16 小时；带 tz 的 ISO 串行为不变。
- `pytest tests/test_analyzer*.py`（grep 实际文件名）

---

## Task 16 — JSON Feed `items` 不判类型

**现状**：`news/fetcher/rss.py:193-199` `data.get("items", [])` 不判类型；源返回
`{"items": {...}}` 时遍历出 key 字符串，`_parse_json_item` 里 `item_data.get` 抛
AttributeError → 被 :586 兜底 except 吃掉 → 整 feed 丢弃。

**改动**（一个文件）：

:193-195 改为：
```python
items_data = data.get("items", [])
if not isinstance(items_data, list):
    print(f"[RSS] JSON Feed 'items' is not a list ({feed_url}), skipping feed")
    return []
if not items_data:
    return []
```

**验收**：
- 新增单测：`items` 为 dict / 字符串 → 返回 [] 且不抛；正常 list → 现行为不变。
  测试放现有 RSS fetcher 测试文件（grep `_parse_json_feed` 定位）。
- `pytest tests/ -k rss`（以实际命中为准）

---

## Task 17 — 用户配置正则无保护

**现状**：`news/keywords.py:184` `re.compile(pattern, flags)` 无保护。frequency_words.txt
写 `/[/` → `re.error` → `load_frequency_words` 抛异常 → 整轮邮件发不出去。

**改动**（一个文件）：

:180-184 包 try：
```python
try:
    group["regexes"].append(re.compile(pattern, flags))
except re.error as e:
    print(f"[Keywords] Invalid regex {pattern!r}, skipped: {e}")
```

**验收**：
- 新增单测（放现有 keywords 测试文件）：`/[/` 不抛、该条被跳过、其余关键词正常装载；
  合法 `/foo/i` 仍编译。
- `pytest tests/ -k keyword`（以实际命中为准）

---

## Task 11 — SQLite 云端合并 lost-update 竞态

**现状**：`cli/crawl.py:31-45` 下载当日 `db/{date}.db` → 增量写入 → :57 无条件覆盖上传。
两个重叠 CI run 后上传者覆盖前者新增行。且 `news/crawler.py:1506-1509` 按 basename
`strptime("%Y-%m-%d")` 解析 S3 key 的日期，解析失败即 :1512-1513 静默 skip——
**这是本任务最大的坑：新命名不改这两处，分片会被 sync 永久忽略。**

**改动**（两个文件）：

1. `cli/crawl.py`：
   - 删除 :31-45 的"下载当日 DB 恢复"块（append-only 后无累计快照可恢复，每次 run 从空库起步，
     只装本次新增）。注释同步删。
   - :57 上传 key 改为分片：`f"db/{date}/{datetime.now().strftime('%H%M%S')}.db"`
     （datetime 从现有 import 方式取；时区用与 `format_date_today(tz)` 同一个 `tz` 的当前时间，
     可用 `utils.get_configured_time(tz)`）。打印信息带上分片 key。
2. `news/crawler.py` `sync_from_cloud`（:1503-1513 与 :1529 两处）：
   日期提取改为对**完整 key** 正则匹配 `r"(\d{4}-\d{2}-\d{2})"`，取第一个匹配；无匹配 skip。
   :1529 处 `date_str` 同样从 key 提取（供 `_rows_to_newsdata(rows, date_str)` 使用，
   保持原语义：该分片所属日期）。旧格式 `db/2026-06-10.db` 必须仍然兼容（正则两种都能命中）。

**验收**：
- 新增/更新单测：
  ① `cli/crawl.py` 分片 key 含 `db/{date}/` 且非覆盖日文件（若现有测试结构不便测函数内部，
     把 key 生成提成模块级小函数测它）；
  ② `sync_from_cloud` 的 key→日期解析：`db/2026-06-10.db`、`db/2026-11-30/103055.db` 都得到
     正确日期，`db/manual-backup.db` 被跳过（该解析若内联在方法里，提成可测的纯函数）。
- `pytest tests/ -k "sync or crawl"`（以实际命中为准）

---

## Task 19 — `normalize_url` 死代码（需用户二选一，未批准前不派工）

**现状**：`utils.py:78` `normalize_url` 零调用方；去重（`news/crawler.py:838`）、存量查重
`_filter_existing_content_urls`、UPSERT 冲突键全用原始 URL 串 → 同文 RSS 带 utm 与热榜不带
被当两条。

**关键约束（审计未提）**：UPSERT 冲突键是 `(source_id, url)`。只在抓取侧 normalize 会让新
normalized URL 与存量原始 URL 行**永久分裂成两篇文章**。正确接入 = 抓取边界 normalize +
存量迁移脚本（含同 source 下 normalize 后撞唯一键的行合并：保留有正文/最新一行，删其余）。

**方案 A（完整修复，约 +80 行含迁移脚本）**：
1. `Crawler.fetch_all` 在 dedup 之前对每条 `item["url"] = normalize_url(item["url"])`
   （import `utils.normalize_url`）。
2. `scripts/migrate_normalize_urls.py`（参考 `scripts/migrate_postgresql.py` 的连接模式）：
   扫 `news_articles` 全表 → Python 侧 normalize → 分组（source_id, normalized）→ 组内保留
   `content` 非空优先、否则最新的一行 UPDATE 其 url，其余 DELETE；幂等（已是 normalized 的跳过）。
   脚本跑前打印影响行数并要求 `--force` 确认（对齐 `cli/db.py` 的风格）。
3. 部署顺序：先跑迁移，再上新版抓取代码。

**方案 B（最小改动，接受跨源重复）**：删 `utils.py:78` 起的 `normalize_url` 及其
`COMMON_TRACKING_PARAMS`/`PLATFORM_PARAMS_TO_REMOVE` 常量（先 grep 确认 tests 之外的引用一并处理）。

**推荐**：B（迁移含删行合并，交给 flash worker 风险偏高；A 留给人工或更强模型执行）。
**此 task 在用户明确选择 A/B 之前不派工。**

**验收（按所选方案）**：A：迁移脚本 dry-run 输出单测 + `pytest tests/ -k crawler`；
B：`pytest`（全量，确认无 import 残留）。

---

## 附录：派工 spec 模板

```
执行 docs/audit-2026-11-21-fix-plan.md 的 Task <N>。
先读该文档「0. 通用约束」和 Task <N> 小节，只做小节内的事。
文档与代码不一致时停下来报告，不要自行发挥。
完成后按约束里的报告格式回报。
```
