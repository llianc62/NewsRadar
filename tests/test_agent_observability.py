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
    assert db.usage[0][0] == "94"
    assert db.usage[0][2] == "chat"
    assert db.usage[0][8] is True  # ephemeral = not persist
    await obs.record_event(
        ctx, "compaction", tokens=100, latency_ms=7,
        detail={"summarize_calls": 1},
    )
    assert db.events[0][1] == "compaction"

    class Boom:
        def record_agent_usage(self, *a):
            raise RuntimeError("db down")

        def record_agent_context_event(self, *a):
            raise RuntimeError("db down")

    await UsageObserver(Boom()).record_usage(
        ctx, purpose="chat", model="m",
        usage={"prompt_tokens": 1, "completion_tokens": 1, "cached_tokens": 0},
        latency_ms=1,
    )
    await UsageObserver(Boom()).record_event(ctx, "compaction")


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
