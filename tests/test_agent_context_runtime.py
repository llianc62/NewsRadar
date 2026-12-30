"""P2 Task 5: runtime wiring, compaction scheduling, manual route, guards."""
import asyncio
import dataclasses
import threading
import time
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, AIMessageChunk

from agent.context import ActiveContext, BudgetConfig, TokenCounter
from agent.data import Context, MemoryBlock, Message
from agent.executor import (
    DirectExecutor,
    ReActExecutor,
    _CONTEXT_CAP_RESULT,
)
from agent.memory import NullMemory, ShortTermMemory
from agent.observability import context_breakdown
from agent.tools import Registry
from agent.tools.base import ContextAwareTool, FunctionTool, ToolContext, ToolDef


def _budget(**over):
    context = {
        "working_budget_preset": "128k",
        "fixed_overhead_tokens": 10,
        "target_tokens": 100,
        "summary_max_tokens": 20,
        "max_blocks_per_compaction": 2,
    }
    context.update(over)
    return BudgetConfig.from_config({"context": context})


class StubClient:
    def __init__(self):
        self.last_messages = None
        self.stream = True

    async def chat(self, messages, tools=None, **kwargs):
        self.last_messages = messages
        return AIMessage(content="answer", usage_metadata={
            "input_tokens": 10, "output_tokens": 2, "total_tokens": 12})

    async def chat_stream(self, messages, tools=None, **kwargs):
        self.last_messages = messages
        yield AIMessageChunk(content="hi")


class StubBrain:
    def __init__(self):
        self.client = StubClient()

    def get(self, name):
        return self.client

    def get_model_version(self, name):
        return "stub-model"


class FakeCompactor:
    def __init__(self, await_result=True, wait_event=None):
        self.await_result = await_result
        self.awaited = []
        self.fallback_calls = []
        self.scheduled = []
        self.wait_event = wait_event

    async def await_pending(self, session_id, timeout=30.0):
        self.awaited.append(str(session_id))
        if self.wait_event is not None:
            await self.wait_event.wait()
        return self.await_result

    async def run_compaction(self, session_id, *, user_id="owner",
                             trigger="auto", current_ctx=None):
        self.fallback_calls.append(
            (str(session_id), user_id, trigger, current_ctx))
        return {"triggered": True, "summarized": 0, "merged": 0,
                "evicted": 0, "error": None}

    def maybe_schedule(self, ctx):
        self.scheduled.append(ctx)
        return True


class FakeActive:
    def __init__(self):
        self.build_calls = []

    async def build_messages(self, ctx):
        self.build_calls.append(ctx)
        return [{"role": "user", "content": ctx.user_input}]


class RecordingObserver:
    def __init__(self):
        self.usage = []
        self.events = []

    async def record_usage(self, ctx, **kwargs):
        self.usage.append((ctx, kwargs))

    async def record_event(self, ctx, event, **kwargs):
        self.events.append((ctx, event, kwargs))


def _executor(**kw):
    return ReActExecutor(brain=StubBrain(), memory=NullMemory(), **kw)


@pytest.mark.asyncio
async def test_prepare_waits_pending_and_uses_active_context():
    comp = FakeCompactor()
    active = FakeActive()
    ctx = Context(user_input="新问题", session_id="94", persist=True,
                  active_context=active, compactor=comp,
                  working_budget=_budget())
    ex = _executor()
    await ex.run(ctx)
    assert comp.awaited == ["94"]
    assert active.build_calls and active.build_calls[0] is ctx
    assert comp.scheduled == [ctx]


@pytest.mark.asyncio
async def test_fallback_compaction_runs_when_pending_fails_or_times_out():
    comp = FakeCompactor(await_result=False)
    ctx = Context(user_input="q", session_id="94", persist=True,
                  active_context=FakeActive(), compactor=comp,
                  working_budget=_budget())
    await _executor().run(ctx)
    assert comp.awaited == ["94"]
    assert comp.fallback_calls
    sid, user_id, trigger, passed = comp.fallback_calls[0]
    assert (sid, user_id, trigger, passed) == ("94", "owner", "fallback", ctx)


@pytest.mark.asyncio
async def test_compress_not_called_and_compaction_scheduled_after_finalize():
    class CountingCtx(Context):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.compress_calls = 0

        async def compress(self):
            self.compress_calls += 1

    comp = FakeCompactor()
    ctx = CountingCtx(user_input="q", session_id="94", persist=True,
                      active_context=FakeActive(), compactor=comp,
                      working_budget=_budget())
    await _executor().run(ctx)
    assert ctx.compress_calls == 0
    assert comp.scheduled == [ctx]


@pytest.mark.asyncio
async def test_canceled_turn_still_schedules_compaction():
    class SlowMemory(NullMemory):
        def __init__(self):
            self.save_started = asyncio.Event()

        async def save(self, ctx):
            self.save_started.set()
            await asyncio.sleep(10)

    comp = FakeCompactor()
    mem = SlowMemory()
    ex = ReActExecutor(brain=StubBrain(), memory=mem)
    ctx = Context(user_input="q", session_id="94", persist=True,
                  active_context=FakeActive(), compactor=comp,
                  working_budget=_budget())
    task = asyncio.create_task(ex.run(ctx))
    await asyncio.wait_for(mem.save_started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert comp.scheduled == [ctx]


@pytest.mark.asyncio
async def test_ephemeral_report_does_not_build_blocks_or_compact():
    class BlockDB:
        def __init__(self):
            self.calls = []

        def list_completed_turn_messages(self, *a, **k):
            self.calls.append("completed")
            return []

        def list_context_blocks(self, *a, **k):
            self.calls.append("blocks")
            return []

        def max_context_block_end(self, *a, **k):
            self.calls.append("max_end")
            return None

    db = BlockDB()
    active = ActiveContext(db, _budget(), TokenCounter())
    comp = FakeCompactor()
    ctx = Context(user_input="报告指令", session_id="94", persist=False,
                  active_context=active, compactor=comp,
                  working_budget=_budget())
    out = await _executor().run(ctx)
    assert out == "answer"
    assert db.calls == []
    assert comp.awaited == [] and comp.scheduled == []
    assert comp.fallback_calls == []


@pytest.mark.asyncio
async def test_all_three_llm_build_call_sites_await_active_builder():
    # ReActExecutor non-stream
    active = FakeActive()
    ctx = Context(user_input="q", session_id="94", active_context=active,
                  working_budget=_budget())
    await ReActExecutor(brain=StubBrain(), memory=NullMemory()).run(ctx)
    assert len(active.build_calls) == 1

    # ReActExecutor stream
    active2 = FakeActive()
    ctx2 = Context(user_input="q", session_id="94", active_context=active2,
                   working_budget=_budget())
    _ = [t async for t in ReActExecutor(
        brain=StubBrain(), memory=NullMemory()).run_stream(ctx2)]
    assert len(active2.build_calls) == 1

    # DirectExecutor
    active3 = FakeActive()
    ctx3 = Context(user_input="q", session_id="94", active_context=active3,
                   working_budget=_budget())
    await DirectExecutor(brain=StubBrain(), memory=NullMemory()).run(ctx3)
    assert len(active3.build_calls) == 1


# ── budget guards ───────────────────────────────────────────────


class _RecordingTool(ContextAwareTool):
    def __init__(self, name="t", payload="x", level=1):
        self._name = name
        self._payload = payload
        self._level = level
        self.contexts = []

    @property
    def category(self):
        return "test"

    @property
    def level(self):
        return self._level

    def get_def(self):
        return ToolDef(self._name, "desc", {}, level=self._level)

    async def execute_with_context(self, tool_ctx: ToolContext, **kwargs):
        self.contexts.append(tool_ctx)
        return self._payload


def _tool_registry(*tools):
    reg = Registry()
    for t in tools:
        reg.add_tool(t)
    return reg


@pytest.mark.asyncio
async def test_budget_guard_stops_tool_calls_at_trigger_and_uses_working_budget():
    base = _budget()
    wb = dataclasses.replace(
        base, working_budget_tokens=1000, trigger_tokens=500,
        target_tokens=400, read_max_tokens=200)
    tool = _RecordingTool("normal", payload="x")
    ex = ReActExecutor(brain=StubBrain(), memory=NullMemory(),
                       tools=_tool_registry(tool))
    ctx = Context(user_input="q", last_input_tokens=500, working_budget=wb)
    await ex._execute_tool_calls(
        [{"name": "normal", "args": {}, "id": "c1"}], ctx)
    assert ctx.messages[-1].content == _CONTEXT_CAP_RESULT
    assert tool.contexts == []

    # under trigger -> executes, ToolContext remaining = W - current_estimate
    ctx2 = Context(user_input="q", last_input_tokens=400, working_budget=wb)
    await ex._execute_tool_calls(
        [{"name": "normal", "args": {}, "id": "c2"}], ctx2)
    assert tool.contexts[-1].remaining_budget == 600


@pytest.mark.asyncio
async def test_tool_caps_follow_working_budget_and_read_max_tokens():
    base = _budget()
    wb = dataclasses.replace(
        base, working_budget_tokens=1000, trigger_tokens=500,
        target_tokens=400, read_max_tokens=200)
    long_tool = _RecordingTool("normal", payload="字" * 2000)
    read_tool = _RecordingTool("read_history", payload="字" * 2000)
    ex = ReActExecutor(
        brain=StubBrain(), memory=NullMemory(),
        tools=_tool_registry(long_tool, read_tool))
    ctx = Context(user_input="q", last_input_tokens=400, working_budget=wb)
    await ex._execute_tool_calls(
        [{"name": "normal", "args": {}, "id": "c1"}], ctx)
    assert len(ctx.messages[-1].content) <= 600
    assert long_tool.contexts[-1].remaining_budget == 600

    ctx2 = Context(user_input="q", last_input_tokens=400, working_budget=wb)
    await ex._execute_tool_calls(
        [{"name": "read_history", "args": {}, "id": "c2"}], ctx2)
    assert len(ctx2.messages[-1].content) <= 200
    assert read_tool.contexts[-1].remaining_budget == 200

    # default cap path inside _execute_tool also respects working budget/R_read
    ctx3 = Context(user_input="q", last_input_tokens=400, working_budget=wb)
    msg = await ex._execute_tool(
        {"name": "normal", "args": {}, "id": "c3"}, ctx3)
    assert len(msg.content) <= 600
    ctx4 = Context(user_input="q", last_input_tokens=400, working_budget=wb)
    msg4 = await ex._execute_tool(
        {"name": "read_history", "args": {}, "id": "c4"}, ctx4)
    assert len(msg4.content) <= 200


# ── restart recovery / DB-backed view ───────────────────────────


class ViewDB:
    def __init__(self, rows):
        self.rows = rows
        self.blocks = []
        self.block_calls = []
        self._next = 1

    def list_completed_turn_messages(self, session_id, *,
                                      exclude_turn_id=None):
        return [dict(r) for r in self.rows
                if r.get("turn_id") != exclude_turn_id]

    def max_context_block_end(self, session_id, user_id):
        ends = [b["message_end_id"] for b in self.blocks]
        return max(ends) if ends else None

    def list_context_blocks(self, session_id, user_id, *, active_only=True):
        return [dict(b) for b in self.blocks if b.get("active", True)]

    def insert_raw_context_block(self, session_id, user_id, ordinal,
                                 message_start_id, message_end_id,
                                 turn_start_id, turn_end_id, token_count,
                                 raw_text):
        self.block_calls.append((turn_start_id, turn_end_id))
        blk = {
            "block_id": self._next, "session_id": session_id,
            "user_id": user_id, "ordinal": len(self.blocks),
            "state": "raw", "message_start_id": message_start_id,
            "message_end_id": message_end_id,
            "turn_start_id": turn_start_id, "turn_end_id": turn_end_id,
            "token_count": token_count, "summary": raw_text,
            "source_block_ids": [], "summarizer_version": "",
            "merge_depth": 0, "active": True,
        }
        self._next += 1
        self.blocks.append(blk)
        return dict(blk)


def _turn_rows(tid, interrupted=False):
    filler = "长" * 2500
    return [
        {"id": tid * 10 + 1, "session_id": 1, "turn_id": tid,
         "role": "user", "content": f"问题{tid}{filler}",
         "tool_calls": None, "reasoning": None},
        {"id": tid * 10 + 2, "session_id": 1, "turn_id": tid,
         "role": "assistant", "content": f"答复{tid}{filler}",
         "tool_calls": None, "reasoning": "思考"},
    ]


class _ConcurrentDB(ViewDB):
    """Models the DB advisory-lock + waterline skip in insert_raw."""

    def __init__(self, rows):
        super().__init__(rows)
        self._lock = threading.Lock()
        self.inserted = []

    def max_context_block_end(self, session_id, user_id):
        with self._lock:
            return super().max_context_block_end(session_id, user_id)

    def insert_raw_context_block(self, session_id, user_id, ordinal,
                                 message_start_id, message_end_id,
                                 turn_start_id, turn_end_id, token_count,
                                 raw_text):
        with self._lock:
            time.sleep(0.01)
            end = super().max_context_block_end(session_id, user_id)
            if (end is not None and message_start_id is not None
                    and int(message_start_id) <= int(end)):
                return None
            blk = super().insert_raw_context_block(
                session_id, user_id, ordinal, message_start_id,
                message_end_id, turn_start_id, turn_end_id, token_count,
                raw_text)
            self.inserted.append(blk["block_id"])
            return blk


@pytest.mark.asyncio
async def test_concurrent_materialization_serializes_without_duplicates():
    rows = []
    for tid in (1, 2, 3, 4):
        rows.extend(_turn_rows(tid))
    db = _ConcurrentDB(rows)
    budget = _budget()

    # Two independent ActiveContext instances (separate processes/factories).
    a1 = ActiveContext(db, budget, TokenCounter())
    a2 = ActiveContext(db, budget, TokenCounter())
    ctx1 = Context(user_input="q", session_id="1", turn_id=9, persist=True,
                   messages=[Message(role="user", content="q")])
    ctx2 = Context(user_input="q", session_id="1", turn_id=9, persist=True,
                   messages=[Message(role="user", content="q")])
    await asyncio.gather(a1.build_messages(ctx1), a2.build_messages(ctx2))
    assert len(db.blocks) == 2
    assert [b["turn_start_id"] for b in db.blocks] == [1, 2]
    assert len({(b["message_start_id"], b["message_end_id"])
                for b in db.blocks}) == 2

    # Same ActiveContext re-entrant/concurrent ensure calls also dedupe.
    db2 = _ConcurrentDB(rows)
    active = ActiveContext(db2, budget, TokenCounter())
    ctx = Context(user_input="q", session_id="1", turn_id=9, persist=True,
                  messages=[Message(role="user", content="q")])
    results = await asyncio.gather(
        active.ensure_top_n_blocks(ctx),
        active.ensure_top_n_blocks(ctx),
    )
    assert sorted(results) == [0, 2]
    assert len(db2.blocks) == 2


@pytest.mark.asyncio
async def test_restart_rebuilds_same_view_from_blocks_and_completed_turns():
    rows = []
    for tid in (1, 2, 3, 4):
        rows.extend(_turn_rows(tid))
    db = ViewDB(rows)
    budget = _budget()
    active = ActiveContext(db, budget, TokenCounter())
    ctx1 = Context(user_input="当前问题", session_id="1", turn_id=9,
                   persist=True, messages=[Message(role="user",
                                                    content="当前问题")])
    msgs1 = await active.build_messages(ctx1)
    assert len(db.blocks) == 2
    calls_after_first = len(db.block_calls)

    # simulate daemon restart: new ActiveContext, no duplicate blocks
    active2 = ActiveContext(db, budget, TokenCounter())
    ctx2 = Context(user_input="当前问题", session_id="1", turn_id=9,
                   persist=True, messages=[Message(role="user",
                                                    content="当前问题")])
    msgs2 = await active2.build_messages(ctx2)
    assert len(db.block_calls) == calls_after_first
    assert [m["content"] for m in msgs1] == [m["content"] for m in msgs2]
    joined = "\n".join(str(m.get("content")) for m in msgs2)
    assert "历史阶段摘要" in joined
    assert "问题3" in joined and "答复4" in joined
    assert "当前问题" in msgs2[-1]["content"]


@pytest.mark.asyncio
async def test_interrupted_turns_visible_as_historical_turns():
    rows = _turn_rows(1) + _turn_rows(2, interrupted=True)
    db = ViewDB(rows)
    active = ActiveContext(db, _budget(top_n_turns=1), TokenCounter())
    ctx = Context(user_input="现在", session_id="1", turn_id=9,
                  messages=[Message(role="user", content="现在")])
    msgs = await active.build_messages(ctx)
    joined = "\n".join(str(m.get("content")) for m in msgs)
    assert "问题2" in joined and "答复2" in joined


# ── memory load / factory / observability ───────────────────────


@pytest.mark.asyncio
async def test_memory_load_skips_history_when_active_context_present():
    db = MagicMock()
    db.get_agent_messages.return_value = [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧答复"},
    ]
    mem = ShortTermMemory(db)
    ctx = Context(session_id="1", active_context=object())
    await mem.load(ctx)
    assert ctx.messages == []
    db.get_agent_messages.assert_not_called()

    legacy = Context(session_id="1")
    await mem.load(legacy)
    assert [m.content for m in legacy.messages] == ["旧问题", "旧答复"]


def test_factory_builds_budget_and_context_components_from_context_config():
    from agent.factory import AgentFactory
    from agent.data import AgentDefinition

    db = MagicMock()
    db.get_agent_knowledge.return_value = None
    factory = AgentFactory(
        {"default": {"protocol": "openai", "model": "m", "api_key": "k"}},
        db, Registry(),
        context_config={"working_budget_preset": "96k",
                        "top_n_turns": 1},
    )
    assert factory.budget.working_budget_tokens == 96000
    assert factory.budget.top_n_turns == 1
    agent = factory.build(AgentDefinition(id="a1", name="A", system_prompt="s"))
    assert agent._active_context is factory.active_context
    assert agent._compactor is factory.compactor
    assert agent._working_budget is factory.budget


@pytest.mark.asyncio
async def test_observability_breakdown_uses_active_context_blocks_and_retrieval():
    rows = _turn_rows(1) + _turn_rows(2) + _turn_rows(3)
    db = ViewDB(rows)
    budget = _budget(top_n_turns=1)
    active = ActiveContext(db, budget, TokenCounter())
    ctx = Context(
        user_input="q", session_id="1", turn_id=9, system_prompt="sys",
        memories=[MemoryBlock(title="长期事实", content="用户偏好价值投资")],
        messages=[
            Message(role="user", content="q"),
            Message(role="assistant", content="",
                    tool_calls=[{"name": "search_history", "args": {},
                                 "id": "c1"}]),
            Message(role="tool", tool_call_id="c1", name="search_history",
                    content="历史检索结果"),
            Message(role="assistant", content="答"),
        ],
        working_budget=budget, active_context=active,
    )
    await active.build_messages(ctx)
    b = context_breakdown(ctx, [{"name": "t", "description": "d"}])
    assert set(b) == {"system", "tools", "facts", "blocks", "top_n_raw",
                      "retrieval", "current", "total"}
    assert b["system"] > 0 and b["tools"] > 0 and b["facts"] > 0
    assert b["blocks"] > 0 and b["top_n_raw"] > 0
    assert b["retrieval"] > 0 and b["current"] > 0
    assert b["total"] == sum(v for k, v in b.items() if k != "total")


@pytest.mark.asyncio
async def test_executor_records_active_breakdown_with_blocks():
    rows = _turn_rows(1) + _turn_rows(2) + _turn_rows(3)
    db = ViewDB(rows)
    budget = _budget(top_n_turns=1)
    active = ActiveContext(db, budget, TokenCounter())
    obs = RecordingObserver()
    ctx = Context(
        user_input="q", session_id="1", turn_id=None,
        messages=[Message(role="user", content="q")],
        active_context=active, working_budget=budget, observer=obs,
        persist=True,
    )
    await ReActExecutor(brain=StubBrain(), memory=NullMemory()).run(ctx)
    assert obs.usage
    b = obs.usage[-1][1]["context_breakdown"]
    assert b["blocks"] > 0 and b["total"] > 0


# ── manual compact route ────────────────────────────────────────


class _Compactor:
    def __init__(self):
        self.calls = []

    async def manual_compact(self, session_id, user_id="owner"):
        self.calls.append((session_id, user_id))
        return {"triggered": True, "summarized": 2, "merged": 1,
                "evicted": 0, "error": None}


def _compact_client(row, actor=None, factory=None):
    from web.app import create_app

    db = MagicMock()
    db.get_session_acl_row = MagicMock(return_value=row)
    app = create_app(
        db, {},
        agent_config={"session_handover": {"require_owner": True}},
        agent_factory=factory,
    )
    if actor is not None:
        @app.middleware("http")
        async def set_actor(request, call_next):
            request.state.actor = actor
            return await call_next(request)
    return TestClient(app), db


def test_manual_compact_route_returns_counts():
    comp = _Compactor()

    class Factory:
        compactor = comp

    row = {"id": 94, "user_id": "owner", "owner_agent_id": "0",
           "is_main": False}
    client, _ = _compact_client(row, factory=Factory())
    resp = client.post("/api/agent/sessions/94/compact")
    assert resp.status_code == 200
    assert resp.json() == {
        "triggered": True, "summarized": 2, "merged": 1,
        "evicted": 0, "error": None,
    }
    assert comp.calls == [(94, "owner")]


def test_manual_compact_route_404_and_403():
    comp = _Compactor()

    class Factory:
        compactor = comp

    client, _ = _compact_client(None, factory=Factory())
    assert client.post("/api/agent/sessions/94/compact").status_code == 404

    row = {"id": 2, "user_id": "owner", "owner_agent_id": "0",
           "is_main": False}
    client2, _ = _compact_client(row, actor="intruder", factory=Factory())
    assert client2.post("/api/agent/sessions/2/compact").status_code == 403
    assert comp.calls == []


# ── P4 per-model budget refresh + pre-call window guard ─────────


class _WindowActive:
    def __init__(self):
        self.compacted = False
        self.builds = 0

    async def build_messages(self, ctx):
        self.builds += 1
        if self.compacted:
            return [{"role": "user", "content": "ok"}]
        return [{"role": "user", "content": "字" * 400}]


class _WindowCompactor:
    def __init__(self, active, compact=True):
        self.active = active
        self.compact = compact
        self.awaited = []
        self.runs = []

    async def await_pending(self, session_id, timeout=30.0):
        self.awaited.append(str(session_id))
        return True

    async def run_compaction(self, session_id, *, user_id="owner",
                             trigger="auto", current_ctx=None):
        self.runs.append((str(session_id), user_id, trigger))
        if self.compact:
            self.active.compacted = True
        return {"triggered": True, "error": None}


class _CountingClient:
    def __init__(self):
        self.chat_calls = 0
        self.stream_calls = 0

    async def chat(self, messages, tools=None, **kwargs):
        self.chat_calls += 1
        return AIMessage(content="answer")

    async def chat_stream(self, messages, tools=None, **kwargs):
        self.stream_calls += 1
        yield AIMessageChunk(content="hi")


class _CountingBrain:
    def __init__(self):
        self.client = _CountingClient()

    def get(self, name):
        return self.client

    def get_model_version(self, name):
        return "stub-model"


def _tiny_window_budget():
    base = _budget()
    return dataclasses.replace(
        base, working_budget_tokens=100, trigger_tokens=50,
        target_tokens=40, top_n_max_tokens=20, block_target_tokens=10,
        block_min_tokens=5, model_window_tokens=200,
        reserve_output_tokens=50, reserve_safety_tokens=50)


@pytest.mark.asyncio
async def test_ensure_window_awaits_then_compacts_synchronously_and_rebuilds():
    active = _WindowActive()
    comp = _WindowCompactor(active, compact=True)
    wb = _tiny_window_budget()
    ctx = Context(user_input="q", session_id="94", persist=True,
                  active_context=active, compactor=comp, working_budget=wb)
    ex = ReActExecutor(brain=StubBrain(), memory=NullMemory())
    out = await ex._ensure_window(
        ctx, [{"role": "user", "content": "字" * 400}])
    assert out == [{"role": "user", "content": "ok"}]
    assert comp.awaited == ["94"]
    assert comp.runs == [("94", "owner", "fallback")]


@pytest.mark.asyncio
async def test_call_llm_refuses_over_window_without_request():
    active = _WindowActive()
    comp = _WindowCompactor(active, compact=False)
    wb = _tiny_window_budget()
    ctx = Context(user_input="q", session_id="94", persist=True,
                  active_context=active, compactor=comp, working_budget=wb)
    brain = _CountingBrain()
    ex = ReActExecutor(brain=brain, memory=NullMemory())
    with pytest.raises(Exception) as exc:
        await ex._call_llm(
            brain.client, [{"role": "user", "content": "字" * 400}], None, ctx)
    from agent.executor import ContextWindowError
    assert isinstance(exc.value, ContextWindowError)
    assert "窗口" in str(exc.value) or "window" in str(exc.value)
    assert brain.client.chat_calls == 0
    assert comp.awaited == ["94"] and len(comp.runs) == 1


@pytest.mark.asyncio
async def test_loop_stream_window_guard_prevents_stream_call():
    active = _WindowActive()
    comp = _WindowCompactor(active, compact=False)
    wb = _tiny_window_budget()
    ctx = Context(user_input="q", session_id="94", persist=True,
                  active_context=active, compactor=comp, working_budget=wb)
    brain = _CountingBrain()
    ex = ReActExecutor(brain=brain, memory=NullMemory())
    tokens = []
    async for token in ex.run_stream(ctx):
        tokens.append(token)
    assert brain.client.stream_calls == 0
    assert any("窗口" in t or "window" in t for t in tokens)


@pytest.mark.asyncio
async def test_agent_refreshes_working_budget_on_model_switch():
    from unittest.mock import MagicMock
    from agent.factory import AgentFactory

    models = {
        "default": {"protocol": "openai", "model": "m", "api_key": "k",
                    "context_window_tokens": 1_000_000},
        "quick": {"protocol": "openai", "model": "q", "api_key": "k",
                  "context_window_tokens": 600_000},
        "deep": {"protocol": "openai", "model": "d", "api_key": "k",
                 "context_window_tokens": 2_000_000,
                 "budget": {"working_budget_preset": "192k"}},
    }
    db = MagicMock()
    db.get_agent_knowledge.return_value = None
    factory = AgentFactory(models, db, Registry(),
                           context_config={"working_budget_preset": "128k"})
    agent = factory.build(
        __import__("agent.data", fromlist=["AgentDefinition"]).AgentDefinition(
            id="a1", name="A", system_prompt="s"))
    ctx = await agent._get_or_create_ctx("q", "1", "quick")
    assert ctx.working_budget is factory.budget_for("quick")
    ctx2 = await agent._get_or_create_ctx("q2", "1", "deep")
    assert ctx2 is ctx
    assert ctx2.working_budget is factory.budget_for("deep")
    assert ctx2.max_context_tokens == 192_000
