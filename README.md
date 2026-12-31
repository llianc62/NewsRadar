# NewsRadar

[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-MITNC--1.0-blue.svg)](LICENSE)
[![CI](https://github.com/llianc62/NewsRadar/actions/workflows/crawler.yml/badge.svg)](https://github.com/llianc62/NewsRadar/actions/workflows/crawler.yml)

> 多源新闻聚合与智能通知系统：自动抓取 30+ 新闻源，完成正文提取、热度评分、情感分析与关键词提取，通过邮件、微信和 Web 面板呈现，内置 AI 对话 Agent 做新闻问答与事件分析。

NewsRadar 有两种运行模式，可单独使用，也可组合使用：云端负责 7×24 小时抓取与邮件推送，本地 daemon 把数据沉淀到自己的数据库并接入 AI Agent。

### 云端运行（GitHub Actions）

零服务器成本、7×24 小时无人值守：每小时抓取一次热点新闻，持续监控、不漏掉正在发生的事情；命中关键词的新闻按你关心的话题筛选后，定时发送到邮箱。

### 本地 Daemon

抓取新闻保存到本地 PostgreSQL（全文搜索、长期保留，避免新闻过期后找不回），并接入 AI Agent：新闻数据分析、AI 聊天室、金融名人角色知识库、微信推送。

## 运行模式比对

| | 云端运行（GitHub Actions） | 本地 Daemon |
|---|---|---|
| 运行环境 | GitHub Actions 定时任务 | 本机常驻进程 |
| 成本 | 零服务器成本，7×24 小时无人值守 | 一台常驻主机（可选MacMini） |
| 存储 | SQLite 按日分库 + S3 云端存储 | PostgreSQL + S3 对象存储(Silo) |
| 抓取 | 每 60 分钟 | 每 60 分钟 + 定时云端同步快照 |
| 通知 | 邮件，按关键词定向推送 | 微信：工作日 9:00 / 12:00 / 20:00 定时报告 |
| 扩展 | 抓取 + 邮件推送 | Web 面板、AI 聊天室、角色知识库、全文搜索 |
| 适合 | 不想维护服务器，持续监控热点 + 邮件定向推送 | 长期部署，沉淀本地新闻库并做深度分析 |


## 推送邮件

![新闻推送邮件](docs/images/readme/email-report.png)

邮件按照关键字规则匹配，以关键字分组按照优先级展示，邮件内容展示新闻源，新闻类型，标题，热度，以及原文链接，方便直接点击调转查阅，定制你个人的专属头条新闻！

## 关键词匹配规则

在 `config/frequency_words.txt` 配置你关心的热点话题，只有命中的新闻才会推送：

- `[GLOBAL_FILTER]` — 全局过滤：排除不想看的词，每行一个，支持 `/正则/`
- `[SPECIAL_GROUPS]` — 特别关注：命中的组在邮件报告置顶、微信报告开篇出现
- 词组定义区 — 按话题分组关注词：支持普通词、`/正则/` 与 `/.../ => 组名` 映射（如 DeepSeek、芯片、能源、光伏）

## 热点新闻

![热点新闻](docs/images/readme/hot-news.png)

Web 面板（FastAPI + Jinja2 SSR）：市场概览、热点榜单卡片流、热度排序、当日增量、情感分布、多维筛选与全文搜索；正文与图片自动下载并保存在本地。

## AI 聊天室

![AI 对话](docs/images/readme/agent.png)

ReAct 推理循环 + 多角色定义，支持工具调用、流式回复与 WebSocket 审批；带短期/长期记忆。MCP Server 暴露新闻查询工具（`search_news` / `get_hot_topics` / `get_news_detail` / `analyze_sentiment` / `get_source_stats`），支持 stdio / SSE 两种传输。

## 金融角色知识库

内置 9 个角色：巴菲特、格雷厄姆、塔勒布、伍德、黑天鹅视角、事实核查员、行业研究员、宏观分析师、舆情分析师。角色定义是 markdown，用 `python -m cli agent` 管理；专业知识来自 pgvector 知识库（本地 Ollama `nomic-embed-text` 768 维或任意 OpenAI 兼容 `/v1/embeddings` 服务），可导入研报/书籍切片做语义检索。详见 [docs/agent/architecture-v1.md](docs/agent/architecture-v1.md)。

## 微信推送

微信个人号私聊（ClawBot/iLink）接 NewsRadar Agent。首次接入先在 NewsRadar 主机上扫码登录：

```bash
python -m cli weixin login   # 显示绑定二维码；若微信要求 PIN，会在终端提示输入
```

在 `config/config.yaml` 中将 `weixin.enabled` 设为 `true`，再启动 `python main.py`。微信里发 `/agent 巴菲特` 可切换对应角色聊天；同时每个工作日 9:00 / 12:00 / 20:00 自动生成时段汇总报告推送，也可主动询问相关感兴趣咨询。完整说明见 [docs/weixin.md](docs/weixin.md)。

## 数据管线

1. **多源抓取** — NewsNow 热点 API + RSS/Atom/JSON Feed，覆盖 30+ 新闻源（华尔街见闻、财联社、新华社、澎湃新闻、36氪等）
2. **正文提取** — 三级降级流水线：站点定制解析器 → readability → 裸 HTML 剥离，24 个站点解析器 / 29 条 source_id 注册
3. **内容富化** — 自动下载正文 + 图片，并发处理，支持失败重试
4. **热度评分** — 百分位 + 增量衰减算法，0-100 热力值追踪新闻生命周期
5. **情感分析** — jieba 分词 + 四组词典规则引擎，0-100 情感评分
6. **关键词提取** — TF-IDF（自定义 IDF 语料）优先，TextRank 兜底
7. **双存储与云端同步** — PostgreSQL（本地）与 SQLite + S3（云端）共享抓取逻辑；daemon 启动时从 S3 拉取 CI 快照，补下载正文后合并到 PG

## 架构

![系统架构](docs/images/readme/architecture.svg)

AI Agent 子系统通过 **Brain**（ModelHub 多模型池）驱动 **Executor**（ReAct 推理循环），挂载 **Memory**（短期/长期记忆）、**Knowledge**（pgvector 检索）与 **Tools**（内置 + MCP 外部工具），读写同一份存储做新闻查询与事件分析。详见 [docs/agent/architecture-v1.md](docs/agent/architecture-v1.md)。

## 快速开始

### 环境要求

- Python 3.13（`.python-version` 已钉住；3.14/3.15 暂无 `psycopg2-binary` wheel）
- Docker（本地 PostgreSQL 16 + pgvector，对象存储由 Silo 提供）
- Ollama（知识库 embedding，`knowledge.enabled: true` 时必需）

### 方式一：本地 Daemon

```bash
# 1. Python 依赖
uv sync
uv pip install pytest  # pytest 不在 pyproject.toml 中
crawl4ai-setup  # 安装 patchright 浏览器（WAF 站点抓取用）

# 2. 基础设施（PostgreSQL 16 + MinIO/Silo）
docker compose up -d

# 3. 环境变量（config.py 在 import 时自动加载 .env，不需要 source）
cp env.example .env
# 编辑 .env：EMAIL_*、S3、MODELS_*_API_KEY、KNOWLEDGE_EMBEDDING_*

# 4. Ollama + embedding 模型（知识库用；不用知识库可跳过并设 KNOWLEDGE_ENABLED=false）
brew install ollama
brew services start ollama        # 常驻 :11434
ollama pull nomic-embed-text      # 768 维，需与 KNOWLEDGE_EMBEDDING_DIM 一致

# 5. 启动 daemon（PostgreSQL + FastAPI + 定时抓取）
python main.py
```

打开 <http://localhost:8000> 进入 Web 面板。微信个人号接入（`python -m cli weixin login` 扫码登录后启用 `weixin.enabled`）见 [docs/weixin.md](docs/weixin.md)；全部配置项见 [docs/configuration.md](docs/configuration.md)。配置 `CLOUD_S3_*` 后，daemon 会定时把云端抓取的快照同步到 PostgreSQL。

### 方式二：云端运行（GitHub Actions）

1. fork 本仓库，在 Actions 页启用 `News Crawl`（`crawler.yml`）与 `News Notify`（`notifier.yml`）
2. 在 Settings → Secrets and variables → Actions 配置 `CLOUD_S3_*`（SQLite 快照与图片存储）与 `EMAIL_FROM_ADDR` / `EMAIL_TO_ADDR` / `EMAIL_PASSWORD`
3. 按需修改 `config/frequency_words.txt` 的关键词分组，提交到默认分支即可生效

抓取与推送分别按 `crawler.yml` / `notifier.yml` 的 cron 定时执行，也可在 Actions 页手动触发一次验证。

## 开发

```bash
pytest
pytest -m integration  # 集成测试（需要 PostgreSQL / MinIO / httpbin.org）
```

CLI 命令与测试详见 [docs/cli.md](docs/cli.md)；项目结构与扩展开发（新增站点解析器）见 [docs/structure.md](docs/structure.md)。

## 文档

| 文档 | 内容 |
|------|------|
| [docs/crawler.md](docs/crawler.md) | 爬取管线、内容富化、失败重试 |
| [docs/parser.md](docs/parser.md) | HTML 提取流水线 + Registry 路由 |
| [docs/analyzer.md](docs/analyzer.md) | 热度评分 + 情感分析 + 关键词提取 |
| [docs/storage.md](docs/storage.md) | PostgreSQL / SQLite+S3 双存储 |
| [docs/web.md](docs/web.md) | FastAPI 前端 + 通知系统 |
| [docs/daemon.md](docs/daemon.md) | 后台调度 + 启动序列 |
| [docs/configuration.md](docs/configuration.md) | 配置项与环境变量 |
| [docs/cli.md](docs/cli.md) | CLI 命令与测试 |
| [docs/structure.md](docs/structure.md) | 项目结构与扩展开发 |
| [docs/weixin.md](docs/weixin.md) | 微信个人号接入 |
| [docs/agent/architecture-v1.md](docs/agent/architecture-v1.md) | AI Agent 子系统（Phase 1-3） |
| [docs/agent/phase0-chat.md](docs/agent/phase0-chat.md) | 聊天 Agent 设计 |

## License

[MITNC-1.0](LICENSE)（MIT + NO CLAUDE License）— source-available，对除 Anthropic, PBC 及其关联方之外的所有人按 MIT 条款授权。
