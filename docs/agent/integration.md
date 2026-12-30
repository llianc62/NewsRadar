# Agent 与现有系统的融合

> **父文档**: [architecture-v1.md](architecture-v1.md)  
> **2026-12-27 变更（上下文/记忆重构）**：§2/§3 的接线叙述仍保留；§4 旧 DDL 已按 P0-P3 现行 schema 更新（`agent_messages` 扩为含 tool/reasoning 的对话记录，新增 `agent_turns`/`agent_facts`/`retrieval_chunks`/`context_blocks`/观测表；检索为关键词 + 可选 pgvector 语义）。机制见 [context.md](context.md)、[memory.md](memory.md)，设计见 [spec](../specs/2026-12-27-agent-context-memory-redesign.md)。

---

## 1. 改动最小化

- **不改现有新闻管线一行代码**。Agent 子系统是 `agent/` 下的独立模块
- **config.yaml 加 `models:` 段**——不改变已有配置结构，只是新增节
- **`web/app.py` 通过 `include_router` 注册 agent 路由**——作为额外路由注册，不修改现有新闻路由
- **`web/templates/base.html` 侧边栏加一个入口**——不改变已有组件
- **`storage/postgres.py` 在 `_init_schema()` 中新增 agent 表**——新增表不干扰现有表
- **Agent 路由始终注册**（页面显示空状态提示），Agent 实例仅在配置了 `models` 段时由 daemon 预构建

---

## 2. 通知系统现状

通知系统**维持双通道**，未迁移到统一 WebSocket：

| 通道 | 用途 | 端点 |
|------|------|------|
| SSE | 新闻抓取/同步/refetch 状态推送 | `GET /api/notifications/stream` |
| WebSocket | Agent 实时聊天 + 工具审批 | `WS /api/ws` |

`NotificationState`（`web/notification.py`）管理 SSE 客户端连接池，跨线程通过 `call_soon_threadsafe` 分发事件。Agent WebSocket 独立管理自己的连接池。

---

## 3. main.py 改动

> **2026-12-27 变更**：下方是 Phase 0 的接线示意；现行 `main.py:_build_agent_factory`（`main.py:172-214`）还会注入 `dialog_history`、`user_id`、`facts/retrieval/session_handover/extraction/context` 配置与 `AgentCleanup` 定时任务，`AgentFactory.start()` 负责 outbox 重放、遗留 turn 对账、旧记忆迁移与提取器定时器。角色编排 `persona` 子系统已移除，当前使用 `agent_definitions` 角色 + WS `switch` + `SessionHandoverService` 会话移交（见 [memory.md](memory.md) §6）。

```python
# main.py 中 create_app() 之前：启动 MCP Server + 构建 AgentFactory
await self._start_mcp_server(mcp_cfg)          # 聊天室 agent 依赖 MCP
tool_registry = setup_builtin_tools()
agent_factory = AgentFactory(self.config["agent"]["models"], self.db,
                             tool_registry, base_prompt=base_prompt)
app = create_app(db, s3_config, queues=queues, crawler=crawler,
                 agent_config=self.config, tool_registry=tool_registry,
                 agent_factory=agent_factory, base_prompt=base_prompt)
```

Agent 路由在 `create_app()` 中**始终**注册（`web/agent.py`）。聊天室 agent 由 `_build_chat_agent` per-session 惰性构建，在没有模型配置时 WebSocket 端点返回"模型未配置"错误。

### 角色与多 agent（2026-12-27 现状）

早期 Phase B/C 的 `PersonaOrchestrator` / `PersonaRegistry` 与 WebSocket `persona/personas` 字段已移除。当前角色来自 `agent_definitions`，由 `AgentFactory.build(defn)` 装配；会话内通过 WS `switch` 切换执行体，跨 agent 协作通过 `SessionHandoverService` 修改会话 `owner_agent_id`（主会话禁止移交，见 [memory.md](memory.md) §6）。

---

## 4. 数据库表

> 2026-12-27 重构后，本节以 `storage/postgres.py::_init_agent_schema()`（`storage/postgres.py:913-1070`）与迁移 013-017（`storage/postgres.py:636-910`）为准；完整机制见 [context.md](context.md)、[memory.md](memory.md)。

### 会话与对话记录（现行）

```sql
-- 字段摘要；完整 DDL/索引见 storage/postgres.py:913-1070
CREATE TABLE agent_sessions (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '新会话',
    message_count INTEGER DEFAULT 0,
    user_id TEXT NOT NULL DEFAULT 'owner',
    ttl_override_days INTEGER,
    owner_agent_id TEXT NOT NULL DEFAULT '0',
    is_main BOOLEAN DEFAULT false,
    created_at/updated_at TIMESTAMPTZ
);

CREATE TABLE agent_turns (
    id BIGSERIAL PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
    user_id TEXT, agent_id TEXT, user_message_id BIGINT,
    state TEXT CHECK (state IN ('running','completed','interrupted','error','dirty')),
    started_at TIMESTAMPTZ, ended_at TIMESTAMPTZ
);

CREATE TABLE agent_messages (
    id BIGSERIAL PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
    turn_id BIGINT, role TEXT CHECK (role IN ('user','assistant','tool')),
    agent_id TEXT, model_version TEXT, content TEXT, content_ref TEXT,
    tool_calls JSONB, tool_call_id TEXT, tool_name TEXT,
    reasoning TEXT, reasoning_ref TEXT, token_count INTEGER,
    redacted BOOLEAN, user_id TEXT, created_at TIMESTAMPTZ
);
```

Web/微信显示与旧读路径仍只投影 `role IN ('user','assistant')`（`storage/postgres.py:1301`）；tool 行只进对话记录、检索与提炼。

### 记忆、事实与检索（2026-12-27 P1 替换）

旧 `agent_memories` 表保留作 P1 一次性迁移源/遗留兼容（`memory_type=fact/summary` → `agent_facts`/`retrieval_chunks`），新运行链路不再写入或注入它。现行表：

- `agent_facts` / `agent_fact_versions`：canonical facts 当前版本与版本历史（`op` = `add|update|supersede|consolidate|legacy`），`scope` 为 `__user__` 或角色 id，带 `source_message_ids`、`conflict_flag`、`superseded_by`。
- `retrieval_chunks`：检索索引 chunk；关键词 `search_tokens + tsv`、`source_message_ids`、`offset_start/end`，以及可空 `embedding vector(KNOWLEDGE_EMBEDDING_DIM)`。**语义检索可选**：`retrieval.embedding.enabled` 默认关闭；开启且服务可用时做 HNSW 语义召回并与关键词 RRF 混合，失败降级关键词（详见 [memory.md](memory.md) §4）。
- `context_blocks`：按 session 持久化 `raw/compressed/merged` 块链（`active`、`replaced_by_block_id`、`source_block_ids`、`merge_depth`），见 [context.md](context.md) §3。
- `agent_memory_deadletter`：`extract|consolidate` 失败批次留档；`agent_usage` / `agent_context_events`：usage 与上下文事件观测；`memory_extract_cursor`：提炼游标。

### 知识库存储（Phase 3，使用 pgvector）

> 知识库独立于 Agent 记忆检索：知识库使用 `knowledge_chunks` + pgvector；Agent 记忆检索使用 `retrieval_chunks`（关键词必选、embedding 可选），详见 [phase3-knowledge.md](phase3-knowledge.md) 与 [memory.md](memory.md)。

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS knowledge_chunks (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source      TEXT NOT NULL,
    namespace   TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL,
    embedding   vector(1536),
    metadata    JSONB DEFAULT '{}',
    created_at  TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_knowledge_namespace ON knowledge_chunks(namespace);
CREATE INDEX IF NOT EXISTS idx_knowledge_embedding
    ON knowledge_chunks USING hnsw (embedding vector_cosine_ops);
```

**前提**：`docker-compose.yml` 镜像 `postgres:16-alpine` -> `pgvector/pgvector:pg16`（vanilla 镜像无 pgvector 扩展）。

CRUD 方法（`get_conn()` ctx manager）：`ingest_knowledge` / `search_knowledge(embedding, namespace, top_k)` / `delete_knowledge(namespace)` / `count_knowledge(namespace)`。