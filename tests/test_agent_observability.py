import pytest
from agent.data import Context, MemoryBlock, Message
from agent.observability import (
    UsageObserver, context_breakdown, estimate_tokens, extract_usage,
)


class FakeDB:
    def __init__(self):
        self.usage = []
        self.events = []
        self.usage_record = []
        self.event_record = []

    def record_agent_usage(self, *args, **kwargs):
        self.usage.append((args, kwargs))
        self.usage_record.append({
            "session_id": args[0] if args else kwargs.get("session_id"),
            "model": args[1] if len(args) > 1 else kwargs.get("model"),
            "purpose": args[2] if len(args) > 2 else kwargs.get("purpose"),
            "ephemeral": args[8] if len(args) > 8 else kwargs.get("ephemeral"),
            "turn_id": kwargs.get("turn_id"),
            "agent_id": kwargs.get("agent_id"),
            "user_id": kwargs.get("user_id"),
        })
        return len(self.usage)

    def record_agent_context_event(self, *args, **kwargs):
        self.events.append((args, kwargs))
        self.event_record.append({
            "event": args[1] if len(args) > 1 else kwargs.get("event"),
            "turn_id": kwargs.get("turn_id"),
            "agent_id": kwargs.get("agent_id"),
            "user_id": kwargs.get("user_id"),
        })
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
    assert set(b) == {
        "system", "tools", "facts", "blocks", "top_n_raw",
        "retrieval", "current", "total",
    }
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
    await obs.record_usage(
        ctx, purpose="chat", model="deepseek-flash",
        usage={"prompt_tokens": 10, "completion_tokens": 2,
               "cached_tokens": 3},
        latency_ms=5, context_breakdown={"total": 10},
    )
    args, _ = db.usage[0]
    assert args[0] == "94"
    assert args[2] == "chat"
    assert args[8] is True  # ephemeral = not persist

    # Ephemeral rounds write usage only; context events are suppressed.
    await obs.record_event(
        ctx, "compaction", tokens=100, latency_ms=7,
        detail={"summarize_calls": 1},
    )
    assert db.events == []

    persist_ctx = Context(session_id="94", persist=True)
    await obs.record_event(
        persist_ctx, "compaction", tokens=100, latency_ms=7,
        detail={"summarize_calls": 1},
    )
    assert db.events[0][0][1] == "compaction"

    class Boom:
        def record_agent_usage(self, *a, **k):
            raise RuntimeError("db down")

        def record_agent_context_event(self, *a, **k):
            raise RuntimeError("db down")

    await UsageObserver(Boom()).record_usage(
        ctx, purpose="chat", model="m",
        usage={"prompt_tokens": 1, "completion_tokens": 1, "cached_tokens": 0},
        latency_ms=1,
    )
    await UsageObserver(Boom()).record_event(persist_ctx, "compaction")


@pytest.mark.asyncio
async def test_ephemeral_event_is_not_written():
    db = FakeDB()
    obs = UsageObserver(db)
    await obs.record_event(Context(session_id="94", persist=False),
                           "tool_result", tokens=1)
    assert db.events == []


@pytest.mark.asyncio
async def test_usage_passes_turn_agent_and_user_fields():
    db = FakeDB()
    obs = UsageObserver(db)
    ctx = Context(session_id="94", persist=True, agent_id="role-1",
                  user_id="owner", turn_id=3)
    await obs.record_usage(
        ctx, purpose="chat", model="m",
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        latency_ms=1,
    )
    rec = db.usage_record[0]
    assert rec["agent_id"] == "role-1"
    assert rec["turn_id"] == 3
    assert rec["user_id"] == "owner"

    await obs.record_event(ctx, "tool_result", tokens=1)
    ev = db.event_record[0]
    assert ev["agent_id"] == "role-1" and ev["turn_id"] == 3
    assert ev["user_id"] == "owner"


def test_extract_usage_from_metadata_and_fallback():
    from langchain_core.messages import AIMessage

    ai = AIMessage(content="x", usage_metadata={
        "input_tokens": 10, "output_tokens": 3, "total_tokens": 13,
        "input_token_details": {"cache_read": 4},
    })
    assert extract_usage(ai) == {
        "prompt_tokens": 10, "completion_tokens": 3,
        "cached_tokens": 4, "total_tokens": 13,
    }

    fallback = AIMessage(
        content="x",
        response_metadata={"token_usage": {"prompt_cache_hit_tokens": 7}},
    )
    assert extract_usage(fallback)["cached_tokens"] == 7
    assert extract_usage(None) == {
        "prompt_tokens": 0, "completion_tokens": 0,
        "cached_tokens": 0, "total_tokens": 0,
    }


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
        def get(self, name):
            return Client()

        def get_model_version(self, name):
            return "deepseek-flash"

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
        def get(self, name):
            return self

        def get_model_version(self, name):
            return "deepseek-flash"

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
        def get_schemas(self):
            return []

        async def execute(self, name, args, running_mode="normal"):
            return "tool output " * 10

    obs = RecordingObserver()
    ctx = Context(user_input="hi", observer=obs)
    ex = ReActExecutor(brain=None, memory=NullMemory(), tools=Tools())
    await ex._execute_tool({"name": "t", "args": {}, "id": "c1"}, ctx)
    assert obs.event_calls[-1][1] == "tool_result"
    assert obs.event_calls[-1][2]["detail"]["name"] == "t"
    assert obs.event_calls[-1][2]["tokens"] > 0


@pytest.mark.asyncio
async def test_default_agent_ctx_gets_observer():
    from agent.agent import DefaultAgent

    obs = RecordingObserver()
    agent = DefaultAgent(config={}, observer=obs)
    ctx = await agent._make_ctx("hi", "s1", "default")
    assert ctx.observer is obs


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


@pytest.mark.asyncio
async def test_compress_summarize_error_keeps_degrade_and_records_event():
    obs = RecordingObserver()

    async def summarize(old, texts):
        raise RuntimeError("llm down")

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
    assert ctx._summary == ""
    assert ctx._summarized_turns == 0
    assert len(obs.event_calls) == 1
    detail = obs.event_calls[0][2]["detail"]
    assert detail["summarize_error"] is True
    assert detail["summarize_calls"] == 1


@pytest.mark.asyncio
async def test_compress_empty_summary_keeps_degrade_and_records_event():
    obs = RecordingObserver()

    async def summarize(old, texts):
        return ""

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
    assert ctx._summary == ""
    assert ctx._summarized_turns == 0
    assert len(obs.event_calls) == 1
    detail = obs.event_calls[0][2]["detail"]
    assert detail["summarize_error"] is False
    assert detail["summarize_calls"] == 1


@pytest.mark.asyncio
async def test_compress_without_summarizer_records_event():
    obs = RecordingObserver()
    ctx = Context(
        user_input="hi", session_id="94", max_context_tokens=1000,
        window_size=7, compress_threshold=0.9, compress_target=0.1,
        observer=obs,
    )
    ctx.last_input_tokens = 950
    ctx.messages = [
        Message(role="user", content="q1"),
        Message(role="assistant", content="a1"),
    ]
    await ctx.compress()
    assert ctx.raw_turns == 7
    assert len(obs.event_calls) == 1
    detail = obs.event_calls[0][2]["detail"]
    assert detail["no_summarizer"] is True
    assert detail["summarize_calls"] == 0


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
        def get(self, name):
            return Client()

        def get_model_version(self, name):
            return "deepseek-flash"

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
