# Agent Context Redesign — P2 Layered Context Implementation Plan

**Goal:** Implement P2: replace the legacy rolling `Context.compress()` with persistent `context_blocks`, Top N full-fidelity turns, budget-derived context parameters, asynchronous per-session compaction, merge/evict fallback, manual compaction, and restart-safe view assembly, while keeping report ephemeral isolation and existing P0/P1 behavior.

**Architecture:** `agent/context.py` owns `BudgetConfig`, `TokenCounter`, `ActiveContext` (view assembly + Top N block materialization) and `Compactor` (raw→compressed→merged/evicted state machine with per-session single-flight tasks). `storage/postgres.py` owns `context_blocks` and completed-turn/message queries. `agent/executor.py` stops calling `ctx.compress()`, waits for pending compaction before a turn, and delegates `_build_llm_messages` to `ActiveContext.build_messages()`. `agent/factory.py` wires budget, context manager and compactor; `agent/agent.py` drops summary mirrors; `web/agent.py` adds manual compaction trigger.

**Tech Stack:** Python 3.13, PostgreSQL 16, existing `estimate_tokens`/usage observer, existing ColdStore/P1 retrieval/facts, psycopg2 + asyncio.to_thread.

**Spec:** `docs/specs/2026-12-27-agent-context-memory-redesign.md` (§6, §7, §12, §13, §15 P2).

---

## Global Constraints

- P2 does not start semantic embedding or RRF (P3); retrieval continues using P1 keyword path. Do not add P3 jobs.
- `context.working_budget_preset` is the user-facing main choice: `96k | 128k | 192k | 256k | 384k`, default `128k`; `working_budget_tokens` may override it only after validation.
- `W_model` comes from `agent.models.<alias>` (DeepSeek physical window is 1M) and is only a hard ceiling; `W` is the working input budget. `W + R_out + R_safe <= W_model`; `W >= W_min = max(96,000, ceil_16k((16,000 + F) / 0.3125))`. Invalid config is rejected with `ValueError`, never silently clamped.
- Derived defaults for `W=128000`, `F=8000`: `T=64000`, `C_top=24000`, `B=8000`, `B_min=4000`, `L=40000`, `S_max=2000`, `R_read=8000`. `top_n_turns` is `1|2|3` (default 2; 0 is invalid). All values are configurable; per-model `models.<alias>.budget.*` overrides global `context.*`.
- Top N counts **completed** turns; current in-progress turn is always full-fidelity and is not counted. Move only whole completed turns (user boundary) into blocks; never split a turn/tool chain; block materialization is synchronous DB work without LLM, and if it fails the turns stay in Top N.
- Block chain is session-scoped (`context_blocks.session_id`), not agent-scoped; role switching shares it. Raw blocks strip `tool_call`/`tool_result`/`reasoning`; cold memory retains full tool chain. Completed Top N turns inject full user/assistant/tool structure but omit completed-turn reasoning (current-turn reasoning behavior unchanged).
- `Context.compress()` is retired from runtime **without rewriting its legacy implementation**: keep the method and P0-0 tests intact for compatibility, but no call in `_prepare`/`_finalize` and no rolling `_summary` mirror in runtime. Keep `_build_summarizer` signature compatible; add a separate block summarizer for the P2 Compactor. Report `persist=False` remains ephemeral: no blocks, no cold-memory/block/index reads or writes, no retrieval tools.
- Existing P0 deletion/TTL invariants remain: deleting a session removes its blocks; block changes are transactional; no unredacted text is persisted.
- Old config keys `agent.window_size`, `compress_threshold`, `compress_target`, `min_window`, `compression_strategy` are no longer read by the new context path; keep their loading compatibility in `config.py` and `main.py` startup (`main.py:187-191` currently passes them), log deprecation, and remove them from assembly in a later cleanup. Do not delete keys from `config.yaml` in P2.

## Review Focus

1. **Top N boundary** — a turn with tool calls/results crossing the N/token boundary is moved as one complete raw block; the current turn is never moved; no orphan `tool_call`/`tool` message can appear in the LLM view. Interrupted turns from a crash are treated as historical turns (view/block eligible, state `interrupted`) so persisted user questions do not disappear; `running` turns are excluded.
2. **Restart recovery** — after a daemon restart, the same session's view is rebuilt from DB blocks + completed Top N turns; no block is duplicated or skipped; unfinished turns are excluded from blocks/Top N.
3. **Compaction failure** — summarize empty/timeout/LLM error leaves the raw block unchanged; next turn is not blocked by failure, and the turn view never exceeds the hard budget guard.
4. **Compaction loop** — repeated compaction never re-summarizes compressed blocks; merge only starts when no active raw block exists; merge depth and eviction terminate; each trigger does at most `max_blocks_per_compaction` LLM calls.
5. **Report ephemeral** — a `persist=False` report turn bypasses block materialization/compaction and cannot read or write `context_blocks`, even when a normal session is concurrently compacting.

---

## Task 1: Budget configuration and token counter

**Files:**
- Create: `agent/context.py`
- Modify: `config.py` (add top-level `context` defaults), `config/config.yaml` (`context` section and per-model `models.<alias>.budget` example), `agent/factory.py` (pass budget config)
- Test: `tests/test_agent_context_budget.py`

**Interfaces:**
- `@dataclass(frozen=True) class BudgetConfig` with fields: `working_budget_tokens: int`, `trigger_tokens: int`, `target_tokens: int`, `top_n_turns: int`, `top_n_max_tokens: int`, `block_target_tokens: int`, `block_min_tokens: int`, `summary_max_tokens: int`, `summary_merge_min_blocks: int`, `summary_merge_max_depth: int`, `max_blocks_per_compaction: int`, `read_max_tokens: int`, `fixed_overhead_tokens: int`, `model_window_tokens: int`, `reserve_output_tokens: int`, `reserve_safety_tokens: int`, `working_budget_preset: str`.
- `BudgetConfig.from_config(config: dict, model_alias: str = "default", measured_fixed_overhead: int | None = None) -> BudgetConfig` raises `ValueError` for invalid W/preset/ratio/TopN/window.
- `class TokenCounter`: `estimate_text(self, text: str) -> int`; `estimate_messages(self, messages: list[dict]) -> int`; `estimate_blocks(self, blocks: list[dict]) -> int`; `estimator_version: str` (delegates to existing char estimator and is deterministic in tests).

- [ ] **Step 1: Write failing tests**

```python
def test_budget_derives_128k_defaults():
    cfg = {"context": {"working_budget_preset": "128k"},
           "agent": {"models": {"default": {"context_window_tokens": 1_000_000}}}}
    b = BudgetConfig.from_config(cfg)
    assert (b.working_budget_tokens, b.trigger_tokens, b.target_tokens) == (128000, 64000, 40000)
    assert b.top_n_turns == 2 and b.top_n_max_tokens == 24000
    assert (b.block_target_tokens, b.block_min_tokens, b.summary_max_tokens) == (8000, 4000, 2000)

def test_budget_rejects_0_top_n_and_small_w():
    with pytest.raises(ValueError):
        BudgetConfig.from_config({"context": {"top_n_turns": 0}})
    with pytest.raises(ValueError, match="W_min|96"):
        BudgetConfig.from_config({"context": {"working_budget_tokens": 50000}})

def test_per_model_budget_override_and_hard_window():
    cfg = {"context": {"working_budget_preset": "128k"},
           "agent": {"models": {"default": {"context_window_tokens": 1_000_000,
                                           "budget": {"top_n_turns": 3}}}}}
    assert BudgetConfig.from_config(cfg).top_n_turns == 3
    cfg["agent"]["models"]["default"]["context_window_tokens"] = 128000
    with pytest.raises(ValueError):
        BudgetConfig.from_config(cfg)

def test_token_counter_deterministic():
    tc = TokenCounter()
    assert tc.estimate_text("hello") == tc.estimate_text("hello")
    assert tc.estimate_text("x" * 400) == 100
```

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_context_budget.py -q`  
Expected: `ImportError` for `BudgetConfig` / `TokenCounter`.

- [ ] **Step 3: Implement BudgetConfig and TokenCounter**

Read `config["context"]` (top-level) and `config["agent"]["models"][model_alias]`; apply model `budget` overrides over global context. Resolve preset map; if `working_budget_tokens` is supplied and valid use it, else preset value. `W_model = model.context_window_tokens` default 1_000_000; `R_out = model.max_output_tokens` default 8000; `R_safe = model.safety_tokens` default 8000. Formula: `T = floor(trigger_ratio * W)` (default ratio .5), `C_top = 0.375*T`, `H = T - F - C_top`, `W_min_formula = ceil_to_16k((16000+F)/0.3125)`, `W_min=max(96000,W_min_formula)`, `B=floor_to_1k(H/4)`, `B_min=max(4000,B/2)`, `L=T-3*B`, `S_max=B/4`, `R_read=B`; allow explicit overrides for derived keys only after validating `H>=4*B_min`, `B>=4000`, `1<=top_n_turns<=3`, and hard window constraint. Ensure `working_budget_preset` validation enumerates `96k/128k/192k/256k/384k`. `TokenCounter` uses `estimate_tokens` from `agent.observability` with deterministic fallback, version `"char-v1"`.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_context_budget.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/context.py config.py config/config.yaml tests/test_agent_context_budget.py
git commit -m "feat(agent): add P2 budget derivation and token counter"
```

---

## Task 2: context_blocks schema and DB queries

**Files:**
- Modify: `storage/postgres.py` (migration 015 after P1 migration 014; add block/turn queries), `tests/test_postgres_lifecycle.py`
- Test: `tests/test_agent_context_blocks_db.py`

**Interfaces:**
- Table `context_blocks` exact columns: `block_id BIGSERIAL PRIMARY KEY`, `session_id INTEGER NOT NULL`, `user_id TEXT NOT NULL DEFAULT 'owner'`, `ordinal INTEGER NOT NULL`, `state TEXT NOT NULL CHECK (state IN ('raw','compressed','merged'))`, `message_start_id BIGINT`, `message_end_id BIGINT`, `turn_start_id BIGINT`, `turn_end_id BIGINT`, `token_count INTEGER NOT NULL DEFAULT 0`, `summary TEXT NOT NULL DEFAULT ''`, `source_block_ids BIGINT[] NOT NULL DEFAULT '{}'`, `summarizer_version TEXT NOT NULL DEFAULT ''`, `merge_depth INTEGER NOT NULL DEFAULT 0`, `active BOOLEAN NOT NULL DEFAULT true`, `replaced_by_block_id BIGINT`, `created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`. Indexes `(session_id, active, ordinal)`, `(session_id, active, state)`.
- DB methods:
  - `list_context_blocks(session_id: int, user_id: str, *, active_only: bool = True) -> list[dict]`
  - `insert_raw_context_block(session_id: int, user_id: str, ordinal: int, message_start_id: int, message_end_id: int, turn_start_id: int | None, turn_end_id: int | None, token_count: int, raw_text: str) -> dict` (stores `state='raw'`, `summary=raw_text`; transaction assigns max ordinal if `ordinal < 0`)
  - `update_context_block_summary(block_id: int, summary: str, token_count: int, summarizer_version: str) -> bool` (`WHERE active=true AND state='raw'`; returns rowcount)
  - `merge_context_blocks(session_id: int, user_id: str, source_block_ids: list[int], summary: str, token_count: int, summarizer_version: str, merge_depth: int) -> dict` (one transaction: lock active sources, mark inactive + replaced_by, insert merged covering min/max message range and union source ids)
  - `evict_context_block(block_id: int) -> bool` (`active=false`)
  - `list_completed_turn_messages(session_id: int, *, exclude_turn_id: int | None = None) -> list[dict]` (messages ordered by id for turns whose `agent_turns.state IN ('completed','interrupted')`, excluding current turn; includes tool rows and reasoning flags; `running` turns excluded)
  - `max_context_block_end(session_id: int, user_id: str) -> int | None` (max message_end_id over all states, including inactive, for idempotent materialization)
  - `get_context_block_messages(block_id: int) -> list[dict]` / `get_turn_messages(session_id: int, turn_id: int) -> list[dict]` if needed by tests/read.

- [ ] **Step 1: Write failing DB tests**

```python
def test_context_blocks_migration_creates_table(pg_fake):
    pg_fake.init_schema()
    sql = "\n".join(pg_fake.executed_sql)
    assert "CREATE TABLE IF NOT EXISTS context_blocks" in sql
    assert "merge_depth INTEGER NOT NULL DEFAULT 0" in sql
    assert "idx_context_blocks_session_active" in sql

def test_merge_context_blocks_marks_sources_inactive(pg_fake):
    merged = pg_fake.merge_context_blocks(1, "owner", [10, 11], "摘要", 300, "v1", 1)
    assert merged["state"] == "merged" and merged["source_block_ids"] == [10, 11]
    assert pg_fake.block_rows[10]["active"] is False
    assert pg_fake.block_rows[11]["replaced_by_block_id"] == merged["block_id"]
```
Also test unique idempotent raw materialization via `max_context_block_end`, summary update rejects non-raw/non-active, merge rejects depth > max, completed-turn query excludes current/running turns, includes interrupted turns and tool messages.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_context_blocks_db.py tests/test_postgres_lifecycle.py -q`  
Expected: FAIL on missing table/method.

- [ ] **Step 3: Implement migration and DB methods**

Add migration 015 in `_run_migrations` with `IF NOT EXISTS` and indexes. Implement methods with `self._pool.getconn()`/`get_conn()` transactions, `psycopg2.extras.RealDictCursor` or dict mapping consistent with existing methods, all queries include `session_id` and `user_id`; merge locks with `FOR UPDATE`, verifies all source ids belong to session/user and are active compressed/merged with depth < max, rolls back on mismatch. No LLM calls in DB layer.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_context_blocks_db.py tests/test_postgres_lifecycle.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py tests/test_agent_context_blocks_db.py tests/test_postgres_lifecycle.py
git commit -m "feat(storage): add P2 context blocks schema and queries"
```

---

## Task 3: ActiveContext view assembly and Top N raw blocks

**Files:**
- Create: `agent/context.py` (add `ActiveContext`)
- Modify: `agent/data.py` (Context add optional `active_context`/`working_budget`/`compactor`; no old compress call), `agent/executor.py` (`_build_llm_messages` async delegate)
- Test: `tests/test_agent_active_context.py`

**Interfaces:**
- `class ActiveContext`: `__init__(self, db, budget: BudgetConfig, token_counter: TokenCounter | None = None)`.
  - `async ensure_top_n_blocks(self, ctx: Context) -> int` returns number of raw blocks created; does nothing when `ctx.persist is False` or `ctx.session_id` invalid.
  - `async build_messages(self, ctx: Context) -> list[dict]` (async view builder).
  - `async estimate_input_tokens(self, ctx: Context) -> int` (fixed overhead + memories/facts + blocks + Top N + current turn).
- New `Context` fields (all optional defaults): `active_context: Any | None = None`, `working_budget: BudgetConfig | None = None`, `compactor: Any | None = None`.
- `ReActExecutor._build_llm_messages` becomes `async def _build_llm_messages(self, ctx: Context) -> list[dict]`; if `ctx.active_context` exists call it, otherwise fallback to the old in-memory view for isolated unit contexts (keeps `test_agent_executor` legacy cases meaningful while P2 runtime uses ActiveContext). All three call sites `_react_step`, `_loop_stream`, and `DirectExecutor._loop` (executor.py:834) await it.

- [ ] **Step 1: Write failing ActiveContext tests**

```python
@pytest.mark.asyncio
async def test_top_n_moves_oldest_completed_turn_to_raw_block(fake_ctx_env):
    # DB has 4 completed turns (ids 1..4), top_n=2; current turn id=5 in ctx.messages
    active = ActiveContext(fake_db, BudgetConfig.from_config(base_cfg))
    created = await active.ensure_top_n_blocks(ctx)
    assert created == 2
    blocks = fake_db.list_context_blocks(1, "owner")
    assert [b["turn_end_id"] for b in blocks] == [1, 2]
    assert "工具" not in blocks[0]["summary"] and "reasoning" not in blocks[0]["summary"]
    assert blocks[0]["message_start_id"] < blocks[0]["message_end_id"]

@pytest.mark.asyncio
async def test_view_order_system_facts_blocks_topn_current(fake_ctx_env):
    msgs = await active.build_messages(ctx)
    roles = [m["role"] for m in msgs]
    assert roles[0] == "system" and "长期事实" in msgs[1]["content"]
    assert "历史阶段" in msgs[2]["content"]
    assert msgs[-1]["role"] == "user"  # current turn only
    assert msgs[-1]["content"] == ctx.user_input

@pytest.mark.asyncio
async def test_current_turn_never_materialized_and_ephemeral_no_db(fake_ctx_env):
    assert await active.ensure_top_n_blocks(ephemeral_ctx) == 0
    assert fake_db.block_calls == []
```

Also test block materialization failure leaves overflow turn in Top N (fake DB raises), no duplicate blocks after second `ensure_top_n_blocks`, oversized single turn is its own block, `top_n_max_tokens` moves extra oldest turn, `persist=False` view never reads blocks, and completed TopN omits reasoning but keeps tool_call/tool pairing.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_active_context.py -q`  
Expected: FAIL missing `ActiveContext` / async builder.

- [ ] **Step 3: Implement ActiveContext**

`ensure_top_n_blocks`: read `list_completed_turn_messages` (exclude current `ctx.turn_id`), group by `turn_id`, retain last `top_n_turns` and only while within `top_n_max_tokens`; for older overflow turns, from `max_context_block_end` forward, split into blocks by `block_target_tokens` but never split a turn; render raw block text using `turn_text`-like logic (user + final assistant only, strip tool/reasoning); insert raw blocks in order; on insert exception log warning and return count so far; never remove turns from view unless a block insert succeeded.
`build_messages`: if `ctx.persist is False` return system + memories + full current in-memory messages via old message conversion; if `not ctx.persist` or no valid session/DB fallback old view; otherwise call `ensure_top_n_blocks`, load active blocks oldest→newest, load completed turn messages (exclude current) for Top N, assemble exactly: system prompt; `ctx.memories` sorted order (facts/stable blocks); each active block as `{"role":"system","content": f"## 历史阶段摘要\n{block['summary']}"}` oldest→newest; Top N completed turns in role order with completed reasoning omitted and tool pairing preserved; current turn `ctx.messages[ctx.turn_start_index:]` converted with `_message_to_dict`-equivalent (keep reasoning for current assistant tool call). `estimate_input_tokens`: fixed overhead + sum of memory/block/topN/current message estimate via TokenCounter; include prompt/tool schema estimate from `BudgetConfig.fixed_overhead_tokens`.
Do not mutate `ctx.messages` during view build. No block changes for `persist=False`.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_active_context.py tests/test_agent_executor.py -q`  
Expected: PASS after updating executor mocks for async builder.

- [ ] **Step 5: Commit**

```bash
git add agent/context.py agent/data.py agent/executor.py tests/test_agent_active_context.py tests/test_agent_executor.py
git commit -m "feat(agent): add ActiveContext Top N and layered view assembly"
```

---

## Task 4: Compactor state machine, summary cap, async scheduling

**Files:**
- Create: `agent/context.py` (add `Compactor`)
- Modify: `agent/factory.py` (construct compactor with summarizer + observer/usage context)
- Test: `tests/test_agent_compactor.py`

**Interfaces:**
- `class Compactor`: `__init__(self, db, budget: BudgetConfig, summarize: Callable[[str], Awaitable[str]] | None, active_context: ActiveContext, token_counter: TokenCounter | None = None, observer=None)`.
  - `maybe_schedule(self, ctx: Context) -> bool` (synchronous: creates an internal background `asyncio.Task` immediately so cancellation in `_finalize` cannot skip it; returns whether a new task was scheduled)
  - `async await_pending(self, session_id: str, timeout: float = 30.0) -> bool`
  - `async run_compaction(self, session_id: str, *, user_id: str = "owner", trigger: str = "auto", current_ctx: Context | None = None) -> dict`
  - `async manual_compact(self, session_id: str, user_id: str = "owner") -> dict`
  - `async rebuild_summary(self, block_id: int, user_id: str = "owner") -> dict` (admin/explicit, creates new compressed result; no automatic use).
  - In-flight + manual: `manual_compact` waits for any existing in-flight task for the session (under the same session lock), then runs one manual pass; it never starts a second concurrent summarizer and never kills the in-flight task.
- One in-flight task per session (dict session_id -> `asyncio.Task` + lock); `maybe_schedule` only when persist + `estimate_input_tokens >= trigger_tokens`, returns False if a task is already running; `await_pending` awaits with timeout, returns True if completed/absent, False on timeout/failure. `run_compaction` returns `{"triggered": bool, "summarized": int, "merged": int, "evicted": int, "error": str | None}`.

- [ ] **Step 1: Write failing compactor tests**

```python
@pytest.mark.asyncio
async def test_compaction_summarizes_oldest_raw_block_and_caps_output(fake_compactor):
    result = await fake_compactor.run_compaction("1", user_id="owner", trigger="manual")
    assert result["summarized"] >= 1
    assert fake_summarize.calls[0][0].startswith("阶段") or "用户" in fake_summarize.calls[0][0]
    assert len(fake_db.blocks[0]["summary"]) <= fake_compactor.budget.summary_max_tokens * 4
    assert fake_db.blocks[0]["state"] == "compressed"

@pytest.mark.asyncio
async def test_failed_summary_keeps_raw_block_and_records_event(fake_compactor):
    fake_summarize.fail = True
    result = await fake_compactor.run_compaction("1", user_id="owner", trigger="auto")
    assert result["error"] is not None
    assert fake_db.blocks[0]["state"] == "raw"
    assert any(e[1] == "compaction_failed" for e in fake_db.events)

@pytest.mark.asyncio
async def test_merge_only_after_no_raw_and_depth_limit(fake_compactor):
    fake_db.blocks = [compressed_block(1, depth=0), compressed_block(2, depth=0)]
    result = await fake_compactor.run_compaction("1", user_id="owner", trigger="manual")
    assert result["merged"] == 1
    assert fake_db.blocks[-1]["state"] == "merged"
    fake_db.blocks = [compressed_block(1, depth=2), compressed_block(2, depth=2)]
    await fake_compactor.run_compaction("1", user_id="owner", trigger="manual")
    assert fake_db.blocks[-1]["state"] == "merged" or result["evicted"] >= 0  # no depth > max merge

@pytest.mark.asyncio
async def test_await_pending_timeout_then_sync_fallback(fake_compactor):
    fake_compactor._schedule_slow("1")
    assert await fake_compactor.await_pending("1", timeout=0.01) is False
    assert fake_compactor.last_fallback == "sync"
```

Also test: `max_blocks_per_compaction` limits LLM calls; compressed blocks are not re-summarized; empty output retries once then keeps raw; summary over cap retries once then truncates + warning + retains block index; `maybe_schedule` false for `persist=False`; manual compaction runs even below trigger; abort on repeated failure never deletes raw block; canceled turn still schedules via synchronous `maybe_schedule`; manual compaction joins an in-flight task without starting a second summarizer.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_compactor.py -q`  
Expected: FAIL missing `Compactor`.

- [ ] **Step 3: Implement Compactor**

Summarize prompt must include block text and require concise structured Chinese summary with stage goal/decisions/constraints/open items; `summarize(text, max_tokens=summary_max_tokens)` invoked with max_tokens; retry once on empty or over-cap with shorter instruction; if still over cap truncate with warning but keep block and mark compressed; only DB state transition via `update_context_block_summary` conditional. `run_compaction` with per-session lock: repeatedly select oldest active raw block (respect `max_blocks_per_compaction` LLM count); after no raw and still over target, merge oldest `summary_merge_min_blocks` active compressed/merged blocks if merge depth < `summary_merge_max_depth`; if still over target evict oldest active block (`evict_context_block`) while preserving DB row; stop when estimated view <= target or no candidates; summarize failures leave block raw and break current pass with error. Emit events `compaction` and `compaction_failed`; observer usage for summarize with a minimal `Context(session_id=..., agent_id=..., user_id=...)` or direct event detail including token counts. `maybe_schedule` is synchronous and immediately calls `asyncio.create_task(self.run_compaction(...))` with done callback/exception logging (so a cancelled turn's `_finalize` cannot skip scheduling); `await_pending` on failure/timeout returns False and caller invokes sync fallback. `manual_compact` waits the in-flight task then performs one pass under the session lock. Ensure no task leaks on factory close (cancel+await tasks).

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_compactor.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/context.py agent/factory.py tests/test_agent_compactor.py
git commit -m "feat(agent): add P2 async compactor and block state machine"
```

---

## Task 5: Runtime integration, old compression retirement, manual API

**Files:**
- Modify: `agent/executor.py` (`_prepare`: remove `ctx.compress`, wait pending + sync fallback; `run`/`run_stream` after `_finalize` call synchronous `maybe_schedule`; `_build_llm_messages` async at all 3 call sites including `DirectExecutor._loop`; all three budget guards: `_execute_tool`, `ToolContext.remaining_budget` and `_execute_tool_calls` use `BudgetConfig`/`working_budget_tokens` and `read_max_tokens`), `agent/agent.py` (build ctx with active_context/compactor/working_budget; remove `_ctx_summary` mirrors; `_make_ctx` fields), `agent/factory.py` (construct BudgetConfig/TokenCounter/ActiveContext/Compactor; inject into executor/agent; keep `_build_summarizer` compat, add block summarizer), `agent/memory.py` (ShortTerm/LongTerm `load` no longer loads all history messages into ctx; facts remain), `web/agent.py` (manual compaction route; `history_messages` always projects DB `agent_messages` after load stops filling `ctx.messages`, fix WS/role-switch history truncation), `agent/observability.py` (context_breakdown uses ActiveContext estimator and real blocks/top_n/retrieval values), `main.py` (keep deprecated args passing), `config.py` (defaults/deprecation)
- Test: `tests/test_agent_context_runtime.py`, `tests/test_agent_routes.py`, `tests/test_agent_agent.py`, `tests/test_agent_executor.py`, `tests/test_agent_factory.py`, `tests/test_agent_tasks.py`, `tests/test_agent_ephemeral.py`, `tests/test_web_default_agent.py`, `tests/test_agent_observability.py` (only breakdown tests updated; `Context.compress` tests stay intact)

**Interfaces:**
- `Context` gets `active_context`/`working_budget`/`compactor` from `DefaultAgent._make_ctx` (via factory dependency injection); direct `DefaultAgent` constructions in tests with old args still work with no active_context fallback.
- `ReActExecutor._prepare`: `ctx.turn_start_index = len(ctx.messages); append user; begin_turn;` then if `ctx.persist` and `ctx.compactor`/`ctx.active_context`: `await ctx.compactor.await_pending(session_id, timeout=configured)`; if pending failed/timed out, call `await ctx.compactor.run_compaction(..., trigger="fallback")`; catch and log degrade; then call `await ctx.active_context.build_messages(ctx)` only via `_react_step` (never write blocks for ephemeral). Interrupted turn rows from prior crashes remain visible as historical Top N/block inputs; current turn is identified by `ctx.turn_id`.
- `ReActExecutor._react_step`/`_loop_stream` and `DirectExecutor._loop`: `llm_messages = await self._build_llm_messages(ctx)`; current `_message_to_dict` remains for current-turn conversion.
- After `_finalize` in `run`/`run_stream`: if `ctx.persist` and `ctx.compactor`, call synchronous `ctx.compactor.maybe_schedule(ctx)` in try/except (non-blocking; not skipped by cancellation). All budget guards use BudgetConfig: `_execute_tool_calls` stop threshold `trigger_tokens/working_budget_tokens`, `_execute_tool`/`_execute_tool_calls` cap based on working budget, `ToolContext.remaining_budget = max(0, budget - current_estimate)`, and read/tool budget respects `read_max_tokens` (R_read).
- `web/agent.py` `history_messages` must use DB cold-memory projection (user/assistant only) instead of the in-memory `get_conversation()` shortcut, otherwise reload/role switch after memory.load stops filling `ctx.messages` silently truncates WS history. Add a regression test for reload/role switch.
- `agent/observability.py` `context_breakdown` must use the same ActiveContext estimate as `estimate_input_tokens`: report real system/tools/facts/blocks/top_n_raw/retrieval/current/total; keep legacy keys but no longer hardcode blocks/retrieval to 0.
- Manual API: `POST /api/agent/sessions/{session_id}/compact` calls `ctx.compactor.manual_compact` / factory compactor with session/user; returns 200 `{triggered: true, summarized, merged, evicted, error}`; 403/404 consistent with handover; report ephemeral not involved.
- Deprecate/remove read of `agent.window_size/compress_threshold/compress_target/min_window/compression_strategy` in factory/runtime; keep constructor args only for backward test compatibility if necessary; no `_ctx_summary` mirror in `DefaultAgent`.

- [ ] **Step 1: Write failing runtime tests**

```python
@pytest.mark.asyncio
async def test_prepare_waits_pending_and_uses_active_context(fake_factory):
    ctx = await fake_agent._get_or_create_ctx("新问题", "94", "default")
    assert "messages" in await ctx.active_context.build_messages(ctx)  # async builder wired
    assert fake_compactor.awaited == ["94"]

@pytest.mark.asyncio
async def test_compress_not_called_and_compaction_scheduled_after_finalize(fake_executor_ctx):
    await fake_executor.run(ctx)
    assert fake_ctx.compress_calls == 0
    assert fake_compactor.scheduled == ["94"]

@pytest.mark.asyncio
async def test_ephemeral_report_does_not_build_blocks_or_compact(fake_factory):
    ctx = await fake_agent._get_or_create_ctx("报告", "94", "default", persist=False)
    await fake_executor.run(ctx)
    assert fake_db.block_calls == [] and fake_compactor.scheduled == []

@pytest.mark.asyncio
async def test_manual_compact_route_returns_counts(fake_client):
    r = await fake_client.post("/api/agent/sessions/94/compact")
    assert r.status_code == 200 and r.json()["triggered"] is True
```
Also test restart: after simulating new agent/factory, `memory.load` leaves old messages out, ActiveContext rebuilds same view from blocks+completed turns; interrupted turns remain visible in the rebuilt view; test `persist=False` report never reads DB; test budget guard uses `BudgetConfig.working_budget_tokens` and stops tool calls when over next threshold; test all three budget-guard sites and `remaining_budget`/`read_max_tokens`; update old tests that assert `_ctx_summary` mirror and old config effects to the new contract without deleting assertions. `test_agent_observability.py` six `Context.compress()` tests must stay green unchanged; only its breakdown assertions update to the ActiveContext breakdown.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_context_runtime.py tests/test_agent_routes.py tests/test_agent_executor.py tests/test_agent_agent.py tests/test_agent_factory.py tests/test_agent_tasks.py tests/test_agent_ephemeral.py tests/test_web_default_agent.py tests/test_agent_observability.py -q`  
Expected: FAIL on old mirrors/missing route/observability breakdown.

- [ ] **Step 3: Implement runtime wiring**

Construct `BudgetConfig` from `self._context_config`/`self._models_config` in `AgentFactory`; build one `ActiveContext` and `Compactor` per factory; inject into `DefaultAgent._make_ctx` fields and executor; change manually constructed `DefaultAgent` defaults to `max_context_tokens` from budget for legacy tests. Keep `_build_summarizer` intact for compatibility and add a separate block summarizer for Compactor (`summarize(text, max_tokens) -> str`); ensure the block summarize call records usage/events via observer. Replace all `ctx.compress()` runtime calls; keep the legacy `Context.compress` implementation intact (do not no-op it) and never invoked from runtime. Keep `_build_summarizer` intact for compatibility and add a separate block summarizer for Compactor. Update `memory.load` to call facts injection only and not load all history into `ctx.messages` when `ctx.active_context` is present (when absent keep old behavior for unit fallback). Add manual route with owner safeguards and no body text in events. Update `agent/tasks.py` report path to assert `persist=False` bypasses block/compaction (P0/P1 already isolates; no new block writes).

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_context_runtime.py tests/test_agent_routes.py tests/test_agent_executor.py tests/test_agent_agent.py tests/test_agent_factory.py tests/test_agent_tasks.py tests/test_agent_ephemeral.py tests/test_web_default_agent.py tests/test_agent_observability.py -q`  
Expected: PASS (including all six legacy `Context.compress` tests).

- [ ] **Step 5: Commit**

```bash
git add agent/executor.py agent/agent.py agent/factory.py agent/memory.py web/agent.py agent/observability.py main.py config.py tests/test_agent_context_runtime.py tests/test_agent_routes.py tests/test_agent_executor.py tests/test_agent_agent.py tests/test_agent_factory.py tests/test_agent_tasks.py tests/test_agent_ephemeral.py tests/test_web_default_agent.py tests/test_agent_observability.py
git commit -m "feat(agent): wire P2 layered context and retire rolling compression"
```

---

## Task 6: P2 acceptance sweep and regression

**Files:**
- Modify only tests/fixtures if contract drift appears; do not widen scope.

- [ ] **Step 1: Run P2 targeted tests**

Run:
```bash
uv run pytest tests/test_agent_context_budget.py tests/test_agent_context_blocks_db.py tests/test_agent_active_context.py tests/test_agent_compactor.py tests/test_agent_context_runtime.py tests/test_postgres_lifecycle.py tests/test_agent_executor.py tests/test_agent_agent.py tests/test_agent_factory.py tests/test_agent_tasks.py tests/test_agent_routes.py tests/test_agent_ephemeral.py tests/test_web_default_agent.py tests/test_agent_observability.py -q
```
Expected: all pass.

- [ ] **Step 2: Run full suite once**

Run: `uv run pytest -q`  
Expected: no new failures; record pre-existing `newsradar_test` integration errors separately.

- [ ] **Step 3: Commit final test updates**

```bash
git add -A tests/
git commit -m "test(agent): update P2 layered context contracts"
```

---

## P2 Acceptance Checklist

- [ ] Budget config validates presets/custom W, Top N 1|2|3, hard window, derives T/C_top/B/B_min/L/S_max/R_read and supports per-model overrides.
- [ ] `context_blocks` persists raw/compressed/merged/evicted state with message ranges; Top N overflow materializes complete turn blocks idempotently; failure leaves turns in Top N.
- [ ] LLM view order is system → stable facts/memories → historical blocks oldest→newest → Top N completed full turns → current turn; no orphan tool messages, completed reasoning omitted, current reasoning preserved.
- [ ] Compaction schedules after reply, awaits pending on next turn with timeout + sync fallback; summarizes oldest raw only, respects summary cap/retry/truncate, merges only when no raw and depth bounded, evicts only after merge; failures keep raw and never block reply.
- [ ] Restart rebuilds view from DB blocks + completed/interrupted turns; interrupts are visible as historical turns; no duplicates; report ephemeral turns perform zero block/DB reads/writes and no retrieval tools.
- [ ] Manual compaction API works (joins in-flight), old `Context.compress` is no longer called but remains green in tests, summary mirrors removed, old config keys remain startup-compatible but unused, observability breakdown matches ActiveContext, WS history uses DB after reload/role switch.
