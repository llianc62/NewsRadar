# Agent P4 收尾实现计划（DialogHistory 重命名 + 遗留闭合）

> **For agentic workers:** 按任务顺序实施，使用 TDD；每步完成后运行对应测试。不要合并 master。

**Goal:** 完成 item 38 P0–P3 留下的收尾项：把 ColdStore/“冷记忆”统一改名为 DialogHistory/“对话记录”，补齐清理级联、提炼批次事务一致性、调用前窗口守卫、handover 自动路由和观测。

**Architecture:** 保持现有存储表（`agent_messages`/`agent_turns` 等）不变，只改概念名、代码符号、配置和文档；清理集中到 PostgreSQL 事务；extraction 的 facts + chunks + cursor 合并为一个事务；executor 在每次 LLM 调用前检查模型窗口；Web/微信按 session.owner_agent_id 解析执行 agent；后台调用写事件/可用 usage。

**Tech Stack:** Python, FastAPI, PostgreSQL/pgvector, pytest.

**Spec:** `docs/specs/2026-12-27-agent-context-memory-redesign.md`（以及 P0–P3 计划）。

## Global Constraints

- 不重命名已有数据库表/列（`agent_messages`、`agent_turns`、`agent_sessions` 等）；只重命名 Python 模块/类/方法、配置键、事件和文档术语。
- 新配置键 `agent.dialog_history_outbox_dir` 默认 `data/dialog_history_outbox`；旧键 `agent.cold_outbox_dir` 读取时兼容并告警。
- `retrieval.embedding.enabled` 仍默认 false；关键词检索不能被破坏。
- 不修改 P3 标定数值；旧 `agent_memories`、旧 config 键、`Context.compress` 仍保留（等到参数定稿后单独清理）。
- 所有清理/事务操作必须幂等；失败的清理不能留下半删会话或悬空 fact source ids。
- 不推送 `origin/master`；所有测试必须保持既有 2 个 `newsradar_test` 集成错误之外的通过。

## Review Focus

- 旧 outbox 目录/旧配置键：升级后仍能找到待重放文件，不丢冷写失败数据。
- 混合来源 fact：一个 fact 的来源覆盖两个 session，删除其中一个 session 后只移除该 session 的 source ids，不能误删 fact。
- extraction 重试：同一批重复提交不得产生重复 fact / chunk；DB 失败不能推进 cursor 丢索引。
- 单轮工具结果超过窗口：调用前守卫必须阻止超窗口 LLM 请求，且给出明确错误或压缩后重试，不静默截断用户消息。
- handover 后旧 WebSocket/微信缓存：下一轮必须使用新 owner agent；主会话仍禁止 handover。

---

### Task 1: DialogHistory 重命名

**Files:**
- Delete: `agent/cold_store.py`
- Create: `agent/dialog_history.py`
- Modify: `agent/factory.py`, `agent/memory.py`, `agent/retrieval.py`, `agent/context.py`, `main.py`, `web/agent.py`, `storage/postgres.py`, `config.py`, `config/config.yaml`
- Tests: update imports/assertions in `tests/test_agent_cold_store.py`（可重命名为 `tests/test_agent_dialog_history.py`）、`tests/test_agent_cold_db.py`、`tests/test_agent_memory.py`, `tests/test_memory_extract.py`, `tests/test_agent_facts_db.py`, `tests/test_agent_factory.py`, `tests/test_web_default_agent.py`, `tests/test_agent_session.py`, `tests/test_agent_retrieval.py`, `tests/test_agent_retrieval_db.py`, `tests/test_agent_retrieval_tools.py`, `tests/test_weixin.py`

**Interfaces:**
- Consumes: 现有 `ColdStore` API（`begin_turn`, `flush_turn`, `replay_outbox`, `delete_session`, `cleanup_expired`, `reconcile_interrupted_turns`）。
- Produces: `class DialogHistory` / `DialogHistoryError`；`AgentFactory.dialog_history`；配置键 `agent.dialog_history_outbox_dir`；事件 `dialog_history_write_failed`；DB 方法 `begin_dialog_turn`、`save_dialog_turn`、`get_dialog_messages*`、`cleanup_dialog_history`、`search_dialog_history`、`get_sessions_with_pending_dialog_messages`。

- [ ] **Step 1:** 写测试（导入 `agent.dialog_history`、检查 `DialogHistory` 可用、配置新键和新事件名；旧键 fallback 测试）。
- [ ] **Step 2:** 运行测试确认失败（新模块不存在）。
- [ ] **Step 3:** 重命名文件/类/属性/DB 方法/配置键/事件/提示词与文档术语；`config.py` 新键优先、旧键兼容并 warning；`config/config.yaml` 改新键；若新 outbox 目录为空且旧 `data/agent_cold_outbox` 存在，则探测并重放旧目录文件（保留旧文件直到重放成功）；同步更新所有调用方与测试（含注释中的 ColdStore 残留）。
- [ ] **Step 4:** 运行 `uv run pytest tests/test_agent_dialog_history.py tests/test_agent_cold_db.py tests/test_agent_memory.py tests/test_agent_factory.py tests/test_web_default_agent.py tests/test_agent_session.py -q`，全部通过。
- [ ] **Step 5:** Commit `refactor(agent): rename cold store to dialog history`。

---

### Task 2: 清理级联（TTL + 会话删除）

**Files:**
- Modify: `storage/postgres.py`（`_init_agent_schema` 关联查询、`delete_agent_session`、`cleanup_dialog_history` 及 helper）、`agent/dialog_history.py`
- Tests: `tests/test_agent_cold_store.py` / `tests/test_agent_dialog_history.py`, `tests/test_agent_db.py`, `tests/test_agent_memory_integration.py`, `tests/test_agent_facts_db.py`

**Interfaces:**
- Consumes: Task 1 的 `DialogHistory.cleanup_expired` / `delete_session`。
- Produces: `delete_agent_session` 返回/完成会话关联数据清理；`cleanup_dialog_history` 返回被删除的 blob refs 与清理计数；facts 清理 helper `_cleanup_facts_for_deleted_messages(conn, user_id, deleted_message_ids)`。

- [ ] **Step 1:** 写测试：会话删除清 `retrieval_chunks`、`context_blocks`、`agent_fact_versions`（仅删除被整体删除 fact 的版本行；部分来源删除只改 active `agent_facts.source_message_ids`，历史版本行保持不可变）、混合来源 fact 只移除本会话 source ids、`agent_memory_deadletter`、`agent_memories`、`agent_usage`/`agent_context_events`（按 session_id 字符串）；TTL 清理按过期消息删 chunks/块/旧 memories，并清理 source 全过期的 fact、保留无来源手工 fact。
- [ ] **Step 2:** 运行测试确认失败。
- [ ] **Step 3:** 在 `delete_agent_session` 单事务中补齐清理；在 `cleanup_dialog_history` 中按 session 收集过期消息/turn，删除相关 chunks/context_blocks/deadletter/旧 memories，并使用同一 helper 更新 facts/versions；所有 SQL 对不存在/空数组安全。
- [ ] **Step 4:** 运行对应测试并确认通过。
- [ ] **Step 5:** Commit `fix(agent): cascade dialog history cleanup`。

---

### Task 3: extraction 的 facts + chunks + cursor 同事务与幂等

**Files:**
- Modify: `storage/postgres.py`, `agent/memory.py`, `agent/facts.py`、迁移（新增 017：retrieval_chunks 唯一约束）
- Tests: `tests/test_agent_cold_db.py`, `tests/test_memory_extract.py`, `tests/test_agent_facts_db.py`, `tests/test_agent_context_blocks_db.py`

**Interfaces:**
- Consumes: `FactService.prepare_operations`（新增，校验/脱敏但暂不写库）、Task 1 的 DB 名称。
- Produces: `PostgresStorage.commit_extraction_batch(session_id, cursor_message_id, chunks, fact_operation_groups)`；`retrieval_chunks` 唯一索引 `uq_retrieval_chunks_source_span`；`retrieval_chunks` INSERT 使用 `ON CONFLICT DO NOTHING`。

- [ ] **Step 1:** 写测试：同一 extraction 批次重复提交不重复 fact/chunk；facts 应用失败时 chunks/cursor 全部回滚；DB 失败不推进 cursor 并写 deadletter。
- [ ] **Step 2:** 运行测试确认失败。
- [ ] **Step 3:** 新增迁移 017 唯一约束（先按同表达式的存量去重 SQL 保最新 created_at，再建唯一索引；SQL 原文见下方 M2 说明）；实现 `commit_extraction_batch` 单事务（facts 操作 + chunks + cursor，`insert_retrieval_chunks` 用 `ON CONFLICT DO NOTHING`）；在 `apply_fact_operations` 中增加 active `(user_id, scope, content)` 去重；重写 `extract_new_memories` 使用单事务方法；移除 commit 失败时“推进 cursor 丢索引”的降级分支，改为 deadletter + cursor 不动。
- [ ] **Step 4:** 运行 `uv run pytest tests/test_memory_extract.py tests/test_agent_facts_db.py tests/test_agent_cold_db.py -q`，全部通过（更新旧 `test_commit_failure_degrades_after_retries` 为新语义）。
- [ ] **Step 5:** Commit `fix(agent): make extraction commits transactional and idempotent`。

---

### Task 4: per-model 预算与 LLM 调用前窗口守卫

**Files:**
- Modify: `agent/context.py`, `agent/factory.py`, `agent/agent.py`, `agent/executor.py`, `config/config.yaml`
- Tests: `tests/test_agent_context_budget.py`, `tests/test_agent_context_runtime.py`, `tests/test_agent_executor.py`（若存在；否则在 `tests/test_agent_context_runtime.py` 增加）

**Interfaces:**
- Consumes: `BudgetConfig.from_config(config, model_alias)`、`ActiveContext`、`Compactor`。
- Produces: `AgentFactory.budget_for(model_name: str) -> BudgetConfig`；`ReActExecutor._ensure_window(ctx, messages) -> list`（超限时同步压缩/重建，仍超则抛 `ContextWindowError`）。

- [ ] **Step 1:** 写测试：`quick`/`deep` 不同窗口配置时 `budget_for` 返回对应预算；换档后 `ctx.working_budget` 同步刷新；模拟 `estimate_input_tokens + reserves > model_window` 时调用前守卫先 `await_pending` 再同步压缩并重算；无法压缩时返回明确错误且不请求 LLM。
- [ ] **Step 2:** 运行测试确认失败。
- [ ] **Step 3:** 工厂按 `default` + `models` 别名构建 `budgets` 字典；`DefaultAgent` 创建 ctx 时及每次更新 `ctx.model_name` 时按别名刷新 `ctx.working_budget`；`_ensure_window` 收进 `_call_llm` 内部（覆盖 `_react_step`、`_loop_stream`、`DirectExecutor._loop`），使用预算中的 `working_budget_tokens` 与 `model_window_tokens` 检查；在 `config/config.yaml` 给 `quick`/`deep` 补 `context_window_tokens: 1000000`、`max_output_tokens: 8000`、`safety_tokens: 8000`（与 DeepSeek 1M 物理窗口一致）；保持 `_prepare`/Compactor 现有行为兼容。
- [ ] **Step 4:** 运行预算/运行时/executor 测试，全部通过。
- [ ] **Step 5:** Commit `fix(agent): enforce per-model windows before llm calls`。

---

### Task 5: handover 后按 owner_agent_id 自动路由

**Files:**
- Modify: `agent/handover.py`（只读 owner 查询 helper 如需要）、`web/agent.py`, `agent/weixin.py`
- Tests: `tests/test_agent_handover.py`, `tests/test_agent_routes.py`, `tests/test_web_default_agent.py`, `tests/test_weixin.py`

**Interfaces:**
- Consumes: `storage/postgres.py` 的 session row（`owner_agent_id`）与 `AgentFactory.build`。
- Produces: Web/微信的请求入口解析函数 `resolve_session_owner_agent(session_id, current_agent, factory)`；非主会话 owner_agent_id 非默认时使用该 agent 定义，主会话和默认 owner 回退原逻辑。

- [ ] **Step 1:** 写测试：handover 后下一轮 Web `_start_chat` 使用新 owner agent；微信按 owner_agent_id 构建 agent；主会话/无 owner 回退默认；旧连接缓存不会继续用旧角色。
- [ ] **Step 2:** 运行测试确认失败。
- [ ] **Step 3:** Web `_start_chat`/会话恢复路径读取 session owner 并刷新 `sess.current_agent`；微信 `_handle_message`/`_main_turn` 读取对应 session owner 并构造/选择 agent；更新缓存键，保留显式切换命令行为并写清优先级。
- [ ] **Step 4:** 运行 handover/Web/微信测试，全部通过。
- [ ] **Step 5:** Commit `fix(agent): route handover sessions to owner agent`。

---

### Task 6: 后台调用观测补齐

**Files:**
- Modify: `agent/memory.py`, `agent/facts.py`, `agent/retrieval.py`, `agent/factory.py`, `agent/observability.py`（如需 helper）
- Tests: `tests/test_memory_extract.py`, `tests/test_agent_facts.py`, `tests/test_agent_retrieval.py`, `tests/test_agent_observability.py`, `tests/test_agent_baseline_report.py`

**Interfaces:**
- Consumes: 现有 `UsageObserver.record_event` / `record_usage`。
- Produces: 事件 `extraction`（session/cursor、message_count、facts_applied、chunks_inserted、latency_ms、error）、`fact_consolidate` 增加 latency/tokens、`embedding_backfill`（processed/updated/failed/latency_ms）；可用的 LLM 调用写 `agent_usage` 的 `purpose='extract'/'consolidate'`。

- [ ] **Step 1:** 写测试断言三类事件字段与失败路径；确认调用链能拿到 observer。
- [ ] **Step 2:** 运行测试确认失败。
- [ ] **Step 3:** 将 observer 传入 `MemoryExtractor`/`FactService`/`RetrievalService` 的后台调用；在 extraction 成功/失败、consolidation、backfill 处记录事件；能拿到 usage 时写 `agent_usage`；异常只告警不阻断。
- [ ] **Step 4:** 运行观测/提取/facts/检索测试，全部通过。
- [ ] **Step 5:** Commit `feat(agent): observe background extraction and embedding`。

---

### Task 7: 文档与最终验证

**Files:**
- Modify: `docs/agent/context.md`, `docs/agent/memory.md`, `docs/agent/index.md`, `docs/agent/integration.md`, `docs/agent/architecture-v1.md`, `docs/specs/2026-12-27-agent-context-memory-redesign.md`
- Update: `docs/agent/phase1-context.md`, `docs/agent/phase2-memory.md` change pointer if term changed

- [ ] **Step 1:** 全局替换当前文档中的“冷记忆/ColdStore”为“对话记录/DialogHistory”，保留历史计划文档中的历史术语并在 docs/agent/index.md 说明。
- [ ] **Step 2:** 更新已知边界清单：删除已关闭的 TTL/事务/路由/预算/观测条目，保留旧资产清理和真实 embedding 验证项。
- [ ] **Step 3:** 全量运行 `uv run pytest -q`，确认只有既有 `newsradar_test` 缺失错误；运行 `grep -R "ColdStore\|cold_store\|冷记忆" --include='*.py' agent storage main.py web config.py` 确认代码命中为 0（兼容迁移/历史文档例外需列明）。
- [ ] **Step 4:** Commit `docs(agent): document dialog history and P4 closeout`。


## M2 迁移 017 SQL（待 CTO 核对）

```sql
-- 017: 先清存量重复（保留 created_at 最新，同时间保留 ctid 较大者），再建唯一索引
DELETE FROM retrieval_chunks a
USING retrieval_chunks b
WHERE a.ctid <> b.ctid
  AND a.session_id = b.session_id
  AND a.source_kind = b.source_kind
  AND COALESCE(a.message_start_id, -1) = COALESCE(b.message_start_id, -1)
  AND COALESCE(a.message_end_id, -1) = COALESCE(b.message_end_id, -1)
  AND a.offset_start = b.offset_start
  AND a.offset_end = b.offset_end
  AND md5(a.content) = md5(b.content)
  AND (a.created_at, a.ctid) < (b.created_at, b.ctid);

CREATE UNIQUE INDEX IF NOT EXISTS uq_retrieval_chunks_source_span
ON retrieval_chunks (
    session_id,
    source_kind,
    COALESCE(message_start_id, -1),
    COALESCE(message_end_id, -1),
    offset_start,
    offset_end,
    md5(content)
);
```

说明：`md5(content)` 加入唯一键是为了避免 `legacy_summary` 的 `message_start_id/message_end_id` 为 NULL 时把不同摘要误判为重复并删掉；同一批重试内容相同仍会命中冲突跳过。
