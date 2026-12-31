# Agent Context Redesign — P3 Semantic Retrieval & Calibration Implementation Plan

**Goal:** Implement P3: add optional embedding-based retrieval with RRF hybrid ranking, background embedding backfill, retrieval configuration, and a reproducible offline calibration harness while keeping keyword retrieval fully functional when embedding is disabled or unavailable; do not change final numeric budget parameters without an explicit owner decision.

**Architecture:** `RetrievalService` keeps the existing ACL-aware keyword channels and adds optional semantic channels from `retrieval_chunks.embedding`; RRF merges the channels, with keyword fallback on any embedding error. `storage/postgres.py` owns the HNSW index and semantic/backfill queries. `MemoryExtractor` schedules embedding backfill after extraction/consolidation. `agent/calibration.py` + `scripts/agent_calibration_report.py` simulate candidate `BudgetConfig` values from observed messages for owner review without mutating config.

**Tech Stack:** Python 3.13, PostgreSQL 16 + pgvector, existing `EmbeddingClient` (OpenAI-compatible `/v1/embeddings`), existing P1/P2 retrieval and context code, psycopg2 + asyncio.to_thread.

**Spec:** `docs/specs/2026-12-27-agent-context-memory-redesign.md` (§4, §6.3, §10, §11, §13, §15 P3).

---

## Global Constraints

- P3 must not regress P0/P1/P2 behavior: report ephemeral turns (`persist=False`) remain isolated, ACL is unchanged, facts/context/compaction tests stay green, keyword search always works without an embedding service.
- `retrieval.embedding.enabled` defaults to `false`; semantic ranking is opt-in. Missing API key/provider/table dimension mismatch degrades to keyword with a warning; it must never block chat startup.
- The embedding vector dimension must match the existing `retrieval_chunks.embedding` column (`KNOWLEDGE_EMBEDDING_DIM`, default 1536). A mismatch disables semantic retrieval with a warning rather than silently truncating/mixing dimensions.
- Semantic indexing input is the already-redacted chunk text; never embed unredacted content, and never embed `persist=False` report content.
- Embedding failures are non-fatal: chunks stay `embedding IS NULL`, background backfill retries later, and search falls back to keyword.
- Do not change `context.working_budget_preset` or other final calibration numbers in P3. `scripts/agent_calibration_report.py` only reports candidate values; actual config changes require the owner's confirmation.
- Do not drop `agent_memories` or delete legacy `Context.compress` in P3; they remain rollback/legacy-test assets. Keep old config keys load-compatible; P3 must not remove old config.yaml keys.
- `retrieval_top_k` and `rrf_k` are configurable; RRF uses `score = Σ 1/(k + rank)` and deterministic tie-breaking (keyword/message channels before summaries, then newer chunks).

## Review Focus

1. **Embedding-disabled path** — with no embedding config/key/client, `search_history` returns exactly the keyword results and never calls embedding; all P1 ACL and keyword tests stay green.
2. **Embedding failure path** — embedding request timeout/error/empty vector during search or indexing leaves keyword results available, records an event/log without blocking the turn, and leaves chunks with `embedding=NULL` for backfill.
3. **RRF correctness** — the same chunk found by both channels is ranked once; chunks found only by semantic or only by keyword remain eligible; summary high scores cannot evict direct message matches; ACL filtering happens before final ranking/limit.
4. **Backfill idempotency** — a chunk is only embedded once; repeated backfill skips rows with non-null embeddings; a failed batch is retried next trigger; a reported `persist=False` turn never appears in chunks/backfill.
5. **Dimension mismatch** — enabling embedding with a configured dimension different from the DB column disables semantic retrieval with a clear warning and does not crash daemon startup.

---

## Task 1: Retrieval embedding configuration and client factory

**Files:**
- Modify: `config.py` (`_load_retrieval_config`), `config/config.yaml` (`retrieval` section), `agent/factory.py` (`_build_retrieval_embedding_client`, retrieval embedding wiring)
- Test: `tests/test_config.py`, `tests/test_agent_factory.py`

**Interfaces:**
- `_load_retrieval_config(raw: dict) -> dict` keeps existing keys (`allow_main_session_read`, `trigger`, `chunk_max_tokens`, `snippet_max_tokens`, `read_max_tokens`, `embedding_enabled`, `embedding_model`) and adds:
  - `embedding_provider: str` (`"ollama" | "openai_compatible"`, default `"openai_compatible"`; invalid values fall back to `"openai_compatible"`)
  - `embedding_base_url: str`
  - `embedding_api_key: str`
  - `embedding_dim: int` (positive; default from `KNOWLEDGE_EMBEDDING_DIM` env via `storage.postgres.KNOWLEDGE_EMBEDDING_DIM`, fallback 1536)
  - `top_k: int` default 5
  - `rrf_k: int` default 60
  - `backfill_batch_size: int` default 32
- Config source precedence: nested `retrieval.embedding.*` -> env `RETRIEVAL_EMBEDDING_*` (`BASE_URL`, `API_KEY`, `MODEL`, `DIM`) -> legacy flat `retrieval.embedding_enabled` / `embedding_model` -> legacy `KNOWLEDGE_EMBEDDING_*` for model/base_url/key/dim. For `provider="ollama"` with empty values use `base_url="http://127.0.0.1:11434/v1"`, `api_key="ollama"`.
- `AgentFactory._build_retrieval_embedding_client() -> EmbeddingClient | None`: returns `None` when `embedding_enabled` is false; if `embedding_dim != storage.postgres.KNOWLEDGE_EMBEDDING_DIM`, log warning and return `None`; if provider is `openai_compatible` and no API key, log warning and return `None`; otherwise construct existing `EmbeddingClient`.
- `config/config.yaml` `retrieval` documents the nested `embedding` block with `enabled: false` and a commented Ollama example; keep existing flat keys for backward compatibility.

- [ ] **Step 1: Write failing config/factory tests**

```python
def test_retrieval_embedding_defaults_and_nested_override():
    raw = {"retrieval": {"embedding": {"enabled": True, "provider": "ollama",
                                       "model": "bge-m3", "dim": 1024,
                                       "base_url": "http://127.0.0.1:11434/v1"}}}
    cfg = config._load_retrieval_config(raw)
    assert cfg["embedding_enabled"] is True
    assert cfg["embedding_provider"] == "ollama"
    assert cfg["embedding_model"] == "bge-m3"
    assert cfg["embedding_dim"] == 1024
    assert cfg["rrf_k"] == 60 and cfg["top_k"] == 5

def test_retrieval_embedding_legacy_flat_key_still_read():
    cfg = config._load_retrieval_config(
        {"retrieval": {"embedding_enabled": True, "embedding_model": "old"}})
    assert cfg["embedding_enabled"] is True
    assert cfg["embedding_model"] == "old"
```

In `tests/test_agent_factory.py` add tests asserting `AgentFactory._build_retrieval_embedding_client` returns `None` when disabled, uses Ollama defaults, and returns `None` on dimension mismatch. Also update existing assertions at `tests/test_agent_factory.py:408/:426` that currently assert `factory.retrieval_service._embedding is factory.embedding`: retrieval embedding is now decoupled from the knowledge embedding client, so assert `is not None` and verify the retrieval client is configured from the retrieval section instead of using object identity.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_config.py tests/test_agent_factory.py -q`  
Expected: FAIL for missing `embedding_provider`/nested parsing/client method behavior.

- [ ] **Step 3: Implement config parsing and factory client**

Implement `_load_retrieval_config` with coercion helpers already in `config.py`, and add `_build_retrieval_embedding_client` on `AgentFactory`. Replace `self._retrieval_embedding` construction with this method. Keep `_build_embedding_client` for knowledge-base use unchanged. Add the documented `retrieval.embedding` block to `config/config.yaml` with `enabled: false`.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_config.py tests/test_agent_factory.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add config.py config/config.yaml agent/factory.py tests/test_config.py tests/test_agent_factory.py
git commit -m "feat(agent): configure retrieval embedding provider"
```

---

## Task 2: Semantic retrieval schema and DB queries

**Files:**
- Modify: `storage/postgres.py` (migration 016 after P2 migration 015; add HNSW index + semantic/backfill methods), `tests/test_postgres_lifecycle.py`
- Test: `tests/test_agent_retrieval_db.py`

**Interfaces:**
- Migration 016: `CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_embedding ON retrieval_chunks USING hnsw (embedding vector_cosine_ops)`.
- Add DB methods:
  - `search_retrieval_chunks_semantic(self, user_id: str, session_ids: list[int] | None, query_embedding: list[float], limit: int, source_kind: str | None = None) -> list[dict]` — filter `user_id`, optional `session_id = ANY`, optional `source_kind`, `embedding IS NOT NULL`; select same chunk fields as `search_retrieval_chunks` plus `1 - (embedding <=> %s::vector) AS score`; order by `embedding <=> %s::vector`, `created_at DESC`; return `score=float`.
  - `get_retrieval_chunks_without_embedding(self, limit: int = 50) -> list[dict]` — return `chunk_id`, `content`, `source_kind`, `session_id`, `user_id`, `created_at` for `embedding IS NULL` and nonempty content, ordered oldest first.
  - `update_retrieval_chunk_embeddings(self, rows: list[tuple[str, list[float], str]]) -> int` — each row `(chunk_id, embedding, model)`; update `embedding=%s::vector, embedding_model=%s` for matching `chunk_id`; commit and return total rowcount.
- Empty `session_ids` returns `[]` without SQL, matching keyword search.

- [ ] **Step 1: Write failing DB tests**

Add tests asserting:
- migration 016 SQL creates `idx_retrieval_chunks_embedding` with HNSW/vector_cosine_ops;
- semantic search SQL includes `user_id = %s`, `session_id = ANY(%s)`, `embedding IS NOT NULL`, `embedding <=> %s::vector`, and optional `source_kind`;
- empty session list executes no SQL;
- backfill query selects only `embedding IS NULL`; update writes vector literal and model.

Use existing `pg_agent` mock-cursor fixture pattern in `tests/test_agent_retrieval_db.py`.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_retrieval_db.py tests/test_postgres_lifecycle.py -q`  
Expected: FAIL for missing methods/index.

- [ ] **Step 3: Implement migration 016 and DB methods**

Add migration 016 block after migration 015 in `_run_migrations`; add the three methods near existing retrieval chunk methods. Use `_vec_to_str` for vector literals. Ensure `_run_migrations` remains idempotent and existing lifecycle cursor mocks are updated only where the new migration query count requires it.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_retrieval_db.py tests/test_postgres_lifecycle.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py tests/test_postgres_lifecycle.py tests/test_agent_retrieval_db.py
git commit -m "feat(agent): add semantic retrieval index and queries"
```

---

## Task 3: RRF hybrid search and embedding backfill in RetrievalService

**Files:**
- Modify: `agent/retrieval.py`
- Test: `tests/test_agent_retrieval.py`, `tests/test_agent_retrieval_tools.py`

**Interfaces:**
- `RetrievalService.__init__(..., rrf_k: int = 60, top_k: int = 5, backfill_batch_size: int = 32)`; expose these as attributes for wiring/tool defaults.
- `async def search(...) -> dict` keeps existing signature/result keys (`hits`, `text`, `sessions`, optional `error`) and:
  - runs existing keyword channels for `message`, `session_summary`, `legacy_summary`;
  - if `self._embedding is not None`, embeds the query once (`to_thread(self._embedding.embed, [query])`), runs `search_retrieval_chunks_semantic` per kind when DB method exists, and catches all exceptions (log warning; no exception escapes);
  - merges channels with RRF: keep each channel separate (`message` / `session_summary` / `legacy_summary` plus semantic channels), rank rows in SQL-returned order within each channel 1..n and add `1/(rrf_k + rank)`; dedupe by chunk id/identity; filter ACL/time before final score sort and limit; message-source hits rank before summary hits on equal score, then newer `created_at`; existing `limit=1` message preference and `ids==[10,12,13]` assertions must remain green;
  - if semantic path is unavailable/fails, results and ordering remain the keyword result;
  - records `retrieval_search` event detail including `keyword_hits`, `semantic_hits`, `semantic_used`, `semantic_error`, `rrf_k`.
- `async def backfill_embeddings(self, limit: int | None = None) -> dict`: no client/DB method -> `{"processed":0,"updated":0,"failed":0,"skipped":True}`; fetch `get_retrieval_chunks_without_embedding`, embed batches, write valid vectors through `update_retrieval_chunk_embeddings`; failures leave rows NULL and are counted; return counts; never raise on embedding errors.

- [ ] **Step 1: Write failing retrieval tests**

Add tests:
```python
async def test_search_rrf_merges_keyword_and_semantic():
    # keyword channel finds c1; semantic fake finds c2 and c1;
    # assert both hits present, c1 appears once, score follows RRF.
async def test_search_embedding_error_falls_back_to_keyword():
    # embedding client raises; assert hits equal keyword baseline and event mentions error.
async def test_backfill_embeddings_updates_null_rows_only():
    # fake DB returns two NULL chunks, embedding fake returns vectors; assert update called with chunk ids.
```
Add tests for the RRF tie-break rules above (message beats summary at equal score; each channel is ranked independently), and a tool test that `SearchHistoryTool` uses service `top_k` when `limit` is omitted (`limit: int | None = None` sentinel, not `int(limit or 5)`); update `ToolDef.input_schema` default to reflect configured `top_k` or omit a hard-coded 5 default.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_retrieval.py tests/test_agent_retrieval_tools.py -q`  
Expected: FAIL for new methods/RRF behavior.

- [ ] **Step 3: Implement hybrid search and backfill**

Implement private helpers for channel fetch and RRF merge; preserve existing safety marker, snippets, ACL checks, fallback cold-message search, and event recording. The existing `persist=False` early return (already present in `search()`) stays and must run before any embedding call. Update `SearchHistoryTool.execute_with_context` to use service default `top_k` when `limit` is omitted (`limit: int | None = None` sentinel) while retaining explicit limit behavior; update its `ToolDef` schema accordingly.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_retrieval.py tests/test_agent_retrieval_tools.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/retrieval.py agent/tools/retrieval_tools.py tests/test_agent_retrieval.py tests/test_agent_retrieval_tools.py
git commit -m "feat(agent): add RRF hybrid retrieval and embedding backfill"
```

---

## Task 4: Wire embedding backfill and config into runtime

**Files:**
- Modify: `agent/memory.py` (`MemoryExtractor._maybe_backfill_embeddings`, `_run`), `agent/factory.py` (RetrievalService constructor options, MemoryExtractor wiring), `config.py`/`config/config.yaml` (document remaining retrieval keys), `main.py` (startup log/deprecation cleanup only)
- Test: `tests/test_memory_extract.py`, `tests/test_agent_factory.py`, `tests/test_main_daemon.py`

**Interfaces:**
- `MemoryExtractor._maybe_backfill_embeddings(self) -> dict | None`: if `retrieval_service` has `backfill_embeddings`, call it inside try/except and log warning on failure; do not affect extraction/consolidation.
- Call `_maybe_backfill_embeddings()` after `_maybe_consolidate()` inside `MemoryExtractor._run`; timer `poke` therefore triggers backfill too.
- `AgentFactory` constructs `RetrievalService` with `rrf_k`, `top_k`, `backfill_batch_size` from `retrieval_config`; `MemoryExtractor` receives same retrieval embedding client.
- `main.py` may log whether retrieval embedding is enabled, but must not fail startup when disabled/unavailable. Keep old compression config keys load-compatible; do not delete them or `agent_memories` in P3.

- [ ] **Step 1: Write failing wiring tests**

Add tests:
```python
async def test_extractor_runs_backfill_after_extraction():
    # fake retrieval_service.backfill_embeddings records call count; _run once triggers it.
async def test_factory_passes_retrieval_embedding_options():
    # disabled -> retrieval service has no embedding; rrf_k/top_k values wired.
```
Update `tests/test_main_daemon.py` only if assertions cover changed wiring; keep old config compatibility tests green.

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_memory_extract.py tests/test_agent_factory.py tests/test_main_daemon.py -q`  
Expected: FAIL for missing backfill hook/options.

- [ ] **Step 3: Implement wiring and startup logging**

Add `_maybe_backfill_embeddings` and call it; pass retrieval config options; ensure all exceptions are isolated and logged. Do not start a second timer or block the reply path with embedding work.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_memory_extract.py tests/test_agent_factory.py tests/test_main_daemon.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/memory.py agent/factory.py config.py main.py config/config.yaml tests/test_memory_extract.py tests/test_agent_factory.py tests/test_main_daemon.py
git commit -m "feat(agent): wire embedding backfill into extraction loop"
```

---

## Task 5: Calibration simulation harness and report script

**Files:**
- Create: `agent/calibration.py`, `scripts/agent_calibration_report.py`
- Test: `tests/test_agent_calibration.py`

**Interfaces:**
- `simulate_budget(rows: list[dict], budget: BudgetConfig, *, fixed_tokens: int = 8000, facts_tokens: int = 0) -> dict` — deterministic token-only simulation over chronological message rows grouped by `turn_id` (or each row if no turn_id), returning at least `chat_calls`, `prompt_tokens_total`, `prompt_p95`, `compactions`, `summarize_calls`, `top_n_tokens_p95`, `hard_limit_violations`. When a simulated turn reaches `trigger_tokens`, compact oldest raw blocks repeatedly up to `max_blocks_per_compaction` per pass and loop passes until input is below `trigger_tokens` or no raw block remains; then apply merge/evict fallback if still above trigger and no raw block exists.
- `sweep_budgets(rows: list[dict], candidates: list[BudgetConfig], **kwargs) -> list[dict]` — run `simulate_budget` for each candidate and return rows sorted by `prompt_tokens_total` ascending, with a `preset`/working budget label.
- `render_calibration_report(results: list[dict], *, days: int, usage_calls: int = 0, events: list[dict] | None = None) -> str` — Markdown table/notes, explicitly says final config requires owner confirmation and includes retrieval/embedding/compaction event counts when supplied.
- Script CLI: `python scripts/agent_calibration_report.py --days 7 [--out path.md] [--presets 96k,128k,192k,256k,384k] [--top-n 1,2,3]`; reads `agent_messages` role in user/assistant/tool and `agent_usage`/`agent_context_events` aggregate counts; writes report only; never updates config or DB.

- [ ] **Step 1: Write failing calibration tests**

```python
def test_simulate_budget_is_monotonic_for_larger_window():
    rows = synthetic_long_session(...)
    small = simulate_budget(rows, budget_96k)
    large = simulate_budget(rows, budget_256k)
    assert large["prompt_tokens_total"] >= small["prompt_tokens_total"]
    assert small["hard_limit_violations"] == 0

def test_sweep_and_report_names_owner_confirmation():
    results = sweep_budgets(rows, [budget_96k, budget_128k])
    assert [r["working_budget_tokens"] for r in results] == sorted(...)
    report = render_calibration_report(results, days=7)
    assert "owner" in report.lower() and "confirm" in report.lower()
```

- [ ] **Step 2: Run tests to confirm failure**

Run: `uv run pytest tests/test_agent_calibration.py -q`  
Expected: `ImportError`/missing functions.

- [ ] **Step 3: Implement simulation and report script**

Use `BudgetConfig` and `TokenCounter`/`estimate_tokens`; model per-turn cost deterministically as top-N full turns + active block summaries; when estimated input reaches `trigger_tokens`, loop compaction passes per Interfaces (oldest raw blocks up to `max_blocks_per_compaction` each pass, loop until below trigger or no raw blocks; then merge/evict fallback), summarizing blocks to `min(block_tokens, summary_max_tokens)`; mark a hard-limit violation if any simulated input exceeds `working_budget_tokens - reserve_output_tokens - reserve_safety_tokens`. Keep the simulation explicitly approximate and report it as a decision aid, not an LLM-quality judge. Script only reads DB and prints/writes Markdown.

- [ ] **Step 4: Re-run tests**

Run: `uv run pytest tests/test_agent_calibration.py -q`  
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/calibration.py scripts/agent_calibration_report.py tests/test_agent_calibration.py
git commit -m "feat(agent): add budget calibration simulation report"
```

---

## Final Acceptance Checklist (P3)

- [ ] `uv run pytest tests/test_agent_retrieval.py tests/test_agent_retrieval_db.py tests/test_agent_retrieval_tools.py tests/test_agent_factory.py tests/test_memory_extract.py tests/test_agent_calibration.py tests/test_config.py tests/test_postgres_lifecycle.py -q` passes.
- [ ] Full `uv run pytest -q` passes except pre-existing `test_news_distill_integration.py` missing `newsradar_test` DB errors.
- [ ] Keyword path is unchanged with embedding disabled; semantic path uses RRF and falls back on error; backfill is idempotent and non-blocking.
- [ ] `scripts/agent_calibration_report.py --days 7` runs on local DB and writes a report without mutating config/DB.
- [ ] No final numeric budget changes are made until the owner confirms the calibration report; `agent_memories` and legacy `Context.compress` remain intact for rollback/legacy tests.
