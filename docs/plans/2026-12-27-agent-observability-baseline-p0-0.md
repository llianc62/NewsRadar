# Agent Observability Baseline P0-0 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在不改变现有对话、压缩、记忆行为的前提下，落 `agent_usage` / `agent_context_events` 最小观测表与最小运行时打点，并提供一个生成《基线报告》的脚本。

**Architecture:** 新增 `agent/observability.py` 负责 token 估算、上下文分解和写库封装（失败只 warn，不影响主链路）；`ReActExecutor` 在每次 chat/stream 完成后、每次工具结果后调用 observer；`Context.compress` 记录当前压缩行为，`_build_summarizer` 记录 summary 调用的真实 usage；`DefaultAgent`/`AgentFactory` 注入 observer。PostgreSQL `_init_agent_schema()` 幂等创建两张最小表。`scripts/agent_baseline_report.py` 聚合 `/agent_usage`、`/agent_context_events` 与历史消息生成 Markdown 报告。

**Tech Stack:** Python 3.13, pytest, PostgreSQL psycopg2, LangChain AIMessage usage_metadata。

**Spec:** `docs/specs/2026-12-27-agent-context-memory-redesign.md`（§11.1、§11.2、§15 P0-0）

## Global Constraints

- **P0-0 不改业务行为**：不得改变 `Context.compress()` 的触发阈值、窗口计算、`raw_turns`、摘要文本、消息拼接或持久化行为。
- **观测失败不得影响对话**：DB/observer 抛异常只 `logger.warning`，不得改变返回文本、工具结果或压缩结果。
- **不新增依赖**：token 估算使用代码内 deterministic 估算，不引入 tiktoken；真实 usage 以 provider 返回的 `usage_metadata` 为准。
- **只记元数据**：日志/表不记录消息正文；只存 token、长度、session_id、event、JSON detail（detail 不包含正文）。
- **最小 schema**：`agent_usage`、`agent_context_events` 在 `storage/postgres.py::_init_agent_schema()` 用 `CREATE TABLE IF NOT EXISTS` 幂等创建；P0 会在此基础上扩展最终字段，不重复建表。
- **现有测试必须保持通过**：除 `tests/test_postgres_lifecycle.py` 的 DDL 数量断言按新表更新外，不修改旧断言使其变绿；新增测试覆盖新增行为。
- 所有提交留在当前 branch，不修改 `config/config.yaml` 的压缩参数。

## Review Focus

- DB 不可用或 `UsageObserver` 内部抛异常时，`chat()` / `chat_stream()` / `_execute_tool()` 仍返回原结果，不丢工具结果、不额外重试。
- `Context.compress()` 未达阈值不调用 summarize、不写 event；触发后 summarize 抛异常/返回空字符串时仍保持原有降级行为，但 event 仍能记录触发事实。
- 流式 `chat_stream` 每个完整 step 只写一条 `agent_usage`（不能与非流式重复、不能在重试/取消/空流时重复写）；usage 必须是该 step 聚合后的 AIMessageChunk。
- 报告轮 `persist=False` 的调用写 `agent_usage.ephemeral=true`；不得因为观测写入而让报告轮变成持久消息。
- `context_breakdown` 必须只做估算且不修改 `ctx.messages`/`ctx.raw_turns`；`content=None`、`tool_schemas=None`、空历史、空 memories 不得抛异常。

---

### Task 1: Minimal observation schema + PostgreSQL write methods

**Files:**
- Modify: `storage/postgres.py:640-795`（`_init_agent_schema()` 内新增两张表及索引）
- Modify: `storage/postgres.py`（新增 `record_agent_usage` / `record_agent_context_event`，放在 `save_agent_message` 后面）
- Test: `tests/test_agent_db.py`（新增两个测试类/方法）
- Test: `tests/test_postgres_lifecycle.py`（DDL 数量断言 9 → 11）

**Interfaces:**
- Consumes: existing `PostgreSQL` pool helpers / `psycopg2.extras.Json` / `capture_sql`.
- Produces:
  - `PostgreSQL.record_agent_usage(self, session_id: str, model: str, purpose: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0, latency_ms: int = 0, context_breakdown: dict | None = None, ephemeral: bool = False) -> int`
  - `PostgreSQL.record_agent_context_event(self, session_id: str, event: str, tokens: int = 0, latency_ms: int = 0, detail: dict | None = None) -> int`

- [ ] **Step 1: Write failing PostgreSQL method tests**

Add to `tests/test_agent_db.py`:

```python
class TestRecordAgentUsage:
    def test_inserts_usage_and_returns_id(self, pg_agent):
        cur = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = [9]
        result = pg_agent.record_agent_usage(
            "94", "deepseek-flash", "chat",
            prompt_tokens=1200, completion_tokens=80, cached_tokens=300,
            latency_ms=456, context_breakdown={"system": 100, "total": 1200},
            ephemeral=False,
        )
        assert result == 9
        sql, params = capture_sql(cur)
        assert "INSERT INTO agent_usage" in sql
        assert params[0] == "94"
        assert params[1] == "deepseek-flash"
        assert params[2] == "chat"
        assert params[3] == 1200
        assert params[4] == 80
        assert params[5] == 300
        assert params[6] == 456
        assert getattr(params[7], "adapted", params[7]) == {"system": 100, "total": 1200}
        assert params[8] is False

class TestRecordAgentContextEvent:
    def test_inserts_event_and_returns_id(self, pg_agent):
        cur = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = [10]
        result = pg_agent.record_agent_context_event(
            "94", "compaction", tokens=128000, latency_ms=90,
            detail={"phase": "trigger", "summarize_calls": 1},
        )
        assert result == 10
        sql, params = capture_sql(cur)
        assert "INSERT INTO agent_context_events" in sql
        assert params[:4] == ("94", "compaction", 128000, 90)
        assert getattr(params[4], "adapted", params[4]) == {
            "phase": "trigger", "summarize_calls": 1,
        }
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_agent_db.py -q -k 'usage or context_event'`
Expected: FAIL with `AttributeError: 'PostgreSQL' object has no attribute 'record_agent_usage'`.

- [ ] **Step 3: Add tables in `_init_agent_schema()`**

In `storage/postgres.py::_init_agent_schema()` after `memory_extract_cursor` create:

```python
cur.execute("""
    CREATE TABLE IF NOT EXISTS agent_usage (
        id BIGSERIAL PRIMARY KEY,
        session_id TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        purpose TEXT NOT NULL DEFAULT 'chat',
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        completion_tokens INTEGER NOT NULL DEFAULT 0,
        cached_tokens INTEGER NOT NULL DEFAULT 0,
        latency_ms INTEGER NOT NULL DEFAULT 0,
        context_breakdown JSONB NOT NULL DEFAULT '{}'::jsonb,
        ephemeral BOOLEAN NOT NULL DEFAULT false,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
""")
cur.execute("""
    CREATE INDEX IF NOT EXISTS idx_agent_usage_created
        ON agent_usage(created_at DESC);
""")
cur.execute("""
    CREATE INDEX IF NOT EXISTS idx_agent_usage_session
        ON agent_usage(session_id, created_at DESC);
""")
cur.execute("""
    CREATE TABLE IF NOT EXISTS agent_context_events (
        id BIGSERIAL PRIMARY KEY,
        session_id TEXT NOT NULL DEFAULT '',
        event TEXT NOT NULL,
        tokens INTEGER NOT NULL DEFAULT 0,
        latency_ms INTEGER NOT NULL DEFAULT 0,
        detail JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
""")
cur.execute("""
    CREATE INDEX IF NOT EXISTS idx_agent_context_events_created
        ON agent_context_events(created_at DESC);
""")
cur.execute("""
    CREATE INDEX IF NOT EXISTS idx_agent_context_events_session
        ON agent_context_events(session_id, created_at DESC);
""")
```

- [ ] **Step 4: Add write methods**

Add methods after `save_agent_message` in `storage/postgres.py`:

```python
def record_agent_usage(
    self, session_id: str, model: str, purpose: str,
    prompt_tokens: int, completion_tokens: int,
    cached_tokens: int = 0, latency_ms: int = 0,
    context_breakdown: dict | None = None,
    ephemeral: bool = False,
) -> int:
    conn = self._pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO agent_usage
                   (session_id, model, purpose, prompt_tokens, completion_tokens,
                    cached_tokens, latency_ms, context_breakdown, ephemeral)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (session_id, model, purpose, prompt_tokens, completion_tokens,
                 cached_tokens, latency_ms,
                 psycopg2.extras.Json(context_breakdown or {}), ephemeral),
            )
            row_id = cur.fetchone()[0]
        conn.commit()
        return row_id
    finally:
        self._pool.putconn(conn)

def record_agent_context_event(
    self, session_id: str, event: str,
    tokens: int = 0, latency_ms: int = 0,
    detail: dict | None = None,
) -> int:
    conn = self._pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO agent_context_events
                   (session_id, event, tokens, latency_ms, detail)
                   VALUES (%s, %s, %s, %s, %s)
                   RETURNING id""",
                (session_id, event, tokens, latency_ms,
                 psycopg2.extras.Json(detail or {})),
            )
            row_id = cur.fetchone()[0]
        conn.commit()
        return row_id
    finally:
        self._pool.putconn(conn)
```

- [ ] **Step 5: Update lifecycle DDL assertions**

In `tests/test_postgres_lifecycle.py::TestInitSchema::test_init_when_schema_exists`:
- change `assert len(ddl_calls) == 9` to `assert len(ddl_calls) == 11`;
- add assertions for `agent_usage` and `agent_context_events`.

Run: `uv run pytest tests/test_agent_db.py tests/test_postgres_lifecycle.py -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add storage/postgres.py tests/test_agent_db.py tests/test_postgres_lifecycle.py
git commit -m "feat(agent): add minimal usage and context event observation tables"
```

---

### Task 2: Observability helpers and observer class

**Files:**
- Create: `agent/observability.py`
- Modify: `agent/data.py`（`Context` 增加 `observer` 字段）
- Test: `tests/test_agent_observability.py`

**Interfaces:**
- Consumes: `agent.data.Context`, `Message`, `MemoryBlock`, `split_turns`, `turn_text`, `_render_turn`.
- Produces:
  - `estimate_tokens(text: str | None) -> int`
  - `extract_usage(ai: Any) -> dict`（`prompt_tokens/completion_tokens/cached_tokens/total_tokens`）
  - `context_breakdown(ctx: Context, tool_schemas: list[dict] | None = None) -> dict[str, int]`，固定 keys：`system/tools/facts/blocks/top_n_raw/retrieval/current/total`
  - `UsageObserver(db: Any | None)`，方法：
    - `async record_usage(self, ctx: Context, *, purpose: str, model: str, usage: dict, latency_ms: int, context_breakdown: dict | None = None) -> None`
    - `async record_event(self, ctx: Context, event: str, *, tokens: int = 0, latency_ms: int = 0, detail: dict | None = None) -> None`
  - 两个方法都 `try/except Exception` 只 `logger.warning`，不向外抛。

- [ ] **Step 1: Write failing observability tests**

Create `tests/test_agent_observability.py`:

```python
import pytest
from agent.data import Context, MemoryBlock, Message
from agent.observability import (
    UsageObserver, context_breakdown, estimate_tokens, extract_usage,
)

class FakeDB:
    def __init__(self):
        self.usage = []
        self.events = []
    def record_agent_usage(self, *args):
        self.usage.append(args)
        return len(self.usage)
    def record_agent_context_event(self, *args):
        self.events.append(args)
        return len(self.events)

def test_estimate_tokens_cjk_and_ascii():
    assert estimate_tokens(None) == 0
    assert estimate_tokens("你好") == 2
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("你好abcd") == 3

def test_context_breakdown_keeps_components_and_no_mutation():
    ctx = Context(
        system_prompt="system prompt",
        memories=[MemoryBlock(title="用户画像", content="偏好价值投资")],
        raw_turns=2,
    )
    ctx.messages = [
        Message(role="user", content="q1"),
        Message(role="assistant", content="a1"),
        Message(role="user", content="q2"),
        Message(role="assistant", content="a2"),
        Message(role="user", content="now"),
    ]
    before = len(ctx.messages)
    b = context_breakdown(ctx, [{"name": "tool", "description": "desc"}])
    assert set(b) == {"system", "tools", "facts", "blocks", "top_n_raw", "retrieval", "current", "total"}
    assert b["system"] > 0 and b["tools"] > 0 and b["facts"] > 0
    assert b["top_n_raw"] > 0 and b["current"] > 0
    assert b["blocks"] == 0 and b["retrieval"] == 0
    assert b["total"] == sum(v for k, v in b.items() if k != "total")
    assert len(ctx.messages) == before

@pytest.mark.asyncio
async def test_observer_records_and_swallows_errors():
    db = FakeDB()
    obs = UsageObserver(db)
    ctx = Context(session_id="94", persist=False)
    await obs.record_usage(ctx, purpose="chat", model="deepseek-flash",
                           usage={"prompt_tokens": 10, "completion_tokens": 2,
                                  "cached_tokens": 3}, latency_ms=5,
                           context_breakdown={"total": 10})
    assert db.usage[0][0] == "94"
    assert db.usage[0][2] == "chat"
    assert db.usage[0][8] is True  # ephemeral = not persist
    await obs.record_event(ctx, "compaction", tokens=100, latency_ms=7,
                           detail={"summarize_calls": 1})
    assert db.events[0][1] == "compaction"

    class Boom:
        def record_agent_usage(self, *a): raise RuntimeError("db down")
        def record_agent_context_event(self, *a): raise RuntimeError("db down")
    await UsageObserver(Boom()).record_usage(ctx, purpose="chat", model="m",
        usage={"prompt_tokens": 1, "completion_tokens": 1, "cached_tokens": 0},
        latency_ms=1)
    await UsageObserver(Boom()).record_event(ctx, "compaction")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_agent_observability.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'agent.observability'`.

- [ ] **Step 3: Implement `agent/observability.py` + `Context.observer`**

`estimate_tokens`: CJK chars count 1 token each，其他字符 `ceil(len/4)`；`extract_usage` 从 `usage_metadata` 取 `input_tokens/output_tokens`，cached 取 `input_token_details.cache_read`，若无则从 `response_metadata.token_usage.prompt_cache_hit_tokens` 取，缺省 0。

`context_breakdown`：按 `_build_llm_messages` 同样口径计算并返回上述固定 keys；`facts` 是所有 `ctx.memories` 的 `## title\ncontent` 估算和；`top_n_raw` 是 `turns[-raw_turns:][:-1]` 的 `_render_turn` 估算和；`current` 是最后一轮消息的 content/tool_calls/reasoning 估算和；不修改 ctx。`blocks/retrieval` 固定 0（P0-0 当前实现没有这两个块）。

`UsageObserver` 用 `asyncio.to_thread` 调 `db.record_agent_usage` / `record_agent_context_event`；`ephemeral = not getattr(ctx, "persist", True)`；任何异常只 `logger.warning("agent observation failed: %s", e)`。

`agent/data.py::Context` 增加：

```python
observer: Any | None = None
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_agent_observability.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add agent/observability.py agent/data.py tests/test_agent_observability.py
git commit -m "feat(agent): add token estimation and usage observer helpers"
```

---

### Task 3: Wire chat/tool observation into executor and agents

**Files:**
- Modify: `agent/executor.py`（`_react_step`、`_loop_stream`、`_execute_tool`）
- Modify: `agent/agent.py`（`DefaultAgent.__init__`、`_make_ctx`）
- Modify: `agent/factory.py`（`AgentFactory.build` 注入 `UsageObserver`）
- Test: `tests/test_agent_observability.py`（新增 fake observer + executor/agent 测试）

**Interfaces:**
- Consumes: Task 2 的 `UsageObserver`, `context_breakdown`, `extract_usage`, `estimate_tokens`；现有 `ReActExecutor`、`DefaultAgent`、`AgentFactory`。
- Produces:
  - `DefaultAgent.__init__(..., observer: Any | None = None)`；`ctx.observer = self._observer`
  - executor 每次 chat 调用产生一条 `agent_usage` row（`purpose='chat'`）；每次工具结果产生一条 `agent_context_events` row（`event='tool_result'`）
  - 所有 observer 调用失败只 warn，不影响原执行路径。

- [ ] **Step 1: Write failing wiring tests**

Add to `tests/test_agent_observability.py`:

```python
class RecordingObserver(UsageObserver):
    def __init__(self):
        self.usage_calls = []
        self.event_calls = []
    async def record_usage(self, ctx, **kwargs):
        self.usage_calls.append((ctx, kwargs))
    async def record_event(self, ctx, event, **kwargs):
        self.event_calls.append((ctx, event, kwargs))

@pytest.mark.asyncio
async def test_react_step_records_chat_usage():
    from langchain_core.messages import AIMessage
    from agent.executor import ReActExecutor
    from agent.memory import NullMemory
    class Client:
        async def chat(self, **kwargs):
            return AIMessage(content="answer", usage_metadata={
                "input_tokens": 123, "output_tokens": 45,
                "total_tokens": 168,
                "input_token_details": {"cache_read": 20},
            })
    class Hub:
        def get(self, name): return Client()
        def get_model_version(self, name): return "deepseek-flash"
    obs = RecordingObserver()
    ctx = Context(user_input="hi", system_prompt="sys", observer=obs)
    ex = ReActExecutor(brain=Hub(), memory=NullMemory())
    await ex._react_step(ctx, Client(), [{"name": "t"}], "deepseek-flash")
    assert len(obs.usage_calls) == 1
    _, kw = obs.usage_calls[0]
    assert kw["purpose"] == "chat"
    assert kw["usage"]["prompt_tokens"] == 123
    assert kw["usage"]["completion_tokens"] == 45
    assert kw["usage"]["cached_tokens"] == 20
    assert kw["context_breakdown"]["total"] > 0

@pytest.mark.asyncio
async def test_stream_records_one_chat_usage():
    from langchain_core.messages import AIMessageChunk
    from agent.executor import ReActExecutor
    from agent.memory import NullMemory
    class Hub:
        def get(self, name): return self
        def get_model_version(self, name): return "deepseek-flash"
        async def chat_stream(self, messages, **kwargs):
            yield AIMessageChunk(content="hi")
            yield AIMessageChunk(content="", usage_metadata={
                "input_tokens": 11, "output_tokens": 2, "total_tokens": 13,
            })
    obs = RecordingObserver()
    ctx = Context(user_input="hi", observer=obs)
    ex = ReActExecutor(brain=Hub(), memory=NullMemory())
    _ = [x async for x in ex.run_stream(ctx)]
    assert len(obs.usage_calls) == 1
    assert obs.usage_calls[0][1]["usage"]["prompt_tokens"] == 11

@pytest.mark.asyncio
async def test_tool_result_records_event():
    from agent.executor import ReActExecutor
    from agent.memory import NullMemory
    class Tools:
        def get_schemas(self): return []
        async def execute(self, name, args, running_mode="normal"):
            return "tool output " * 10
    obs = RecordingObserver()
    ctx = Context(user_input="hi", observer=obs)
    ex = ReActExecutor(brain=None, memory=NullMemory(), tools=Tools())
    await ex._execute_tool({"name": "t", "args": {}, "id": "c1"}, ctx)
    assert obs.event_calls[-1][1] == "tool_result"
    assert obs.event_calls[-1][2]["detail"]["name"] == "t"
    assert obs.event_calls[-1][2]["tokens"] > 0
```

流式测试模拟真实 provider：只在最后一个 chunk 携带 usage_metadata，因此聚合后的 `prompt_tokens` 为 11；断言恰好一条 usage 记录是必须的不变量。再添加 `test_default_agent_ctx_gets_observer`：用 `DefaultAgent(..., observer=obs)` 并 `await agent._make_ctx(...)`，断言 `ctx.observer is obs`。

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_agent_observability.py -q -k 'react_step or stream or tool_result or observer'`
Expected: FAIL because executor/DefaultAgent have no observer wiring.

- [ ] **Step 3: Implement executor wiring**

In `agent/executor.py`:
- `_react_step`: record `started = time.monotonic()` immediately before `_call_llm`; after `ai` returns (and after hooks), call `await _record_chat_call(ctx, ai, tool_schemas, started, model_version)`。
- `_loop_stream`: record `started` immediately before entering the retry/`chat_stream` loop; after `agg` is available and before any return/append, when `agg is not None` call `await _record_chat_call(ctx, agg, tool_schemas, started, model_version)`。不得在 `CancelledError` 或重试失败时记录；每个 step 只记录一次。
- Add module helper:

```python
async def _record_chat_call(ctx, ai, tool_schemas, started, model_version):
    if getattr(ctx, "observer", None) is None:
        return
    from .observability import context_breakdown, extract_usage
    await ctx.observer.record_usage(
        ctx, purpose="chat", model=model_version,
        usage=extract_usage(ai),
        latency_ms=int((time.monotonic() - started) * 1000),
        context_breakdown=context_breakdown(ctx, tool_schemas),
    )
```

- `_execute_tool`: after `tool_msg` is built (before hooks or after hooks), if `ctx.observer is not None`: `await ctx.observer.record_event(ctx, "tool_result", tokens=estimate_tokens(content), detail={"name": name, "success": tr.success, "retries": tr.retries, "timing_ms": tr.timing_ms, "content_chars": len(content)})`。

- [ ] **Step 4: Implement DefaultAgent/Factory wiring**

`agent/agent.py::DefaultAgent.__init__` add `observer=None`, store `self._observer = observer`; `_make_ctx` pass `observer=self._observer`.

`agent/factory.py::AgentFactory.build`:
```python
from .observability import UsageObserver
observer = UsageObserver(self._db)
...
DefaultAgent(..., observer=observer)
```
（已有 `executor` 不变；observer 走 ctx，不需要改 ReActExecutor 构造器。）

- [ ] **Step 5: Run tests**

Run: `uv run pytest tests/test_agent_observability.py tests/test_agent_agent.py tests/test_agent_factory.py -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add agent/executor.py agent/agent.py agent/factory.py tests/test_agent_observability.py
git commit -m "feat(agent): record chat and tool usage observations"
```

---

### Task 4: Record current compression behavior and summary LLM usage

**Files:**
- Modify: `agent/data.py`（`Context.compress()`、`current_ctx` ContextVar）
- Modify: `agent/factory.py`（`_build_summarizer` 记录 summarize usage）
- Test: `tests/test_agent_observability.py`（compression event tests + summarize usage test）

**Interfaces:**
- Consumes: Task 2 observer (`ctx.observer.record_event/record_usage`)、现有 `_build_summarizer`。
- Produces:
  - `agent.data.current_ctx: ContextVar[Context | None]`（`Context.compress` 调 summarize 前 set、finally reset）
  - `Context.compress()` 触发时写 `agent_context_events` `event="compaction"`，detail 含 `size/threshold_tokens/target_tokens/total_turns/raw_turns_before/raw_turns_after/summarized_before/summarized_after/summarize_calls/summarize_error`；
  - `_build_summarizer` 在每次 summary 调用后写一条 `agent_usage` `purpose="summarize"`（session_id/ephemeral 来自 current_ctx）。

- [ ] **Step 1: Write failing compression tests**

Add to `tests/test_agent_observability.py`:

```python
@pytest.mark.asyncio
async def test_compress_records_compaction_event():
    obs = RecordingObserver()
    async def summarize(old, texts):
        return "summary"
    ctx = Context(
        user_input="hi", session_id="94", max_context_tokens=1000,
        summarize=summarize, window_size=2, min_window=1,
        compress_threshold=0.9, compress_target=0.1, observer=obs,
    )
    ctx.last_input_tokens = 950
    ctx.messages = [
        Message(role="user", content="q1"),
        Message(role="assistant", content="a1"),
        Message(role="user", content="q2"),
        Message(role="assistant", content="a2"),
        Message(role="user", content="q3"),
        Message(role="assistant", content="a3"),
    ]
    await ctx.compress()
    assert len(obs.event_calls) == 1
    _, event, kw = obs.event_calls[0]
    assert event == "compaction"
    assert kw["detail"]["summarize_calls"] == 1
    assert kw["detail"]["summarize_error"] is False
    assert kw["tokens"] == 950

@pytest.mark.asyncio
async def test_compress_no_event_under_threshold():
    obs = RecordingObserver()
    ctx = Context(user_input="hi", max_context_tokens=1000,
                  compress_threshold=0.9, observer=obs)
    ctx.last_input_tokens = 100
    await ctx.compress()
    assert obs.event_calls == []
```

Add to `tests/test_agent_observability.py`:

```python
@pytest.mark.asyncio
async def test_build_summarizer_records_summarize_usage():
    from langchain_core.messages import AIMessage
    from agent.factory import _build_summarizer

    class Client:
        async def chat(self, **kwargs):
            return AIMessage(content="summary", usage_metadata={
                "input_tokens": 50, "output_tokens": 7, "total_tokens": 57,
            })
    class Hub:
        def get(self, name): return Client()
        def get_model_version(self, name): return "deepseek-flash"

    obs = RecordingObserver()
    ctx = Context(
        user_input="hi", session_id="94", max_context_tokens=1000,
        summarize=_build_summarizer(Hub()), window_size=2, min_window=1,
        compress_threshold=0.9, compress_target=0.1, observer=obs,
    )
    ctx.last_input_tokens = 950
    ctx.messages = [
        Message(role="user", content="q1"),
        Message(role="assistant", content="a1"),
        Message(role="user", content="q2"),
        Message(role="assistant", content="a2"),
        Message(role="user", content="q3"),
        Message(role="assistant", content="a3"),
    ]
    await ctx.compress()
    summaries = [kw for _, kw in obs.usage_calls if kw["purpose"] == "summarize"]
    assert len(summaries) == 1
    assert summaries[0]["usage"]["prompt_tokens"] == 50
    assert summaries[0]["usage"]["completion_tokens"] == 7
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_agent_observability.py -q -k 'compress or summarize'`
Expected: FAIL because no compaction/summary observations exist.

- [ ] **Step 3: Implement `Context.compress()` instrumentation**

Add module-level in `agent/data.py`:

```python
from contextvars import ContextVar
current_ctx: ContextVar[Context | None] = ContextVar("current_ctx", default=None)
```

In `Context.compress()`:
- Keep all existing decision branches and summary logic unchanged.
- Save `raw_before`, `summarized_before`, `total_turns = len(turns)`, `window_start = window`, `started = time.monotonic()`, `summary_calls = 0`, `summarize_error = False`.
- Before every `await self.summarize(...)`: `tok = current_ctx.set(self)`；after await `current_ctx.reset(tok)` in a `finally` block（summarize 抛异常也必须 reset）；increment `summary_calls` in `finally` for each actual attempt；set `summarize_error=True` in existing `except Exception`.
- After `self._sync_summary_block()` at the end, if `self.observer is not None`, `await self.observer.record_event(self, "compaction", tokens=size, latency_ms=int((time.monotonic()-started)*1000), detail={...})` with the keys listed in Interfaces.
- `size < threshold` branch returns before recording event; `summarize is None` branch records `compaction` with `no_summarizer=True` (no summarize calls) then returns with existing `raw_turns = window_size` behavior.

- [ ] **Step 4: Implement `_build_summarizer` summary usage**

In `agent/factory.py::_build_summarizer`, import `current_ctx` from `.data` and `extract_usage` from `.observability`; after `ai = await hub.get("default").chat(...)`:
```python
ctx = current_ctx.get()
if ctx is not None and getattr(ctx, "observer", None) is not None:
    await ctx.observer.record_usage(
        ctx, purpose="summarize",
        model=hub.get_model_version("default") or "default",
        usage=extract_usage(ai),
        latency_ms=int((time.monotonic() - started) * 1000),
    )
```
Keep return `_chunk_text(ai)` unchanged.

- [ ] **Step 5: Run tests**

Run: `uv run pytest tests/test_agent_observability.py tests/test_agent_agent.py tests/test_agent_factory.py -q`
Expected: PASS; existing compression tests all remain green.

- [ ] **Step 6: Commit**

```bash
git add agent/data.py agent/factory.py tests/test_agent_observability.py
git commit -m "feat(agent): record compression events and summarize usage"
```

---

### Task 5: Baseline report script

**Files:**
- Create: `agent/baseline_report.py`
- Create: `scripts/agent_baseline_report.py`
- Test: `tests/test_agent_baseline_report.py`

**Interfaces:**
- Consumes: `estimate_tokens`；`PostgreSQL.get_conn()`；表 `agent_usage` / `agent_context_events` / `agent_messages`。
- Produces:
  - `percentile(values: list[int], p: float) -> int`
  - `summarize_usage(rows: list[dict]) -> dict`
  - `summarize_events(rows: list[dict]) -> dict`
  - `render_report(usage_rows, event_rows, message_rows, *, days: int) -> str`
  - `scripts/agent_baseline_report.py --days 7 [--out path]`，开始和结束均连接/关闭 DB，输出 Markdown。

- [ ] **Step 1: Write failing report tests**

Create `tests/test_agent_baseline_report.py`:

```python
from agent.baseline_report import (
    percentile, render_report, summarize_events, summarize_usage,
)

def test_percentile_handles_empty_and_values():
    assert percentile([], 0.5) == 0
    assert percentile([10, 20, 30], 0.5) == 20
    assert percentile([10, 20, 30], 0.95) == 30

def test_summarize_usage_groups_purpose_and_percentiles():
    rows = [
        {"purpose": "chat", "prompt_tokens": 100, "completion_tokens": 10,
         "cached_tokens": 0, "latency_ms": 50, "ephemeral": False,
         "context_breakdown": {"system": 10, "tools": 20, "facts": 5,
                                "blocks": 0, "top_n_raw": 15,
                                "retrieval": 0, "current": 50, "total": 100}},
        {"purpose": "summarize", "prompt_tokens": 50, "completion_tokens": 20,
         "cached_tokens": 0, "latency_ms": 30, "ephemeral": False,
         "context_breakdown": {}},
    ]
    stats = summarize_usage(rows)
    assert stats["calls"] == 2
    assert stats["by_purpose"]["chat"]["calls"] == 1
    assert stats["by_purpose"]["summarize"]["calls"] == 1
    assert stats["prompt_p95"] == 100
    assert stats["breakdown_avg"]["total"] == 50.0

def test_summarize_events_counts_compaction_and_tool_result():
    rows = [
        {"event": "compaction", "tokens": 950, "latency_ms": 20,
         "detail": {"summarize_calls": 1, "summarize_error": False}},
        {"event": "tool_result", "tokens": 300, "latency_ms": 5,
         "detail": {"name": "search_news", "success": True}},
    ]
    stats = summarize_events(rows)
    assert stats["by_event"]["compaction"]["calls"] == 1
    assert stats["by_event"]["tool_result"]["calls"] == 1
    assert stats["compaction_tokens_p95"] == 950

def test_render_report_contains_required_sections():
    report = render_report([], [], [], days=7)
    assert "Agent 基线报告" in report
    assert "Chat usage" in report
    assert "Compression" in report
    assert "Tool result" in report
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_agent_baseline_report.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'agent.baseline_report'`.

- [ ] **Step 3: Implement aggregation functions**

`percentile` nearest-rank (empty → 0); `summarize_usage` returns keys `calls`, `total_prompt_tokens`, `total_completion_tokens`, `total_cached_tokens`, `prompt_p50/p90/p95/max`, `by_purpose`（每组 calls/tokens/latency/percentile）, `ephemeral_calls`, `breakdown_avg`（所有 `context_breakdown` 中数值键的平均，空为 0）；`summarize_events` returns `calls`, `by_event`（calls/tokens/latency）, `compaction_tokens_p95`, `tool_result_tokens_p95`；`render_report` 输出 Markdown，包含标题 `Agent 基线报告（最近 {days} 天）`、`Chat usage`、`Compression`、`Tool result`、`History`（message rows 的 session/消息长度分布）。

- [ ] **Step 4: Implement script `scripts/agent_baseline_report.py`**

Connect using `load_config("config/config.yaml")` + `PostgreSQL`; query:
- `agent_usage` rows since `NOW() - (%s || ' days')::interval`；
- `agent_context_events` rows since same；
- `agent_messages` rows `(session_id, role, content)` for history distribution，SQL 带 `WHERE created_at >= NOW() - (%s || ' days')::interval ORDER BY created_at DESC LIMIT 50000`（避免全量拉正文；调用 `estimate_tokens` 计算 token）。
Print `render_report(...)` to stdout; if `--out` given write file; always `pg.close()` in `finally`.

- [ ] **Step 5: Run tests + script smoke with no data**

Run: `uv run pytest tests/test_agent_baseline_report.py -q`
Expected: PASS.
Run: `uv run python scripts/agent_baseline_report.py --days 1 --out /tmp/agent_baseline.md`
Expected: exit 0, file contains `Agent 基线报告`（若 DB 暂不可用，记录失败原因并在本任务报告；不得伪造成通过）。

- [ ] **Step 6: Commit**

```bash
git add agent/baseline_report.py scripts/agent_baseline_report.py tests/test_agent_baseline_report.py
git commit -m "feat(agent): add baseline usage report script"
```

---

## Self-Review

- **Spec coverage:** P0-0 最小 schema（Task 1）、最小 usage/事件观测（Task 2-4）、当前压缩行为/摘要成本（Task 4）、工具结果/单轮/会话长度基线（Task 5）、真实数据采集入口（Task 5 script）；不改压缩/注入/记忆行为（Global Constraints）。验收前需实际采集窗口后由阿梁产出《基线报告》，再确认是否进入 P0 最终参数。
- **Type consistency:** `Context.observer` 为 Task 2 定义；`UsageObserver.record_usage/record_event` 签名在 Task 2 固定，Task 3/4 使用同一签名；`current_ctx` 在 Task 4 定义；PostgreSQL 方法名在 Task 1 固定，Task 2/5 使用。
- **Review Focus 覆盖:** 每条在 Task 2/3/4 有测试或实现约束钉住；流式只记一次、观测失败不影响、ephemeral、context breakdown 不修改 ctx 都有测试。
- **Proportion:** 计划只写签名、精确测试和必要 SQL/算法，不把实现完整抄进计划；worker 可据此逐任务实现并提交。
