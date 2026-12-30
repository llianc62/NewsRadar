# Agent 分层上下文（Layered Context）

> **父文档**: [index.md](index.md)  
> **实施状态**: 已实施（P2 分层上下文；P3 标定脚本）  
> **权威设计**: [2026-12-27-agent-context-memory-redesign.md](../specs/2026-12-27-agent-context-memory-redesign.md)（§6 / §7）  
> **实施计划**: [P2 分层上下文](../plans/2026-12-28-agent-layered-context-p2.md) · [P3 语义标定](../plans/2026-12-28-agent-semantic-calibration-p3.md)  
> **代码入口**: `agent/context.py`、`agent/executor.py`、`agent/data.py`、`agent/factory.py`、`storage/postgres.py`、`web/agent.py`、`config/config.yaml`

---

## 1. 当前实现概览

上下文视图不再由 `Context.compress()` 在 `_prepare` 里做内存滚动摘要，而是：

```
system prompt + 稳定事实块（ctx.memories）
  → context_blocks（raw / compressed / merged，按 ordinal 从旧到新）
  → Top N 全保真已完成轮（含 user / assistant / tool 消息）
  → 当前进行中轮（ctx.messages[turn_start_index:]）
```

| 模块 | 位置 | 职责 |
|---|---|---|
| `BudgetConfig` / `TokenCounter` | `agent/context.py:50` / `:202` | 从工作预算导出阈值、块大小、Top N 上限；确定性 token 估算 |
| `ActiveContext` | `agent/context.py:416` | Top N 边界物化、分层视图装配、分项 token 估算 |
| `Compactor` | `agent/context.py:825` | 单会话 single-flight 异步压缩、合并、淘汰、手动压缩 |
| `Context` | `agent/data.py:109` | 运行态数据总线；保留旧 `compress()` 但运行时不再调用 |
| `ReActExecutor` | `agent/executor.py:301` / `:337` / `:645` | 等待/兜底压缩、委托视图装配、回复后调度压缩、工具预算守卫 |
| `context_blocks` | `storage/postgres.py:868`（迁移 015） | 持久化块链与高水位恢复 |
| 手动压缩 API | `web/agent.py:549` | `POST /api/agent/sessions/{session_id}/compact` |

---

## 2. 预算模型

### 2.1 工作预算与模型物理窗口

- `W = context.working_budget_tokens`（主配置；可由预设 `context.working_budget_preset` 派生，预设 `96k | 128k | 192k | 256k | 384k`，默认 `128k`）。
- `W_model = agent.models.<alias>.context_window_tokens`（物理窗口，默认 `1,000,000`）；`R_out = max_output_tokens`（默认 `8,000`）；`R_safe = safety_tokens`（默认 `8,000`）。
- 配置校验（`agent/context.py:72-198`）：
  1. 预设必须在枚举内；自定义 `W` 必须为正；
  2. `W >= W_min = max(96_000, ceil_16k((16_000 + F) / 0.3125))`，其中 `F = fixed_overhead_tokens`（默认 `8_000`）；
  3. `W + R_out + R_safe <= W_model`；
  4. `top_n_turns ∈ {1,2,3}`（禁止 0）；派生值必须为正；`block_target_tokens >= 4000`；`0 < block_min_tokens <= block_target_tokens`；`H >= 4 * block_min_tokens`；`summary_merge_min_blocks >= 2`、`summary_merge_max_depth >= 1`、`max_blocks_per_compaction >= 1`。
  5. 非法配置抛 `ValueError`（`AgentFactory` 构造 `BudgetConfig` 时失败即拒绝启动，不静默 clamp）。

### 2.2 派生公式与当前配置示例

`agent/context.py:145-161`：

- `T = floor(trigger_ratio × W)`，`trigger_ratio` 默认 `0.5`
- `C_top = floor(0.375 × T)`
- `H = T - F - C_top`
- `B = floor_to_1k(H / 4)`
- `B_min = max(4_000, B // 2)`
- `L = T - 3 × B`
- `S_max = max(1, B // 4)`
- `R_read = B`

按当前 `F = 8000`、默认值推导（实测以配置加载结果为准）：

| 预设 | W | T（触发） | C_top | B（块目标） | B_min | L（压缩目标） | S_max | R_read |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `96k` | 96,000 | 48,000 | 18,000 | 5,000 | 4,000 | 33,000 | 1,250 | 5,000 |
| `128k`（默认） | 128,000 | 64,000 | 24,000 | 8,000 | 4,000 | 40,000 | 2,000 | 8,000 |
| `192k` | 192,000 | 96,000 | 36,000 | 13,000 | 6,500 | 57,000 | 3,250 | 13,000 |
| `256k` | 256,000 | 128,000 | 48,000 | 18,000 | 9,000 | 74,000 | 4,500 | 18,000 |
| `384k` | 384,000 | 192,000 | 72,000 | 28,000 | 14,000 | 108,000 | 7,000 | 28,000 |

**高级覆盖**：`context.*` 可显式覆盖 `target_tokens`、`top_n_max_tokens`、`block_target_tokens`、`block_min_tokens`、`summary_max_tokens`、`read_max_tokens`；`agent.models.<alias>.budget.*` 覆盖同名键。`AgentFactory` 为 `default` 及每个 `models` 别名构建 `BudgetConfig` 字典，`budget_for(model_name)` 返回对应预算；`DefaultAgent` 创建 ctx 时及每次更新 `ctx.model_name`（`_get_or_create_ctx` 复用路径）都会刷新 `ctx.working_budget`（及 `max_context_tokens`/`compress_threshold`）。`config/config.yaml` 的 `quick`/`deep` 与 `default` 同样显式配置 `context_window_tokens: 1000000`、`max_output_tokens: 8000`、`safety_tokens: 8000`。

**运行期守卫**：工具循环仍以 `W`/`T` 为界（达到 `T` 后不再执行工具并回填 `[Context 上限]` 提示；工具结果按字符上限与剩余预算近似截断）。此外 `ReActExecutor._ensure_window` 收进每次 LLM 调用前：用当前 `ctx.working_budget` 估算请求（messages + tool schemas + `reserve_output_tokens` + `reserve_safety_tokens`），超过 `working_budget_tokens` 或 `model_window_tokens` 时先 `compactor.await_pending`，再重建视图，仍超则同步 `run_compaction(trigger="fallback")` 并重算；仍超或无法压缩时抛 `ContextWindowError`（明确错误），**不发起 LLM 请求**。`_react_step`/`DirectExecutor._loop` 经 `_call_llm`、`_loop_stream` 直接套用同一守卫。

---

## 3. Top N 全保真层与块物化

### 3.1 Top N 边界

- `ActiveContext.ensure_top_n_blocks`（`agent/context.py:515`）仅对 `persist=True` 且有效数字 `session_id` 生效；ephemeral/报告轮直接跳过。
- 从 `list_completed_turn_messages`（`storage/postgres.py:1958`）读取 `state IN ('completed','interrupted')` 的轮次消息，排除当前轮 `ctx.turn_id`；`running` 轮不进入视图/块。崩溃遗留的 `interrupted` 轮按历史轮处理。
- 倒序保留最近轮次：同时受 `top_n_turns` 与 `top_n_max_tokens` 限制；`top_n_max_tokens` 使用 `_raw_turn_text`（仅 user + 最终无 `tool_calls` 的 assistant，去掉工具/reasoning）估算，不按完整工具链计。当前进行中轮始终保留在 `ctx.messages`，不占 Top N 轮数。
- 溢出轮按「完整轮」切块，不能切半轮：按 `block_target_tokens` 顺序打包；单个超大轮独占一块。块内容同样是去工具、去 reasoning 的 user/最终 assistant 文本。
- 物化为同步 DB 事务、不调 LLM：`insert_raw_context_block`（`storage/postgres.py:1768`）使用会话级 advisory xact lock，读取所有状态块的最大 `message_end_id` 做高水位；已被覆盖的范围直接跳过（幂等），`ordinal = MAX(ordinal)+1`。插入失败只告警，未物化的溢出轮继续留在当前视图，不丢轮、不推进水位。

### 3.2 `context_blocks` 状态与迁移

表定义在迁移 015（`storage/postgres.py:868-901`），核心列：`block_id`、`session_id`、`user_id`、`ordinal`、`state`（`raw|compressed|merged`）、`message_start_id`/`message_end_id`、`turn_start_id`/`turn_end_id`、`token_count`、`summary`、`source_block_ids`、`summarizer_version`、`merge_depth`、`active`、`replaced_by_block_id`。块链按 **session** 持有，不按 agent 拆分；同一会话角色切换共享块链。

| 迁移 | 触发/实现 | 说明 |
|---|---|---|
| 新块 → `raw` | `insert_raw_context_block` | 写入原始去工具文本作为 `summary`；`active=true` |
| `raw` → `compressed` | `Compactor` 调摘要器，成功后 `update_context_block_summary` | 仅允许 `active=true AND state='raw'`；保存摘要、token、`summarizer_version`（当前 `p2-block-v1`） |
| `compressed/merged` → `merged` | 无 active raw 且仍超目标时，`merge_context_blocks` | 合并最旧 `summary_merge_min_blocks` 个块；要求源均 active 且非 raw、源 `merge_depth < 新深度`、新深度 `<= summary_merge_max_depth`；源置 `active=false` 并回填 `replaced_by_block_id`，新块继承源 `message` 范围与 `source_block_ids` 并集，`ordinal` 取最旧源 |
| `compressed/merged` → 淘汰 | 无 raw、无法合并且仍超目标时，`evict_context_block` | 置 `active=false`（状态字段仍保留 compressed/merged）；高水位包含非 active 块，已淘汰范围不会被重新物化 |

摘要失败（LLM 异常/空输出/更新被拒）不改块状态，raw 保留，并写 `compaction_failed` 事件；当前轮/下一次触发可重试。`rebuild_summary(block_id)`（`agent/context.py:1229`）是显式管理入口，读取块范围消息重新摘要并 `replace_context_block_summary`（不自动调用）。

---

## 4. ActiveContext 视图装配

入口 `ActiveContext.build_messages`（`agent/context.py:743`）：

1. `ensure_top_n_blocks`（仅持久化会话）；
2. 读取 active `context_blocks`（按 `ordinal, block_id` 升序）与已完成轮；将溢出轮中未被块覆盖的部分（`turn_last_id > max_context_block_end`）仍放入视图，防止块写入失败时丢轮；
3. 组装顺序：
   - `system_prompt`；
   - `ctx.memories` 按 `order` 排序（当前事实块 `title="长期事实"`、`source="facts"`、`order=5`，来自 `FactService.inject_blocks`）；
   - 每个 active 块一条 `{"role":"system","content":"## 历史阶段摘要\n<summary>"}`；
   - Top N 已完成轮（`include_reasoning=False`，保留 assistant `tool_calls` 与 `tool` 消息；`_sanitize_tool_pairing` 去孤立工具调用/结果）；
   - 当前轮 `ctx.messages[turn_start_index:]`（`include_reasoning=True`；仅对有 `tool_calls` 的 assistant 回传 reasoning，兼容 DeepSeek 工具调用）。
4. `search_history` / `read_history` 的返回作为当前轮 `tool` 消息保留在当前轮内，位于历史块之后；`_context_sections` 缓存分项估算，供 `context_breakdown` / `UsageObserver` 使用。
5. 无 `active_context` 或非持久化/无效 session 时走 `_legacy_parts`（当前轮内存消息 + system/memories），不访问 DB；报告轮因此不读写 blocks。

`TokenCounter` 估算规则（`agent/observability.py:19-26`）：CJK 字符每字 1 token，其余字符 `ceil(len/4)`；`estimator_version="cjk1-ascii4-v1"`。分项键：`system / tools / facts / blocks / top_n_raw / retrieval / current / total`（`agent/observability.py:68`；有 `ActiveContext` 时取 `breakdown_sync`，`tool_schemas=None` 时 tools 用 `F - system` 估算）。

---

## 5. 异步压缩、合并、淘汰与恢复

### 5.1 触发与等待

- **回复后调度**：`ReActExecutor.run`/`run_stream` 的 `finally` 调 `_maybe_schedule_compaction`（`agent/executor.py:598-654`）→ `Compactor.maybe_schedule`（`agent/context.py:845`）；`persist=False` 不调度。
- `maybe_schedule` 条件：无同会话在跑任务；若有 `last_input_tokens > 0` 用其判断 `>= trigger_tokens`，否则用同步估算判断；满足即 `asyncio.create_task(run_compaction(trigger="auto"))`，**不阻塞当前回复**。
- **下一轮前等待**：`_prepare` 追加本轮 user、`memory.begin_turn` 写对话记录后，若 compactor/active_context/session 存在，先 `await_pending(session_id)`（默认超时 `30s`）；无任务或任务成功直接继续；超时/失败则同步 `run_compaction(trigger="fallback")` 一次。等待/兜底失败只告警，不阻断本轮（`agent/executor.py:301-334`）。
- **mid-turn**：单轮 ReAct 循环中不触发压缩；由工具预算守卫处理。

### 5.2 单次压缩循环

`run_compaction`（`agent/context.py:1101`）持每会话锁、记录 `llm_calls`，循环直到 `estimate <= target_tokens` 或达到 `max_blocks_per_compaction`：

1. 有 active raw 且仍超目标（或 `trigger="manual"`）→ 取最旧 raw 调块摘要器（`_summarize_text`：普通 prompt，空/超 `summary_max_tokens` 时重试一次短 prompt；仍超则按 token 估算截断并告警）；成功后 `update_context_block_summary`，`summarized++`。
2. 无 active raw 且仍超目标 → 尝试合并最旧 `summary_merge_min_blocks` 个块；满足深度限制则调合并摘要器并 `merge_context_blocks`，`merged++`。
3. 仍超目标且无法合并 → `evict_context_block` 最旧 active 块，`evicted++`。
4. 任一步摘要/合并异常：写 `compaction_failed` 事件并中断本轮，保留原状态；全部路径末尾写 `compaction` 事件（`session_id`、tokens、latency_ms、`trigger/summarized/merged/evicted/llm_calls/error`）。

### 5.3 手动压缩与管理接口

- `POST /api/agent/sessions/{session_id}/compact`（`web/agent.py:549`）：校验会话存在（404）、按 `session_handover.require_owner` 校验 owner/actor（403）、compactor 可用（503），调用 `manual_compact(session_id, user_id=row.user_id)`；返回 `triggered/summarized/merged/evicted/error`。
- `Compactor.manual_compact`（`agent/context.py:951`）：若已有在跑任务，先 `asyncio.shield` 等待（默认 `wait_timeout=30s`，可传 `timeout`）；超时返回 `triggered=False` 和错误，不杀在跑任务；在跑任务异常后继续手动 pass；随后 `run_compaction(trigger="manual")`（即使低于触发阈值也会处理 raw）。
- `Compactor.close()` 取消所有未完成任务并清空任务表（daemon 关闭/工厂 close 调用）。

### 5.4 重启恢复

- `context_blocks`、摘要、`ordinal`、`state` 全在 PostgreSQL 事务中；`AgentFactory.start` 重放对话记录 outbox 并把遗留 `running` turn 标为 `interrupted`（`agent/factory.py:389-399`，`storage/postgres.py:2118`）。
- 重启后视图由 DB active blocks + 已完成/中断轮 + 当前轮重建，不重算已有摘要；未提交的摘要/合并回滚保持 raw/原状态。内存中的压缩任务不持久化：重启后由下一轮触发/等待超时/同步 fallback 或手动 API 重新发起。

---

## 6. 旧 `Context.compress` 与兼容边界

- `Context.compress()` 仍保留在 `agent/data.py:174`（及 `_sync_summary_block` / `_summary` 镜像字段），仅作为回滚资产与旧单测使用；当前运行路径**不调用**（`agent/executor.py::_prepare` 只等待/兜底 P2 压缩；`_build_llm_messages` 仅在没有 `active_context` 的隔离测试路径使用旧窗口投影）。
- 旧配置键 `agent.window_size`、`max_context_tokens`、`compress_threshold`、`compress_target`、`min_window`、`compression_strategy` 仍被 `config.py:372-395` 加载以保持兼容；`main.py:_build_agent_factory` 检测到并在启动日志打印 `deprecated ... ignored by P2 context`（`main.py:172-200`）。它们不再驱动新路径的预算/压缩（仅无 budget 的旧 executor 测试 fallback 用）。
- `DefaultAgent._make_ctx` 仍将 budget 的 `working_budget_tokens` 与 `trigger_tokens/W` 填入 Context 的旧 token 字段，以便工具预算守卫与观测复用（`agent/agent.py:120-153`）。

---

## 7. 配置键（`config/config.yaml` + `config.py`）

| 键 | 默认 | 说明 |
|---|---|---|
| `context.working_budget_preset` | `"128k"` | 主预算预设：`96k/128k/192k/256k/384k` |
| `context.working_budget_tokens` | 未设置（用预设） | 自定义 `W` 高级覆盖，仍走同一校验 |
| `context.fixed_overhead_tokens` | `8000` | `F` 固定开销 |
| `context.trigger_ratio` | `0.5` | `T = floor(ratio × W)`，代码要求 `0 < ratio <= 1` |
| `context.top_n_turns` | `2` | Top N 已完成轮数：`1/2/3` |
| `context.summary_merge_min_blocks` | `2` | 合并触发块数，需 `>=2` |
| `context.summary_merge_max_depth` | `2` | 合并最大层级，需 `>=1` |
| `context.max_blocks_per_compaction` | `2` | 单次压缩最多 LLM 调用数（摘要+合并） |
| `agent.models.<alias>.context_window_tokens` | 默认 `1000000`（`quick`/`deep` 亦显式配置） | `W_model`，配置校验与调用前硬窗口守卫 |
| `agent.models.<alias>.max_output_tokens` / `safety_tokens` | `8000` / `8000`（`quick`/`deep` 亦显式配置） | `R_out` / `R_safe` |
| `agent.models.<alias>.budget.*` | — | 覆盖顶层 `context.*` 同名键 |

其他可覆盖派生键：`top_n_max_tokens`、`target_tokens`、`block_target_tokens`、`block_min_tokens`、`summary_max_tokens`、`read_max_tokens`（来自 `context` 或相应 model budget）。加载与合并见 `config.py:349-369`、`agent/factory.py:236-320`。

---

## 8. 观测与事件

- `agent_usage`：chat step 记 `purpose="chat"`、模型、`prompt/completion/cached` tokens、延迟、`context_breakdown`；摘要器调用记 `purpose="summarize"`（旧/新 block 摘要均通过 `current_ctx` 绑定 observer）；extraction/consolidation 在 provider 返回 usage 时分别记 `purpose="extract"`/`"consolidate"`（`LLMReply` 携带 usage/model）；`persist=False` 写 `ephemeral=true`（`agent/observability.py`）。
- `agent_context_events`：当前代码实际写入的事件包括 `compaction`、`compaction_failed`、`tool_result`、`retrieval_search` / `retrieval_read`、`fact_consolidate`（含 `latency_ms`/`tokens`）/ `fact_inject_truncated`、`extraction`（session/cursor/message_count/facts_applied/chunks_inserted/latency_ms/error）、`embedding_backfill`（processed/updated/failed/latency_ms）、`dialog_history_write_failed`、`session_handover`。`UsageObserver.record_event` 对 `persist=False` 直接跳过；DB 异常只 `logger.warning`，不影响对话。
- 当前没有 `block_materialize` 事件；`compaction` 由新 Compactor 与旧 `Context.compress` 都可能使用，前者 detail 为 `trigger/summarized/merged/evicted/llm_calls/error`。

---

## 9. 验证清单

- [ ] 预算公式/校验：对照 `agent/context.py:72-198` 与本文 §2；运行 `pytest tests/test_agent_context_budget.py`。
- [ ] `context_blocks` 状态/高水位/合并：对照 `storage/postgres.py:868-901, 1744-1995`；运行 `pytest tests/test_agent_context_blocks_db.py`。
- [ ] Top N/视图顺序/当前轮/ephemeral：对照 `agent/context.py:416-782`；运行 `pytest tests/test_agent_active_context.py`。
- [ ] Compactor 调度/重试/合并/淘汰/手动超时/重建：对照 `agent/context.py:825-1278`；运行 `pytest tests/test_agent_compactor.py`。
- [ ] 运行时接线/手动 API/重启路径：对照 `agent/executor.py:301-354, 585-654`、`agent/factory.py:266-300, 389-410`、`web/agent.py:549-579`；运行 `pytest tests/test_agent_context_runtime.py tests/test_agent_session.py`。
- [ ] 旧 `Context.compress` 无运行调用（仅定义/测试）：`grep -R "ctx\\.compress\\|context\\.compress" --include='*.py' agent web main.py`。
- [ ] 配置键：对照 `config/config.yaml`、`config.py`。
- [ ] per-model 预算/调用前守卫：对照 `agent/factory.py::budget_for`、`agent/agent.py::_budget_for`、`agent/executor.py::_ensure_window`；运行 `pytest tests/test_agent_context_budget.py tests/test_agent_context_runtime.py`。
- [ ] 已知遗留（P4 未关闭）：旧资产清理（`Context.compress`、旧 `agent_memories` 表、旧 `agent.window_size/compress_*` 配置键、旧 outbox 目录）待参数定稿后单独清理；`retrieval.embedding.enabled=true` 的真实 embedding 服务端到端验证尚未覆盖；压缩联动提炼尚未接线。
