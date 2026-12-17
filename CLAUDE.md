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
Config sources ──► NewsnowFetcher (hot-list API) ──► NewsData ──► Storage backend
              ──► RssFetcher (RSS/Atom/JSON Feed) ──┘
                                                    └── Optional: trafilatura body + images
```

### Fetcher hierarchy

```
Fetcher (ABC, news/fetcher/fetcher.py)
├── NewsnowFetcher — NewsNow 热点列表 API，逐 source 并发拉取
└── RssFetcher     — RSS/Atom/JSON Feed，支持 If-Modified-Since
```

All fetchers return `list[dict]` — flat list of standardised item dicts. Failures are logged internally; fetchers never raise.

### OutputStyle 枚举

`OutputStyle`（`news/crawler.py:38`）决定 `Crawler.persist()` 的路由：

| 值 | 存储目标 | 场景 |
|----|----------|------|
| `POSTGRESQL` | PostgreSQL（UPSERT） | daemon 本地运行 |
| `SQLITE` | SQLite（按日分库 `output/news_YYYY-MM-DD.db`） | Cloud CI |
| `MARKDOWN` | 本地 `.md` 文件 | `grab-one` 调试 |

### Crawler: fetch_all() 完整流程

`Crawler.fetch_all()` 执行以下步骤（在 daemon 和 CLI 中共享）：

1. **Fetch** — NewsnowFetcher + RssFetcher 并发拉取
2. **Dedup** — `_dedup_items_by_url()` 按 URL 去重，同 URL 保留 priority 最高的来源
3. **Skip existing** — `_filter_existing_content_urls()` 查询 PG，跳过已有正文的 URL
4. **Enrich** — `enrich_content()` 双阶段管线：
   - Phase 1: `_run_batch_parse()` — ThreadPoolExecutor 并发下载 HTML → parse Markdown
   - Phase 2: `_run_batch_image_download()` — 收集图片 URL → 并发下载 → replace in-place
5. **Analyze** — sentiment（仅正文非空项）+ heat score（全部项）
6. **Persist** — `persist()` 按 OutputStyle 路由到对应后端
7. **Retry** （仅 daemon） — `retry_failed_tasks()` 重试之前失败的 content_fetch 和 image_download

### Cloud sync 流程

`Crawler.sync_from_cloud()` 将 CI 抓取的 SQLite 快照增量合并到 PG：
1. 查询 PG 中最新的 `crawled_from='cloud'` 记录的 `updated_at`
2. 列出 S3 `db/` 前缀下所有 `.db` 文件，过滤日期 >= 阈值
3. 逐日下载，按 `created_at` 过滤增量行，enrich → UPSERT（非 DO NOTHING，会刷新元数据）

### 失败重试系统

- `failed_tasks` 表记录失败的 content_fetch 和 image_download，带 `max_retry` 和 `retry_times`，context 含 `error` 失败原因
- `retry_failed_tasks()` 每轮开始先清理超过 `failure_retention_days`（默认 7 天）的过期任务（全状态），再重试 pending 任务，成功标记 completed，失败递增 retry_times（打满转 `failed` 永久排除）
- **无正文补录（backfill）**：`_backfill_missing_content_failures()` 在重试 pending 之后跑，用 `get_missing_content_articles()`（反连接 `NOT EXISTS`）找出「近 7 天无正文 **且** failed_tasks 无 pending/failed content_fetch 记录」的孤儿 URL（覆盖 daemon 关停期间不记表的失败 + 解析失败 + 「completed 但正文从未落库」的历史孤儿），逐条 `record_failure` 后立即 `_retry_one_content_fetch` 补抓。只排除 pending（已排队）与 failed（重试打满，避免每轮重锤、退避失效），**completed 不作为跳过依据**——旧版「先标完成、后落库」在 persist 被中断时会留下永久空正文
- **重试标记时机**：`_retry_one_content_fetch` 下载成功**不立即** `mark_failure_completed`，而是返回 `(item, task_id)`；`retry_failed_tasks` 在 `enrich_content` + `persist` 成功之后才批量标 completed。persist 抛异常时任务保持 pending 下轮重试，避免「任务 completed、正文丢失」的静默孤儿
- 重试批量上限 `retry_batch_size`（默认 200），`ORDER BY created_at DESC` 新任务优先；重试循环 per-task 异常隔离，单条坏任务只跳过不炸整轮
- `mark_failure_retried` 撞唯一键冲突（同 URL 已有另一条 pending）自动降级标 completed 让位
- image 重试必须在 content 重试 + persist 之后执行（需要文章已在 DB 中才能 UPDATE 图片路径）

### Key modules
- `news/crawler.py` — `Crawler` class. Public API: `fetch()`, `fetch_all()`, `enrich_content()`, `sync_from_cloud()`, `retry_failed_tasks()`. WAF 站点(huxiu/xueqiu/juejin)用 crawl4ai(undetected+magic+simulate_user)下载 HTML 绕过阿里云滑块,拿到 HTML 后走现有 parser;非 WAF 站点走 requests。阿里云 WAF 按**浏览器会话(profile/cookie)**拉黑——同一浏览器内重试必再被挑战或再超时(挂起连接不返回滑块页),故检测到挑战页**或导航超时/抓取失败(success=False)** 后 `_recycle_crawl4ai()` 关停旧浏览器换全新 profile 再重试(同 IP 新浏览器立即放行)。`_throttle_waf_request()` 每次 arun 前补足 `waf_request_interval`(默认 3s+抖动)拉平同轮 burst;`_download_with_crawl4ai()` 返回 `(html, error)` 把真实失败原因写进 failed_tasks;`_close_crawl4ai()` 超时时兜底停 playwright driver 防 run-driver 进程泄漏。失败任务重试按 `retry_backoff_base_minutes` 指数退避,不再每轮重锤
- `news/models.py` — `NewsItem` / `NewsData` dataclasses. `NewsItem.ranks` = `[[rank, total], ...]` JSONB; `heat_score` = 0-100
- `news/fetcher/` — `Fetcher` ABC + `NewsnowFetcher` + `RssFetcher`
- `news/parser/` — HtmlParser + Registry + 24 个站点解析器（29 条 source_id 注册）。Three-tier extraction: custom hook → readability → HTML-strip fallback
- `news/analyzer/` — `Analyzer` ABC + `JiebaAnalyzer` (heat + sentiment + keywords) + `AgentAnalyzer` (LLM 提炼：一次调用产 `_distilled`，主表回填 summary/tags/sentiment，jieba 组合兜底)
- `news/images.py` — `ImageProcessor`: concurrent download → `FileStorage` backend
- `news/notifier.py` — HTML report + SMTP email
- `news/keywords.py` — parses `frequency_words.txt` format
- `news/constants.py` — tier labels/colors, source types, sentiment thresholds
- `utils.py` — time formatting (timezone-aware, default `Asia/Shanghai`), `normalize_url()`
- `config.py` — YAML + env vars, **env 优先级高于 YAML**

### Storage (详见 [docs/storage.md](docs/storage.md))

- **PostgreSQL** — canonical store. ThreadedConnectionPool, batch UPSERT, GIN+trigram CJK search. Two UPSERT templates: `_UPDATE_SET` (preserve content) / `_UPDATE_SET_OVERWRITE` (replace).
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
| `GET /news/{id}` | 新闻详情，Mistune GFM 渲染 |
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

`_download_and_parse()` overwrites ALL metadata fields directly — no manual clearing needed. **Only `content` must be cleared first** because `_run_batch_parse()` skips items that already have content.

## Tests

48 test files in `tests/`. Site-specific parser tests use real HTML fixtures in `tests/parser_sites/`（11 个站点 fixture 文件）. Shared fixtures in `conftest.py` and `conftest_db.py`.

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
