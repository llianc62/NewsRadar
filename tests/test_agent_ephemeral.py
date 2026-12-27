"""Report round (persist=False) uses an isolated ephemeral Context."""
import pytest

from agent.agent import DefaultAgent
from agent.data import Context, Message
from agent.memory import NullMemory


class FakeExecutor:
    def __init__(self):
        self.contexts = []

    async def run_stream(self, ctx):
        self.contexts.append(ctx)
        ctx.messages.append(Message(role="assistant", content="report"))
        yield "report"


class RecordingMemory(NullMemory):
    def __init__(self):
        self.loads = 0
        self.saves = 0
        self.turns = 0
        self.agent_id = "agent-x"
        self.user_id = "user-y"

    async def load(self, ctx):
        self.loads += 1

    async def save(self, ctx):
        self.saves += 1

    async def begin_turn(self, ctx, user_message):
        self.turns += 1


def _agent(executor=None, memory=None):
    return DefaultAgent(
        config={}, executor=executor or FakeExecutor(),
        memory=memory or RecordingMemory(),
    )


@pytest.mark.asyncio
async def test_ephemeral_chat_does_not_mutate_resident_ctx():
    mem = RecordingMemory()
    ex = FakeExecutor()
    agent = _agent(ex, mem)
    resident = Context(
        session_id="94",
        messages=[Message(role="user", content="q1"),
                  Message(role="assistant", content="a1")],
    )
    agent._ctx = resident
    before = list(resident.messages)

    tokens = [t async for t in agent.chat_stream(
        "report instruction", session_id="94", persist=False)]

    assert tokens == ["report"]
    assert agent._ctx is resident and resident.messages == before
    assert mem.loads == 0 and mem.saves == 0 and mem.turns == 0
    assert ex.contexts[0] is not resident
    assert ex.contexts[0].persist is False


@pytest.mark.asyncio
async def test_ephemeral_chat_without_resident_ctx_leaves_ctx_none():
    mem = RecordingMemory()
    agent = _agent(memory=mem)
    [_ async for _ in agent.chat_stream("report", session_id="94", persist=False)]
    assert agent._ctx is None
    assert mem.loads == 0 and mem.saves == 0


@pytest.mark.asyncio
async def test_ephemeral_chat_uses_empty_summary_and_no_resident_mirror():
    ex = FakeExecutor()
    agent = _agent(ex)
    assert not hasattr(agent, "_ctx_summary")
    assert not hasattr(agent, "_ctx_summarized_turns")

    [_ async for _ in agent.chat_stream("report", session_id="94", persist=False)]

    eph = ex.contexts[0]
    assert eph._summary == "" and eph._summarized_turns == 0
    assert not hasattr(agent, "_ctx_summary")
    assert not hasattr(agent, "_ctx_summarized_turns")


@pytest.mark.asyncio
async def test_real_chat_uses_memory_identity_and_persist_ctx():
    mem = RecordingMemory()
    ex = FakeExecutor()
    agent = _agent(ex, mem)
    [_ async for _ in agent.chat_stream("hello", session_id="94")]
    assert agent._ctx is ex.contexts[0]
    assert agent._ctx.persist is True
    assert agent._ctx.agent_id == "agent-x"
    assert agent._ctx.user_id == "user-y"

    # Ephemeral round leaves the resident ctx untouched.
    resident = agent._ctx
    before = list(resident.messages)
    [_ async for _ in agent.chat_stream("report", session_id="94", persist=False)]
    assert agent._ctx is resident and resident.messages == before

    # Next real round reuses the same resident ctx.
    [_ async for _ in agent.chat_stream("again", session_id="94")]
    assert agent._ctx is resident
