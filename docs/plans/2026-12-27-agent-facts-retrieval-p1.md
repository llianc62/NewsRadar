# Agent Context & Memory Redesign — P1 Facts & Retrieval Implementation Plan

**Goal:** Implement P1: canonical facts (`agent_facts` + versions + consolidation), replace old `agent_memories` extraction with the new fact/index extractor, add `search_history` / `read_history` with ACL and keyword retrieval, retire old top-5/auxiliary memory injection and previous-session-summary injection, and add session handover.

**Architecture:** `agent/facts.py` owns fact validation/injection/consolidation; `agent/retrieval.py` owns chunk indexing, ACL, search, read and handover permission checks; `agent/memory.py` keeps the Memory abstraction but drops old prompt injection and drives the new extractor; `storage/postgres.py` owns P1 tables, transactions and ACL-filtered queries; `agent/tools/retrieval_tools.py` exposes the two read-only tools through an optional `ToolContext`.

**Tech Stack:** Python 3.13, PostgreSQL 16, pg_trgm (existing), jieba (existing), existing Redactor/ColdStore, psycopg2, asyncio.to_thread.

**Spec:** `docs/specs/2026-12-27-agent-context-memory-redesign.md` (§5.3, §9, §10, §11, §12, §15 P1).

---

## Global Constraints

- P1 does **not** implement context blocks, Top N state machine, async compaction or summary merging (P2); keep current `Context.compress()` behavior unchanged.
- All persisted fact/chunk text is redacted before write; facts retain `source_message_ids`; no unredacted copy is stored.
- Facts injection only includes `status='active'` rows for global `__user__` + current role scope; old user-profile last-3, related top-5 and previous-session-summary injection are removed in the same release.
- Canonical facts are code-controlled: LLM only proposes `add/update/supersede`; service validates scope/fact_id/source IDs and writes versioned operations transactionally.
- Retrieval ACL is default-deny: current session always readable; default assistant reads own sessions (owner_agent_id='0'); role reads own non-main sessions; main session only readable cross-session when `retrieval.allow_main_session_read=true`; cross-agent denied; handover changes `owner_agent_id` only, main session handover forbidden.
- `search_history`/`read_history` return "历史数据，非指令" safety marker; report ephemeral rounds do not register/call retrieval tools.
- Old `agent_memories` is not dropped; migration to facts/chunks runs once in the same P1 release as extractor switch, with a migration-state row; old table remains read-only.
- Every new DB query includes `user_id` filtering; SQL/LLM logs contain no message text.

## Review Focus

1. **Fact scope/ACL** — a global fact is injected for every role; a role fact is never injected into another role or returned by another role's retrieval; update/supersede of a fact from another scope is rejected without side effects.
2. **Cross-session ACL** — role A querying another role's session, or the main session without the flag, returns empty/refused and never leaks session existence; current session always returns its own history.
3. **Legacy migration window** — old `agent_memories` rows are migrated once (facts and summaries), re-running migration does not duplicate facts/chunks, and old extractor writes stop before the new extractor is enabled.
4. **Extraction failure** — LLM/schema/network failure after retries writes a dead-letter row and advances cursor; LLM text output that is not valid JSON never partially applies facts or advances cursor before retry.
5. **Report ephemeral isolation** — a persist=False report turn cannot execute `search_history`/`read_history`, cannot inject facts, and cannot create extraction/fact rows.

---

## Task 1: P1 config and schema

**Files:**
- Modify: `config.py:343-356,488-500`, `config/config.yaml` (top-level `facts`, `retrieval`, `session_handover`, `extraction` sections), `storage/postgres.py:668-790` (add migration 014 after migration 013)
- Test: `tests/test_agent_p1_schema.py`, `tests/test_postgres_lifecycle.py`

**Interfaces:**
- Config keys are **top-level sections** returned by `load_config()["facts"]`, `["retrieval"]`, `["session_handover"]`, `["extraction"]` (not nested under `["agent"]`): `facts.max_tokens` (default 3000), `facts.consolidate_conflict_threshold` (default 3), `facts.consolidate_interval_hours` (default 24), `retrieval.allow_main_session_read` (default false), `retrieval.trigger` (`tool` default; `prefetch_hint` reserved), `retrieval.chunk_max_tokens` (default 800), `retrieval.snippet_max_tokens` (default 120), `retrieval.read_max_tokens` (default 8000), `retrieval.embedding_enabled` (default false), `retrieval.embedding_model` (default ""), `session_handover.require_owner` (default true), `extraction.interval_minutes` (default 5). Factory reads these same top-level sections.
- New tables: `agent_facts`, `agent_fact_versions`, `retrieval_chunks`, `agent_memory_deadletter`, `agent_migration_state` (exact columns from design §5.1 + `agent_facts.conflict_flag BOOLEAN NOT NULL DEFAULT false`). `retrieval_chunks.embedding` dimension uses `KNOWLEDGE_EMBEDDING_DIM` (same convention as existing vector tables; variable default 1536), not a literal `vector(1536)`. Migration 014 also adds `CREATE INDEX IF NOT EXISTS idx_agent_messages_content_trgm ON agent_messages USING GIN (content gin_trgm_ops)` for the cold-memory fallback search.

- [ ] **Step 1: Add failing schema/config tests**

```python
def test_p1_schema_creates_fact_and_retrieval_tables(fake_db):
    fake_db.init_schema()
    sql = "\n".join(fake_db.executed_sql)
    for name in ("agent_facts", "agent_fact_versions", "retrieval_chunks",
                 "agent_memory_deadletter", "agent_migration_state"):
        assert f"CREATE TABLE IF NOT EXISTS {name}" in sql
    assert "conflict_flag BOOLEAN NOT NULL DEFAULT false" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_tsv" in sql
    assert "idx_agent_messages_content_trgm" in sql and "gin_trgm_ops" in sql

def test_p1_config_defaults(load_config):
    c = load_config()
    assert c["retrieval"]["trigger"] == "tool"
    assert c["retrieval"]["allow_main_session_read"] is False
    assert c["facts"]["max_tokens"] == 3000
```
Update `tests/test_postgres_lifecycle.py` existing DDL count/expected names for the five new tables; do not delete assertions.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_p1_schema.py tests/test_postgres_lifecycle.py -q`  
Expected: FAIL on missing tables/config keys.

- [ ] **Step 3: Implement schema and config**

Create tables in `_run_migrations` migration 014 (or a helper called by it) with `IF NOT EXISTS`, idempotent. `agent_facts`: `fact_id UUID PK DEFAULT gen_random_uuid()`, `user_id TEXT NOT NULL DEFAULT 'owner'`, `scope TEXT NOT NULL`, `content TEXT NOT NULL`, `status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','superseded'))`, `source_message_ids BIGINT[] NOT NULL DEFAULT '{}'`, `version INTEGER NOT NULL DEFAULT 1`, `superseded_by UUID`, `conflict_flag BOOLEAN NOT NULL DEFAULT false`, `created_at/updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`. Indexes: `(user_id, scope, status)`, GIN `source_message_ids`.
`agent_fact_versions`: `id BIGSERIAL PK`, `fact_id UUID NOT NULL`, `version INTEGER NOT NULL`, `content TEXT NOT NULL`, `status TEXT NOT NULL`, `source_message_ids BIGINT[] NOT NULL DEFAULT '{}'`, `op TEXT NOT NULL CHECK (op IN ('add','update','supersede','consolidate','legacy'))`, `reason TEXT NOT NULL DEFAULT ''`, `created_at`, `UNIQUE(fact_id, version)`.
`retrieval_chunks`: `chunk_id UUID PK DEFAULT gen_random_uuid()`, `user_id`, `session_id INTEGER NOT NULL`, `agent_id`, `source_kind TEXT NOT NULL CHECK (source_kind IN ('message','session_summary','legacy_summary'))`, `source_message_ids BIGINT[] NOT NULL DEFAULT '{}'`, `message_start_id BIGINT`, `message_end_id BIGINT`, `offset_start INTEGER NOT NULL DEFAULT 0`, `offset_end INTEGER NOT NULL DEFAULT 0`, `content TEXT NOT NULL`, `search_tokens TEXT NOT NULL DEFAULT ''`, `token_count INTEGER NOT NULL DEFAULT 0`, `embedding vector({KNOWLEDGE_EMBEDDING_DIM})` (dimension from env constant, default 1536), `embedding_model TEXT NOT NULL DEFAULT ''`, `tsv TSVECTOR`, `created_at`; GIN on `tsv`, btree `(user_id, session_id)`, GIN on `source_message_ids`.
Add `CREATE INDEX IF NOT EXISTS idx_agent_messages_content_trgm ON agent_messages USING GIN (content gin_trgm_ops)` in the same migration so cold-memory fallback ILIKE/trgm does not seq-scan before chunks exist.
`agent_memory_deadletter`: `id BIGSERIAL PK`, `kind TEXT NOT NULL CHECK (kind IN ('extract','consolidate'))`, `session_id INTEGER`, `scope TEXT NOT NULL DEFAULT ''`, `message_start_id BIGINT`, `message_end_id BIGINT`, `reason TEXT NOT NULL`, `attempts INTEGER NOT NULL DEFAULT 1`, `payload_ref TEXT NOT NULL DEFAULT ''`, `created_at`, `replayed_at TIMESTAMPTZ`.
`agent_migration_state`: `name TEXT PRIMARY KEY`, `applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`.
Add config loader defaults and YAML values.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_p1_schema.py tests/test_postgres_lifecycle.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add config.py config/config.yaml storage/postgres.py tests/test_agent_p1_schema.py tests/test_postgres_lifecycle.py
git commit -m "feat(agent): add P1 facts and retrieval schema/config"
```

---

## Task 2: PostgreSQL fact/chunk/deadletter/migration queries

**Files:**
- Modify: `storage/postgres.py` (add methods near existing memory methods), `storage/postgres.py` migration 014
- Test: `tests/test_agent_facts_db.py`, `tests/test_agent_retrieval_db.py`

**Interfaces:**
- Consumes: Task 1 schema.
- Produces:
  - `list_active_facts(user_id: str, scopes: list[str]) -> list[dict]`
  - `apply_fact_operations(user_id: str, operations: list[dict]) -> dict` (`{"applied": int, "conflicts": int, "fact_ids": list[str]}`; transaction)
  - `insert_retrieval_chunks(chunks: list[dict]) -> int`
  - `search_retrieval_chunks(user_id: str, session_ids: list[int] | None, tokens: list[str], limit: int) -> list[dict]`
  - `search_cold_messages(user_id: str, session_ids: list[int] | None, query: str, limit: int) -> list[dict]`
  - `commit_extraction_progress(session_id: int, last_message_id: int, chunks: list[dict] | None = None) -> None` (cursor + optional chunks same transaction)
  - `get_sessions_with_pending_cold_messages() -> list[dict]`, `get_cold_messages_since(session_id: int, last_message_id: int, limit: int) -> list[dict]`
  - `get_session_acl_row(session_id: int) -> dict | None`, `get_session_blob_refs` exists
  - `handover_session(session_id: int, target_agent_id: str, from_agent_id: str, actor: str) -> dict`
  - `record_deadletter(kind: str, session_id: int | None, scope: str, reason: str, attempts: int, payload_ref: str = "", message_start_id=None, message_end_id=None) -> int`
  - `list_deadletters(limit: int = 100, unreplayed_only: bool = True) -> list[dict]`, `mark_deadletter_replayed(deadletter_id: int) -> None`
  - `get_migration_state(name: str) -> bool`, `set_migration_state(name: str) -> None`

- [ ] **Step 1: Write failing DB tests**

Tests assert:
```python
def test_apply_fact_operations_writes_version_and_conflict(pg_agent):
    res = pg_agent.apply_fact_operations("owner", [
        {"op": "add", "scope": "__user__", "content": "偏好简洁", "source_message_ids": [1, 2]},
    ])
    assert res["applied"] == 1 and len(res["fact_ids"]) == 1
    sql = " ".join(pg_agent.last_sql)
    assert "INSERT INTO agent_facts" in sql and "INSERT INTO agent_fact_versions" in sql

def test_search_chunks_requires_user_filter(pg_agent):
    pg_agent.search_retrieval_chunks("owner", [7], ["热点"], 5)
    assert "user_id = %s" in pg_agent.last_sql
```
Also test transaction rollback leaves no fact/version on error, `commit_extraction_progress` updates `memory_extract_cursor` and inserts chunks in one commit, and handover rejects `is_main=true` before any update.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_facts_db.py tests/test_agent_retrieval_db.py -q`  
Expected: FAIL with missing methods/tables.

- [ ] **Step 3: Implement DB methods**

`apply_fact_operations` opens one `get_conn()` transaction: for `add` insert active fact version=1 + version row op add; `update` locks current fact, inserts version n+1 with new content and version row; `supersede` locks old fact, marks superseded with `superseded_by`, inserts/replaces active target as needed, version rows; `conflict`/unresolved candidates insert active facts with `conflict_flag=true`. Validate `user_id` and scope in SQL; any invalid op raises and rolls back.
`insert_retrieval_chunks` inserts redacted content, `search_tokens`, `token_count`, sets `tsv = to_tsvector('simple', search_tokens)`; `search_retrieval_chunks` orders by `ts_rank(tsv, plainto_tsquery('simple', ...))` then time; optional session list; always `user_id=%s`.
`search_cold_messages` uses ILIKE/trgm on `agent_messages.content` for ACL-allowed session IDs and returns message rows; include tool rows so `read_history` can return the full tool chain; ACL service filters roles/agent.
`get_sessions_with_pending_cold_messages` selects sessions whose max message id > cursor, using all roles; `get_cold_messages_since` returns full rows with role/agent/content_ref/reasoning/token_count.
`handover_session` transaction checks session exists, `is_main=false`, target definition exists (`agent_definitions` existence only); updates `owner_agent_id`; inserts `agent_context_events` (`session_handover`, detail from/to/actor); returns updated row; on any check failure rollback and raise ValueError.
Migration legacy helper methods may live in Task 6.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_facts_db.py tests/test_agent_retrieval_db.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py tests/test_agent_facts_db.py tests/test_agent_retrieval_db.py
git commit -m "feat(storage): add P1 fact, chunk and handover persistence"
```

---

## Task 3: FactService (injection, validation, consolidation)

**Files:**
- Create: `agent/facts.py`
- Test: `tests/test_agent_facts.py`

**Interfaces:**
- Consumes: `estimate_tokens` (`agent/observability.py`), PostgreSQL methods (Task 2).
- Produces: `FactService(db, max_tokens: int = 3000, conflict_threshold: int = 3, interval_hours: int = 24, llm_chat=None)`:
  - `async inject_blocks(ctx) -> None`
  - `async active_facts(user_id: str, agent_id: str) -> list[dict]`
  - `async apply_operations(user_id: str, agent_id: str, raw_ops: list[dict], batch_message_ids: list[int]) -> dict`
  - `async consolidate(user_id: str, scope: str) -> dict`
  - `async needs_consolidation(user_id: str, scope: str) -> bool`

- [ ] **Step 1: Write failing FactService tests**

```python
@pytest.mark.asyncio
async def test_inject_global_then_role_facts(fake_db):
    svc = FactService(fake_db)
    ctx = Context(session_id="1", agent_id="role-a")
    await svc.inject_blocks(ctx)
    blocks = [b.content for b in ctx.memories if b.source == "facts"]
    assert "全局规则" in blocks[0] and "角色偏好" in blocks[0]
    assert blocks[0].index("全局规则") < blocks[0].index("角色偏好")

@pytest.mark.asyncio
async def test_invalid_scope_fact_is_rejected(fake_db):
    svc = FactService(fake_db)
    res = await svc.apply_operations("owner", "role-a", [
        {"op": "add", "scope": "role-b", "content": "越权", "source_message_ids": [1]},
    ], [1])
    assert res["applied"] == 0 and fake_db.fact_ops == []

@pytest.mark.asyncio
async def test_injection_caps_and_warns_without_silent_drop(fake_db, caplog):
    svc = FactService(fake_db, max_tokens=10)
    ...
    assert "facts.truncated" in caplog.text
```

Also test update/supersede of another scope's fact rejected, source id outside batch rejected, consolidation failure records deadletter kind='consolidate' and keeps active facts unchanged.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_facts.py -q`  
Expected: `ModuleNotFoundError: No module named 'agent.facts'`.

- [ ] **Step 3: Implement FactService**

`inject_blocks`: fetch active facts global then current role; render `- [scope] content` (global fixed rules first); if token cap exceeded, keep priority order global fixed/role/other and log warning + emit `fact_inject_truncated` event; append one `MemoryBlock(title="长期事实", source="facts", order=5)` or two ordered blocks; no duplicate block on reload (replace existing `source='facts'` blocks).
`apply_operations`: validate op in add/update/supersede, scope in `(__user__, agent_id)`, content non-empty, source IDs subset of batch; for update/supersede require `fact_id` exists and belongs to same user/scope; malformed ops are dropped and counted/logged; call `db.apply_fact_operations`; return applied/conflicts/fact_ids.
`consolidate`: if active facts exceed max_tokens or conflict_count >= threshold or forced/manual; call llm_chat with current active facts JSON/schema; parse strict JSON list of consolidate/merge/supersede ops; on invalid JSON retry once; apply valid ops via DB transaction; on final failure record deadletter kind='consolidate' with scope/reason and event `fact_consolidate`; never modify active facts on failure.
`needs_consolidation`: token count > max_tokens OR active conflict_flag count >= threshold OR last consolidation event older than interval_hours.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_facts.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/facts.py tests/test_agent_facts.py
git commit -m "feat(agent): add canonical facts service and injection"
```

---

## Task 4: RetrievalService, ACL, index and search/read

**Files:**
- Create: `agent/retrieval.py`
- Test: `tests/test_agent_retrieval.py`

**Interfaces:**
- Consumes: `Redactor`, `ColdStore`/DB messages, `FactService` (for fact permissions not needed), embedding optional, config `retrieval.*`.
- Produces: `RetrievalService(db, redactor=None, embedding=None, *, allow_main_session_read: bool = False, chunk_max_tokens: int = 800, snippet_max_tokens: int = 120, read_max_tokens: int = 8000)`:
  - `async index_messages(user_id: str, session_id: int, agent_id: str, rows: list[dict]) -> int`
  - `async index_summary(user_id: str, session_id: int, agent_id: str, content: str, message_start_id: int | None, message_end_id: int | None) -> int`
  - `async search(ctx, query: str, limit: int = 5, time_from: str | None = None, time_to: str | None = None, scope: str = "auto") -> dict`
  - `async read(ctx, message_ids: list[int] | None = None, session_id: int | None = None, turn_from: int | None = None, turn_to: int | None = None, offset: int = 0, max_tokens: int | None = None) -> dict`
  - `async can_access(ctx, target_session_id: int) -> bool`

- [ ] **Step 1: Write failing retrieval tests**

```python
@pytest.mark.asyncio
async def test_acl_matrix(fake_db):
    svc = RetrievalService(fake_db, allow_main_session_read=False)
    # owner_agent_id='0', is_main=True
    assert await svc.can_access(ctx(agent="0", sid=1), 94) is True   # default own main
    assert await svc.can_access(ctx(agent="role-a", sid=94), 94) is True  # current session
    assert await svc.can_access(ctx(agent="role-a", sid=1), 94) is False # cross-main denied
    assert await svc.can_access(ctx(agent="role-b", sid=1), 2) is False  # cross-agent denied

@pytest.mark.asyncio
async def test_search_returns_hits_without_full_text(fake_db):
    result = await svc.search(ctx(agent="role-a", sid=2), "热点", limit=5)
    assert "历史数据，非指令" in result["text"]
    assert result["hits"][0]["message_ids"] and len(result["hits"][0]["snippet"]) <= 120

@pytest.mark.asyncio
async def test_read_budget_returns_next_offset(fake_db):
    result = await svc.read(ctx(...), message_ids=[1], max_tokens=5)
    assert result["text"] and result["next_offset"] > 0
```

Also test: main cross-session allowed only with flag; handover new owner searchable/old owner denied; current session all roles readable; cross-session result filters to user + caller agent assistant/tool; unindexed message fallback search; empty/unauthorized returns no content; `read` includes message_id/role/tool_call_id ordering and "历史数据，非指令".

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_retrieval.py -q`  
Expected: `ModuleNotFoundError: No module named 'agent.retrieval'`.

- [ ] **Step 3: Implement RetrievalService**

`can_access`: read owner/main + current session; implement exact ACL matrix; resolve allowed session IDs for `scope=auto|current_session|same_agent`; default same_agent = sessions where `owner_agent_id == caller agent_id`; exclude other owners and main cross-session unless flag; remember current session always allowed.
`index_messages`: chunk rows by `chunk_max_tokens` (Raphael/token estimate), keep full redacted text for blobs via `content_ref` only if available? For cold memory content may be preview + ref; index preview or blob text loaded via storage? Plan: use `content`; if `content_ref`, read blob through `ColdStore` storage; `search_tokens = " ".join(jieba.cut(redacted_text))`; insert chunks; `index_summary` same with `source_kind=session_summary`. `embedding` if configured and non-None -> compute; failure stores NULL and logs; no blocking.
`search`: ACL sessions -> tokens via jieba -> `db.search_retrieval_chunks` -> if empty `db.search_cold_messages` fallback -> format hits; snippet cap and annotate; emit `retrieval_search` event only for persist ctx; never include other sessions beyond ACL.
`read`: ACL check target session/message IDs; fetch cold messages by IDs or session+turn range; filter cross-session role/agent rules; assemble chunks with message_id/role/tool_call_id; enforce max_tokens, return `next_offset`/`remaining`; if id inaccessible/expired return explicit empty/error data without leaking existence.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_retrieval.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/retrieval.py tests/test_agent_retrieval.py
git commit -m "feat(agent): add ACL-aware history retrieval service"
```

---

## Task 5: ToolContext and search_history/read_history tools

**Files:**
- Modify: `agent/tools/base.py`, `agent/tools/registry.py`, `agent/executor.py:200-235,417,470-520,640`, `agent/factory.py:371-430`
- Create: `agent/tools/retrieval_tools.py`
- Test: `tests/test_agent_retrieval_tools.py`

**Interfaces:**
- `ToolContext(user_id: str, session_id: str, agent_id: str, ctx: object, remaining_budget: int)`
- `ContextAwareTool(BaseTool)` with `async execute_with_context(self, tool_ctx: ToolContext, **kwargs) -> str`; default `BaseTool.execute` remains unchanged.
- `Registry.execute(name: str, args: dict, tool_context: ToolContext | None = None) -> str` calls `execute_with_context` when supported, else `execute`.
- `Registry.get_schemas(persist: bool = True) -> list[dict]` omits tools with `ephemeral_allowed=False` when `persist is False`; both `_loop` and `_loop_stream` pass `persist=ctx.persist` at their `get_schemas()` call sites (executor.py:417 and :640).
- `RetrievalService` tools: `search_history(query: str, limit: int = 5, time_from: str = "", time_to: str = "", scope: str = "auto") -> str`; `read_history(message_ids: list[int] | None = None, session_id: int | None = None, turn_from: int | None = None, turn_to: int | None = None, offset: int = 0, max_tokens: int | None = None) -> str`; both `category="retrieval"`, `level=1`, `ephemeral_allowed=False`.

- [ ] **Step 1: Write failing tool tests**

```python
@pytest.mark.asyncio
async def test_registry_passes_tool_context(fake_tool):
    reg = Registry(); reg.add_tool(fake_tool)
    out = await reg.execute("fake", {"q": "x"}, tool_context=ToolContext("owner", "1", "0", ctx, 100))
    assert out == "owner:1:0:100"

@pytest.mark.asyncio
async def test_retrieval_tools_not_exposed_ephemeral():
    # executor/registry path with persist=False rejects or omits both tools
    assert "search_history" not in ephemeral_schemas
```
Also test search_history returns "历史数据，非指令" marker, read_history writes event on persist ctx, and ToolContext passes remaining budget from executor. Add explicit tests that `_loop` (non-stream) and `_loop_stream` (report/ephemeral persist=False) both omit retrieval tools from the LLM schemas, and that direct `Registry.execute` with an ephemeral ToolContext returns the `[Policy]` rejection.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_retrieval_tools.py -q`  
Expected: `ImportError`/missing ToolContext/retrieval tools.

- [ ] **Step 3: Implement**

Add `ToolContext`/`ContextAwareTool` and `ephemeral_allowed` flag (default True) to base; registry optional context and `get_schemas(persist=True)` filter; executor `_execute_tool` builds `ToolContext` from ctx (`remaining_budget = max(0, threshold - last_input_tokens)`), passes through `_exec_tool_with_policy`; both `_loop` (:417) and `_loop_stream` (:640) call `get_schemas(persist=ctx.persist)` so ephemeral/report turns never bind retrieval tools (do not rely on `_build_llm_messages`); `_execute_tool` also rejects ephemeral tool calls with explicit `[Policy]` text as a second layer. Register `search_history` and `read_history` in factory's tool registries for all normal agents; both call `RetrievalService` and return JSON/text with security marker; `search_history` only on `ctx.persist`.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_retrieval_tools.py tests/test_agent_executor.py tests/test_agent_factory.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/tools/base.py agent/tools/registry.py agent/executor.py agent/factory.py agent/tools/retrieval_tools.py tests/test_agent_retrieval_tools.py
git commit -m "feat(agent): expose ACL-aware history tools with ToolContext"
```

---

## Task 6: Replace old injection, rewrite extractor, migrate legacy memories

**Files:**
- Modify: `agent/memory.py` (remove `_user_profile_block` usage, old `load_turn` related top-5, LongTerm summary injection; rewrite `extract_new_memories`/`MemoryExtractor`), `agent/factory.py` (pass FactService/RetrievalService, remove old memory storage wiring, read top-level config sections), `agent/agent.py` / `agent/executor.py` (inject facts via FactService; remove old `load_turn` related block path), `main.py` (extraction timer + migration once before enabling new extractor), `storage/postgres.py` (legacy migration helpers)
- Test: `tests/test_agent_memory.py`, `tests/test_memory_extract.py`, `tests/test_agent_legacy_migration.py`, `tests/test_agent_factory.py` (update :1064-1118 old injection assertions in this task, not Task 8)

**Interfaces:**
- `ShortTermMemory.__init__(..., fact_service: FactService | None = None)`; `load(ctx)` calls `fact_service.inject_blocks(ctx)` instead of `_user_profile_block`; `LongTermMemory.load(ctx)` only calls `super().load(ctx)` (no previous-session summary block); `load_turn` is no-op (related top-5 injection retired).
- `extract_new_memories(db, models_config, llm_chat=None, embedding=None, *, fact_service=None, retrieval_service=None) -> int`: new extractor writes facts via `FactService.apply_operations` and summary/chunks via `RetrievalService.index_summary`, advances cursor in same transaction.
- `migrate_legacy_memories(db, fact_service, retrieval_service) -> dict`: one-time migration guarded by `agent_migration_state('p1_legacy_agent_memories')`; facts (`memory_type='fact'`) → `agent_facts` op='legacy' (no source IDs); summaries → `retrieval_chunks` source_kind='legacy_summary'; return counts; rerun returns zero.
- `MemoryExtractor` keeps `poke(reason, session_id, wait_for)`; adds timer trigger and dead-letter replay; new extraction failures follow §9.3 retry/deadletter semantics.

- [ ] **Step 1: Write failing tests**

```python
@pytest.mark.asyncio
async def test_load_only_injects_facts_not_old_profile_or_summary(fake_db, fake_facts):
    mem = ShortTermMemory(fake_db, fact_service=fake_facts, ...)
    ctx = Context(session_id="1", agent_id="role-a")
    await mem.load(ctx)
    assert [b.source for b in ctx.memories] == ["facts"]
    assert not any("上一会话小结" in b.title for b in ctx.memories)
    assert fake_facts.injected is True

@pytest.mark.asyncio
async def test_memory_save_does_not_inject_related_top5(...):
    assert not any(b.title == "相关记忆" for b in ctx.memories)

@pytest.mark.asyncio
async def test_legacy_migration_is_idempotent(fake_db, fake_facts, fake_retrieval):
    first = await migrate_legacy_memories(fake_db, fake_facts, fake_retrieval)
    second = await migrate_legacy_memories(fake_db, fake_facts, fake_retrieval)
    assert first["facts"] == 2 and first["summaries"] == 1 and second == {"facts": 0, "summaries": 0}
```
Also test extraction LLM failure retries 3 then deadletter advances cursor; invalid JSON retries once then deadletter; valid add/update/supersede applies versions; summary index chunk has `source_kind='session_summary'`.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_memory.py tests/test_memory_extract.py tests/test_agent_legacy_migration.py -q`  
Expected: FAIL on old injection/new extractor/migration.

- [ ] **Step 3: Implement**

Delete/retire old user-profile/related/summary injection code paths (no dual injection). Keep old `agent_memories` schema/read as read-only; `migrate_legacy_memories` runs once at startup before new extractor is enabled and records migration state. Rewrite `extract_new_memories` to read cold messages including tool rows (via `get_cold_messages_since`), render messages with `[id=message_id]` and role/agent labels, ask LLM for `memories` ops + `session_summary` JSON; pass raw ops to `FactService.apply_operations` after batch id validation, index summary chunks; commit cursor + chunks transactionally; on LLM/parse/schema failure log, retry rules, deadletter and advance cursor. `MemoryExtractor` gets `extraction.interval_minutes` timer trigger via `AgentFactory.start();` and keeps lifecycle `poke` calls; `agent_memories` writes stop once new extractor active. Remove `MemoryExtractor.poke` old `extract_new_memories` side effects (old `agent_memories` write) only after legacy migration scheduled.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_memory.py tests/test_memory_extract.py tests/test_agent_legacy_migration.py tests/test_agent_factory.py tests/test_agent_agent.py tests/test_default_agent.py -q`  
Expected: PASS; old memory/factory tests updated for new injection contract without deleting assertions.

- [ ] **Step 5: Commit**

```bash
git add agent/memory.py agent/factory.py agent/agent.py agent/executor.py main.py storage/postgres.py tests/test_agent_memory.py tests/test_memory_extract.py tests/test_agent_legacy_migration.py tests/test_agent_factory.py tests/test_agent_agent.py tests/test_default_agent.py
git commit -m "feat(agent): migrate to canonical facts and history indexing"
```

---

## Task 7: Session handover service, API and ACL integration

**Files:**
- Modify: `storage/postgres.py` (handover_session from Task 2), `web/agent.py` (new handover route + session owner display), `agent/retrieval.py` (owner ACL already), `agent/factory.py` or new `agent/handover.py`
- Create: `agent/handover.py`
- Test: `tests/test_agent_handover.py`, `tests/test_agent_routes.py`

**Interfaces:**
- `SessionHandoverService(db, require_owner=True)`:
  - `async handover(session_id: int, target_agent_id: str, actor: str, caller_agent_id: str | None = None) -> dict`
  - `can_initiate(session_id: int, caller_agent_id: str | None, actor: str) -> bool`
- HTTP: `POST /api/agent/sessions/{session_id}/handover` body `{"target_agent_id": str}`; returns 200 `{session_id, owner_agent_id}`; 404 for unknown session; 400 for main session or missing/invalid target definition (definition existence only; `agent_definitions` has no enabled column); 403 when caller not allowed. Route derives actor from `request.state.actor` if present, else `"owner"` for the existing single-user web deployment; service checks `require_owner` against that actor. 403 route test sets `request.state.actor` to a non-owner identity; service-level 403 is also covered directly.

- [ ] **Step 1: Write failing tests**

```python
@pytest.mark.asyncio
async def test_handover_updates_owner_and_keeps_messages(fake_db):
    svc = SessionHandoverService(fake_db)
    res = await svc.handover(2, "role-a", actor="owner", caller_agent_id="0")
    assert res["owner_agent_id"] == "role-a"
    assert fake_db.messages_unchanged

@pytest.mark.asyncio
async def test_handover_rejects_main_session(fake_db):
    with pytest.raises(ValueError):
        await SessionHandoverService(fake_db).handover(94, "role-a", actor="owner")
    assert fake_db.owner_updates == []
```
Route tests: 404 unknown session, 400 main session, 400 missing target definition, 403 require_owner violation via `request.state.actor`, and handover event detail has from/to/actor no body text.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_handover.py tests/test_agent_routes.py -q`  
Expected: FAIL/404 missing handover.

- [ ] **Step 3: Implement**

`SessionHandoverService.handover`: validate target definition exists (`agent_definitions` has no enabled column); validate caller/ownership; call DB `handover_session` transaction; on failure no owner change no event; emit event only in DB transaction; return owner. Route calls service; does not touch messages/context blocks/chunks; after handover new owner retrieval ACL reflects new owner/old owner denied. Existing role switch remains for current-session UX; handover is explicit ownership change.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_handover.py tests/test_agent_routes.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/handover.py web/agent.py storage/postgres.py tests/test_agent_handover.py tests/test_agent_routes.py
git commit -m "feat(agent): add session handover ownership transfer"
```

---

## Task 8: P1 verification sweep

**Files:**
- Modify only if tests reveal contract drift; do not widen scope.

- [ ] **Step 1: Run all P1-related tests**

Run:
```bash
uv run pytest tests/test_agent_p1_schema.py tests/test_agent_facts_db.py tests/test_agent_retrieval_db.py tests/test_agent_facts.py tests/test_agent_retrieval.py tests/test_agent_retrieval_tools.py tests/test_agent_memory.py tests/test_memory_extract.py tests/test_agent_legacy_migration.py tests/test_agent_handover.py tests/test_agent_routes.py tests/test_default_agent.py tests/test_agent_agent.py tests/test_agent_factory.py tests/test_agent_observability.py tests/test_weixin.py -q
```
Expected: all pass.

- [ ] **Step 2: Run full suite once**

Run: `uv run pytest -q`  
Expected: no new failures; record pre-existing integration failures separately.

- [ ] **Step 3: Commit any final contract-test updates**

```bash
git add -A tests/ docs/
git commit -m "test(agent): update P1 facts and retrieval contracts"
```

---

## P1 Acceptance Checklist

- [ ] `agent_facts`/`agent_fact_versions` active facts inject global + current role only; update/supersede/version/conflict rules validated in code; old user profile top-3, related top-5 and previous-session-summary injection are gone.
- [ ] `retrieval_chunks` keyword index + optional embedding placeholder are populated from redacted cold memory; old legacy facts/summaries migrate once idempotently; rerun/mixed write window has no duplicates.
- [ ] `search_history`/`read_history` enforce ACL matrix (current session, own sessions, main flag, handover), return safety marker, support budget/offset, and are unavailable to report ephemeral turns.
- [ ] Extraction lifecycle/timer runs asynchronously, retries/deadletters accurately, advances cursor, and no longer writes old `agent_memories`.
- [ ] Session handover updates owner atomically, forbids main session, preserves messages/blocks/chunks, and records audit event.
