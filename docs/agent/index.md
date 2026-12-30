# Agent 子系统设计文档

> **版本**: v1.4（2026-12-30 P4 DialogHistory 重命名与遗留闭合）  
> **现行实现**: [context.md](context.md)（分层上下文） · [memory.md](memory.md)（对话记录 / canonical facts / 检索 / 移交）  
> **架构与历史设计**: [architecture-v1.md](architecture-v1.md)（Phase 1-3 设计；§3.2/§3.6 已标注 2026-12-27 重构指针）  
> **2026-12-27 重构 spec**: [2026-12-27-agent-context-memory-redesign.md](../specs/2026-12-27-agent-context-memory-redesign.md)  
> **实施计划**: [P0-0](../plans/2026-12-27-agent-observability-baseline-p0-0.md) · [P0](../plans/2026-12-27-agent-cold-memory-p0.md) · [P1](../plans/2026-12-27-agent-facts-retrieval-p1.md) · [P2](../plans/2026-12-28-agent-layered-context-p2.md) · [P3](../plans/2026-12-28-agent-semantic-calibration-p3.md) · [P4](../plans/2026-12-30-agent-p4-closeout.md)  
> **术语说明**: 现行代码与文档统一使用「对话记录 / DialogHistory」；历史计划（`docs/plans/` 与 `docs/superpowers/`，含 P0 `2026-12-27-agent-cold-memory-p0.md` 文件名及正文）保留当时的“冷记忆 / ColdStore”历史术语，不代表当前命名。  
> **旧版 Phase 文档**: [phase0-chat.md](phase0-chat.md) 至 [phase4-tools.md](phase4-tools.md) 为历史设计记录  
> **目标**: 为 NewsRadar 引入可演进的 AI Agent 子系统，从"无角色对话"渐进到"深度角色扮演+知识库+工具编排"  
> **设计原则**: 增量搭建、每层可验证、不侵入现有新闻管线

---

## 模块索引

| 模块 | 文档 | 说明 |
|------|------|------|
| Phase 0 | [phase0-chat.md](phase0-chat.md) | LLM 接入 + 聊天界面 + WebSocket |
| 分层上下文（现行） | [context.md](context.md) | 预算 / Top N 全保真 / context_blocks / 异步压缩 / 观测 |
| 记忆与检索（现行） | [memory.md](memory.md) | 对话记录 / canonical facts / RRF 检索 / 移交 / 标定 |
| Phase 1（历史） | [phase1-context.md](phase1-context.md) | 历史设计：上下文窗口→摘要→多级压缩（已被 context.md 取代） |
| Phase 2（历史） | [phase2-memory.md](phase2-memory.md) | 历史设计：记忆提取/合并/检索（已被 memory.md 取代） |
| Phase 3 | [phase3-knowledge.md](phase3-knowledge.md) | 知识库 RAG（pgvector，已完成） |
| Phase 4 | [phase4-tools.md](phase4-tools.md) | 工具调用 / MCP |
| KB 升级 | [knowledge-upgrade-plan.md](knowledge-upgrade-plan.md) | 知识库 RAG 后续演进（hybrid/rerank/query 改写，规划中） |
| 新闻提炼 | [news-distillation.md](news-distillation.md) | AgentAnalyzer 新闻提炼 + 派生层 + 语义检索/聚合工具（设计定稿，待实施） |
| 集成 | [integration.md](integration.md) | 与现有系统融合 + 数据库表 |
| 重构 spec | [2026-12-27-agent-context-memory-redesign.md](../specs/2026-12-27-agent-context-memory-redesign.md) | 2026-12-27 上下文/记忆重构技术设计 + 决策索引 |

---


> 注：§1-§2 保留 Phase 0-4 设计快照；2026-12-27 重构后的当前实现与目录以 [context.md](context.md) / [memory.md](memory.md) 及 `agent/` 实际模块为准。

## 1. 架构总览

### 1.1 系统边界

Agent 子系统与现有 NewsRadar 代码隔离：

```
┌─────────────────────────────────────────────────────┐
│                    Web Frontend                       │
│  /agent  → 聊天界面（独立页面）                        │
│  ws://.../api/ws → 统一 WebSocket（聊天 + 通知）       │
├─────────────────────────────────────────────────────┤
│                   agent/ 模块                          │
│  Agent (核心类)                                       │
│  ├─ llm.py          → 模型工厂                        │
│  ├─ context.py      → 上下文管理                      │
│  ├─ memory/         → 记忆系统                        │
│  ├─ knowledge/      → 知识库（预留）                   │
│  └─ tools/          → 工具（预留）                     │
├─────────────────────────────────────────────────────┤
│  共享基础设施                                          │
│  config.py    → 配置加载（扩展 llm 段）         │
│  storage/postgres.py → PG 复用（用户/记忆/知识库存储）  │
└─────────────────────────────────────────────────────┘
```

### 1.2 分阶段演进

| Phase | 产出 | 核心新增 | 可验证方式 |
|-------|------|---------|----------|
| 0 | 聊天窗口 + 默认 agent | LLM 工厂 + 聊天 UI + WebSocket | 浏览器 `/agent` 能对话 |
| 1 | 长对话不爆 token | 阶梯式上下文压缩（窗口→摘要→多级） | 20 轮对话后观察 token |
| 2 | 跨会话记忆 | 记忆提取/合并/检索（异步） | 关页重开，回忆之前信息 |
| 3 | 知识库支撑角色扮演 | 知识库 RAG（system prompt 注入） | 问知识库事实，答案正确 |
| 4 | 外部工具调用 | tools + ReAct 循环 | 自主决定调工具 |

---

## 2. 目录结构

```
agent/                              # 核心逻辑，不依赖 Web
├── __init__.py
├── types.py                        # LlmConfig / Turn 等 dataclass
├── llm.py                          # build_llm() 工厂
├── agent.py                        # Agent 核心类（逐 Phase 递增）
├── context.py                      # 上下文管理器
├── memory/
│   ├── __init__.py
│   ├── store.py                    # 记忆存储抽象 + pgvector 实现
│   └── manager.py                  # 提取/合并/检索（批量）
├── knowledge/
│   └── __init__.py                 # Phase 3 预留
└── tools/
    └── __init__.py                 # Phase 4 预留

web/
├── app.py                          # 新增 register_agent_routes()
├── templates/
│   ├── base.html                   # 侧边栏加"AI 助手"入口
│   └── pages/
│       └── agent_chat.html         # 聊天界面
├── static/
│   └── css/
│       └── agent_chat.css          # 聊天界面样式

storage/
├── postgres.py                     # 新增 _init_agent_schema() / _init_pgvector()
```

**说明**：
- 去掉 `agent/config.py`——配置加载统一在 `config.py`
- 新增 `agent/types.py`——存放所有 dataclass/TypedDict 类型定义
- 存储层在 `storage/postgres.py` 中新增 agent 专用表的 schema 初始化

---

## 附录：设计决策记录

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 模型接入 | LiteLLM / 原生 SDK / langchain 薄包装 | `langchain-openai` / `langchain-anthropic` | 供应商已双协议，LiteLLM 多余；薄包装与 LangGraph 无缝集成 |
| 流式方案 | SSE / WebSocket | WebSocket | 统一实时通道，支持停止生成、工具调用可见性、通知推送；比双通道（SSE+WS）更简单 |
| 记忆存储 | mem0 / Letta / Zep / 自建 | 自建（pgvector 复用 PG） | 零新组件，可控制，后续可迁移到专用方案 |
| 知识库起步 | 裸 Neo4j+pgvector / LlamaIndex / GraphRAG | **LlamaIndex + pgvector** | 起步快，跑通后看量升级 |
| 知识库接入方式 | system prompt 注入 / tool call | Phase 3 用注入，Phase 4 转 tool | 注入简单可靠，tool 灵活可编排 |
| 聊天状态 | 服务端 / 客户端 | 服务端 PostgreSQL | 记忆系统需要会话记录做基础数据；避免 localStorage 丢失风险 |
| 记忆提取时机 | 仅 close() / 每条消息后异步 | 每条消息后异步 + close() 保底 | 关标签页不丢记忆，不阻塞用户 |
| 合并策略 | 逐条 LLM / 批量 LLM | 批量 LLM | 一次 prompt 处理所有新事实，大幅降低调用次数 |
| 用户系统 | 做 / 不做 | **不做** | Personal 分析系统，无需用户概念；session 由 cookie 自动管理 |
| 模型偏好 | 固定 / 用户可选 | 用户可选 deep/quick | 用户控制成本和质量；系统底层自动用 quick |
| 默认模型 | deep / quick | **quick** | 默认快速响应，需要深度时手动切换 |
| 会话标题 | 首消息前 30 字 / LLM 生成 | 首消息前 30 字 | 简单可靠，不浪费 LLM 调用 |
| 上下文压缩 | 截断 / LLM 摘要 / 多级摘要 | 三级演进（window → summary → multi） | 每阶段可验证，逐步提升压缩质量 |
| 与现有系统隔离 | 侵入 / 独立模块 | 独立模块 | 不改新闻管线一行，风险最低 |