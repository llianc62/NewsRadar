# NewsRadar

[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-MITNC--1.0-blue.svg)](LICENSE)
[![CI](https://github.com/llianc62/NewsRadar/actions/workflows/crawler.yml/badge.svg)](https://github.com/llianc62/NewsRadar/actions/workflows/crawler.yml)

> 多源新闻聚合与智能通知系统：自动抓取 30+ 新闻源，完成正文提取、热度评分、情感分析与关键词提取，通过邮件、微信和 Web 面板呈现，内置 AI 对话 Agent 做新闻问答与事件分析。

两种运行模式：**本地常驻**（`main.py`，PostgreSQL + FastAPI Web 面板，适合长期部署）与**云端 CI**（GitHub Actions，SQLite + S3，每小时抓取 + 每日 4 次邮件通知，零服务器成本）。

## 界面预览

截图取自本地实例：热点新闻（`/hot-news`）与 AI 对话（`/agent`）。

| 热点新闻 | AI 对话 |
|---|---|
| ![热点新闻](docs/images/readme/hot-news.png) | ![AI 对话](docs/images/readme/agent.png) |

## 核心特性

### 新闻抓取与分析

1. **多源抓取** — NewsNow 热点 API + RSS/Atom/JSON Feed，覆盖 30+ 新闻源（华尔街见闻、财联社、新华社、澎湃新闻、36氪等）
2. **正文提取** — 三级降级流水线：站点定制解析器 → readability → 裸 HTML 剥离，24 个站点解析器 / 29 条 source_id 注册
3. **内容富化** — 自动下载正文 + 图片，并发处理，支持失败重试
4. **热度评分** — 百分位 + 增量衰减算法，0-100 热力值追踪新闻生命周期
5. **情感分析** — jieba 分词 + 四组词典规则引擎，0-100 情感评分
6. **关键词提取** — TF-IDF（自定义 IDF 语料）优先，TextRank 兜底
7. **双存储与云端同步** — PostgreSQL（本地）与 SQLite + S3（云端）共享抓取逻辑；daemon 启动时从 S3 拉取 CI 快照，补下载正文后合并到 PG
8. **邮件通知** — 关键词匹配 → HTML 报告 → SMTP 发送，SMTP 自动探测
9. **Web 面板** — FastAPI + Jinja2 SSR：市场概览、分页卡片流、多维度筛选、全文搜索

### AI Agent

1. **对话与推理** — ReAct 推理循环 + 多角色定义，支持工具调用、流式回复、WebSocket 审批
2. **记忆系统** — 短期对话记忆（PostgreSQL）+ 长期记忆提炼与检索
3. **知识库检索** — pgvector 语义检索，文档切片入库，embedding 走本地 Ollama（`nomic-embed-text`，768 维）或任意 OpenAI 兼容 `/v1/embeddings` 服务，作为角色专业知识的来源
4. **MCP Server** — 暴露新闻查询工具（`search_news` / `get_hot_topics` / `get_news_detail` / `analyze_sentiment` / `get_source_stats`），支持 stdio / SSE 两种传输
5. **微信私聊入口** — 可选直连微信 ClawBot/iLink，消息由 NewsRadar Agent 处理（首版文字私聊）

## 架构

```mermaid
flowchart TD
    S[新闻源<br/>NewsNow 热点 API / RSS·Atom·JSON Feed] --> F[Fetcher<br/>NewsnowFetcher / RssFetcher]
    F --> E[enrich_content<br/>并发下载正文 + 图片]
    E --> A[Analyzer<br/>热度 · 情感 · 关键词]
    A --> ST[Storage<br/>PostgreSQL / SQLite + S3]
    A --> N[Notifier<br/>关键词匹配 → HTML 报告 → 邮件]
    ST --> W[Web 面板<br/>FastAPI + Jinja2]
    ST --> AG[AI Agent<br/>ReAct · 记忆 · 知识库 · MCP]
```

AI Agent 子系统独立于抓取管线：`DefaultAgent` 编排 **Brain**（ModelHub 多模型池）→ **Executor**（ReAct 推理循环）→ **Memory**（短期/长期记忆）+ **Knowledge**（pgvector 检索）+ **Tools**（内置 + MCP 外部工具）。详见 [docs/agent/architecture-v1.md](docs/agent/architecture-v1.md)。

## 快速开始

### 环境要求

- Python 3.13（`.python-version` 已钉住；3.14/3.15 暂无 `psycopg2-binary` wheel）
- Docker（本地 PostgreSQL 16 + pgvector，对象存储由 Silo 提供）
- Ollama（知识库 embedding，`knowledge.enabled: true` 时必需）

### 安装与启动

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

打开 <http://localhost:8000> 进入 Web 面板。微信个人号接入（`python -m cli weixin login` 扫码登录后启用 `weixin.enabled`）见 [docs/weixin.md](docs/weixin.md)；全部配置项见 [docs/configuration.md](docs/configuration.md)。

### 云端 CI 模式

GitHub Actions 定时执行，零服务器成本；SQLite 快照与图片上传到 S3，本地 daemon 启动时自动同步到 PostgreSQL：

```bash
python -m cli crawl    # 抓取新闻（SQLite 模式，用于 CI）
python -m cli notify   # 发送通知邮件
```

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
