# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Documentation

模块设计文档在 `docs/` 目录，按需读取：
- [analyzer.md](docs/analyzer.md) — 热度评分 + 情感分析 + 关键词提取
- [parser.md](docs/parser.md) — HTML 提取流水线 + Registry 路由
- [storage.md](docs/storage.md) — PostgreSQL / SQLite+S3 双存储
- [crawler.md](docs/crawler.md) — 爬取管线 + 内容富化 + 失败重试
- [web.md](docs/web.md) — FastAPI 前端 + 通知系统
- [daemon.md](docs/daemon.md) — 后台调度 + 启动序列
- [agent/architecture-v1.md](docs/agent/architecture-v1.md) — AI Agent 子系统设计（Phase 1-3 完成）
- [agent/configuration.md](docs/agent/configuration.md) — 配置参考
- [agent/phase0-chat.md](docs/agent/phase0-chat.md) — 聊天 Agent 设计
- [agent/news-distillation.md](docs/agent/news-distillation.md) — 新闻提炼与语义检索（已实施）

历史开发记录在 `docs/superpowers/`（plans + specs），不主动加载。

## CLI 模块结构

CLI 使用 Typer 框架，入口在 `cli/__init__.py`：

```
cli/
├── __init__.py   # Typer app 创建 + 子命令注册
├── crawl.py      # python -m cli crawl — 抓取 → SQLite
├── notify.py     # python -m cli notify — 关键词匹配 → 邮件
├── grab.py       # python -m cli grab-one — 单 URL 测试
├── knowledge.py  # python -m cli knowledge - 知识库 ingest/search/list/clear
├── agent.py      # python -m cli agent - 角色定义 create/list/delete
├── distill.py    # python -m cli distill - 存量提炼回填（--start/--end/--dry-run）
├── image_origins.py # python -m cli backfill-image-origins / reconcile-image-origins / migrate-legacy-image-paths - 图片映射种子、手动 S3 对账与旧裸路径迁移
└── db.py         # python -m cli db clear — 数据库维护
```

`python -m cli` 自动路由到 `cli.__main__`，后者调用 `cli.app()`。

## 环境设置

```bash
# 1. 安装依赖 (Python 3.13 —— 见 .python-version；3.15 无 psycopg2-binary wheel)
uv sync
uv pip install pytest  # pytest 不在 pyproject.toml 中
crawl4ai-setup  # 装 patchright 浏览器(WAF 站点抓取)

# 2. 启动基础设施 (PostgreSQL 16 + MinIO)
docker compose up -d

# 3. 配置环境变量（config.py 在 import 时自动加载 .env，不需要 source）
cp env.example .env
# 按需编辑 .env，至少填写 EMAIL_*、S3、MODELS_*_API_KEY

# 4. Ollama —— 知识库 embedding（knowledge.enabled: true 时必需）
brew install ollama
brew services start ollama        # 常驻 :11434
ollama pull nomic-embed-text      # 768 维，必须与 KNOWLEDGE_EMBEDDING_DIM 一致
```

Ollama 只在知识库开启时需要：`knowledge.enabled: false` 时角色退化为纯 prompt；也可把 `KNOWLEDGE_EMBEDDING_BASE_URL` 指向其它 OpenAI 兼容 `/v1/embeddings` 服务。

配置优先级：**环境变量 > .env > config.yaml**。`.env` 由 `config.py` 在 import 时 `load_dotenv(override=False)` 加载（main / `python -m cli` / MCP server 全入口生效），shell 里已 export 的变量优先。可通过 `CONFIG_PATH` 指定配置文件路径。

## Commands

```bash
# Local daemon — PostgreSQL + FastAPI web dashboard
python main.py
CONFIG_PATH=/path/to/custom.yaml python main.py  # 指定配置文件

# Cloud CI (GitHub Actions) — fetch + SQLite + S3
python -m cli crawl
python -m cli notify

# Test content extraction on a single URL
python -m cli grab-one "https://example.com" --output-style markdown
python -m cli grab-one "https://example.com" --output-style postgresql --images

# Database maintenance
python -m cli db clear --start "2026-07-02" --end "2026-07-04" --force
python -m cli db clear --all --force

# Knowledge base (pgvector) - requires `knowledge.enabled: true` + embedding key
python -m cli knowledge ingest path/to/doc.md --namespace buffett   # 导入文档
python -m cli knowledge search "查询语句" --namespace buffett        # 语义检索
python -m cli knowledge list --namespace buffett                    # 查看切片数
python -m cli knowledge clear --namespace buffett --force           # 清空命名空间

# News distillation backfill (requires 本地 Ollama 的 MODELS_DISTILL_*（base_url 指向 localhost）与 batch_distill 配置段；不再依赖 analyzer.backend)
python -m cli distill --start "2026-11-01" --end "2026-11-30"      # 存量提炼回填
python -m cli distill --dry-run                                    # 只估数量与 token

# Image origin seed (recent N days articles -> image_origins pending rows)
python -m cli backfill-image-origins --days 7

# Image origin manual S3 reconcile (recent N days by image_origins.updated_at; missing -> pending)
python -m cli reconcile-image-origins --days 7

# Legacy bare image path migration (dry-run by default; --apply writes; backup both tables first)
python -m cli migrate-legacy-image-paths [--apply] [--batch-size N] [--limit N]

# MCP Server (standalone)
python -m agent.mcp.news_server                           # stdio mode (default)
python -m agent.mcp.news_server --transport sse --port 8001  # HTTP SSE mode

# Tests
pytest                                                           # unit tests only (default)
pytest -m integration                                            # integration tests
pytest tests/test_agent_agent.py                                 # agent unit tests
pytest tests/test_agent_tools.py                                 # tool tests
pytest tests/test_agent_memory.py                                # memory module tests
pytest tests/test_agent_memory_integration.py -m integration     # memory PG integration
pytest tests/test_agent_routes.py                                # agent API routes
pytest tests/test_agent_db.py                                    # agent DB operations
pytest --cov=. --cov-report=term-missing                         # coverage
```

## Architecture

NewsRadar is a **news aggregation system** with two operational modes sharing the same fetch logic:

- **Local daemon** (`main.py`) — PostgreSQL, FastAPI, background workers (signal-driven Event model)
- **Cloud CI** (`cli/` + GitHub Actions) — hourly crawl + 4× daily notify, SQLite → S3

### News fetch pipeline

```
Config sources ──► Fetcher 实例（每源一个）──► SourceRunner 并行抓源 + 配置顺序合并
                                                         │
                       去重（URL priority / (source_id,guid)）+ 跳过已有正文
                                                         │
                    主链路 Downloader（HTML WorkerPool / WAF 域名 lane）
                                                         │
                 Parser.parse → analyze → 立即 persist（同事务登记 image_origins）→ PG 派生层
                                                         │
                     独立 lazy ImageUpdate pipeline（update_images）
                                                         │
                    消费 image_origins 队列 → 写 storage_key（丢图检查走手动 CLI reconcile-image-origins）
```

### Fetcher / SourceRunner（`news/fetcher/`）

- `Fetcher` ABC（`fetcher.py`）：`source_id/source_name/source_type/enabled`，`fetch_items(limiter=None) -> List[NewsItem]`；有效条件 `url` 非空或（`guid` 非空且 `content` 非空），产出前 `clean_url`；无效条目过滤日志。
- `NewsnowFetcher(config, source)`：一个平台一个实例；保留 `NewsFetcher.fetch_data` 重试、同平台 title 合并/ranks/published_date 推导；限速经 `HostRateLimiter`（interval ±15%）。
- `RssFetcher(config, feed_cfg, timezone=...)`：一个 feed 一个实例；保留 `max_items` / `max_age_days` 与无 URL inline `<content:encoded>` fallback（解析 markdown 放 `NewsItem.content`，保留 `guid`）；限速 ±20%。
- `SourceRunner`（`runner.py`）：线程池 `source_workers` 并行 `fetch_items(limiter)`，全部返回后按配置顺序合并（不按完成顺序）；单源异常只日志返回空；`HostRateLimiter` per-host 锁 + 单调钟；线程池调用内创建并 join（CI 不残留线程）。

### OutputStyle 枚举

`OutputStyle`（`news/crawler.py`）决定 `Crawler.persist()` 路由：

| 值 | 存储目标 | 场景 |
|----|----------|------|
| `POSTGRESQL` | PostgreSQL（UPSERT；热榜冲突仅在已有正文为空时回填） | daemon 本地运行 |
| `SQLITE` | SQLite（按日分库 `output/news_YYYY-MM-DD.db`） | Cloud CI |
| `MARKDOWN` | 本地 `.md` 文件 | `grab-one` 调试 |
| `HTML` | 本地 `.html` 文件 | `grab-one` 调试 |

### Crawler: fetch_all() 完整流程

`Crawler.fetch_all(output_style, with_content=False)`：

1. **Source** — `SourceRunner` 并行抓源，按配置顺序合并。
2. **Dedup / Skip** — `_dedup_items_by_url()`（URL priority 最高者胜；同 priority 保留先出现；无 URL 按 `(source_id, guid)` 去重）→ `_filter_existing_content_urls()`（PG 批量查已有正文；无 PG 一次探测失败整批跳过）。
3. **主链路（with_content=True）** — 每个有 URL 条目创建文章状态并提交 HTML 到主链路 `Downloader`（`PRIORITY_HIGH`）；无 URL 但有 inline content 的条目直接进入 analyze/persist。continuation 在完成下载的 worker 线程锁外执行 `Parser.parse` →（analyze=True 时）`_analyze_items([item])` → **立即 `persist(item)`**（逐篇，不等其他下载/图片）；settled 校验：`save_news_data processed>0` 或回读 `article_has_content(url)` 为真；POSTGRESQL 下紧接着 `_persist_distilled`/`_persist_embeddings`。HTTP→browser 升级：初始 `type=="http"` 遇 `waf_challenge`/`parse_empty` 按五步协议（cond 内状态/pending+1 → 释放锁 → submit → add_done_callback → 当前 finally pending−1）重提交 `type="browser"`；判定先于失败记录/空正文 persist；`waf_challenge` 学 host、`parse_empty` 只升当前 URL、browser 不再升级、`browser_start_failed` 清学习条目。
   - HTML 失败：非 stop 记 `failed_tasks(content_fetch, error=真实错误, error_kind=...)`，仍持久化元数据空正文行（只算 heat）。
   - 解析 None：记 `failed_tasks(content_fetch, "No content extracted", error_kind="parse_empty")`，仍持久化元数据空正文行。
   - persist 失败/未写入：状态 failed，不标 persisted；普通批次记 `error_kind="persist_failed"`，重试批次 persist 异常保持 pending。
   - stop/cancelled：不再提交剩余条目，迟到回调丢弃，不 persist、不记失败、不 submit；已 persist 文章保留。
   - 返回 `{"total", "hotlist", "rss", "persisted", "failed"}`。
4. **CI `with_content=False`** — 不创建 Downloader/线程/浏览器、不 import crawl4ai；保留 `_analyze_items`（heat）+ 单次批 `persist`，返回 `persisted=len(items), failed=0`。
5. **`enrich_content(*items)`** — 只补正文（有 URL 无 content 的条目走 Downloader + Parser；与主批次同一升级语义；dict 入口边界转 `NewsItem` 并写回 `title/content/author/published_at/summary/category/tags`）；不 analyze、不 persist、不下载图片。
6. **`Crawler.fetch(url, output_style, with_content=True)`** — 单 URL 下载/解析/analyze/立即持久化；初始 type → 下载 → 解析/最小质量 → 必要时升级 browser 一次 → 仍失败抛异常；入口 `clean_url`。

### Downloader（`news/downloader.py`）

唯一网络下载入口，主链路与图片 pipeline 各持有一个实例（池隔离）：

- `DownloadRequest(url, kind, referer="", priority=0, type="auto")` / `DownloadResponse(ok, error, html, content, content_type, error_kind="")`；`submit(req) -> Future` 非阻塞（优先级队列，高优先级先）；非法 URL 立即失败 `"invalid url: <url>"`/`invalid_url`；stop 后立即 `"stopped"`/`stopped`。`type` 取 `"auto"|"http"|"browser"`。
- `HostChannelPolicy`：静态种子 `{xueqiu.com, huxiu.com, juejin.cn, 36kr.com}`（去一个前导 `www.` 精确匹配，不扩子域）+ 进程内粘性学习集合（无 TTL、不落库；`mark_browser_first`/`clear_browser_first`/`lane_key`）；daemon 共享给每轮 Crawler 与 Web/batch crawler。
- HTTP 通道：`requests.Session` + 连接池 ≥ workers + encoding hook；3 次尝试（2s/4s 退避，stop 可打断）。图片只走 HTTP（`kind="image"` 永远 `"http"`，不做 WAF 检查）。异常分类 `error_kind`（`ssl_eof`/`ssl_error`/`proxy_error`/`timeout`/`connection_error`/`http_4xx`/`http_5xx`/`invalid_url`/`unknown`）；WAF 硬信号 `looks_like_waf_response`（2xx 强组合挑战页或 WAF 状态 403/412/429/503 + 强 cookie/挑战 body）返回 `ok=False, error="WAF challenge detected", error_kind="waf_challenge"` 且不原地重试；SSL EOF 换新 Session 重试；`crawler.proxy_bypass_hosts`（默认 `["csrc.gov.cn"]`，含子域）走 `trust_env=False` 直连 Session（忽略环境代理/`NO_PROXY`/证书 env/`.netrc`）。
- WAF 浏览器通道：`resolve_channel(url, kind="html", requested="auto") -> "browser" | "http"`（`kind!="html"` 永远 http；显式 `requested` 优先；非法值 ValueError；auto 查 policy）。每个规范化 host 独立 lane（独立队列/worker/事件循环/`AsyncWebCrawler`（`max_pages_before_recycle=1` 每页回收并重启浏览器进程），并发 1，独立 `waf_request_interval` 默认 3s+抖动、`max_retry` 默认 3 重试）；lane 状态 `starting|ready|failed` + `start_error`；启动失败返回 `"browser lane start failed: <err>"`/`browser_start_failed`（不误报 stopped），只有全局 stop 返回 `"stopped"`；挑战检测统一 `looks_like_waf_challenge`（严格判据，空 html 也 `"WAF challenge detected"`/`waf_challenge`；`arun` 失败 `browser_error`）→ 回收重建浏览器（全新 profile，末次不回收）；close 超时兜底 `_force_stop_crawl4ai_driver`；图片永不走浏览器。
- 生命周期：`Crawler.__init__` 不建 Downloader/线程/浏览器，模块顶层不 import crawl4ai；`stop()` 终态释放（不 join、不重建）、`close()` 释放并等待（含直连 Session）；均幂等、线程安全、不抛异常。

### 图片更新 pipeline（lazy、独立、可关闭）

图片管线基于 `image_origins` 映射表（`original_url_hash → storage_key`），**不改写 `news_articles.content` / `updated_at` / `news_distilled.content_hash`**（一次性 `migrate-legacy-image-paths` 迁移 CLI 是存量旧正文的例外）：

- **登记**：`save_news_data` 每页与正文 INSERT 同一 `with conn:` 事务登记远程图片 URL（`ImageOriginRegistrationError` 不被 100→10→1 降级吞掉，异常回滚该页）；`update_article_content` / `update_article_full` 同事务登记；只登记本次实际写入正文的行（RSS 旧正文非空不登记、`skip_existing` 不登记）。共享工具 `news/image_urls.py`：`normalize_image_url` / `image_url_hash` / `extract_remote_image_urls` / `replace_remote_image_urls`。
- **种子**：`python -m cli backfill-image-origins --days 7` 幂等登记近 7 天正文远程图片 URL。
- **手动对账**：`python -m cli reconcile-image-origins [--days N]`（默认 7、最小 1）用 `S3Storage.list_all_keys("news/")` 全量列举检查 `image_origins.updated_at` 最近 N 天内的已映射行；缺失对象行 `clear_missing_image_origins` 回置 `storage_key=NULL`（由下一轮 job 重下）。`--days` 过滤 `updated_at` 不是首次下载时间；S3 配置缺失/列举失败退出码 1 且不清映射。
- **存量旧路径迁移**：`python -m cli migrate-legacy-image-paths [--apply] [--batch-size N] [--limit N]` 一次性把正文旧裸 `images/<file>` 改写为 S3 实际存在的 `news/YYYY-MM-DD/images/<file>`（日期优先级 `updated_at`、`created_at`、`created_at - 1 天`、`created_at + 1 天`；S3 不存在的保留原样并报未解析数）。默认 dry-run 不写库，`--apply` 才写；只改 `news_articles.content`、不改 `updated_at`；文章更新带 `content` 旧值乐观锁（并发冲突跳过并报告，可重跑幂等）；对改写前后 `content_hash`（`sha256(content[:4000])`）变化的文章按 `WHERE url = %s AND content_hash = old_hash` 原子守卫刷新 `news_distilled.content_hash`（不做读时预检，stale 行不命中）；S3 列举失败/无图片对象时不写库、退出码 1。执行 `--apply` 前必须完成 `news_articles`/`news_distilled` 两表备份并验证可恢复（`pg_dump -Fc` + `pg_restore` 到临时库核对行数），并先 `--limit 500 --apply` 小批量验证再全量。
- `Crawler.update_images(article_urls=None, force=False, image_storage=None)`（daemon `ImageUpdate` job，每 `crawler.image_update_circle` 分钟新建 Crawler + `finally stop()`）：
  - `crawler.download_images=false` 或 stop → 立即返回零计数。
  - 完整周期只消费待下载队列，不做任何 S3 列举/对账；完整周期忽略 `force=True`（记 warning）。
  - 候选：`get_pending_image_origins()`（`storage_key IS NULL`）扣除被未到期/永久失败 `failed_tasks` 阻塞的 URL（历史 URL 先 `normalize_image_url`）；到期任务对应行已有 `storage_key` 直接 `mark_failure_completed`，无对应行忽略等 7 天清理；同一归一 URL 多条历史行只下载一次、成功后 `mark_failures_completed` 全部标 completed。
  - 限定调用（`article_urls` 非 None，grab-one `--images`）：先从已落库 `content` 幂等 `record_image_urls` 再取候选；`force=True` 重下已有 `storage_key` 行。
  - single-flight key `(id(storage), target_dir, canonical_url)`（`target_dir = news/{今天}/images`），保存重试 3 次；成功 `set_image_origin_storage_key`（撞键 warning）才计 `applied` 并标失败任务完成；失败沿用 `mark_failure_retried` / `record_failure("image_download", {url: 归一化 URL, article_url: referer, target_dir, error, error_kind})`，`storage_key` 保持 NULL。
  - stop 中断不更新映射、不标 completed/retried、不记新失败。
  - 返回四键：`scanned`（候选行数）/`downloaded`/`failed`/`applied`（成功写 `storage_key` 行数，≤ downloaded）。
  - 旧函数 `apply_image_updates` / `rewrite_article_image_content` / `_scan_image_articles` / `find_articles_by_image_urls` 保留不删，但不在调用链上。
- web 详情页先 `_apply_image_origin_map`（按 `image_origins` 把已映射远程图替换为 `/media/{storage_key}`，未命中保留远程 URL，查表异常 warning 降级），再 `_resolve_image_paths` 单趟锚定：`news/YYYY-MM-DD/images/...` → `/media/news/...`；旧裸 `images/...` → `/media/news/{updated_at 日期}/images/...`；远程/`/media/...` 不动，幂等。

### Cloud sync 流程

`Crawler.sync_from_cloud()` 将 CI 抓取的 SQLite 快照增量合并到 PG：
1. 查询 PG 中最新的 `crawled_from='cloud'` 记录的 `updated_at`
2. 列出 S3 `db/` 前缀下所有 `.db` 文件，过滤日期 >= 阈值
3. 逐日下载，按 `created_at` 过滤增量行，`enrich_content`（只补正文/不图片）→ UPSERT（非 DO NOTHING，会刷新元数据）；正文写入时自动登记远程图片 URL 到 `image_origins`，图片由 ImageUpdate pipeline 消费待下载队列；S3 丢图检查走手动 `python -m cli reconcile-image-origins`

### 失败重试系统

- `failed_tasks` 表记录失败的 content_fetch / image_download / distill，带 `max_retry`、`retry_times`，context 含 `error` 与稳定 `error_kind`（`waf_challenge`/`ssl_eof`/`ssl_error`/`proxy_error`/`timeout`/`connection_error`/`http_4xx`/`http_5xx`/`parse_empty`/`parse_low_quality`/`browser_error`/`browser_start_failed`/`persist_failed`/`image_save_failed`/`invalid_url`/`backfill_missing`/`stopped`/`unknown`）；`mark_failure_retried(task_id, error="", error_kind="")` 把 error 合并进 context，`error_kind` 非空时追加 `jsonb_build_object('error_kind', %s)`（参数绑定 `(error, error_kind, task_id)`），空时不覆盖已有 kind。只统计 content_fetch/image_download，不记 feed_fetch、不新增表；`python -m cli fetch-stats` 只读聚合 source/host/error_kind（天数 clamp 到 retention，旧记录记 `legacy`）。
- `retry_failed_tasks()` 每轮先清理超过 `failure_retention_days`（默认 7 天）的过期任务，再做 **content_fetch 重试/backfill**（主链路批次，`analyze=False`）：
  - `_retry_content_fetch_failures` 收集到期 pending 任务（URL 先 `clean_url`；已有正文直接 completed）；`_backfill_missing_content_failures` 对无正文且无 pending/failed 记录的近期文章先 `record_failure("content_fetch", context, max_retry)` 建 pending（`error_kind="backfill_missing"`）再并入同一批次。
  - 逐条结算：settled（persist 成功且校验通过）→ `mark_failure_completed`；failed(error) → `mark_failure_retried(task_id, error=真实错误, error_kind=...)`（不再 `record_failure` 吞 pending；persist-not-settled 为 `persist_failed`）；stopped 或 persist 抛异常 → 保持 pending。
  - 批量上限 `retry_batch_size`（默认 200）新任务优先；单条异常跳过不炸整轮。
  - image_download 重试归属 `Crawler.update_images()`；distill 重试/backfill 保留在 `retry_failed_tasks()` 末尾（`backend=agent` 回滚态；批量由 `DistillBatchJob` 驱动）。
- 指数退避：`get_pending_failures()` 只取距 `last_retry`（新任务取 `created_at`）已过 `retry_backoff_base_minutes * 2^retry_times` 分钟的任务（默认 60 → 1h/2h/4h…）。

### Key modules
- `news/crawler.py` — `Crawler` 编排：主内容 pipeline（即时落库）、图片更新 pipeline（`update_images`）、content_fetch 重试、cloud sync；延迟资源加锁 double-check；专用单线程 Analyzer worker；共享 embedding 串行锁
- `news/downloader.py` — `Downloader` / `DownloadRequest` / `DownloadResponse` / WAF 域名 lane（WorkerPool + HTTP/WAF 通道）
- `news/fetcher/` — `Fetcher` ABC + `NewsnowFetcher`（按源实例）+ `RssFetcher`（按 feed 实例）+ `runner.py`（`HostRateLimiter` / `SourceRunner`）
- `news/models.py` — `NewsItem` / `NewsData` dataclasses. `NewsItem.ranks` = `[[rank, total], ...]` JSONB; `heat_score` = 0-100
- `news/parser/` — HtmlParser + Registry + 24 个站点解析器（29 条 source_id 注册）。Three-tier extraction: custom hook → readability → HTML-strip fallback
- `news/analyzer/` — `Analyzer` ABC + `JiebaAnalyzer` (heat + sentiment + keywords) + `AgentAnalyzer` (LLM 提炼：一次调用产 `_distilled`，主表回填 summary/tags/sentiment，jieba 组合兜底)
- `news/notifier.py` — HTML report + SMTP email
- `news/keywords.py` — parses `frequency_words.txt` format
- `news/constants.py` — tier labels/colors, source types, sentiment thresholds
- `utils.py` — time formatting (timezone-aware, default `Asia/Shanghai`), `clean_url()`
- `config.py` — YAML + env vars, **env 优先级高于 YAML**；`crawler` 白名单含 `source_workers=8`、`image_max_workers=16`、`download_images=true`、`image_update_circle=60`、`proxy_bypass_hosts=["csrc.gov.cn"]`；`postgresql.max_connections` 默认 48

### Storage (详见 [docs/storage.md](docs/storage.md))

- **PostgreSQL** — canonical store. ThreadedConnectionPool, batch UPSERT, GIN+trigram CJK search. Two UPSERT templates: `_UPDATE_SET` (preserve content) / `_UPDATE_SET_OVERWRITE` (replace).
- **图片原始 URL 映射（`image_origins`）** — `original_url_hash CHAR(64) PRIMARY KEY`（`sha256(normalize_image_url(url))`）、`original_url`、`storage_key`（NULL=待下载/丢失）、`referer`、`created_at`/`updated_at`；部分索引 `idx_image_origins_pending` + `idx_image_origins_storage_key`。Migration 012；正文写入同事务登记（`_register_rows` / `_insert_image_origins`），图片 job 消费/回写 `storage_key`（`get_pending_image_origins` / `get_image_origins_by_hashes` / `set_image_origin_storage_key` / `clear_missing_image_origins` / `list_mapped_image_origins` / `mark_failures_completed`）；`S3Storage.list_all_keys` 全量分页列举供手动 CLI `reconcile-image-origins` 对账与 `migrate-legacy-image-paths` 构建日期索引。
- **新闻提炼派生层** — `news_distilled`（LLM 提炼行，url 键 + `content_hash` 新鲜度校验 + `summary` 副表优先水合）+ `news_embeddings`（整篇向量，维度同 `KNOWLEDGE_EMBEDDING_DIM`）。`news_articles` schema 零改动；jieba 模式无写入方，表空即降级。写入方：**`news/distill_batch.py` 的 `DistillBatchJob`**（daemon `DistillBatch` 定时任务 + `batch_distill.enabled` 开关，每 2h 批量、本地 Ollama、spike 定档 `qwen3:8b`、并发 1；窗口候选读取 → `_distill_article` → `apply_distill_result` 单篇事务 → embeddings 补写 → `_retry_distill_failures`/`backfill_distilled`）；`analyzer.backend` 只管爬取链路（jieba），`_retry_distill_failures`/`backfill_distilled` 由批量任务驱动（回滚态 backend=agent 仍走 crawler 门控段 + `fetch_all`/单条 `fetch` persist 后 `_persist_distilled`/`_persist_embeddings` 旧挂接）；语义失败走 `failed_tasks` type=`distill` 重试预算；推送 `get_incremental_news(…, distilled_only=true)`；CLI `python -m cli distill` 存量回填。口径：候选读取/回填/停摆判定统一按 `crawler.failure_retention_days`（默认 7 天）滚动窗口收口（每轮末尾 `backfill_distilled(days=...)` 同口径安全网；更早历史不回填，需 CLI 手动）；无领取/状态表（只读候选查询 + 逐篇单行事务幂等，CLI×daemon 并发最多重复调用一次本地 LLM，`DistillBatchJob` 本轮内存去重防同轮重复）。
- **SQLite + S3** — Cloud CI backend. One `.db` per day, uploaded to S3.
- **Cloud sync** — downloads daily DBs, enriches content, UPSERTs into PG.
- **FileStorage** — ABC with Local/S3 implementations for article images.

### Analyzer (详见 [docs/analyzer.md](docs/analyzer.md))

`JiebaAnalyzer` provides three capabilities:
- **Heat Score**: percentile-based for new items, delta-adjusted for existing, decay for dropped. `_calc_heat_score()` is a pure static method. Config 参数：`half_life_hours`（衰减半衰期）、`tier_base`（各 tier 基础分）、`boost_cap`（各 tier 排名加成上限）。
- **Sentiment**: jieba tokenization + 4 dictionaries (positive/negative/negation/degree), tanh mapping to 0-100.
- **Keywords**: TF-IDF with custom IDF corpus from DB articles, TextRank fallback with POS filtering.

Config: `analyzer.enabled: true/false`, `analyzer.backend: jieba | agent`（只管爬取链路；yaml 默认 `jieba`（CI 无 env）；本地 `.env` 设 `ANALYZER_BACKEND=agent` 仅回滚云端逐篇提炼时用，agent 档需 `MODELS_DISTILL_*`，缺配置 fail fast）；派生层批量提炼受独立开关 `batch_distill.enabled` 控制（`batch_distill.interval_min` 默认 120、本地 Ollama、spike 定档 `qwen3:8b`、`batch_distill.reasoning_effort` 默认 `none` 用于关 qwen3 thinking，换非 thinking 模型可设 `""` 不传）；`batch_distill.enabled=true` 且 `analyzer.backend=agent` 仍生效时启动告警（防漏删 `ANALYZER_BACKEND` 覆盖）；降级三层见 [docs/agent/news-distillation.md](docs/agent/news-distillation.md) §5）。

### Web frontend (详见 [docs/web.md](docs/web.md))

FastAPI + Jinja2 SSR，路由：

| 路由 | 说明 |
|------|------|
| `GET /` | 市场概览（T1-T4 统计、热门来源） |
| `GET /hot-news` | 分页卡片流，URL-as-state 筛选（tier / sentiment / keyword / search / date） |
| `GET /news/{id}` | 新闻详情，Mistune GFM 渲染（渲染前按 `image_origins` 把远程图替换为 `/media/{storage_key}`，未命中保留远程 URL） |
| `GET /media/{path}` | 图片代理 — S3 presigned URL 重定向或本地文件 |
| `POST /api/trigger/crawl` | 手动触发抓取（409 如果正在运行），通过 SSE 推送通知 |
| `POST /api/trigger/sync` | 手动触发云端同步 |
| `POST /api/news/fetch` | 按 URL 提交后台抓取任务（refetch） |
| `GET /api/notifications/stream` | SSE 端点，推送实时通知更新 |

通知系统：内存存储（上限 50 条），重启后重置。

### Daemon (详见 [docs/daemon.md](docs/daemon.md))

**Channel 模式**（Go-style signal + data carrier）— 每个任务类型拥有独立的 `asyncio.Queue`：

```
Timer ──put(None)──▶ asyncio.Queue ◀──get── Worker ──job──▶
Manual trigger ──put(callback)──▶  (callback 用于 SSE 通知)
```

- **Timer** 每 N 分钟向 queue 放入 `None`（跳过通知）
- **Manual trigger**（Web API）向 queue 放入 callback（通过 SSE 推送完成通知）
- **Worker** 从 queue 取任务执行，`asyncio.Lock` 防止重复触发
- Blocking I/O 在 `ThreadPoolExecutor(max_workers=4)` 中执行
- 优雅关闭：signal → set event → cancel tasks → shutdown executor → close DB

启动序列（7 步）：DB init → signal handlers → web server → Workers → Timers → manual trigger（当前已注释）→ await shutdown。

## Agent Subsystem (`agent/`)

模块化 AI Agent 基座（Phase 1-3 完成）。详见 [docs/agent/architecture-v1.md](docs/agent/architecture-v1.md)。

### Architecture

```
DefaultAgent (编排器,构造时注入组件给 executor)
├── Brain (ModelHub) - LLM Client 池
│   ├── OpenAIClient      - OpenAI 兼容 API（含 tool calling）
│   └── AnthropicClient   - Anthropic API
├── Executor - 推理循环（构造注入 brain/memory/knowledge/tools,run(ctx) 只收数据）
│   ├── DirectExecutor    - 单次 chat 无工具（继承 ReActExecutor 共享 _prepare/_finalize,override _loop）
│   └── ReActExecutor     - ReAct 循环,三阶段 _prepare/_loop/_finalize
├── MemoryModule - 记忆系统（可选,load/save 接口）
│   ├── NullMemory        - 无记忆
│   ├── ShortTermMemory   - 持 db,本会话转写读写(agent_messages,带 agent_id)
│   └── LongTermMemory    - 继承 ShortTerm + agent_memories 角色记忆(memory_id;加载注入上一会话小结/画像块;提炼由 MemoryExtractor 会话生命周期触发)
├── Registry - 工具注册中心
│   ├── FunctionTool      - 内置函数（@tool 装饰器）
│   └── MCPTool           - 外部 MCP 协议工具
├── ExecutorHook - 生命周期 hook（before_chat/after_chat/before_tool/after_tool/on_error）
└── Context - 数据总线（输入区 history_messages/memories + 执行区 messages/step_count + compress() 压缩 + final_output property）
```

### Key patterns

- **@tool decorator** (`agent/tools/base.py`): 自动从类型注解 + Google-style docstring 生成 OpenAI format JSON Schema。支持 sync/async、默认值、可选参数。
- **Executor 三阶段** (`agent/executor.py`): `_prepare`(memory.load + knowledge.search + 组装 messages) -> `_loop`(LLM 推理 + 工具执行循环) -> `_finalize`(memory.save)。`run(ctx)` 只收数据,组件构造注入。DirectExecutor 继承 ReActExecutor 共享骨架,只 override `_loop`(单次 chat)。
- **流式必须绑 tools** (`agent/executor.py` `_loop_stream`): 流式路径每步 `chat_stream(tools=...)` 且始终绑定 tool schemas,`AIMessageChunk` 聚合(`+`)还原 tool_calls。**请求缺 tools 时 DeepSeek 会把工具调用意图写成 DSML 标记纯文本流给用户**(session 44 事故),故全程(含非流式 `_loop`)不摘 schemas;`max_tool_rounds` 打满后不再执行工具,而是给仍想调工具的模型回填一条 `_TOOL_CAP_RESULT`("已达上限,此工具未执行")的 tool 结果,逼它基于已有信息收尾(session 67 事故同根因,旧方案"摘 schemas + 注入收尾引导"已废弃)。`_chunk_text` 兼容 OpenAI str content 与 Anthropic block 列表(thinking/text/tool_use)。
- **ExecutorHook**: 生命周期 hook(`before_chat`/`after_chat`/`before_tool`/`after_tool`/`on_error`),子类按需 override,默认 no-op。`approval_callback`/`_normalize_tool_result` 内置策略,不混入 hook。
- **鲁棒性**: LLM 调用重试(`llm_max_retries` + 退避)、单工具异常隔离(记 `ToolResult.error` 继续循环)、memory/knowledge 失败降级、整体 try/except 兜底(错误文本不进 messages,返回调用方)。executor 永不向调用方抛未捕获异常。
- **ToolResult**: 结构化记录(name/args/result/error/timing/retries/success),归 tool 消息 `tool_result` 字段(不存 ctx),供 troubleshooting + memory 消费。
- **Policy-based tool security**: 工具分 level 1-4，`running_mode`（strict/normal/loose）决定自动/需审批。
- **WebSocket 审批通道**: 前端通过 WebSocket 收 tool_approval_request，用户决定允许/拒绝，后端继续执行。
- **MCP Client**: 基于官方 mcp SDK 的 `ClientSession`，封装 stdio/SSE 传输层生命周期。

### MCP Server (`agent/mcp/`)

MCP 协议实现，两个子进程（`news_server` 只读新闻数据 / `weixin_server` 推送），两种传输模式：

- **stdio**: 子进程管道，`python -m agent.mcp.news_server`（或 `weixin_server`）默认模式；客户端用 `MCPClient.connect_stdio()` 连接（不支持断线自愈）
- **SSE**: HTTP 服务，daemon 启动后由 `AgentFactory.start()` 分别连接并把工具注册进共享 registry；外部 Agent 可通过 `MCPClient.connect_sse()` 连接

新闻工具列表：`search_news` / `get_hot_topics` / `get_news_detail` / `analyze_sentiment` / `get_source_stats` / `get_incremental_news` / `get_market_summary`（`search_news` 为向量+词面双通道引擎，签名 `(query, days=0, event_type="", entity="", start="", end="", limit=30, offset=0)`，`days=0` 不限时间；`entity` 非空走实体索引通道，零命中降级语义双通道 `mode: entity-fallback-*`；embedding 不可用时降级词面单通道返回 `mode: keyword-only`。`get_incremental_news` 为定时报告/今日汇总拉料工具，预渲染纯文本、覆盖度在首行，已进共享 registry；`get_market_summary` 走新闻提炼派生层，层空时返回 `available: false` + hint 改用 `search_news`）。`weixin_server` 提供 `weixin_notify(text)` 推送工具（`mcp_weixin` 段控制，缺省跟 `weixin.enabled`）。

两个 Server 都用 FastMCP，全局延迟初始化 DB 连接；`news_server` 的 `init_db` **固定**用 `JiebaAnalyzer`（不随 `analyzer.backend` 走，防止 backend: agent 时 `analyze_sentiment` 工具对裸文本触发 LLM 提炼）。两者 host 默认 `127.0.0.1`（无鉴权，CLI `--host` 可覆盖）。

### Session 托管 (`web/agent.py`)

WebSocket 端点瘦身为纯传输层，对话任务由 `ChatSession` 托管，与 WS 连接解耦。三角色：`ChatSession`(会话，跨轮) > `ChatTask`(轮) > `asyncio.Task`；Agent 与 ChatTask 平行→session 同时管"谁在执行"(agent,保活)与"跑到哪了"(ChatTask,随轮生灭)。

| 组件 | 职责 |
|------|------|
| `ChatTask` | 单轮任务运行时：`task`(驱动协程句柄) + `buffer`(本轮 partial,先累积后广播,轮结束作废;完成态权威在 agent ctx/DB) + `subscribe()`/`broadcast()` 订阅通道 + `request_approval()`/`respond_approval()` 审批通道(120s 超时拒绝)。WS 断开只退订,不取消任务。 |
| `ChatSession` | 会话运行时：`agents`(多 agent 缓存) + `current_agent`/`current_key`(当前执行体) + `chat_task`(本轮任务,防重入:同时最多一轮) + `db`。`history_messages()` 就近读 `current_agent.get_conversation()`,None/异常/空兜底 DB;`destroy()` 取消任务 + 清空缓存。 |
| `_sessions` | 模块级 `dict[int, ChatSession]`。`get_session(sid, db)` 命中返回,未命中新建空壳(agent 惰性构建);`destroy_session(sid)` cancel 任务 + 清 agents + 移出表。 |
| `_drive` | 泵 `agent.chat_stream`:`buffer += token`(先) + `broadcast`(后,同一同步步骤→保证快照不重不漏)。`CancelledError`(用户 stop)→广播 `done(stopped)`;assistant 落库由 agent 内部 `_finalize`。 |
| `_forward` | 转发事件到 WS。`snapshot=True`(连接/重连):running 时先 `subscribe()` 再同步读 `buffer`(两步间无 await,原子快照)→发 `snapshot{messages, partial, running, agent}`→续推队列至 done/error;已完成任务不 replay(快照已含最终回复)。`snapshot=False`(新 chat)仅续推队列。 |
| `_start_chat` | 启动对话任务:防重入 + 复用/惰性构建 `current_agent`(无则构建默认 agent 并 `activate`)+ **接口层落库 user**(接收即存,不进 agent)+ 绑定审批通道。chat 路径零 agent 判断。 |
| `_switch_agent` | 显式切换(WS `switch` 消息,点击触发,只在轮间):freeze 旧→build/复用→activate 新(reload 最近 window_size 条历史,切回缓存 agent 不再 ctx 陈旧)→换 `current_agent`。生成中拒绝。 |

**写权限契约：** user 消息由接口层(`_start_chat`)接收即落库;assistant 回复 + 长期记忆由 agent 的 `memory.save`(`_finalize`,增量水位幂等)落库;读取开放(显示走 snapshot 就近读 agent、兜底 DB)。stop 中断时 executor 先把已流出 partial append 进 ctx 再 `_finalize`,不丢。

**重连续推流程：** WS 连接带 `?session_id=` 即发 `snapshot`(历史 + 运行中任务的 partial + 当前 agent key),运行中任务续推 token。WS 断开(`WebSocketDisconnect`)仅 cancel `forward_task`,**绝不取消 agent 任务或动 ChatSession**。

### Web Agent routes (`web/agent.py`)

| 路由 | 方法 | 说明 |
|------|------|------|
| `/agent` | GET | 聊天页面 |
| `/api/agent/sessions` | GET | 会话列表（分页） |
| `/api/agent/sessions` | POST | 新建会话（设 cookie） |
| `/api/agent/sessions/{session_id}` | DELETE | 删除会话 |
| `/api/agent/sessions/{session_id}/messages` | GET | 消息历史 |
| `/api/agents` | GET | 列出所有角色定义 |
| `/api/agents` | POST | 创建角色定义 |
| `/api/agents/{defn_id}` | GET | 查询角色定义 |
| `/api/agents/{defn_id}` | PUT | 更新角色定义 |
| `/api/agents/{defn_id}` | DELETE | 删除角色定义 |
| `/api/agent/knowledge` | GET | 列出所有知识库 |
| `/api/agent/knowledge` | POST | 创建知识库 |
| `/api/agent/knowledge/{knowledge_id}` | DELETE | 删除知识库（含切片） |
| `/api/agent/knowledge/{knowledge_id}/ingest` | POST | 上传文档到知识库（multipart） |
| `/api/tools` | GET | 列出所有可用工具 |

**WebSocket 端点：**

| 端点 | 说明 |
|------|------|
| `WS /api/agent/ws` | 统一聊天通道,`?session_id=` 连接即发 snapshot(历史 + 运行中任务续推) |

**WebSocket 协议：** 输入 `chat` / `switch` / `stop` / `tool_approval_response` 四种消息类型。`chat` 消息支持 `model`、`running_mode` 参数;`switch` 为点击触发的显式智能体切换(轮间,含 `agent_id`,空 = 默认助手)。输出事件:`snapshot`(连接快照:`messages`/`partial`/`running`/`agent`)、`token`(流式文本)、`done`(含 `full_reply`、`stopped`)、`switch_ack`、`error`(异常)、`tool_approval_request`(审批请求)。前端流式 markdown 用 rAF 节流增量渲染,历史渲染不再走 REST `loadMessages`(messages 端点保留作兜底/调试)。

### Web Settings routes (`web/settings.py`)

设置面板：HTML 页面（`/settings*`）+ 系统设置/新闻源/模型的 JSON API（只读，数据来自 `app.state.agent_config` 即 config.yaml）。写操作（POST/PUT/DELETE）当前为只读模式占位，已禁用。

| 路由 | 方法 | 说明 |
|------|------|------|
| `/api/settings` | GET | 系统配置（只读） |
| `/api/settings/sources` | GET | 列出新闻源（可过滤 source_type） |
| `/api/settings/sources` | POST | 新建新闻源（占位，已禁用） |
| `/api/settings/sources/{source_id}` | PUT | 更新新闻源（占位，已禁用） |
| `/api/settings/sources/{source_id}` | DELETE | 删除新闻源（占位，已禁用） |
| `/api/settings/sources/{source_id}/test` | POST | 测试 RSS 连通性 |
| `/api/settings/sources/seed` | POST | 从 config.yaml 种子（占位，已禁用） |
| `/api/models` | GET | 列出模型配置（隐藏 api_key） |
| `/api/models` | POST | 添加模型（占位，已禁用） |
| `/api/models/{model_name}` | PUT | 更新模型（占位，已禁用） |
| `/api/models/{model_name}` | DELETE | 删除模型（占位，已禁用） |

### Agent DB (PostgreSQL)

`storage/postgres.py` 包含 5 个 agent 相关方法：
- `create_agent_session()` / `get_agent_sessions()` / `delete_agent_session()`
- `save_agent_message()` / `get_agent_messages()`

表：`agent_sessions` / `agent_messages` / `agent_memories` / `memory_extract_cursor`（提炼游标，FK 级联删）。`agent_memories` 由两类记忆读（load/load_turn 注入）、`MemoryExtractor` 会话生命周期驱动写（挂 `AgentFactory.memory_extractor`；触发点：新建会话 / WS `switch` / WS 断开，统一 `poke(reason, session_id, wait_for)`，fire-and-forget 不阻塞请求路径）；`embedding vector(N)` 供语义检索，`UNIQUE(memory_id, content)` 防逐字重复。提炼查询：`get_sessions_with_new_messages` / `get_session_messages_since` / `commit_memory_extraction`；检索：`search_memories_semantic`。

### Memory system

`MemoryModule` ABC 提供 `load(ctx)` / `save(ctx)` / `load_turn(ctx)` 接口。`DefaultAgent` 首次 chat / activate 时调 `load`；executor `_prepare` 每轮调 `load_turn`（默认 no-op,LongTerm 做「相关记忆」检索）、`_finalize` 调 `save`。**压缩归 `Context`,不归 memory**：`Context.compress()`（`agent/data.py`）在 `_prepare` 每轮调用,`last_input_tokens` 超阈值时把最老轮折进滚动摘要；`DefaultAgent` 持 `_summary`/`_summarized_turns` 镜像,跨 activate 重建 ctx 仍存续。所有记忆类型都具备压缩能力（`summarize` 由工厂注入）。

| 记忆类型 | 存储 | load 行为 | save 行为 |
|---------|------|---------|---------|
| NullMemory | 无 | no-op | no-op |
| ShortTermMemory | PG (`agent_messages`) | 全局「用户画像」块(order=8,最近 3 条) + 本会话转写 -> `ctx.messages`；`load_turn` 语义检索「相关记忆」(范围仅全局画像) | 增量存 assistant(`messages[_saved_up_to:]`,水位为 memory 私有状态:load 建基线、save 逐条推进;user 由接口层落库;带构造注入的 `agent_id`) |
| LongTermMemory | `agent_messages` + `agent_memories` | 继承 ShortTerm(画像块 + 本会话转写) + 「上一会话小结」(order=7,该角色最近一条 `memory_type='summary'` 记忆,注入侧按 2000 字符保尾截断)；`load_turn` 语义检索「相关记忆」(order=10,同题替换,范围=全局画像+当前角色) | 同 ShortTerm；fact + 会话小结提炼**不在 save 路径**,由 `MemoryExtractor` 会话生命周期触发(session 游标增量) 写 `agent_memories` |

`LongTermMemory` 以 `memory_id`(= `AgentDefinition.id`) 隔离角色记忆；全局用户画像 `memory_id=__user__`（`USER_MEMORY_ID`），所有角色（含默认助手）共享。跨会话内容只进 `ctx.memories`,不进 `ctx.messages`(显示 `get_conversation()` 与 save 水位零污染)。`PgMemoryStorage` 通过 `asyncio.to_thread` 桥接同步 psycopg2 到异步接口；`_search_sync` 按 `memory_id = ANY([__user__, 角色id])` 词面兜底，`semantic_search` 走 pgvector 余弦（embedding 不可用/空结果自动降级词面）。

### Knowledge Base (`agent/knowledge/`) — Phase A

pgvector 语义检索知识库，作为角色扮演 agent 的专业知识来源。详见 [docs/agent/phase3-knowledge.md](docs/agent/phase3-knowledge.md)。

| 模块 | 职责 |
|------|------|
| `engine.py` | `KnowledgeEngine`：文档切片 -> embedding -> 存 pgvector -> 语义检索 -> `retrieve_render()` 文本块 |
| `embedding.py` | `EmbeddingClient`：OpenAI 兼容 `/v1/embeddings`（独立 base_url/api_key，DeepSeek 无 embedding 端点） |
| `chunker.py` | 段落 + 长度切片（~512 token，重叠 64） |
| `store.py` | `KnowledgeStore` ABC + `PgVectorKnowledgeStore`（委托 `storage/postgres.py`） |

- **表**：`knowledge_chunks`（`vector(N)` + HNSW `vector_cosine_ops` 索引），namespace 隔离（`investing/buffett`、`macro-economics`…）。DDL 在 `storage/postgres.py:_init_agent_schema()`，需 `pgvector/pgvector:pg16` 镜像。
- **注入**：`KnowledgeEngine.search(ctx)` 由 executor 在 `_prepare` 调用 -> `ctx.memories.append(MemoryBlock(source="knowledge", order=20))`。`_build_llm_messages` 按 order 拼成 `## 知识库` system 块。KnowledgeEngine 构造时绑定 `namespace`。
- **配置**：`knowledge:` 段（`enabled`/`embedding_*`/`top_k`/`table`）。`enabled: false` 时 KnowledgeEngine=None，角色退化为纯 prompt。
- **embedding 后端**：任意 OpenAI 兼容 `/v1/embeddings` 服务。本机走 Ollama：`KNOWLEDGE_EMBEDDING_BASE_URL=http://localhost:11434/v1`、`KNOWLEDGE_EMBEDDING_MODEL=nomic-embed-text`、`KNOWLEDGE_EMBEDDING_DIM=768`（DeepSeek 无 embedding 端点）。**向量维度在 `knowledge_chunks` 建表时固化**，换模型必须同步改 `KNOWLEDGE_EMBEDDING_DIM` 并 DROP 重建该表；Ollama 未运行时不会阻塞启动，只在 ingest/search 时报错。
- **CLI**：`python -m cli knowledge ingest <file> --namespace buffett` / `search` / `list` / `clear`。

### Factory

`AgentFactory` 是唯一的 Agent 构造入口（`agent/factory.py`），没有其它快捷构造函数：

- `AgentFactory(models_config, db, registry=None, *, mcp_cfg=..., base_prompt=...)` — 工厂构造。`registry=None` 时自建内置工具表；MCP 工具在 `start()` 时注册进同一 registry。
- `await AgentFactory.start()` — 先把默认助手种子行幂等写进 `agent_definitions`（固定 uuid5 ID；提炼器的 scope→memory_id 映射只认表内角色，没有这行"默认助手"相关 fact/小结会被丢弃），再在 MCP 启用时连接 MCP Server（SSE）并注册其工具；3 次尝试仍失败则抛 `RuntimeError`（显式失败，不静默降级为无 MCP 工具的 daemon）。建立并保留共享连接，由 `await AgentFactory.close()` 释放。
- `AgentFactory.build(defn)` — 从 `AgentDefinition` 构建 `DefaultAgent`：`tools=None` 用全量共享 registry，否则按名解析；`knowledge_id` 构建 `KnowledgeEngine(namespace=kb.namespace)`；`memory_type="short"` 装配 `ShortTermMemory`（注入 `PgMemoryStorage(db, USER_MEMORY_ID)` 读全局画像），否则 `LongTermMemory(db, PgMemoryStorage(db, defn.id), memory_id=defn.id, ...)`；两类记忆都注入共享 embedding 客户端（`factory.embedding`，env 无 key 时为 None）；压缩参数与 `summarize` 注入 `DefaultAgent`，system_prompt = `base_prompt + "\n\n" + defn.system_prompt`。
- `default_assistant_definition()` — 内置默认助手定义（无角色个性、`tools=None`、**固定 uuid5 ID**、`long` 记忆）：记忆归自己 ID 名下（跨会话小结 + 相关记忆检索成立），全局用户画像 `__user__` 仍共享；与 DB 种子行共用同一 ID，`agent_messages.agent_id` 落库亦用该 ID（存量 `"0"` 行为历史遗留）。

```python
factory = AgentFactory(config["agent"]["models"], db,
                       mcp_cfg=config["mcp_server"], base_prompt=base_prompt)
await factory.start()
agent = factory.build(default_assistant_definition())
```

MCP 连接鲁棒性分两级：

- **L1**（`agent/mcp/client.py`）— `MCPClient.call_tool` 连接级失败（session 缺失或调用抛异常）时对共享 SSE 连接按需重连并重试一次（stdio 无 URL，不自愈）；工具级错误（`result.isError`）不重连；`close()` 后拒绝重连防复活。
- **L2**（`main.py:_watch_mcp_server`）— daemon 看门狗监视 MCP 子进程，崩溃后 2s 退避重启；重启失败显式打印并继续循环。

Daemon 启动时启动 MCP Server 并构建 `AgentFactory`（`agent.models` 必填，缺失时 load_config 报错），通过 `app.state.agent_factory` / `app.state.base_prompt` 注入 Web 应用。聊天室 agent 由 `_build_chat_agent` 在首个请求时 per-session 惰性构建（`factory.build(default_assistant_definition())`）。

### Agent 使用场景与隔离约定（重要）

NewsRadar 的 agent 仅用于 **AI 聊天室**场景：每个 session **严格隔离**，各自独立 build agent（无 `agent_id` 时由 `_build_chat_agent` 构建聊天室默认 agent，有 `agent_id` 时走 `AgentFactory.build`），session 间互不影响。切换智能体走 WS `switch` 消息（`_switch_agent`：freeze 旧→activate 新），不再经 WS query param。Agent 跟随 session 生命周期（session 不删除则 agent 不清理）。

不再有页面级全局 agent 单例——原 `app.state.agent_instance` 预留位已移除（无后续实现需求）。

**`default`/`quick`/`deep` 是 `agent.models` 配置的模型选择 key**（不同模型/速度档位），**不是 agent 类型**，不要与 agent 概念混淆。聊天室由 `agent.default_model` 指定默认模型。

### 微信 iLink 通道 (`agent/weixin.py` + `cli/weixin.py`)

个人微信私聊入口（腾讯 iLink/ClawBot HTTP API），默认关闭（`weixin.enabled`）。`python -m cli weixin login/status/logout` 扫码绑定，凭证存 `~/.newsradar/weixin/account.json`（0600 原子写）。`WeixinBridge` 长轮询 `getupdates`（游标 + seen 去重 + `in_progress_message_id` 防崩溃重放；`errcode=-14` 停通道，其余分级退避），只处理 `message_type=1` 的 allowlist 私聊文字，非白名单/非文字直接忽略或提示。

- **会话**：每个微信发送者对应一个 PG 会话（标题取首条消息截断 20 字 `微信 · <text>`，`/agent` 命令/空文本回退 `微信私聊`；openid 只留在映射不进标题），映射持久在 account.json；与网页聊天共用 `AgentFactory`/`agent_messages`，但**不经 `web/agent.py` 的 ChatSession**（无 WS/SSE/审批 UI，`running_mode="normal"` 下需审批工具直接拒绝）。
- **agent 选择**：`weixin.agent_id` 设通道默认角色（空 = 默认助手，查不到回退并告警）；微信内文本命令切换——`/agent 名字或ID`、`/agent 默认` 切回、`/agent` 列角色。命令走代码路由不进 LLM；切换语义同 `_switch_agent`（freeze 旧→build/复用→activate 重载同一会话历史，缓存 key = `sender|defn_id`）。
- **记忆提炼**：微信会话无 open/close 生命周期，每轮回复后 `factory.memory_extractor.poke("weixin", session_id)` fire-and-forget，否则微信对话永不进 `agent_memories`。
- **定时推送**：`agent/weixin_report.md`（YAML frontmatter + 多行指令）是 default agent 的自动化任务 spec——`AgentFactory.start()` 解析并缓存，`build()` 把它挂到默认助手，`AgentTaskRunner`（`agent/tasks.py`）定点在**主会话** fire（持 `default_lock`、锁内重置 `running_mode="normal"`、指令不预存、以临时上下文进模型（`persist=False`，报告轮零落库））。推送工具 `weixin_notify` 由独立 `agent/mcp/weixin_server.py` 子进程承载（`mcp_weixin` 段，缺省跟 `weixin.enabled`），底层与程序调用共用 `agent/weixin.py` 的 `push_text_to_owner`；报告轮零行落库、无可提炼（不进记忆）。
- 回复聚合后去 Markdown、按行边界切块（`weixin.max_message_chars`，默认 3000）逐条 `send_text`；消息处理串行，长回合会阻塞同轮其他发送者。

## Web refactoring (`web/`)

Web 模块从单个 `web/app.py` 拆分为多文件结构：

| 文件 | 职责 |
|------|------|
| `app.py` | FastAPI 工厂函数 `create_app()`，组装 lifespan / static / state / routers |
| `news.py` | 新闻相关路由（hot-news / detail / trigger / refetch / SSE / sentiment） |
| `agent.py` | Agent 聊天路由 + WebSocket |
| `settings.py` | 设置面板路由：HTML 页面（/settings*）+ 系统设置/新闻源/模型 JSON API（/api/settings*, /api/models*） |
| `background.py` | `BackgroundTaskRunner` — 通用后台任务执行器（ThreadPoolExecutor） |
| `notification.py` | `NotificationState` — 内存通知系统 + SSE 分发 |
| `config.py` | 模板渲染配置（Jinja2） |

`BackgroundTaskRunner` 是零业务依赖的通用任务执行器，提供 dedup（by task_id）、状态追踪、生命周期管理。Crawler refetch 和 URL fetch 都使用它。

`NotificationState` 线程安全，支持 scope/category 过滤、未读计数、SSE 广播。上限 50 条。

## Parser Registry

Three-tier routing in `news/parser/registry.py`: source_id exact match → URL hostname domain match → default `HtmlParser`.

To add a new site parser:
1. Create `news/parser/sites/<site>.py` — subclass `HtmlParser`, override `_extract()` and/or `_preprocess()`
2. Register in `news/parser/sites/__init__.py` via `registry.register(source_id, parser, domains=[...])`

## Refetch behavior ⚠️

`enrich_content(*items)` only enriches items with a URL and empty `content` (already-contentful / no-URL items skipped) and does not analyze or persist; web refetch clears `content` on the article dict first, calls `enrich_content(article)`, then writes back `title/content/author/published_at/summary/category/tags`. Main pipeline `fetch()`/`fetch_all()` persist each parsed article immediately (registering remote image URLs in `image_origins`); `Crawler.update_images()` later downloads pending queue rows and writes `storage_key` without touching article content (never awaited by the main pipeline).

## Tests

75 test files in `tests/`. Site-specific parser tests use real HTML fixtures in `tests/parser_sites/`（11 个站点 fixture 文件）. Shared fixtures in `conftest.py` and `conftest_db.py`.

### Agent test files

| 文件 | 覆盖内容 |
|------|---------|
| `test_agent_agent.py` | DefaultAgent 构造/chat/chat_stream，DirectExecutor 运行，ModelHub 多模型 |
| `test_agent_tools.py` | @tool 装饰器、FunctionTool、Registry、MCPTool、schema 生成 |
| `test_agent_memory.py` | NullMemory / ShortTermMemory / LongTermMemory / PgMemoryStorage |
| `test_agent_memory_integration.py` | PG 记忆持久化集成测试 |
| `test_agent_routes.py` | Web agent 路由（页面 / sessions / messages API） |
| `test_agent_session.py` | ChatTask 订阅/广播/审批、history_messages 就近+兜底、_drive 三种收尾、_forward snapshot 语义、_start_chat user 落库/防重入、_switch_agent freeze/activate、WS 集成 |
| `test_agent_data.py` | AgentDefinition / AgentKnowledge dataclass 序列化 |
| `test_agent_factory.py` | AgentFactory.build 从 AgentDefinition 构建完整 agent |
| `test_agent_db.py` | Agent DB 操作（create/get/delete session, save/get messages） |
| `test_knowledge_engine.py` | KnowledgeEngine 单元（mock embedding + store）+ pgvector 集成 |
| `test_mcp_news_server.py` | MCP `analyze_sentiment` 路由真分析器 + 兜底词典 |

### 运行

```bash
pytest                                          # 默认跳过集成测试
pytest -m integration                           # 仅集成测试（需要 PostgreSQL/MinIO/httpbin.org）
pytest -m "not integration"                     # 仅单元测试（与默认行为相同）
pytest tests/test_parser.py::TestTrimNoise::test_trims_footer_copyright -v
pytest --cov=. --cov-report=term-missing
```

默认 `addopts = "-m 'not integration'"`（见 `pyproject.toml`），因此 `pytest` 会跳过标记为 `integration` 的测试。

### DB 测试模式

`tests/conftest_db.py` 提供 mock PostgreSQL 连接链：`db` → `mock_pool` → `mock_conn` → `mock_cursor`。`capture_sql(mock_cursor)` 工具函数从最后一次 `execute()` 调用中提取 `(sql_template, params_tuple)`，用于断言生成的 SQL 而非 mock 返回值：

```python
def test_xxx(db, mock_cursor):
    mock_cursor.fetchone.return_value = [42]
    result = db.get_news_count()
    sql, params = capture_sql(mock_cursor)
    assert "COUNT(*)" in sql
```

### Agent 测试模式

`test_agent_agent.py` 使用 `MockClient(BaseClient)` 模拟 LLM 响应，不调真实 API：

```python
mock_client = MockClient(api_key="test")
mock_client.tool_calls_to_return = [...]  # 模拟工具调用
hub = ModelHub({"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "test"}})
hub._clients["default"] = mock_client  # 注入 mock
```

`test_agent_tools.py` 测试 @tool 装饰器的 schema 自动生成（类型注解 → JSON Schema）、工具注册/去重/移除、执行 sync/async 工具。

### Parser 站点测试

`tests/parser_sites/` 下每个文件测试一个站点解析器。`tests/parser_sites/test_framework.py` 包含 30 个通用解析器测试（标题提取、正文提取、边界情况等），使用参数化 fixture 对多个站点执行。`tests/helpers.py` 提供共享测试工具。

## Key env vars

`PG_*`, `CLOUD_S3_*` (SQLite transfer), `RESOURCE_S3_*` (images/MinIO), `EMAIL_*`, `WEB_HOST/PORT`, `CONFIG_PATH`，以及：

| 变量族 | 作用 |
|--------|------|
| `MODELS_<NAME>_{MODEL,BASE_URL,API_KEY}` | 覆盖 `agent.models.<name>`（`DEFAULT`/`QUICK`/`DEEP` 三档），优先级高于 YAML |
| `KNOWLEDGE_{ENABLED,EMBEDDING_BASE_URL,EMBEDDING_API_KEY,EMBEDDING_MODEL,EMBEDDING_DIM,TOP_K}` | 知识库开关与 embedding（本机 Ollama：`http://localhost:11434/v1` + `nomic-embed-text` + 768 维） |
| `ANALYZER_BACKEND` | 覆盖 `analyzer.backend`（`jieba` \| `agent`，只管爬取链路）；yaml 默认 `jieba`；批量提炼不依赖它（见 `batch_distill.enabled`） |
| `MODELS_DISTILL_{MODEL,BASE_URL,API_KEY}` | 提炼 LLM（`agent.models.distill` 档；`analyzer.backend: agent` 回滚档必填、缺 key 即 fail fast；本地批量：`.env` 指向 `http://localhost:11434/v1` + `batch_distill.enabled: true`，部署删 `ANALYZER_BACKEND=agent`） |

### 本地批量提炼部署/回滚（一次性切换）

1. `ollama pull qwen3:8b`
2. `.env` 删除 `ANALYZER_BACKEND=agent` 行，设 `MODELS_DISTILL_BASE_URL=http://localhost:11434/v1`、`MODELS_DISTILL_MODEL=qwen3:8b`、`MODELS_DISTILL_API_KEY=ollama`
3. `config/config.yaml` 设 `batch_distill.enabled: true`（`reasoning_effort` 默认 `none` 关 qwen3 thinking；非 thinking 模型可设 `""`）
4. 重启 daemon（注册 `DistillBatch`，每 120 分钟）；回滚 = `batch_distill.enabled: false` + 恢复 `.env` 的 `ANALYZER_BACKEND=agent` 行
5. 首跑观察：首轮结束后看日志 `success>0`（若 `aborted` 整轮中止，检查模型是否已 pull / Ollama 可达；模型未 pull 的 404/429 归传输级熔断，不记单篇失败）

Agent 依赖 `config.yaml` 的 `agent.models` 段（`default`/`quick`/`deep` 是模型档位，不是 agent 类型），api_key 建议留空由环境变量注入：

```yaml
agent:
  models:
    default:
      protocol: openai            # openai | anthropic
      model: deepseek-v4-flash
      base_url: "https://api.deepseek.com"
      api_key: ""                 # 由 MODELS_DEFAULT_API_KEY 注入
```

```bash
MODELS_DEFAULT_API_KEY=sk-...
MODELS_QUICK_API_KEY=sk-...
MODELS_DEEP_API_KEY=sk-...
```

Daemon 启动时构建 Agent（`agent.models` 必填）。Agent 路由始终注册。
