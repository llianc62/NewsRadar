# Agent Context & Memory Redesign — P0 Data Base Implementation Plan

**Goal:** Build the P0 cold-memory data base: stable message/turn IDs, full redacted persistence for `user / assistant / tool_call / tool_result / reasoning`, cold-write outbox recovery, TTL/delete/isolation, report-round ephemeral isolation, and the legacy read-path filters needed to keep current UI/compression behavior unchanged.

**Architecture:** `agent/redaction.py` owns deterministic redaction; `agent/cold_store.py` owns turn/message persistence, blob offload, retries/outbox, replay, TTL and session delete; `storage/postgres.py` owns schema migrations and transaction-level DB methods. Existing `ShortTermMemory` remains the context loader but delegates writes to `ColdStore`; `DefaultAgent` creates a separate ephemeral `Context` for `persist=False`, so report rounds never touch the resident context.

**Tech Stack:** Python 3.13, LangChain message objects, psycopg2/PostgreSQL 16, existing `storage/files.py` (LocalStorage/S3Storage).

**Spec:** `docs/specs/2026-12-27-agent-context-memory-redesign.md` (§5, §6.1–§6.3, §7.5, §8, §11, §12, §15 P0).

---

## Global Constraints

- P0 does **not** migrate or drop `agent_memories`; old `MemoryExtractor` keeps writing `agent_memories` until P1. Do not add `context_blocks`, `agent_facts`, `retrieval_chunks`, or retrieval tools in P0.
- P0 keeps the existing `Context.compress()` / rolling-summary behavior; do not change `agent/data.py::Context.compress()` semantics, `agent/factory.py::_build_summarizer()` prompt, or the old LLM view assembly.
- All persisted content is redacted **before** any DB/blob/outbox/log write: `user`, `assistant`, `tool_calls` args, `tool_result` full text, `reasoning`, previews, old `agent_memories` writes generated in P0, and outbox JSON. No unredacted copy is stored. Placeholders: `[REDACTED:PHONE]`, `[REDACTED:ID]`, `[REDACTED:SECRET]`, `[REDACTED:EMAIL]`, `[REDACTED:BANK]`, `[REDACTED:ADDRESS]`.
- Full tool output for cold memory comes from `ToolResult.raw_result` (new field, set before `_normalize_tool_result` truncation); the LLM view keeps its existing `MAX_LEN` cap. Cold memory must not store the truncated LLM text as the full payload.
- Stable IDs: `agent_messages.id` and its sequence are BIGINT; new tool rows are in `agent_messages` with `role='tool'`; every new turn has `agent_turns.id` and every new message has `turn_id`; `user_id` defaults to `'owner'`; `owner_agent_id` defaults to `'0'`.
- `agent_messages.message_count` counts only `user`/`assistant` rows; title update only on first `user` row when title is `'新会话'`; display/load/extraction read paths filter `role IN ('user','assistant')`.
- Report round (`persist=False`) uses a brand-new ephemeral `Context` and performs zero cold/memory/turn writes; it does not mutate resident `DefaultAgent._ctx`, `_ctx_summary`, `_ctx_summarized_turns`, or `get_conversation()`. Only `agent_usage` rows are written with `ephemeral=true`; `agent_context_events` are not written for ephemeral calls.
- Cold write failure path: 2 short retries → redacted append-only local outbox (`data/agent_cold_outbox/`) → mark turn `dirty` + `cold_write_failed` event; replay on startup and before the next turn. If outbox also fails, raise `ColdStoreError`; the turn must not become `completed`.
- TTL defaults: `tool_result`/`reasoning` original text 90 days; `agent_messages`/turns and old `agent_memories` rows for that session 365 days; `agent_facts` not in P0; session `ttl_override_days` overrides both message/turn TTL and tool/reasoning TTL (NULL = defaults; `0` = forever).
- Do not print message content in warnings/logs; log lengths/IDs/hit counts only.
- Never weaken an existing assertion to turn a failing test green; each changed test states why the contract changed.

## Review Focus

1. **DB failure after retries** — a cold-memory write that exhausts retries still leaves a redacted outbox file and a `cold_write_failed` event; replay restores the full turn exactly once without duplicates; a second outbox failure raises and never marks the turn `completed`.
2. **Large tool result / reasoning** — a tool result over `blob.threshold_tokens` keeps its full redacted text in blob storage with `content_ref`, while `agent_messages.content` is only a bounded preview; no silent truncation to `MAX_LEN` in cold memory.
3. **Report-round isolation** — `persist=False` round adds no `agent_messages`/`agent_turns` rows, no `agent_memories` writes, and leaves the resident `DefaultAgent` context/summary/conversation untouched; only usage is recorded with `ephemeral=true`.
4. **Tool-row leakage** — tool rows never appear in web/weixin history, `ShortTermMemory.load`, legacy `MemoryExtractor` input, `agent_messages.message_count`, or title calculation.
5. **Redaction completeness** — secrets in `tool_calls.args`, `tool_result`, `reasoning`, and outbox JSON are replaced before persistence; ordinary numeric news text is not over-redacted.

---

## Task 1: Config keys and deterministic Redactor

**Files:**
- Create: `agent/redaction.py`
- Modify: `config.py:343-356` (`_load_agent_config`), `config.py:488-500` (`load_config`), `config/config.yaml` (`agent:`, new top-level `blob`/`retention`/`redaction` sections)
- Test: `tests/test_agent_redaction.py`

**Interfaces:**
- Consumes: existing `config.py` config loader conventions.
- Produces: `Redactor(enabled: bool = True, extra_patterns: list[dict] | None = None)`; `Redactor.redact(text: str | None) -> tuple[str | None, int]`; `Redactor.redact_value(value: Any) -> tuple[Any, int]`; config dict keys `blob["threshold_tokens"]`, `retention["message_days"]`, `retention["tool_reasoning_days"]`, `redaction["enabled"]`, `redaction["patterns"]`, `agent["user_id"]`, `agent["cold_outbox_dir"]`.

- [ ] **Step 1: Write failing redaction tests**

```python
from agent.redaction import Redactor

def test_redacts_phone_id_secret_email_bank():
    r = Redactor()
    text = "联系 13800138000，身份证 110101199003071234，密钥 sk-abc123，邮箱 a@b.com，卡号 6222020202020202"
    out, hits = r.redact(text)
    assert "[REDACTED:PHONE]" in out and "[REDACTED:ID]" in out
    assert "[REDACTED:SECRET]" in out and "[REDACTED:EMAIL]" in out
    assert "[REDACTED:BANK]" in out and hits >= 5

def test_redact_value_recurses_dict_and_list():
    r = Redactor()
    out, hits = r.redact_value({"args": {"token": "sk-abc123"}, "items": ["13800138000"]})
    assert out["args"]["token"] == "[REDACTED:SECRET]"
    assert out["items"] == ["[REDACTED:PHONE]"] and hits == 2

def test_disabled_redactor_is_noop():
    out, hits = Redactor(enabled=False).redact("13800138000")
    assert out == "13800138000" and hits == 0

def test_ordinary_news_numbers_not_over_redacted():
    out, hits = Redactor().redact("2026年12月27日，成交额 12.5 亿元")
    assert out == "2026年12月27日，成交额 12.5 亿元" and hits == 0

def test_16_digit_bank_card_not_eaten_by_id_pattern():
    out, _ = Redactor().redact("卡号 6222020202020202")
    assert out == "卡号 [REDACTED:BANK]" and "[REDACTED:ID]" not in out
```

- [ ] **Step 2: Run tests to confirm they fail**

Run: `uv run pytest tests/test_agent_redaction.py -q`  
Expected: `ModuleNotFoundError: No module named 'agent.redaction'`.

- [ ] **Step 3: Implement `agent/redaction.py` and config loaders**

Default pattern order: secret/token → email → 15/18-digit ID → bank card → phone → conservative address. ID regex must use digit boundaries `(?<!\d)...(?!\d)` so a 16-digit bank card is not partially consumed by the ID pattern. `redact` must run each pattern once per span with a placeholder-safe scan so a placeholder is not re-matched; `redact_value` walks dict/list/tuple and replaces only string values (including nested dict keys' values), returning unchanged non-strings. `extra_patterns` entries are `{"name": "PHONE", "regex": "..."}`; invalid regex raises `ValueError`.

Add config defaults:
- `agent.user_id: "owner"`
- `agent.cold_outbox_dir: "data/agent_cold_outbox"`
- top-level `blob: {threshold_tokens: 8000}`
- `retention: {message_days: 365, tool_reasoning_days: 90}`
- `redaction: {enabled: true, patterns: []}`

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_redaction.py -q`  
Expected: PASS (all redaction tests).

- [ ] **Step 5: Commit**

```bash
git add agent/redaction.py tests/test_agent_redaction.py config.py config/config.yaml
git commit -m "feat(agent): add redactor and P0 cold-memory config"
```

---

## Task 2: Blob storage byte read/delete

**Files:**
- Modify: `storage/files.py:24-142`, `storage/s3.py` (add `get_bytes`/`delete_object`)
- Test: `tests/test_agent_blob_storage.py`

**Interfaces:**
- Consumes: existing `FileStorage`, `LocalStorage`, `S3Storage`, `S3Client`.
- Produces: `FileStorage.get_bytes(path: str) -> bytes`, `FileStorage.delete(path: str) -> bool`; `S3Storage` delegates to `S3Client.get_bytes`/`delete_object`.

- [ ] **Step 1: Write failing tests**

```python
def test_local_storage_round_trip_bytes(tmp_path):
    from storage.files import LocalStorage
    st = LocalStorage(str(tmp_path))
    st.save(b"secret-bytes", "agent/owner/1/x/tool_result.txt")
    assert st.get_bytes("agent/owner/1/x/tool_result.txt") == b"secret-bytes"
    assert st.delete("agent/owner/1/x/tool_result.txt") is True
    assert st.exists("agent/owner/1/x/tool_result.txt") is False
```

Add an S3 test using the existing `test_s3_list_all.py` `object.__new__(S3Storage)` pattern: fake `_s3.get_bytes` returns bytes and `delete_object` is called.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_blob_storage.py -q`  
Expected: `AttributeError: ... has no attribute 'get_bytes'`.

- [ ] **Step 3: Implement**

`LocalStorage.get_bytes` reads bytes and raises `FileNotFoundError` when missing; `LocalStorage.delete` unlinks and returns False when missing. `S3Client.get_bytes(key)` returns `response["Body"].read()`; `S3Client.delete_object(key)` calls `delete_object(Bucket=..., Key=...)` and returns True on success; missing object returns False. `S3Storage` delegates both.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_blob_storage.py tests/test_s3_list_all.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add storage/files.py storage/s3.py tests/test_agent_blob_storage.py
git commit -m "feat(storage): add byte read/delete for cold-memory blobs"
```

---

## Task 3: P0 schema and migrations

**Files:**
- Modify: `storage/postgres.py:639-851` (`_init_agent_schema`), `storage/postgres.py` migration section
- Test: `tests/test_agent_db.py`, `tests/test_postgres_lifecycle.py`

**Interfaces:**
- Consumes: current schema conventions (`_init_agent_schema` idempotent DDL + `_run_migrations`).
- Produces final P0 tables/columns described below.

- [ ] **Step 1: Add failing schema tests**

Add tests that call `_init_agent_schema` / `_run_migrations` with mocked cursor and assert:
- `CREATE TABLE IF NOT EXISTS agent_turns` exists;
- `agent_messages` DDL includes `id BIGSERIAL` (fresh) or migration `ALTER COLUMN id TYPE BIGINT`;
- role constraint migration contains `role IN ('user', 'assistant', 'tool')`;
- `agent_sessions` migration adds `user_id`, `ttl_override_days`, `owner_agent_id`;
- `agent_messages` migration adds `turn_id`, `user_id`, `content_ref`, `tool_calls`, `tool_call_id`, `tool_name`, `reasoning`, `reasoning_ref`, `token_count`, `redacted`;
- `agent_usage` and `agent_context_events` migration adds `turn_id`, `agent_id`, `user_id`;
- migration first queries `information_schema.columns` for `agent_messages.id` and skips `ALTER COLUMN` when the type is already `bigint`;
- `tests/test_postgres_lifecycle.py` updates the existing DDL-count expectation for the added `agent_turns` table and extends explicit `fetchone`/`fetchall` side_effect lists for the new schema/catalog queries (not by deleting assertions).

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_db.py tests/test_postgres_lifecycle.py -q`  
Expected: FAIL on missing DDL/tables/columns.

- [ ] **Step 3: Implement migrations**

Fresh schema columns:
- `agent_sessions`: `user_id TEXT NOT NULL DEFAULT 'owner'`, `ttl_override_days INTEGER`, `owner_agent_id TEXT NOT NULL DEFAULT '0'`.
- `agent_turns` (id BIGSERIAL PK, session_id FK CASCADE, user_id, agent_id, user_message_id BIGINT, state CHECK `running|completed|interrupted|error|dirty`, started_at, ended_at).
- `agent_messages`: `id BIGINT`/BIGSERIAL PK, role CHECK `user|assistant|tool`, columns listed above; indexes `(session_id, id)`, `(turn_id)`, `(user_id, session_id)`.
- `agent_usage` / `agent_context_events`: add `turn_id BIGINT`, `agent_id TEXT NOT NULL DEFAULT '0'`, `user_id TEXT NOT NULL DEFAULT 'owner'`.

Existing DB migration in `_run_migrations` / `_init_agent_schema` must be idempotent:
1. check `information_schema.columns` for `agent_messages.id`; only run `ALTER TABLE agent_messages ALTER COLUMN id TYPE BIGINT` when the current type is not `bigint` (and ensure sequence is BIGINT) — avoids repeated ACCESS EXCLUSIVE rewrite on every startup;
2. find/drop existing `agent_messages` role check constraint by constraint definition, add named `agent_messages_role_check CHECK (role IN ('user','assistant','tool'))` only when absent;
3. add missing columns with `IF NOT EXISTS`;
4. backfill legacy rows: `user_id='owner'`, `redacted=false`, `token_count=0`; for legacy turns, create completed `agent_turns` rows per session/user boundary and assign `agent_messages.turn_id` (skip when all existing rows already have `turn_id`; idempotent);
5. add indexes and `agent_turns`.
Catalog/backfill queries add explicit `fetchone`/`fetchall` entries to mocked-cursor tests (`tests/test_postgres_lifecycle.py`, `tests/test_agent_db.py`); do not use loose `side_effect` assumptions.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_db.py tests/test_postgres_lifecycle.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py tests/test_agent_db.py tests/test_postgres_lifecycle.py
git commit -m "feat(agent): add P0 cold-memory schema migrations"
```

---

## Task 4: PostgreSQL cold-memory and observation methods

**Files:**
- Modify: `storage/postgres.py:972-1296`, `storage/postgres.py:1060-1106`
- Test: `tests/test_agent_cold_db.py`, `tests/test_agent_db.py`

**Interfaces:**
- Consumes: Task 3 schema.
- Produces:
  - `create_agent_turn(session_id: int, agent_id: str = "0", user_id: str = "owner") -> int`
  - `set_agent_turn_state(turn_id: int, state: str, user_message_id: int | None = None) -> None`
  - `save_cold_turn(session_id: int, turn_id: int | None, agent_id: str, user_id: str, records: list[dict]) -> tuple[int, list[int]]`
  - `get_cold_messages(session_id: int, *, after_id: int | None = None, limit: int | None = None, roles: tuple[str, ...] | None = None) -> list[dict]`
  - `get_session_blob_refs(session_id: int) -> list[str]`
  - `cleanup_agent_cold_memory(now: datetime, message_days: int, tool_days: int) -> dict`
  - updated `record_agent_usage(..., turn_id: int | None = None, agent_id: str = "0", user_id: str = "owner")` and `record_agent_context_event(..., turn_id: int | None = None, agent_id: str = "0", user_id: str = "owner")`

`records` item shape: `{role, content, content_ref, tool_calls, tool_call_id, tool_name, reasoning, reasoning_ref, token_count, redacted, model_version}`.

- [ ] **Step 1: Write failing DB tests**

Add tests:
```python
def test_get_agent_messages_filters_user_and_assistant(pg_agent):
    pg_agent.get_agent_messages(1)
    sql, _ = capture_sql(pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value)
    assert "role IN ('user', 'assistant')" in sql

def test_save_cold_turn_inserts_turn_and_messages(pg_agent):
    mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
    mock_cursor.fetchone.side_effect = [[10], [101], [102]]
    turn_id, ids = pg_agent.save_cold_turn(1, None, "0", "owner", [
        {"role": "user", "content": "q", "content_ref": None, "tool_calls": None,
         "tool_call_id": None, "tool_name": None, "reasoning": None,
         "reasoning_ref": None, "token_count": 1, "redacted": True,
         "model_version": ""},
        {"role": "tool", "content": "r", "content_ref": None, "tool_calls": None,
         "tool_call_id": "tc1", "tool_name": "search_news", "reasoning": None,
         "reasoning_ref": None, "token_count": 1, "redacted": True,
         "model_version": ""},
    ])
    assert turn_id == 10 and ids == [101, 102]
    sqls = " ".join(str(c[0][0]) for c in mock_cursor.execute.call_args_list if c[0])
    assert "INSERT INTO agent_turns" in sqls and "INSERT INTO agent_messages" in sqls
    assert "UPDATE agent_sessions" in sqls and "state = 'completed'" in sqls
```
Also assert `save_agent_message(..., "tool", ...)` does not increment `message_count`; `record_agent_usage` inserts `turn_id/agent_id/user_id`; `get_session_messages_since` contains the role filter.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_cold_db.py tests/test_agent_db.py -q`  
Expected: FAIL with missing methods/columns.

- [ ] **Step 3: Implement**

`save_cold_turn` runs in one `get_conn()` transaction (rollback on error): create turn when `turn_id is None`, insert all records (`RETURNING id`), set `agent_turns.user_message_id` to the first `user` message id, update `agent_sessions.message_count` by count of records with role in `user/assistant` and `updated_at=NOW()`, update title from first `user` content only when title is `'新会话'`, set turn `completed` + `ended_at`; when `turn_id` already exists and state is `completed`, skip all inserts (idempotent replay); when the turn already has a `user_message_id`, skip duplicate `user` records. `get_cold_messages` selects all P0 columns with optional role/after/limit filters. `cleanup_agent_cold_memory` deletes tool rows older than tool TTL and clears reasoning/reasoning_ref on assistant rows older than tool TTL, then deletes all rows/turns older than message TTL, respecting `ttl_override_days` (0 = forever; the session override applies to both message/turn TTL and tool/reasoning TTL), and returns `{"deleted_message_ids": [...], "cleared_reasoning_message_ids": [...], "blob_refs": [...]}` before deleting.

Update existing read filters in the same change:
- `get_agent_messages` adds `role IN ('user', 'assistant')`;
- `get_session_messages_since` adds the same filter;
- `get_sessions_with_new_messages` computes pending sessions from user/assistant rows only;
- `save_agent_message` accepts `tool`, counts only user/assistant, title only user;
- `delete_agent_session` also deletes `agent_memories` rows where `session_id = str(session_id)` (still cascade messages/turns/cursor).

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_cold_db.py tests/test_agent_db.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py tests/test_agent_cold_db.py tests/test_agent_db.py
git commit -m "feat(storage): add cold-memory turn and message operations"
```

---

## Task 5: ColdStore, outbox, TTL and session deletion

**Files:**
- Create: `agent/cold_store.py`
- Test: `tests/test_agent_cold_store.py`

**Interfaces:**
- Consumes: `Redactor` (Task 1), `FileStorage` byte read/delete (Task 2), PostgreSQL methods (Task 4), `Message`/`Context`/`ToolResult` (Task 6 fields, including `ToolResult.raw_result`).
- Produces: `ColdStoreError`, `ColdStore(db, redactor, blob_storage, *, outbox_dir="data/agent_cold_outbox", blob_threshold_tokens=8000, user_id="owner", retention_message_days=365, retention_tool_days=90, retry_delays=(0.1, 0.5))`.
  - `async begin_turn(ctx: Context, user_message: Message) -> int | None`
  - `async flush_turn(ctx: Context, messages: list[Message]) -> int`
  - `async replay_outbox() -> int`
  - `async reconcile_interrupted_turns() -> int`
  - `async delete_session(session_id: int) -> None`
  - `async cleanup_expired(now: datetime | None = None) -> dict`

- [ ] **Step 1: Write failing ColdStore tests**

Use fake DB with methods from Task 4; fake blob storage; `tmp_path` outbox. Required assertions:
```python
@pytest.mark.asyncio
async def test_flush_persists_full_tool_result_and_reasoning(fake_db, tmp_path):
    store = ColdStore(
        fake_db, Redactor(), fake_blob,
        outbox_dir=str(tmp_path), blob_threshold_tokens=1000,
    )
    ctx = Context(session_id="1", agent_id="0", user_id="owner", turn_id=7)
    msg = Message(
        role="tool", content="truncated",
        tool_result=ToolResult("t", {}, result="truncated", raw_result="FULL" * 5000),
    )
    await store.flush_turn(ctx, [Message(role="user", content="q"), msg])
    rec = fake_db.records[1]
    assert rec["role"] == "tool" and rec["content_ref"]
    assert fake_blob.read(rec["content_ref"]) == "FULL" * 5000

@pytest.mark.asyncio
async def test_flush_retries_then_writes_redacted_outbox(fake_failing_db, tmp_path):
    store = ColdStore(...)
    written = await store.flush_turn(ctx, [Message(role="user", content="13800138000")])
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1 and "13800138000" not in files[0].read_text()
    assert "[REDACTED:PHONE]" in files[0].read_text()
    assert fake_db.dirty_turns == [7]
    assert written == 1

@pytest.mark.asyncio
async def test_replay_outbox_restores_and_deletes_file(fake_db, tmp_path): ...
```

Also test: TTL calls `cleanup_agent_cold_memory`, deletes returned blob refs; `delete_session` deletes blob refs and calls `db.delete_agent_session`; outbox write failure raises `ColdStoreError`; second flush after success is no-op (`ctx.turn_id=None`).

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_cold_store.py -q`  
Expected: `ModuleNotFoundError: No module named 'agent.cold_store'`.

- [ ] **Step 3: Implement ColdStore**

Rules:
- `begin_turn`: no-op for `ctx.persist=False`; retry `db.create_agent_turn` with `retry_delays`; set `ctx.turn_id` and return it; if all attempts fail return `None` (flush will create the turn in its transaction).
- `flush_turn`: no-op for `ctx.persist=False` or empty `messages`; build records from `Message`:
  - tool full text = `m.tool_result.raw_result` when present/non-empty, else `m.tool_result.result` when present/non-empty, else `m.content or ""`; assistant/ user text = `m.content or ""`;
  - redact content, `tool_calls` via `redact_value`, reasoning;
  - if `estimate_tokens(full_text) > blob_threshold_tokens`, write redacted UTF-8 bytes to `blob_storage.save(..., f"agent/{user_id}/{session_id}/{uuid4().hex}/{kind}.txt")`, set `content_ref`/`reasoning_ref`, store preview `text[:500]` in content/reasoning;
  - `token_count = estimate_tokens(full_text)`, `redacted = True`.
  - call `db.save_cold_turn(session_id, ctx.turn_id, agent_id, user_id, records)` with retries; on success clear `ctx.turn_id = None`, `ctx.turn_start_index = len(ctx.messages)`? (caller does), return len(records).
  - on failure: best-effort `set_agent_turn_state(turn_id, "dirty")`; write redacted JSON file atomically (`tmp` + `os.replace`) to `outbox_dir`; best-effort emit `cold_write_failed` detail `{turn_id, message_count}` via `ctx.observer.record_event`; if outbox write fails raise `ColdStoreError`; clear `ctx.turn_id` only after outbox file written; return len(records).
- `replay_outbox`: sorted `*.json`; parse; call `db.save_cold_turn`; on success unlink file; on failure log and keep file; return count restored. `reconcile_interrupted_turns`: call `db.set_turn_states`/SQL helper that marks `running` turns `interrupted` and returns count; do not modify `completed`.
- 现状约束：`begin_turn` 在同一事务内创建 turn 并写入已脱敏 user 行（带 `turn_id`、`user_message_id`、`message_count`/title 更新）；后续 `flush_turn` 与 outbox/replay 跳过该已落库 user，不重复写入。`save_cold_turn` 对已 `completed` 的 `turn_id` 幂等跳过全部 INSERT；`reconcile_interrupted_turns` 默认单进程/单 daemon 假设（多 daemon 共享同一 DB 会误标其他存活进程的 `running` 轮次）。
- `delete_session`: fetch blob refs via `db.get_session_blob_refs`, delete each via `blob_storage.delete`, remove matching outbox files (payload `session_id` match), then `db.delete_agent_session`.
- `cleanup_expired(now=None)`: use UTC now; call `db.cleanup_agent_cold_memory(now, retention_message_days, retention_tool_days)`; delete returned blob refs; return result.
- All DB and file IO (`create_agent_turn`, `save_cold_turn`, `set_agent_turn_state`, blob save/read/delete, outbox read/write/delete) must run through `await asyncio.to_thread(...)`; cold writes happen inside executor finalize on the event loop and must not block it.

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/test_agent_cold_store.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/cold_store.py tests/test_agent_cold_store.py
git commit -m "feat(agent): add cold store with redaction, outbox, TTL and delete"
```

---

## Task 6: Runtime wiring, cold writes, report-round isolation

**Files:**
- Modify: `agent/data.py:99-145` (`ToolResult` + `Context`), `agent/memory.py:132-225,415-431` (`ShortTermMemory` + `LongTermMemory`), `agent/agent.py:58-160`, `agent/executor.py:293-316,443-520,526-576`, `agent/factory.py:185-238,371-391`, `web/agent.py:230-262,342-357,359-417`, `agent/weixin.py:795-833,853-935`, `main.py:130-157`
- Test: `tests/test_agent_ephemeral.py`, `tests/test_default_agent.py`, `tests/test_agent_agent.py`, `tests/test_agent_executor.py`, `tests/test_agent_memory.py`, `tests/test_web_default_agent.py`, `tests/test_weixin.py`, `tests/test_agent_observability.py`

**Interfaces:**
- `ToolResult` adds `raw_result: str = ""`; `_execute_tool` sets `tr.raw_result = raw` on success before `_normalize_tool_result`, while `tr.result` remains the truncated LLM-view result.
- `Context` adds `agent_id: str = "0"`, `user_id: str = "owner"`, `turn_id: int | None = None`, `turn_start_index: int = 0`.
- `Memory.begin_turn(ctx, user_message)` no-op default; `ShortTermMemory.begin_turn` delegates to `ColdStore.begin_turn`.
- `ShortTermMemory.__init__(..., cold_store=None, user_id="owner")`; `LongTermMemory.__init__` accepts and forwards `cold_store`/`user_id` to `super()`; both expose `agent_id`/`user_id`.
- `ShortTermMemory.save` with cold_store calls `cold_store.flush_turn(ctx, ctx.messages[ctx.turn_start_index:])`; without cold_store keeps old behavior.
- `AgentFactory.__init__(..., cold_store=None, user_id="owner")` stores `self.cold_store`/`self._user_id`; `_build_memory` passes both to `ShortTermMemory` **and** `LongTermMemory`.

- [ ] **Step 1: Write failing runtime tests**

Add to `tests/test_agent_ephemeral.py`:
```python
@pytest.mark.asyncio
async def test_ephemeral_chat_does_not_mutate_resident_ctx():
    agent = ...  # DefaultAgent with fake memory/executor; resident ctx has 2 messages
    resident = agent._ctx
    before = list(resident.messages)
    async for _ in agent.chat_stream("report instruction", session_id="94", persist=False):
        pass
    assert agent._ctx is resident and resident.messages == before
```
Add in `tests/test_agent_memory.py`: with cold_store fake, `ShortTermMemory.begin_turn` + `save` calls `flush_turn` with all turn messages; `LongTermMemory` constructed with `cold_store` also delegates via `save`; `load` still gets user/assistant only; add a test that a turn flushed through `ColdStore` writes the `user` row with the expected `agent_id` (fake DB records). `tests/test_agent_executor.py` adds `test_execute_tool_keeps_raw_result_after_normalization`: a `ToolResult` with oversized raw output keeps `raw_result == raw` while `result` is capped. `tests/test_weixin.py` asserts user message is not saved directly by `_main_turn` (cold store/executor owns it); `tests/test_agent_observability.py` rewrites the existing ephemeral event assertion to expect no event write.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_ephemeral.py tests/test_default_agent.py tests/test_agent_memory.py tests/test_weixin.py -q`  
Expected: FAIL for shared ctx/duplicate save/missing cold_store arg.

- [ ] **Step 3: Implement runtime**

1. `ToolResult` adds `raw_result: str = ""`; in `ReActExecutor._execute_tool`, on successful retry set `tr.raw_result = tr.result` **before** `tr.result = self._normalize_tool_result(tr.result, cap)`; `tr.result` stays capped for LLM messages.
2. `Context` fields and `ShortTermMemory`/`LongTermMemory` cold_store delegation.
3. `DefaultAgent._get_or_create_ctx`: when `persist is False`, return a fresh `_make_ctx(... persist=False)` with empty summary (`_summary=""`, `_summarized_turns=0`), do not call `memory.load`, do not store into `self._ctx`; `chat`/`chat_stream` only mirror `_summary`/`_summarized_turns` when `ctx.persist`. `_make_ctx` sets `agent_id`/`user_id` from `self.memory` (fallback `"0"`/`"owner"`).
4. `ReActExecutor._prepare`: set `ctx.turn_start_index = len(ctx.messages)`; append user; if `ctx.persist` call `await self._memory.begin_turn(ctx, ctx.messages[-1])`; run `compress()`/`memory.load_turn` only when `ctx.persist`; keep knowledge search behavior. `_finalize`: call `memory.save(ctx)` only when `ctx.persist`.
5. `ShortTermMemory.save`: if `cold_store` exists, `await cold_store.flush_turn(ctx, ctx.messages[ctx.turn_start_index:])`, update `ctx.turn_start_index = len(ctx.messages)`, clear `ctx.turn_id`; if no cold_store keep old save logic (including `_saved_up_to` watermark). `LongTermMemory.__init__` forwards `cold_store`/`user_id`.
6. Remove direct user saves from `web/agent.py` (`_save_user_message` and its calls) and `agent/weixin.py` (`db.save_agent_message` user calls in `_main_turn` and fallback): user row is now written by `ColdStore.flush_turn` from the turn messages. Keep session creation/lookup/title through `ColdStore.save_cold_turn`.
7. `AgentFactory.__init__` accepts `cold_store=None, user_id="owner"`, stores `self.cold_store` and `self._user_id`; `_build_memory` passes `cold_store=self.cold_store, user_id=self._user_id` to **both** `ShortTermMemory` and `LongTermMemory`; `AgentFactory.start()` calls `await cold_store.replay_outbox()` then `await cold_store.reconcile_interrupted_turns()` when configured.
8. `main._build_agent_factory` constructs `ColdStore` from `config["blob"]`, `config["retention"]`, `config["redaction"]`, `config["agent"]["user_id"]`, `config["agent"]["cold_outbox_dir"]`; blob storage = `S3Storage(config["storage"]["resource"])` when configured else `LocalStorage(config["storage"]["local"]["data_path"])`; pass `cold_store=..., user_id=config["agent"]["user_id"]` to `AgentFactory`. Add daily cleanup scheduling in `main.py` (`AgentCleanup` every 1440 min, job calls `cold_store.cleanup_expired()`).
9. Existing tests with direct user-save assertions must be rewritten explicitly: all `db.saved` user-save assertions in `tests/test_weixin.py` (11 occurrences: 281, 312, 316, 324, 360, 367, 452, 466, 468, 480, 546; 466 is the lock-busy empty assertion and stays) and `tests/test_web_default_agent.py` (171, 188, 191, 443) now assert the cold-store/executor path (no direct `db.save_agent_message` user call); add one integration-level assertion in `tests/test_web_default_agent.py` that a completed web turn persists a `user` row through `ColdStore.flush_turn` with the session/agent id. Do not leave these tests with only negative assertions.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_ephemeral.py tests/test_default_agent.py tests/test_agent_memory.py tests/test_weixin.py tests/test_agent_executor.py tests/test_agent_agent.py tests/test_web_default_agent.py tests/test_agent_observability.py -q`  
Expected: PASS; all existing persist/activation tests updated to the new contract; ephemeral event test rewritten to expect no event.

- [ ] **Step 5: Commit**

```bash
git add agent/data.py agent/agent.py agent/executor.py agent/memory.py agent/factory.py web/agent.py agent/weixin.py main.py tests/test_agent_ephemeral.py tests/test_default_agent.py tests/test_agent_memory.py tests/test_weixin.py tests/test_agent_executor.py tests/test_agent_agent.py tests/test_web_default_agent.py tests/test_agent_observability.py
git commit -m "feat(agent): wire cold memory and isolate report ephemeral contexts"
```

---

## Task 7: Observation fields, legacy read paths and baseline report filter

**Files:**
- Modify: `agent/observability.py:103-153`, `scripts/agent_baseline_report.py:56-64`
- Test: `tests/test_agent_observability.py`, `tests/test_agent_routes.py`, `tests/test_agent_session.py`, `tests/test_postgres_agent_roles.py`

**Interfaces:**
- `UsageObserver.record_usage` passes `turn_id`, `agent_id`, `user_id` from `ctx`.
- `UsageObserver.record_event` returns early when `not getattr(ctx, "persist", True)`.
- `scripts/agent_baseline_report.py` history query filters `role IN ('user','assistant')`.

- [ ] **Step 1: Add failing observation/read-path tests**

```python
@pytest.mark.asyncio
async def test_ephemeral_event_is_not_written():
    obs = UsageObserver(fake_db)
    await obs.record_event(ctx_persist_false, "tool_result", tokens=1)
    assert fake_db.events == []

@pytest.mark.asyncio
async def test_text_persisted_with_new_fields():
    obs = UsageObserver(fake_db)
    ctx = Context(session_id="94", persist=True, agent_id="role-1", user_id="owner", turn_id=3)
    await obs.record_usage(ctx, purpose="chat", model="m",
                           usage={"prompt_tokens": 1, "completion_tokens": 1},
                           latency_ms=1)
    assert fake_db.usage_record[1]["agent_id"] == "role-1"
    assert fake_db.usage_record[1]["turn_id"] == 3
```
Rewrite the existing `tests/test_agent_observability.py` `test_observer_records_and_swallows_errors` event assertion: the old test used `Context(session_id="94", persist=False)` and asserted `db.events[0][1] == "compaction"`; under the P0 contract ephemeral rounds write usage only, so that test must assert `db.events == []` for the ephemeral ctx and add a separate persist=True ctx case asserting the compaction event is written.
Add route/session tests asserting `GET .../messages` never includes tool rows (DB method mocked or SQL assert includes role filter), `message_count` ignores tool rows, `get_sessions_with_new_messages` ignores tool-only sessions.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_observability.py tests/test_agent_routes.py tests/test_agent_session.py tests/test_postgres_agent_roles.py -q`  
Expected: FAIL on event/parameter/filter assertions.

- [ ] **Step 3: Implement**

Update observer calls; update `record_agent_usage`/`record_agent_context_event` call sites; filter baseline report history; update `test_agent_routes`, `test_agent_session`, `test_postgres_agent_roles` for new signature/role filter without dropping assertions; explicitly rewrite `tests/test_agent_observability.py:57-81` for the ephemeral event contract as described in Step 1.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_observability.py tests/test_agent_routes.py tests/test_agent_session.py tests/test_postgres_agent_roles.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/observability.py scripts/agent_baseline_report.py tests/test_agent_observability.py tests/test_agent_routes.py tests/test_agent_session.py tests/test_postgres_agent_roles.py
git commit -m "feat(agent): record P0 observation fields and filter legacy reads"
```

---

## Task 8: Full P0 verification sweep

**Files:**
- Modify only if tests reveal contract drift; do not widen scope.

- [ ] **Step 1: Run all P0-related tests**

Run:
```bash
uv run pytest tests/test_agent_redaction.py tests/test_agent_blob_storage.py tests/test_agent_cold_store.py tests/test_agent_cold_db.py tests/test_agent_db.py tests/test_postgres_lifecycle.py tests/test_agent_routes.py tests/test_agent_session.py tests/test_weixin.py tests/test_postgres_agent_roles.py tests/test_default_agent.py tests/test_web_default_agent.py tests/test_agent_observability.py tests/test_agent_ephemeral.py tests/test_agent_memory.py tests/test_agent_executor.py tests/test_agent_agent.py -q
```
Expected: all pass.

- [ ] **Step 2: Run full suite once**

Run: `uv run pytest -q`  
Expected: no new failures; record any pre-existing integration errors separately.

- [ ] **Step 3: Commit any final contract-test updates**

```bash
git add -A tests/
git commit -m "test(agent): update P0 cold-memory contracts"
```

---

## P0 Acceptance Checklist

- [ ] `agent_messages` supports `user/assistant/tool`, BIGINT IDs, turn/user fields, full tool/reasoning fields; old rows backfilled; display/extraction/session count ignore tool rows.
- [ ] Every real turn persists redacted `user/assistant/tool_call/tool_result/reasoning`; large payloads use blob refs; no unredacted content in DB/blob/outbox.
- [ ] DB failure path exercises retry → outbox → `dirty`/`cold_write_failed` → replay recovery; outbox failure raises and leaves turn non-completed.
- [ ] `persist=False` report round uses an isolated ephemeral `Context`; zero cold/turn/memory writes; resident context untouched; usage ephemeral=true.
- [ ] TTL cleanup and session delete remove/clear cold rows and blobs; session override honored; old `agent_memories` rows for deleted session removed.
- [ ] Existing rolling-summary behavior still works during P0; no new context blocks/facts/retrieval are introduced.
