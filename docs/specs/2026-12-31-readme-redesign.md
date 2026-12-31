# README 重新设计（门面化整理）

- 日期：2026-12-31
- 规模：小改（纯文档 + 截图，无代码改动）
- 状态：待 CTO 评审 / 待主人批准

## 背景与痛点

`README.md`（306 行）是 public 仓库首页，但写成了内部开发手册：

- 配置表、环境变量清单、CLI 明细、完整目录树占了约一半篇幅，首页没有重点。
- 没有 badge、截图、目录；开头直接把两种运行模式当卖点，读者看不出「这是什么、解决什么问题」。
- 顶部架构图是 15 行 ASCII，信息量大但难读。
- 仓库里有 4 张 11 月的旧截图（`output/shots/`，未入库），README 没用。
- 仓库描述是英文，README 纯中文；主人已定：**中文为主，面向中文用户**。

## 目标 / 非目标 / anti-goals

**目标**：README 压缩到 130~150 行，成为 top 仓库风格的中文首页——一眼看懂定位、亮点、截图、上手路径；原有信息全部保留（搬到 `docs/` 或精简进首页）。

**非目标**：
- 不做英文版 / 双语。
- 不改任何代码、Web UI、`AGENTS.md`、`docs/` 下已有文档内容（只新增文件）。
- 不重新整理 `docs/plans`、`docs/specs` 等历史文档（那是后续另一件事）。
- 不搭公网 demo 站点（当前无部署）。

**anti-goals**（即使改完也算失败）：
- 原 README 里的任何事实/能力/命令/配置项在新 README + 新 docs 里找不到（信息丢失）。
- README 或新文档出现死链。
- 截图与实际 Web 界面不符（用旧图或拼凑）。
- 文案虚构未实现的能力或夸大（如写「10k stars」之类不存在的东西）。

## 总体结构

### 新 README 结构（约 130~150 行）

1. **标题 + badge**：`# NewsRadar`；shields.io 静态 badge：Python 3.13、FastAPI、PostgreSQL 16 + pgvector、Docker、License MITNC-1.0；动态 CI badge（`actions/workflows/crawler.yml/badge.svg`）。
2. **一句话定位 + 简介**（2~3 句）：多源新闻聚合 + 热度/情感分析 + AI 对话 Agent + 邮件/微信推送；一行说明两种运行模式（本地常驻 / 云端 CI）。
3. **截图**：2 张重拍截图（热点列表、AI 对话主会话清洁页），路径 `docs/images/readme/*.png`（主人 2026-12-31 定：只截这两页，不做 dashboard）。
4. **核心特性**：分两组突出两大主线（主人 2026-12-31 定：README 主要介绍新闻抓取与 AI Agent 两块，其他功能暂不完善不展开）：
   - **新闻抓取与分析**：多源抓取、正文提取三级降级、内容富化、热度/情感/关键词分析、双存储 + 云端同步、邮件通知
   - **AI Agent**：ReAct 推理 + 多角色 + 工具调用、短期/长期记忆、pgvector 知识库、MCP Server、微信私聊入口
   不展示/不宣传未完善的功能（持仓分析、个股分析、行业报告、交易决策等 Web 页面）。
5. **架构**：简化 mermaid flowchart（抓取 → 富化 → 分析 → 存储/通知），Agent 子系统一段说明 + 链接 `docs/agent/architecture-v1.md`。
6. **快速开始**：环境要求（3 条）+ 安装 4 步（`uv sync` / `docker compose up -d` / `cp env.example .env` / Ollama）+ `python main.py` + 访问 `localhost:8000`；微信通道一行链接到 `docs/weixin.md`。
7. **开发**：`pytest` 一行 + 链接 `docs/structure.md`、`docs/cli.md`。
8. **文档**：索引表（原有组件文档 + 4 个新文档 + `docs/agent/architecture-v1.md`）。
9. **License**：MITNC-1.0，链接 `LICENSE`。

### 内容搬迁映射（旧 README → 去向）

| 旧 README 段落 | 去向 |
|---|---|
| 功能概览 14 条 | README 核心特性合并为 6~8 条（细节保留在措辞里） |
| 架构 ASCII 图 | README mermaid 简化图 |
| 知识库 embedding 说明段 | `docs/configuration.md` |
| 快速开始·环境要求/安装/本地运行 | README 保留（精简） |
| 微信个人号（可选）整段 | `docs/weixin.md` |
| CLI 命令整段 | `docs/cli.md` |
| 运行测试 | README 开发小节一行 + `docs/cli.md` 保留完整命令 |
| 配置 / 主要配置项表 / 关键环境变量 | `docs/configuration.md` |
| 项目结构树 | `docs/structure.md` |
| 扩展开发（添加新站点解析器） | `docs/structure.md` |
| 文档索引表 | README 更新（加 4 个新文档 + agent 文档） |

### 新增文件

- `docs/configuration.md`
- `docs/cli.md`
- `docs/structure.md`
- `docs/weixin.md`
- `docs/images/readme/hot-news.png`、`agent.png`

## 备选与取舍

- **A. 精简门面型（主人已定）**：README 130~150 行，配置/CLI/目录树/扩展开发搬 `docs/`。多 4 个文档文件，首页干净。
- B. 原地美化型：全留 README，只加 badge/目录/截图/`<details>` 折叠。改动小，但仍是 300+ 行手册，门面感弱。
- C. 双语型：排除，主人定中文为主。

## 技术上下文

- 仓库 `llianc62/NewsRadar`，public，无公网 demo；Web 面板本地 `localhost:8000`（当前 daemon 在跑，有实时数据）。
- 现有截图 `output/shots/*.png`（未入库，11 月旧图，1440 宽），弃用，重拍。
- Web 路由：`/`（dashboard）、`/hot-news`、`/agent`（`web/news.py:255,288`、`web/agent.py:457`）。
- CI 工作流：`.github/workflows/crawler.yml`、`notifier.yml`。
- 许可证：`LICENSE` 为 MITNC-1.0（MIT + NO CLAUDE）。
- 截图由阿梁用 ego-browser 对运行中的本地实例重拍（`/hot-news`、`/agent` 主会话空态），存到 `docs/images/readme/`，worker 从主 checkout 绝对路径复制入分支。
- 文档落地由 worker 在独立 workspace 完成，开 PR。

## 边界与错误处理

- 截图：视口宽 1440，只截首屏/必要区域；页面需有数据（当前实例有）；若某页无法加载，报告并停下问阿梁，不拿旧图顶替。入库存出前压缩（pngquant 或截图工具自带压缩），单张控制在 500 KB 以内。
- 链接校验：改完后用脚本检查 README + 4 个新文档中所有相对链接路径存在，死链即失败。
- 信息不丢校验：实施时逐段对照旧 README（git show HEAD:README.md），旧段落每条事实在新位置可找到。
- 新文档沿用现有 docs 的中文风格（短标题、表格、代码块）；不写实现细节以外的推测。

## 风险与遗留

- shields.io badge 依赖外网渲染（GitHub 正常）；badge 数值（Python 版本、PostgreSQL 版本等）实施时以 `pyproject.toml`、`docker-compose.yml` 实际为准核对，不照抄本文档。
- mermaid 仅 GitHub 原生渲染，本地 Markdown 查看器可能不显示（可接受）。
- 截图含本地数据，需检查不含敏感信息（邮箱、key、个人对话）；聊天页截图选通用问答内容。
- 实施时定：2 张截图的具体构图与裁剪、mermaid 图的精确节点排版、badge 颜色。
- 主人 2026-12-31 追加：只截热点新闻和 AI 对话两页（AI 对话用重制后的干净主会话），README 重点介绍新闻抓取与 AI Agent，其余不完善功能不展开。
- CTO 评审（2026-12-31）：通过；2 条建议（截图压缩、badge 事实核对）已并入本文档。
