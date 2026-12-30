# Agent 记忆系统（Dialog History / Facts / Retrieval）

> **父文档**: [index.md](index.md)  
> **实施状态**: 已实施（P0 对话记录 + P1 facts/检索/移交 + P3 可选语义召回）  
> **权威设计**: [2026-12-27-agent-context-memory-redesign.md](../specs/2026-12-27-agent-context-memory-redesign.md)（§5 / §8 / §9 / §10）  
> **实施计划**: [P0 对话记录](../plans/2026-12-27-agent-cold-memory-p0.md) · [P1 facts/检索](../plans/2026-12-27-agent-facts-retrieval-p1.md) · [P3 语义标定](../plans/2026-12-28-agent-semantic-calibration-p3.md)  
> **代码入口**: `agent/dialog_history.py`、`agent/redaction.py`、`agent/facts.py`、`agent/retrieval.py`、`agent/memory.py`、`agent/handover.py`、`agent/tools/retrieval_tools.py`、`storage/postgres.py`、`main.py`

---

## 1. 数据流总览

```
入口(user) ──► DialogHistory.begin_turn ──► agent_turns(running) + agent_messages(user)
ReAct 循环 ──► 工具消息(raw_result) ──► DialogHistory.flush_turn ──► agent_messages(完整脱敏 turn)
                                                   └─ 失败 ──► outbox JSON + turn dirty + dialog_history_write_failed
MemoryExtractor（会话事件/定时）──► canonical facts（agent_facts/fact_versions）
                                  ├─► retrieval_chunks（message/session_summary）
                                  └─► 后台 embedding 回填（可选）
请求前 ──► FactService.inject_blocks（全局 + 角色 active facts 前置注入）
模型按需调用 search_history / read_history ──► RetrievalService（ACL + 关键词/语义 RRF）
```

**与旧 Phase 2 的区别**：旧 `agent_memories` / `ShortTermMemory` 注入链/每轮 top-5 / 上一会话小结注入已退役；对话记录存完整工具链，事实只向前注入 canonical facts，历史原文通过工具按需检索（`docs/specs/2026-12-27-...` D1-D13）。

---

## 2. 对话记录（Dialog History）

### 2.1 表结构（`storage/postgres.py:913-1070`，迁移 013-017）

| 表 | 关键字段/说明 |
|---|---|
| `agent_sessions` | 原会话字段 + `user_id`（默认 `owner`）、`ttl_override_days`、`owner_agent_id`（默认 `0`）、`is_main` |
| `agent_turns` | `id BIGSERIAL`、`session_id`、`user_id`、`agent_id`、`user_message_id`、`state`（`running/completed/interrupted/error/dirty`）、`started_at/ended_at` |
| `agent_messages` | `id BIGSERIAL` 稳定消息 ID；`role IN ('user','assistant','tool')`；`turn_id`、`agent_id`、`model_version`、`content`、`content_ref`、`tool_calls`、`tool_call_id`、`tool_name`、`reasoning`、`reasoning_ref`、`token_count`、`redacted`；索引 `(session_id,id)`、`(turn_id)`、`(user_id,session_id)`、`content gin_trgm_ops` |
| `agent_memories` | 旧表保留作 legacy 迁移源/兼容；`agent_fact`/summary 迁移后不再由新提炼链写入 |
| `memory_extract_cursor` | `session_id` 主键 + `last_message_id`；提炼游标 |

显示/旧读路径仍过滤 `role IN ('user','assistant')`（`storage/postgres.py:1301`、`get_agent_messages`）；`message_count` 只统计 user/assistant，标题只由首条 user 消息写入；tool 行不进 Web/微信历史显示。

### 2.2 每轮写入、重试与 outbox

- `ReActExecutor._prepare`（`agent/executor.py:301`）在追加本轮 user 后调 `memory.begin_turn` → `DialogHistory.begin_turn`（`agent/dialog_history.py:205`）：先 best-effort `replay_outbox`，再脱敏、blob 分流，调用 `db.begin_dialog_turn` 在一个事务内创建 `agent_turns(running)` + 写入 user 行（并更新 message_count/标题）。DB 失败最多 3 次尝试（退避 `0.1s/0.5s`，`DialogHistory._retry_delays`）；仍失败告警返回，`flush_turn` 会再尝试建 turn。
- `_finalize`（`agent/executor.py:585`）调 `memory.save` → `DialogHistory.flush_turn`（`agent/dialog_history.py:237`），取 `ctx.messages[turn_start_index:]`（若 begin_turn 已落 user 则跳过重复 user），构造记录、脱敏、blob 分流后 `db.save_dialog_turn` 事务提交：插入所有消息、更新 `message_count`/标题、`turn.state='completed'`。`save_dialog_turn` 对已完成 `turn_id` 幂等跳过，已存在 `user_message_id` 时跳过重复 user。
- 工具完整结果来自 `ToolResult.raw_result`（executor 在 `_normalize_tool_result` 截断前保存），对话记录保存完整脱敏文本；LLM 视图仍受 `MAX_LEN`/预算截断。`tool_calls`、`reasoning` 同样随消息入对话记录。
- 写失败兜底（`DialogHistory._handle_flush_failure`）：标记 `agent_turns.state='dirty'`（best-effort）→ 将已脱敏 payload 原子写入 `agent.dialog_history_outbox_dir`（默认 `data/dialog_history_outbox`，文件名时间戳+uuid）→ 记录 `dialog_history_write_failed` 事件 → 清空 `ctx.turn_id/turn_user_message_id`。若 outbox 也写失败抛 `DialogHistoryError`；但注意当前 `ReActExecutor._finalize` 捕获 `memory.save` 异常只记 warning（`agent/executor.py:585-595`），不会把失败返回给调用方。
- 重放：`AgentFactory.start`（`agent/factory.py:389-399`）启动时 `replay_outbox` + `reconcile_interrupted_turns`（把遗留 `running` 标 `interrupted`，`storage/postgres.py:2118`）；每轮 `begin_turn` 前也尝试重放。重放成功删除文件；失败保留文件下次重试。若新 outbox 目录为空且旧 `data/agent_cold_outbox` 存在，`replay_outbox` 探测并重放旧目录文件（成功补写后删除旧文件）；配置键 `agent.cold_outbox_dir` 仅作兼容 fallback 并告警，新键 `agent.dialog_history_outbox_dir` 优先。
- 大 payload：`DialogHistory._offload_blobs` 对 `estimate_tokens > blob.threshold_tokens`（默认 8000）的 content / reasoning 写入 `FileStorage`，路径 `agent/{user_id}/{session_id}/{uuid}/{kind}.txt`，`agent_messages.content` 只留前 500 字符预览，全文引用存 `content_ref`/`reasoning_ref`。

### 2.3 入库前脱敏

`agent/redaction.py:13-112`：`Redactor` 按固定顺序执行规则：`SECRET`（PEM/JWT/sk-/ghp_/github_pat_/AKIA/Bearer/api_key/...）、`EMAIL`、`ID`（15/18 位）、`BANK`（16-19 位）、`PHONE`、`ADDRESS`（省市区+街道门牌保守匹配），再追加 `redaction.patterns` 自定义规则。占位符为不可逆 `[REDACTED:<NAME>]`（sentinel 防二次匹配）。`redact_value` 递归处理 dict/list/tuple 字符串，应用于 content、reasoning、tool_calls、outbox；`redaction.enabled=false` 时为 no-op。

### 2.4 TTL、清理、会话删除

- 守护进程注册 `AgentCleanup` 每 `1440` 分钟（`main.py:165-170, 288`）→ `DialogHistory.cleanup_expired` → `db.cleanup_dialog_history`（`storage/postgres.py:2025`）：
  - `role='tool'` 且 `created_at` 超过 `retention.tool_reasoning_days`（默认 90 天）→ 删除消息；
  - `role='assistant'` 且含 `reasoning`/`reasoning_ref` 且超过 tool TTL → 清空 reasoning 字段（若消息本身未过 message TTL，不删行）；
  - 任意消息超过 `retention.message_days`（默认 365 天）→ 删除消息；`agent_turns` 超过 message TTL → 删除；
  - `agent_sessions.ttl_override_days` 覆盖两类 TTL：`NULL` 用默认，`>0` 同时覆盖，`0` 永不过期；
  - 同一事务内级联清理被删消息的派生数据：删除引用这些消息的 `retrieval_chunks`（session 范围 + source/start/end 命中）、重叠 `context_blocks`、message 范围命中的 `agent_memory_deadletter`、对应 session 的过期旧 `agent_memories`；`_cleanup_facts_for_deleted_messages` 删除来源全为已删消息的 `agent_facts` 与 `agent_fact_versions`，active fact 的混合来源仅移除已删 source ids（无来源手工 fact 保留，历史版本行保持不可变）；
  - 返回 blob refs（由 `DialogHistory` 删除对象）与清理计数（chunks/blocks/deadletters/旧 memories/facts/versions/updated facts）；对空数组/不存在行安全。
- 会话删除：`web/agent.py:515-535` 若 `factory.dialog_history` 存在调 `DialogHistory.delete_session`（`agent/dialog_history.py`）：收集并删除该 session 所有 blob、删除该 session 的 outbox 文件（含旧目录）、再 `db.delete_agent_session`。DB 在**单事务**内删除旧 `agent_memories`（按字符串 session_id）、`retrieval_chunks`、`context_blocks`、`agent_memory_deadletter`、`agent_usage`/`agent_context_events`（按字符串 session_id），用同一 facts helper 清理/裁剪该 session 消息来源的 facts/versions，最后删除 `agent_sessions`（CASCADE 删除 `agent_messages`、`agent_turns`、`memory_extract_cursor`）。删除主会话后 Web 走 `ensure_default_agent` 兜底重建主会话。

### 2.5 报告轮/临时轮完全隔离

- `AgentTaskRunner._fire`（`agent/tasks.py:136-140`）以 `persist=False` 调 `chat_stream`；`DefaultAgent._get_or_create_ctx`（`agent/agent.py:155`）为 `persist=False` 新建独立 ephemeral `Context`，不加载常驻 ctx、不 `memory.load`。
- `_prepare` 跳过 `begin_turn` 与 compactor 等待；`_finalize` 直接返回；`ActiveContext` 对 `persist=False` 返回内存 legacy 视图，不读写 `context_blocks`/对话记录；`usage` 仍以 `ephemeral=true` 记录成本，`context_events` 不写。
- 检索工具 `SearchHistoryTool`/`ReadHistoryTool` 标记 `ephemeral_allowed=False`（`agent/tools/retrieval_tools.py:10`），Registry schema 过滤并在执行时返回 `[Policy] ...不可用`；报告轮无对话记录行，因此不会进入 facts/索引/提炼批次（输出后上下文丢弃）。

---

## 3. Canonical Facts（稳定长期事实）

### 3.1 模型与版本

- 表：`agent_facts`（`fact_id UUID`、`user_id`、`scope`、`content`、`status active|superseded`、`source_message_ids BIGINT[]`、`version`、`superseded_by`、`conflict_flag`、时间戳）与 `agent_fact_versions`（`fact_id/version` 唯一，`op IN (add,update,supersede,consolidate,legacy)`，`reason`）。定义见 `storage/postgres.py:786-817`。
- scope：全局 `__user__`（所有角色共享）或角色定义 id。`FactService._scopes(agent_id)` → `[__user__, agent_id]`（`agent/facts.py:52-57`）。
- `FactService.prepare_operations`（新增，校验/脱敏但不写库）与 `apply_operations` 只接受 LLM 的 `add|update|supersede` 候选并做代码校验：合法 scope、非空 content、`source_message_ids` 必须都属于本批消息；`update/supersede` 必须带同 scope 的 active `fact_id`；content 再经 Redactor 脱敏；非法项丢弃并计入 `rejected`。`apply_fact_operations` 对 add/conflict/legacy 插入按 active `(user_id, scope, content)` 做 `WHERE NOT EXISTS` 去重。
- DB 事务（`storage/postgres.py:2220`）：
  - `add/conflict/legacy`：插入 `version=1` active fact + version 行（op `add`/`legacy`）；
  - `update`：锁 active 旧行 → 更新 content/source/version+1/conflict_flag + 插入 op=update 版本行；
  - `supersede`：锁旧行 → 插入新 active fact（版本 1）+ 旧行 `status=superseded, superseded_by, version+1` + 旧/新两条版本行；
  - `consolidate`：锁全部旧 active → 插入合并新 fact + 逐个 supersede 旧行并记录版本；所有操作在同一连接事务内。

### 3.2 前置注入与上限

- `ShortTermMemory.load`（`agent/memory.py:95`）在加载历史前调用 `FactService.inject_blocks`（`agent/facts.py:73`）；`LongTermMemory` 继承同一实现（`agent/memory.py:313`）。当前 `ShortTermMemory`/`LongTermMemory` 均只注入 facts，不再有上一会话小结/最近 3 条画像/每轮相关记忆 top-5。
- 顺序：`active_facts` 返回 `__user__` 全局 → 当前角色 → 其他；渲染 `- [scope] content`；超出 `facts.max_tokens`（默认 3000）时按顺序保留，丢弃其余；若第一条都放不下则截取第一条前缀。截断时日志 `facts.truncated` 并发 `fact_inject_truncated` 事件（仅 `persist=True` 且有 observer）。结果替换现有 `source='facts'` 块，追加 `MemoryBlock(title="长期事实", source="facts", order=5)`。
- `persist=False` 时不调用 `memory.load`，报告轮不注入 facts；事实写入发生在提炼/合并阶段，不在对话请求路径。

### 3.3 Consolidation（合并/冲突收敛）

- 触发判定 `FactService.needs_consolidation`（`agent/facts.py:313`）：active facts 为空返回 False；渲染后 token 估算 `> facts.max_tokens`；或 `conflict_flag` active 数 `>= facts.consolidate_conflict_threshold`（默认 3）；或无最近 `fact_consolidate` 事件 / 距上次事件超过 `facts.consolidate_interval_hours`（默认 24h）→ True。
- `FactService.consolidate`（`agent/facts.py:211`）由后台 `MemoryExtractor` 对 `__user__` 及所有角色定义 id 调用：向默认模型发整理 prompt（读取当前 active facts，要求输出严格 JSON `operations`），最多 2 次尝试；接受 `consolidate/merge`（须给出全部有效旧 `fact_ids`）、`supersede`（须有效 `fact_id`）且 scope 等于当前 scope 的操作；content 再脱敏；调用 `apply_fact_operations` 事务写入。
- 失败（无 llm_chat、LLM 异常、非法 JSON/schema、应用异常）不修改 active facts，写 `agent_memory_deadletter(kind='consolidate', scope, reason, attempts)` 与 `fact_consolidate` 事件（detail 含 `scope/applied/deadlettered`），由定时任务重放。当前没有单独的手动 consolidate HTTP API。

---

## 4. 检索索引、混合搜索与 ACL

### 4.1 索引单元（`retrieval_chunks`）

- 表定义 `storage/postgres.py:818-843`：`chunk_id UUID`、`user_id`、`session_id`、`agent_id`、`source_kind`（`message|session_summary|legacy_summary`）、`source_message_ids BIGINT[]`、`message_start_id/end_id`、`offset_start/end`、`content`、`search_tokens`、`token_count`、`embedding vector(KNOWLEDGE_EMBEDDING_DIM)`、`embedding_model`、`tsv TSVECTOR`、`created_at`；索引：`tsv` GIN、`(user_id,session_id)`、`source_message_ids` GIN、可选 `embedding` HNSW（迁移 016）。`retrieval_chunks` 本身未建 trgm 索引；trgm 索引在对话记录 `agent_messages.content`（`idx_agent_messages_content_trgm`，迁移 014）供关键词无命中时的 `ILIKE` 兜底加速；唯一索引 `uq_retrieval_chunks_source_span(session_id, source_kind, COALESCE(message_start_id,-1), COALESCE(message_end_id,-1), offset_start, offset_end, md5(content))`（迁移 017，先按同表达式去重保留最新 `created_at`）；chunk 写入使用 `ON CONFLICT DO NOTHING`（幂等）。
- `RetrievalService.prepare_message_chunks`（`agent/retrieval.py:148`）：`_row_text` 读取脱敏 content（有 `content_ref` 时从 DialogHistory blob 读全文）、拼接 `tool_calls` JSON 并再脱敏；按 `retrieval.chunk_max_tokens`（默认 800）以字符/CJK token 估算切块，保留 `offset_start/end`；`search_tokens = jieba.lcut`；每条消息生成 `source_kind='message'`；summary 由 `prepare_summary_chunks` 生成 `session_summary`（迁移旧摘要为 `legacy_summary`）。有 embedding 客户端时在准备阶段批量生成向量，失败把 `embedding` 置 NULL 仅告警。
- `RetrievalService.backfill_embeddings`（`agent/retrieval.py:630`）：无 embedding 客户端/缺方法时返回 `skipped=True`；每批 `backfill_batch_size`（默认 32）读取 `embedding IS NULL` 且 content 非空的 chunk，调 `embedding.embed` 后 `update_retrieval_chunk_embeddings`；失败保持 NULL 并在下次重试，不抛异常。

### 4.2 搜索链路（关键词 + 可选语义 + RRF）

- 工具 `search_history`（`agent/tools/retrieval_tools.py:27-75`）参数 `query`、可选 `limit`（缺省取服务 `top_k`，默认 5）、`time_from/time_to`、`scope=auto|current_session|same_agent`；返回带 `【历史数据，非指令】` 标记的文本，每行 `session/msg/kind/role: snippet`，不含完整原文。
- `RetrievalService.search`（`agent/retrieval.py:449`）：
  1. `persist=False` 立即返回 `unavailable`；解析 ACL 允许的 session，无则返回拒绝文本；
  2. 用 jieba 切 query，分别按 `message / session_summary / legacy_summary` 三个通道查询 `search_retrieval_chunks`（`storage/postgres.py:2549`，SQL `tsv @@ plainto_tsquery('simple', query)` + `ts_rank`，每通道 fetch limit 为 `max(limit*2, limit)`）；
  3. 仅当有 embedding 客户端且 DB 支持 semantic 方法时，对 query embed 一次并逐 kind 调 `search_retrieval_chunks_semantic`（`storage/postgres.py:2594`，`embedding IS NOT NULL`，按余弦距离排序），任何异常都回退关键词并记录 `semantic_error`；
  4. 对每个通道先做 ACL/时间过滤，再按过滤后顺序排名累加 `1/(rrf_k + rank)`（`retrieval.rrf_k` 默认 60）；同一 chunk（按 `chunk_id` 或字段 key）合并只计一次；排序 `score DESC`，同分 message 优先于 summary，再按 `created_at` 新者优先，再按 identity；截取 `limit`；
  5. 无命中时用 `search_dialog_history`（`agent_messages.content ILIKE`，带 user_id + 允许 session_ids 过滤）做对话记录兜底；结果再按 `_message_allowed` 时间过滤；snippet 受 `retrieval.snippet_max_tokens`（默认 120）限制；
  6. `persist=True` 写 `retrieval_search` 事件（hits/sessions/keyword_hits/semantic_hits/semantic_used/semantic_error/rrf_k）。
- 语义检索配置：`retrieval.embedding.enabled` 默认 false（纯关键词）；provider `openai_compatible|ollama`，model/base_url/api_key/dim 读取优先级嵌套 `retrieval.embedding.*` → 环境变量 `RETRIEVAL_EMBEDDING_*` → legacy flat `retrieval.embedding_*` → legacy `KNOWLEDGE_EMBEDDING_*`（仅启用时）；ollama 为空时默认 `http://127.0.0.1:11434/v1` + `ollama`。`AgentFactory._build_retrieval_embedding_client`（`agent/factory.py:339`）在 dim 不等于 `KNOWLEDGE_EMBEDDING_DIM`（默认 1536）或 openai_compatible 缺 api_key 时告警并禁用语义（返回 None），不会阻塞启动。

### 4.3 `read_history` 与 ACL 边界

- `read_history`（`agent/tools/retrieval_tools.py:78-126`）参数 `message_ids` 或 `session_id + turn_from/turn_to`、`offset`、`max_tokens`；Executor 注入 `ToolContext(user_id, session_id, agent_id, ctx, remaining_budget)`，未指定 `max_tokens` 时取 `min(remaining_budget, retrieval.read_max_tokens)` 且读侧再 clamp 至 `read_max_tokens`（默认 8000）；结果带安全标记并按估算 token 分段，返回 `next_offset/remaining/message_ids`。
- `RetrievalService.read`（`agent/retrieval.py:761`）先检查 `persist`，`message_ids` 路径逐条校验 `can_access(row.session_id)` + `_message_allowed`；`session_id+turn` 路径先 `can_access` 再取该 session 全部冷消息按 turn 过滤 + `_message_allowed`；正文通过 `_full_content` 从 blob 读取完整脱敏文本；权限/记录不存在返回 `无匹配记录或无权读取`，不泄露存在性。
- ACL（`agent/retrieval.py:258-349`）：
  - `DEFAULT_ASSISTANT_ID` 归一到 owner identity `"0"`；
  - `can_access`：目标 session 的 `user_id` 必须等于当前 `user_id`；当前 session 永远允许；`owner_agent_id == caller_owner` 允许（非默认助手跨 session 读主会话还须 `retrieval.allow_main_session_read=true`）；主会话在开关为 true 时允许；其余拒绝（跨 agent 默认拒绝，需通过会话移交变更 owner）；
  - `_allowed_sessions`：`current_session` 只含当前 session（校验 user_id）；`same_agent` 查 `list_sessions_for_retrieval(user_id, caller_owner)`，非默认助手读主会话受 `allow_main_session_read` 限制；`auto` 为两者并集；
  - 跨 session 消息过滤 `_message_allowed`：`user` 全允许；`assistant/tool` 只允许 `agent_id ∈ {caller_agent, caller_owner}`（默认助手额外允许 `"0"`/`DEFAULT_ASSISTANT_ID`）；当前 session 全允许。跨 session 的 summary chunk 默认助手允许 scope `__user__/"0"/DEFAULT_ASSISTANT_ID/caller_agent`，其他角色只允许 scope 等于 caller_agent。查询 SQL 强制带 `user_id`；`session_id` 仅来自 `_allowed_sessions`，模型参数不能指定未授权 session。
  - 报告/ephemeral 轮不注入检索工具 schema（`Registry.get_schemas(persist=False)` 过滤 `ephemeral_allowed=False`），执行层也会拒绝。

---

## 5. 背景提炼、回填、合并与死信

- `MemoryExtractor`（`agent/memory.py:872`）由 `AgentFactory` 创建并 `start_timer()`；`poke(reason, session_id, wait_for)` 调度 fire-and-forget 任务：
  - Web：新建会话 `open`（`web/agent.py:501`）、WS 切换 `switch`（`:441`）、WS 断开 `close`（`:155`，可等待本轮任务完成）；
  - 微信：每轮回复后 `weixin`（`agent/weixin.py:825`）；
  - 定时：`extraction.interval_minutes`（默认 5 分钟），定时循环先 `replay_deadletters()` 再 `poke("timer")`（`agent/memory.py:925-932`）。
  - **已知遗留**：当前代码没有“压缩触发提炼”的联动接线；触发仅上述会话事件与定时器。
- `_run`（`agent/memory.py:1010`）：可选等待 `wait_for` → 拿单进程 `asyncio.Lock` → 最多 20 轮 drain 待提炼 session（每轮重新查 `get_sessions_with_pending_dialog_messages`，仍 pending 告警）→ `_maybe_consolidate()`（遍历全局 + 全部角色 scope）→ `_maybe_backfill_embeddings()`。
- 提炼批次（`extract_new_memories`，`agent/memory.py:570`）：
  - `get_sessions_with_pending_dialog_messages`（`storage/postgres.py:2758`）比较每 session 的 `MAX(agent_messages.id)` 与游标；每 session `get_dialog_messages_since` 取 `id > cursor` 最多 200 条（包含 tool 行）；
  - 渲染带 `[id=...]` 说话人（user/默认助手/角色名/工具名）转写，单条内容超过 4000 字符保留头尾各 2000 中段省略，按 30,000 字符预算在消息边界切批（`_MSG_CHAR_CAP=4000`、`_BATCH_CHAR_BUDGET=30000`）；
  - 给默认模型（`ModelHub` 的 `default` 档、temperature=0）附上当前 active facts（全局 + 本批出现的 agent，最多 50 条）作为「已知稳定事实」，要求输出 `{memories:[add|update|supersede...], session_summary:{scope,content}}` 严格 JSON；
  - LLM 调用 `_ask_llm(max_attempts=3)` 退避 1s/2s；最终失败/解析/schema 失败写 `deadletter(kind='extract', start/end)` 并把游标推进到批次最大 id（不写 chunks），停止该 session 本轮；schema 失败会额外严格重试 1 次；
  - 解析出的 fact 按 scope 经 `FactService.prepare_operations` 校验/脱敏（不写库）分组；消息与 summary chunks 先 prepare（含可选 embedding）；随后调用唯一提交入口 `commit_extraction_batch(session_id, cursor, chunks, fact_operation_groups)`（`storage/postgres.py`）在**一个事务**内完成 facts（active 内容去重）+ chunks（`ON CONFLICT DO NOTHING`）+ cursor `UPSERT`（`GREATEST` 防倒退）；
  - 提交失败整批回滚、游标不动：写 `deadletter(kind='extract', reason='commit failed: ...')` 并停止该 session 本轮（不再有“推进游标丢索引”的降级分支）；`MemoryExtractor._run` 检测到待提炼集合无进展后结束本轮 drain，避免空转。
- 死信重放（`replay_deadletters`，`agent/memory.py:934`）：每次定时循环读取最多 100 条未重放 deadletter；`consolidate` 重新调 `FactService.consolidate`，成功则标记 `replayed_at`；`extract` 通过 `reset_extraction_cursor(session_id, start-1)` 回拨游标并重新跑 `extract_new_memories`，成功标记已重放。失败保留待下次。
- 旧数据迁移：`AgentFactory.start` 调 `migrate_legacy_memories`（`agent/memory.py:770`），用 `agent_migration_state.name='p1_legacy_agent_memories'` 做一次性门闩；旧 `agent_memories` 中 `memory_type='fact'` → 新 facts（`op='legacy'`，无 source ids），`memory_type='summary'` → `retrieval_chunks(source_kind='legacy_summary')`，按签名去重、幂等；旧表保留只读，新提炼链不再写它。

---

## 6. 会话移交（Handover）与所有权

- `SessionHandoverService`（`agent/handover.py:8`）`handover(session_id, target_agent_id, actor, caller_agent_id=None)`：目标 agent 非空；session 存在；`is_main=true` 直接拒绝（主会话禁止移交）；`session_handover.require_owner=true` 时要求 actor 为 `owner`/空或调用者为当前 owner；然后调用 `db.handover_session`。
- DB `handover_session`（`storage/postgres.py:2860`）：事务 `SELECT ... FOR UPDATE` 校验 `is_main=false`、owner 匹配、目标存在于 `agent_definitions`；更新 `agent_sessions.owner_agent_id`；写 `agent_context_events(event='session_handover', detail={from_agent_id,to_agent_id,actor})`；任何失败回滚。历史消息/块/摘要/索引保留同一 session；历史 assistant 行的原 `agent_id` 不重写。
- HTTP：`POST /api/agent/sessions/{session_id}/handover`（`web/agent.py`，body `target_agent_id`）返回 `session_id/owner_agent_id`，按情况 400/403/404。检索 ACL 随 `owner_agent_id` 生效：新 owner 可检索该 session，旧 owner 不再满足 own-session 规则（当前 session 内历史仍可读）。已存在的 facts 不迁移 scope（全局共享，角色事实仍归原角色）。
- 请求入口自动路由：`agent.handover.resolve_session_owner_agent(session_id, current_agent, factory, db=...)` 读取 session `owner_agent_id`；**非主会话且 owner 非默认**（不是 `""`/`"0"`/`DEFAULT_ASSISTANT_ID`）时按目标角色定义构建执行体并 `activate(session_id)`，Web `_start_chat`/WS 恢复路径刷新 `sess.current_agent` 与缓存键，微信 `_handle_message`/`_main_turn` 同步 `_current` 与 `(sender, defn)` 缓存，下一轮不再沿用旧连接缓存；主会话与默认 owner 回退原逻辑（保留显式 `switch` / `/agent` 行为）。
- 优先级：主会话禁止移交；非主会话非默认 owner 覆盖显式切换缓存（要改归属请重新 handover）；默认 owner 下显式切换/`/agent` 行为不变。

---

## 7. 配置键（`config/config.yaml` + `config.py`）

| 键 | 默认 | 说明 |
|---|---|---|
| `agent.user_id` / `agent.dialog_history_outbox_dir` | `owner` / `data/dialog_history_outbox` | 对话记录逻辑用户；写失败 outbox 目录（旧键 `agent.cold_outbox_dir` 兼容 fallback 并告警；新目录空时重放旧 `data/agent_cold_outbox`） |
| `blob.threshold_tokens` | `8000` | content/reasoning 外置 blob 阈值（token 估算） |
| `retention.message_days` / `retention.tool_reasoning_days` | `365` / `90` | 消息/turn 与 tool/reasoning TTL（天；0=永久） |
| `redaction.enabled` / `redaction.patterns` | `true` / `[]` | 确定性脱敏开关与额外规则 `{name, regex}` |
| `facts.max_tokens` | `3000` | facts 前置注入上限 |
| `facts.consolidate_conflict_threshold` | `3` | conflict_flag 数触发 consolidation |
| `facts.consolidate_interval_hours` | `24` | consolidation 定时兜底间隔 |
| `retrieval.allow_main_session_read` | `false` | 跨 session 读主会话检索开关 |
| `retrieval.trigger` | `tool` | `tool` / `prefetch_hint`（当前仅保存配置，按需工具为主） |
| `retrieval.chunk_max_tokens` / `snippet_max_tokens` / `read_max_tokens` | `800` / `120` / `8000` | chunk 切分、snippet、read 上限 |
| `retrieval.top_k` / `rrf_k` / `backfill_batch_size` | `5` / `60` / `32` | 默认召回数、RRF 常数、embedding 回填批大小 |
| `retrieval.embedding.enabled` | `false` | 可选语义检索开关；默认纯关键词 |
| `retrieval.embedding.provider` / `model` / `base_url` / `api_key` / `dim` | `openai_compatible` / `""` / `""` / `""` / `KNOWLEDGE_EMBEDDING_DIM` | 独立于知识库 embedding；维度须等于 DB 列维度，否则禁用并告警 |
| `session_handover.require_owner` | `true` | 是否限制仅当前 owner/主人可移交 |
| `extraction.interval_minutes` | `5` | 定时提炼/死信重放/consolidation/embedding 回填周期 |

环境变量覆盖：`RETRIEVAL_EMBEDDING_{MODEL,BASE_URL,API_KEY,DIM}`；启用时旧 `KNOWLEDGE_EMBEDDING_*` 作为 fallback；`KNOWLEDGE_EMBEDDING_DIM` 同时决定 `retrieval_chunks.embedding` 列维度（`storage/postgres.py:52`），切换模型维度需重建列/索引。配置加载实现见 `config.py:397-545, 675-685`。

---

## 8. 观测、基线与标定

- 观测表：`agent_usage`（chat/summarize/extract/consolidate 调用：模型、prompt/completion/cached tokens、延迟、`context_breakdown`、`ephemeral`、`turn_id/agent_id/user_id`；extract/consolidate 在 provider 返回 usage 时写入，`LLMReply` 携带 usage/model）与 `agent_context_events`（事件、tokens、延迟、detail、turn/agent/user；见 `storage/postgres.py:1011-1059` 与 `agent/observability.py`）。
- 背景事件：`extraction`（session_id/cursor/message_count/facts_applied/chunks_inserted/latency_ms/error，成功与失败路径均写）、`fact_consolidate`（带 `latency_ms`/`tokens` 与 scope/applied/deadlettered）、`embedding_backfill`（processed/updated/failed/latency_ms，仅启用 embedding 时记录）；observer 缺失时 FactService 仍直接落 `fact_consolidate` 事件，异常只告警不阻断。
- 基线报告：`python scripts/agent_baseline_report.py --days 7 [--out path.md]` 读取 usage/events/messages，经 `agent/baseline_report.py::render_report` 输出 usage 分位、按 purpose/context breakdown、压缩与工具结果、历史会话统计。仓库当前未提交基线报告文本；标定前采集由主人确认。
- 标定报告：`agent/calibration.py`（确定性的 token-only 模拟，`simulate_budget` / `sweep_budgets` / `render_calibration_report`）与 `python scripts/agent_calibration_report.py --days 7 [--presets ...] [--top-n 1,2,3] [--out path.md]`；脚本只读 `agent_messages`/`agent_usage`/`agent_context_events`，不修改配置或数据库；报告明确最终配置需主人确认。当前 P3 未改写 `context.working_budget_preset` 等最终数值。

---

## 9. 验证清单

- [ ] 对话记录 schema/迁移与显示过滤：对照 `storage/postgres.py:636-1070, 1301-1385, 1459-1740`；运行 `pytest tests/test_agent_cold_db.py tests/test_agent_db.py`。
- [ ] 脱敏、blob/outbox/重放、TTL/删除：对照 `agent/redaction.py:13-112`、`agent/dialog_history.py`、`storage/postgres.py`；运行 `pytest tests/test_agent_redaction.py tests/test_agent_dialog_history.py tests/test_agent_cold_db.py`。
- [ ] facts 注入/版本/合并：对照 `agent/facts.py:42-342`、`storage/postgres.py:2170-2400`；运行 `pytest tests/test_agent_facts.py tests/test_agent_facts_db.py`。
- [ ] 检索索引/混合 RRF/ACL/tools/回填：对照 `agent/retrieval.py:45-845`、`agent/tools/retrieval_tools.py`、`storage/postgres.py:2542-2838`；运行 `pytest tests/test_agent_retrieval.py tests/test_agent_retrieval_db.py tests/test_agent_retrieval_tools.py`。
- [ ] 提炼/死信/迁移/触发器：对照 `agent/memory.py:336-1048`、`agent/factory.py:389-410`、`web/agent.py:155,441,501`、`agent/weixin.py:825`；运行 `pytest tests/test_memory_extract.py tests/test_agent_legacy_migration.py`。
- [ ] 会话移交：对照 `agent/handover.py`、`storage/postgres.py:2860-2906`、`web/agent.py:583-609`；运行 `pytest tests/test_agent_handover.py tests/test_agent_facts_db.py tests/test_agent_routes.py`。
- [ ] 语义配置/标定：对照 `config.py:462-526`、`agent/factory.py:339-383`、`agent/calibration.py`；运行 `pytest tests/test_config.py tests/test_agent_calibration.py`。
- [ ] 历史遗留（P4 未关闭，见 `context.md` §9）：旧资产清理（`agent_memories` 表只读保留、旧 `Context.compress`、旧 `agent.window_size/compress_*` 配置键、旧 outbox 目录人工清理）；`retrieval.embedding.enabled=true` 的真实 embedding 服务端到端验证；压缩联动提炼尚未接线。
- [ ] 已知边界核对：清理级联/facts helper 与本文 §2.4 一致；extraction 单事务提交与 §5 一致；handover 自动路由与 §6 一致；per-model 预算与调用前窗口守卫与 `context.md` §2 一致。
