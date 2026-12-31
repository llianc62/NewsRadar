# README 重新设计（门面化整理）Implementation Plan

> **For agentic workers:** 按任务顺序执行；每个任务末尾有验证步骤与 commit。步骤用 checkbox 标记进度。

> **评审记录：** CTO 实施文档评审（2026-12-31）：M1 PR 目标分支 `main` → `master` 已修；S1 Silo 背景说明已加到 `docs/configuration.md`（Task 2）。主人追加：截图只留热点新闻 + AI 对话主会话，README 聚焦新闻抓取与 AI Agent。

**Goal:** 把 `README.md` 从 306 行内部手册重写为 130~150 行的中文门面首页（badge、2 张重拍截图、合并后的核心特性、mermaid 架构图、快速开始、文档索引、License），原有配置/CLI/项目结构/微信内容搬入 4 个新 docs 文件，信息零丢失；重点介绍**新闻抓取**与 **AI Agent** 两块，其余不完善功能不展开。

**Architecture:** 纯文档改动：新增 `docs/configuration.md`、`docs/cli.md`、`docs/structure.md`、`docs/weixin.md` 与 `docs/images/readme/` 2 张截图（热点新闻、AI 对话主会话清洁页），重写 `README.md`；不改任何代码、不改 `docs/` 已有文档。

**Tech Stack:** Markdown、mermaid、shields.io badge、PIL 处理过的 PNG 截图。

**Spec:** `docs/specs/2026-12-31-readme-redesign.md`（两份文档随分支入库；本计划从 spec 论证）

## Global Constraints

- 中文为主，面向中文用户；不做英文版。
- 不改任何代码文件（`*.py`、`*.html`、`*.css`、`*.js`）、不改 `docs/` 下已有文档、不改 `AGENTS.md`、不删 `output/shots/`。
- 旧 README（`git show HEAD:README.md`）的每条事实必须在新 README 或新 docs 文件里保留，措辞可精简但数值/命令/环境变量名/路径不得改。
- README 目标 130~150 行，硬上限 160 行。
- 新文件路径固定：`docs/configuration.md`、`docs/cli.md`、`docs/structure.md`、`docs/weixin.md`；截图只有 2 张：`docs/images/readme/hot-news.png`、`agent.png`（每张 < 500 KB）；不做 dashboard 截图。
- 主人 2026-12-31 追加：README 重点介绍新闻抓取与 AI Agent 两块；持仓分析、个股分析、行业报告、交易决策等不完善功能不展示、不宣传。
- 旧 README 文档索引里的 `docs/agent/configuration.md` 是死链（文件不存在），新 README 不得保留该链接，改为指向新建的 `docs/configuration.md`。
- 不虚构未实现的能力。
- 提交用 conventional commit（`docs: ...`）；最后开 PR 到 `main`，PR 打开即结束任务（等评审）。

## Review Focus

1. **信息丢失**：旧 README 的细节句（如「pytest 不在 pyproject.toml 中」「crawl4ai-setup 安装 patchright」「同一个 iLink Bot 只能由一个进程轮询」「embedding 维度建表时固化，换模型需重建 knowledge_chunks」）搬家时被删或被改写丢事实 → Task 4 逐条 grep 校验。
2. **死链**：README 或新文档里任何相对链接指向不存在的文件（尤其旧死链 `docs/agent/configuration.md`）→ Task 5 链接校验脚本必须全过。
3. **badge 事实**：Python 3.13、FastAPI、PostgreSQL 16 + pgvector、License MITNC-1.0、CI 工作流 `crawler.yml`，不得写错或编造 → Task 4 用 pinned badge 块。
4. **截图引用与体积**：2 张图存在、路径大小写正确、每张 < 500 KB → Task 1 与 Task 5 校验。
5. **搬家后命令/配置矛盾**：`docs/cli.md`、`docs/configuration.md`、`docs/weixin.md` 的命令参数、环境变量名、配置段必须与旧 README 原文一字不差（原文搬迁，不改写）→ Task 2 用 `diff`/grep 校验。

---

### Task 1: 资产入分支（截图 + 两份文档）

**Files:**
- Create: `docs/images/readme/hot-news.png`、`docs/images/readme/agent.png`
- Create: `docs/specs/2026-12-31-readme-redesign.md`、`docs/plans/2026-12-31-readme-redesign.md`

**Interfaces:**
- Consumes: 主 checkout 里的现成文件（绝对路径 `/Users/llianc62/ws/NewsRadar/docs/images/readme/*.png`、`/Users/llianc62/ws/NewsRadar/docs/specs/2026-12-31-readme-redesign.md`、`/Users/llianc62/ws/NewsRadar/docs/plans/2026-12-31-readme-redesign.md`）。
- Produces: 分支内可被 README 相对链接引用的截图与文档。

- [ ] **Step 1: 复制资产**

```bash
mkdir -p docs/images/readme
cp /Users/llianc62/ws/NewsRadar/docs/images/readme/{hot-news,agent}.png docs/images/readme/
cp /Users/llianc62/ws/NewsRadar/docs/specs/2026-12-31-readme-redesign.md docs/specs/
cp /Users/llianc62/ws/NewsRadar/docs/plans/2026-12-31-readme-redesign.md docs/plans/
```

- [ ] **Step 2: 校验截图存在且每张 < 500 KB**

Run: `ls -l docs/images/readme/*.png && for f in docs/images/readme/*.png; do [ $(stat -f%z "$f") -lt 512000 ] || echo "TOO BIG: $f"; done`
Expected: 恰好 2 个文件（`hot-news.png`、`agent.png`），无 `TOO BIG` 输出。

- [ ] **Step 3: Commit**

```bash
git add docs/images/readme docs/specs/2026-12-31-readme-redesign.md docs/plans/2026-12-31-readme-redesign.md
git commit -m "docs: add README screenshots and design/plan docs"
```

---

### Task 2: 新建 `docs/configuration.md`、`docs/cli.md`、`docs/weixin.md`

**Files:**
- Create: `docs/configuration.md`、`docs/cli.md`、`docs/weixin.md`

**Interfaces:**
- Consumes: 旧 README 原文 `git show HEAD:README.md`（若主 checkout 的 README 尚未被改，也可直接读工作区 `README.md`；以 `git show HEAD:README.md` 为准）。
- Produces: 三个被 Task 4 的 README 链接引用的文件。

- [ ] **Step 1: 写 `docs/configuration.md`**

一级标题 `# 配置`。内容按顺序原文搬迁自 `git show HEAD:README.md`，不改写、不删事实：
1. `## 配置` 下的正文段（「配置分三层…详细说明见 env.example」）。
2. `### 主要配置项` 表格（表头 + 全部行原样）。
3. `### 关键环境变量` 代码块（全部行原样）。
4. `## 知识库 embedding` 段：把旧 README「AI Agent 子系统」小节里的知识库段落原文搬来（「知识库检索需要独立的 embedding 服务…换模型需重建 `knowledge_chunks`」）。
5. `## 基础设施` 段：保留旧 README 环境要求里 Silo 的背景说明（「compose 里的对象存储由 **Silo** 提供 —— MinIO 社区版已归档、官方镜像下架，Silo 是其社区 fork，S3 API / `MINIO_*` 环境变量 / `.minio.sys` 磁盘格式全兼容」）。

- [ ] **Step 2: 写 `docs/cli.md`**

一级标题 `# CLI 命令`。内容原文搬迁：
1. `### CLI 命令` 的代码块全部行。
2. `### 运行测试` 小节（3 行 `pytest` 命令代码块）。

- [ ] **Step 3: 写 `docs/weixin.md`**

一级标题 `# 微信个人号`。内容原文搬迁 `### 微信个人号（可选）` 整段（从「微信通道默认关闭」到「对话每轮结束后自动触发记忆提炼」）。

- [ ] **Step 4: 校验原文事实齐全**

Run:
```bash
grep -c 'KNOWLEDGE_EMBEDDING_DIM' docs/configuration.md
grep -c 'nomic-embed-text' docs/configuration.md
grep -c 'grab-one' docs/cli.md
grep -c 'crawl4ai-setup' docs/cli.md
grep -c 'allow_from' docs/weixin.md
grep -c 'iLink Bot 只能由一个进程轮询' docs/weixin.md
grep -c 'Silo' docs/configuration.md
```
Expected: 每条输出 ≥ 1。

- [ ] **Step 5: Commit**

```bash
git add docs/configuration.md docs/cli.md docs/weixin.md
git commit -m "docs: move configuration, CLI and WeChat sections out of README"
```

---

### Task 3: 新建 `docs/structure.md`

**Files:**
- Create: `docs/structure.md`

**Interfaces:**
- Consumes: 旧 README 的 `## 项目结构` 与 `## 扩展开发` 两节。
- Produces: 被 Task 4 README 链接引用的文件。

- [ ] **Step 1: 写 `docs/structure.md`**

一级标题 `# 项目结构与扩展开发`，含两节：
1. `## 项目结构`：旧 README 的目录树代码块原文；只改一处——`docs/` 那一行的注释 `# 模块设计文档（含 docs/agent/ AI 子系统设计、docs/bugs/）` 改为 `# 模块设计文档（含 docs/agent/ AI 子系统设计）`（`docs/bugs/` 不存在）。
2. `## 扩展开发`：旧 README 的 `### 添加新站点解析器` 整段原文（1/2/3 步骤 + 「详见 docs/parser.md」）。

- [ ] **Step 2: 校验**

Run:
```bash
grep -c 'news/parser/sites' docs/structure.md
grep -c 'tests/parser_sites' docs/structure.md
grep -c 'docs/bugs' docs/structure.md || true
```
Expected: 前两条 ≥ 1；`docs/bugs` 输出 0 且退出码 1（grep 无匹配）。

- [ ] **Step 3: Commit**

```bash
git add docs/structure.md
git commit -m "docs: move project structure and extension guide out of README"
```

---

### Task 4: 重写 `README.md`

**Files:**
- Modify: `README.md`（整文件重写）

**Interfaces:**
- Consumes: `docs/configuration.md`、`docs/cli.md`、`docs/structure.md`、`docs/weixin.md`、`docs/images/readme/*.png`、既有 `docs/*.md` 与 `docs/agent/*.md`。
- Produces: 最终首页。

- [ ] **Step 1: 按以下固定结构写 `README.md`（节标题顺序不变）**

```markdown
# NewsRadar

[badge 块，见 Step 2]

> 多源新闻聚合与智能通知系统：自动抓取 30+ 新闻源，完成正文提取、热度评分、情感分析与关键词提取，通过邮件、微信和 Web 面板呈现，内置 AI 对话 Agent 做新闻问答与事件分析。

[两行运行模式说明，见 Step 3]

## 界面预览
[截图块，见 Step 4]

## 核心特性
### 新闻抓取与分析
[9 条 bullet，见 Step 5]
### AI Agent
[5 条 bullet，见 Step 5]

## 架构
[mermaid 图 + 一句说明 + Agent 子系统段，见 Step 6]

## 快速开始
[环境要求 3 条 + 安装/启动代码块 + 微信一行链接，见 Step 7]

## 开发
[一行 pytest + 链接 docs/cli.md、docs/structure.md，见 Step 8]

## 文档
[文档索引表，见 Step 9]

## License
[一句原文，见 Step 10]
```

- [ ] **Step 2: 写 badge 块（原样抄，逐行一个 badge）**

```markdown
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-MITNC--1.0-blue.svg)](LICENSE)
[![CI](https://github.com/llianc62/NewsRadar/actions/workflows/crawler.yml/badge.svg)](https://github.com/llianc62/NewsRadar/actions/workflows/crawler.yml)
```

- [ ] **Step 3: 写运行模式说明（两句）**

```markdown
两种运行模式：**本地常驻**（`main.py`，PostgreSQL + FastAPI Web 面板，适合长期部署）与**云端 CI**（GitHub Actions，SQLite + S3，每小时抓取 + 每日 4 次邮件通知，零服务器成本）。
```

- [ ] **Step 4: 写截图块（2 张）**

```markdown
| 热点新闻 | AI 对话 |
|---|---|
| ![热点新闻](docs/images/readme/hot-news.png) | ![AI 对话](docs/images/readme/agent.png) |
```

- [ ] **Step 5: 写核心特性（两组共 14 条，每条一行，事实合并自旧 README「功能概览」，不得丢数值；不写持仓分析/个股分析/行业报告/交易决策等未完善功能）**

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

- [ ] **Step 6: 写架构（mermaid + 一句 + Agent 段）**

````markdown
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
````

- [ ] **Step 7: 写快速开始**

```markdown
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

打开 <http://localhost:8000> 进入 Web 面板。微信个人号接入见 [docs/weixin.md](docs/weixin.md)；全部配置项见 [docs/configuration.md](docs/configuration.md)。
```

- [ ] **Step 8: 写开发小节**

```markdown
## 开发

```bash
pytest
```

CLI 命令与测试详见 [docs/cli.md](docs/cli.md)；项目结构与扩展开发（新增站点解析器）见 [docs/structure.md](docs/structure.md)。
```

- [ ] **Step 9: 写文档索引表（原样）**

```markdown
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
```

- [ ] **Step 10: 写 License 段（旧 README 原文）**

```markdown
## License

[MITNC-1.0](LICENSE)（MIT + NO CLAUDE License）— source-available，对除 Anthropic, PBC 及其关联方之外的所有人按 MIT 条款授权。
```

- [ ] **Step 11: 校验行数与关键事实**

Run:
```bash
wc -l README.md
grep -c 'docs/agent/configuration.md' README.md || true
grep -c 'mermaid' README.md
grep -c 'docs/images/readme' README.md
grep -c 'shields.io' README.md
grep -c 'dashboard.png' README.md || true
grep -cE '持仓分析|个股分析|行业报告|交易决策' README.md || true
```
Expected: 行数在 130~160；`docs/agent/configuration.md`、`dashboard.png`、未完善功能关键词均无匹配（退出码 1）；其余每条 ≥ 1（截图引用 2 处）。

- [ ] **Step 12: Commit**

```bash
git add README.md
git commit -m "docs: rewrite README as a concise project landing page"
```

---

### Task 5: 全量验证并开 PR

**Files:**
- Test: 临时校验脚本（命令内联，不落盘）

**Interfaces:**
- Consumes: Task 1~4 的全部产物。
- Produces: 通过校验的 PR。

- [ ] **Step 1: 相对链接死链检查**

Run:
```bash
python3 - <<'EOF'
import re, pathlib, sys
files = ["README.md", "docs/configuration.md", "docs/cli.md", "docs/structure.md", "docs/weixin.md"]
bad = []
for f in files:
    text = pathlib.Path(f).read_text()
    for m in re.finditer(r'\]\(([^)]+)\)', text):
        target = m.group(1).split('#')[0]
        if not target or target.startswith(('http://', 'https://', 'mailto:')):
            continue
        p = (pathlib.Path(f).parent / target).resolve()
        if not p.exists():
            bad.append((f, target))
print(bad)
sys.exit(1 if bad else 0)
EOF
```
Expected: 输出 `[]`，退出码 0。

- [ ] **Step 2: 信息不丢对照（旧 README 关键事实逐条在新位置 grep）**

Run:
```bash
grep -q 'uv pip install pytest' README.md && \
grep -q 'crawl4ai-setup' README.md && \
grep -q 'KNOWLEDGE_ENABLED=false' README.md && \
grep -q 'nomic-embed-text' README.md && \
grep -q 'KNOWLEDGE_EMBEDDING_DIM' docs/configuration.md && \
grep -q 'CLOUD_S3_ENDPOINT_URL' docs/configuration.md && \
grep -q 'MODELS_DEEP_API_KEY' docs/configuration.md && \
grep -q 'grab-one' docs/cli.md && \
grep -q 'knowledge ingest' docs/cli.md && \
grep -q 'news_server --transport sse' docs/cli.md && \
grep -q 'allow_from' docs/weixin.md && \
grep -q 'iLink Bot 只能由一个进程轮询' docs/weixin.md && \
grep -q 'news/parser/sites' docs/structure.md && \
grep -q 'Silo' docs/configuration.md && \
grep -q 'hot-news.png' README.md && \
grep -q 'agent.png' README.md && \
echo OK
```
Expected: 输出 `OK`。

- [ ] **Step 3: 确认只改了允许的文件**

Run: `git status --short && git diff --stat origin/master...HEAD`
Expected: 只有 `README.md`、`docs/configuration.md`、`docs/cli.md`、`docs/structure.md`、`docs/weixin.md`、`docs/images/readme/hot-news.png`、`docs/images/readme/agent.png`、`docs/specs/2026-12-31-readme-redesign.md`、`docs/plans/2026-12-31-readme-redesign.md`；无代码文件。

- [ ] **Step 4: Push 并开 PR**

```bash
git push -u origin HEAD
gh pr create --base master --title "docs: 重写 README 为门面式首页，配置/CLI/结构/微信细节迁入 docs" --body "按 docs/specs/2026-12-31-readme-redesign.md 执行：README 130~150 行（badge + 定位 + 2 张重拍截图 + 核心特性（新闻抓取 / AI Agent）+ mermaid 架构图 + 快速开始 + 文档索引 + License），配置/CLI/项目结构/微信迁入 4 个新 docs 文件。验证：链接检查全过、旧 README 关键事实逐条 grep 保留。"
```
Expected: 返回 PR URL。任务到此结束（等评审），不要合并。
