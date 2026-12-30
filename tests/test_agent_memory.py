"""Tests for agent/memory.py — P1 injection contract and persistence."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.data import Context, MemoryBlock, Message
from agent.memory import (
    USER_MEMORY_ID,
    LongTermMemory,
    Memory,
    NullMemory,
    PgMemoryStorage,
    ShortTermMemory,
)
from tests.conftest_db import capture_sql


class FakeFacts:
    def __init__(self):
        self.injected = False
        self.calls = []

    async def inject_blocks(self, ctx):
        self.injected = True
        self.calls.append(ctx)
        ctx.memories.append(MemoryBlock(
            title="长期事实", content="- [__user__] 用户偏好价投",
            source="facts", order=5))


@pytest.fixture
def mock_db():
    db = MagicMock()
    db.get_agent_messages.return_value = []
    db.get_recent_memories.return_value = []
    return db


@pytest.mark.asyncio
async def test_null_memory_noop():
    ctx = Context(user_input="hi", session_id="1")
    m = NullMemory()
    await m.load(ctx)
    assert ctx.messages == []
    await m.save(ctx)


@pytest.mark.asyncio
async def test_short_term_load_from_db(mock_db):
    mock_db.get_agent_messages.return_value = [
        {"role": "user", "content": "old q"},
        {"role": "assistant", "content": "old a"},
    ]
    m = ShortTermMemory(mock_db, window_size=20)
    ctx = Context(session_id="1")
    await m.load(ctx)
    assert [x.content for x in ctx.messages] == ["old q", "old a"]
    mock_db.get_agent_messages.assert_called_once_with(1, None)


@pytest.mark.asyncio
async def test_short_term_load_no_session():
    m = ShortTermMemory(db=None)
    ctx = Context(session_id="")
    await m.load(ctx)
    assert ctx.messages == []


@pytest.mark.asyncio
async def test_load_only_injects_facts_not_old_profile_or_summary():
    db = MagicMock()
    db.get_agent_messages.return_value = []
    facts = FakeFacts()
    for cls in (ShortTermMemory, LongTermMemory):
        ctx = Context(session_id="1", agent_id="role-a")
        facts.injected = False
        if cls is ShortTermMemory:
            mem = cls(db, fact_service=facts)
        else:
            mem = cls(db, memory_id="role-a", fact_service=facts)
        await mem.load(ctx)
        assert [b.source for b in ctx.memories] == ["facts"]
        assert facts.injected is True
        assert not any("上一会话小结" in b.title for b in ctx.memories)
        assert not any(b.title == "用户画像" for b in ctx.memories)
        db.get_recent_memories.assert_not_called()


@pytest.mark.asyncio
async def test_memory_save_does_not_inject_related_top5():
    db = MagicMock()
    mock_mem_storage = MagicMock()
    mock_mem_storage.search = AsyncMock(return_value=[
        {"memory_type": "fact", "content": "old related"}])
    facts = FakeFacts()
    mem = LongTermMemory(db, memory_id="m1", fact_service=facts)
    ctx = Context(session_id="1", user_input="hi")
    await mem.load(ctx)
    ctx.messages = [Message(role="assistant", content="a")]
    db.save_agent_message.return_value = 1
    await mem.save(ctx)
    assert not any(b.title == "相关记忆" for b in ctx.memories)
    assert [b.source for b in ctx.memories] == ["facts"]
    mock_mem_storage.search.assert_not_called()


@pytest.mark.asyncio
async def test_fact_inject_failure_degrades(mock_db, caplog):
    class BoomFacts:
        async def inject_blocks(self, ctx):
            raise RuntimeError("facts db down")

    m = ShortTermMemory(mock_db, fact_service=BoomFacts())
    ctx = Context(session_id="1")
    await m.load(ctx)
    assert ctx.messages == []


@pytest.mark.asyncio
async def test_short_term_save(mock_db):
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1", user_input="q")
    ctx.messages = [Message(role="assistant", content="a")]
    assert await m.save(ctx) == 1
    mock_db.save_agent_message.assert_called_once_with(
        1, "assistant", "a", agent_id="0")


@pytest.mark.asyncio
async def test_short_term_save_incremental_idempotent(mock_db):
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1", user_input="q")
    ctx.messages = [Message(role="user", content="q"),
                    Message(role="assistant", content="a1")]
    assert await m.save(ctx) == 1
    assert await m.save(ctx) == 0
    ctx.messages += [
        Message(role="user", content="q2"),
        Message(role="tool", tool_call_id="c1", content="res", name="t"),
        Message(role="assistant", content="a2"),
    ]
    assert await m.save(ctx) == 1
    assert mock_db.save_agent_message.call_count == 2


@pytest.mark.asyncio
async def test_short_term_load_initializes_watermark(mock_db):
    mock_db.get_agent_messages.return_value = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a"},
    ]
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1")
    await m.load(ctx)
    assert m._saved_up_to == 2
    assert await m.save(ctx) == 0


@pytest.mark.asyncio
async def test_short_term_save_partial_failure_retries_remaining(mock_db):
    calls = {"n": 0}

    def flaky(sid, role, content, agent_id="0", model_version=""):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("db hiccup")

    mock_db.save_agent_message.side_effect = flaky
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1")
    ctx.messages = [
        Message(role="assistant", content="a1"),
        Message(role="assistant", content="a2"),
        Message(role="assistant", content="a3"),
    ]
    with pytest.raises(RuntimeError):
        await m.save(ctx)
    assert m._saved_up_to == 1
    assert await m.save(ctx) == 2


@pytest.mark.asyncio
async def test_short_term_save_skips_empty_assistant(mock_db):
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1", user_input="q")
    assert await m.save(ctx) == 0
    mock_db.save_agent_message.assert_not_called()


@pytest.mark.asyncio
async def test_short_term_session_id_bounds(mock_db):
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="5", user_input="你好",
                  messages=[Message(role="assistant", content="回复")])
    await m.save(ctx)
    assert isinstance(mock_db.save_agent_message.call_args.args[0], int)

    m2 = ShortTermMemory(mock_db)
    ctx2 = Context(session_id="abc", user_input="你好",
                   messages=[Message(role="assistant", content="回复")])
    await m2.save(ctx2)
    mock_db.save_agent_message.assert_called_once()


@pytest.mark.asyncio
async def test_short_term_load_filters_tool_rows(mock_db):
    mock_db.get_agent_messages.return_value = [
        {"role": "user", "content": "q"},
        {"role": "tool", "content": "tool row"},
        {"role": "assistant", "content": "a"},
    ]
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1")
    await m.load(ctx)
    assert [msg.role for msg in ctx.messages] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_long_save_is_short_save(mock_db):
    m = LongTermMemory(mock_db, memory_id="m1", agent_id="a1")
    ctx = Context(session_id="1", user_input="q")
    ctx.messages = [Message(role="assistant", content="A")]
    assert await m.save(ctx) == 1
    mock_db.save_agent_message.assert_called_once_with(
        1, "assistant", "A", agent_id="a1")


def _mock_pg_db():
    db = MagicMock()
    conn = MagicMock()
    cur = MagicMock()
    db.get_conn.return_value.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchall.return_value = []
    return db, cur


@pytest.mark.asyncio
async def test_legacy_pg_storage_search_and_save():
    db, cur = _mock_pg_db()
    store = PgMemoryStorage(db, memory_id="m1")
    await store.search("x")
    _, params = capture_sql(cur)
    assert params[0] == [USER_MEMORY_ID, "m1"]
    await store.save(session_id="1", content="f")
    _, params = capture_sql(cur)
    assert params[1] == "m1"


class _RecDB:
    def __init__(self):
        self.saved = []

    def save_agent_message(self, session_id, role, content, agent_id="0"):
        self.saved.append((session_id, role, content, agent_id))


@pytest.mark.asyncio
async def test_save_skips_write_but_advances_watermark():
    mem = ShortTermMemory(_RecDB())
    ctx = Context(session_id="1", persist=False, messages=[
        Message(role="user", content="指令"),
        Message(role="assistant", content="报告"),
    ])
    assert await mem.save(ctx) == 0 and mem._db.saved == []
    assert mem._saved_up_to == 2
    ctx.persist = True
    ctx.messages.append(Message(role="assistant", content="真人回复"))
    assert await mem.save(ctx) == 1
    assert [c for _, _, c, _ in mem._db.saved] == ["真人回复"]


class _RecordingDialogHistory:
    def __init__(self):
        self.begun = []
        self.flushed = []

    async def begin_turn(self, ctx, user_message):
        self.begun.append((ctx, user_message))
        ctx.turn_id = 77
        return 77

    async def flush_turn(self, ctx, messages):
        self.flushed.append((ctx, list(messages)))
        return len(messages)


@pytest.mark.asyncio
async def test_short_term_begin_turn_and_save_delegate_dialog_history():
    cold = _RecordingDialogHistory()
    mem = ShortTermMemory(None, dialog_history=cold, user_id="u1", agent_id="a1")
    assert mem.agent_id == "a1" and mem.user_id == "u1"
    ctx = Context(session_id="1", turn_start_index=0)
    user_msg = Message(role="user", content="q")
    assert await mem.begin_turn(ctx, user_msg) == 77
    ctx.messages = [user_msg, Message(role="assistant", content="a"),
                    Message(role="tool", content="trunc")]
    assert await mem.save(ctx) == 3
    assert cold.flushed[0][1] == ctx.messages
    assert ctx.turn_start_index == 3 and ctx.turn_id is None


@pytest.mark.asyncio
async def test_long_term_forwards_dialog_history_and_user_id():
    cold = _RecordingDialogHistory()
    mem = LongTermMemory(None, memory_id="m1", agent_id="a1",
                         dialog_history=cold, user_id="u1")
    assert mem.agent_id == "a1" and mem.user_id == "u1"
    ctx = Context(session_id="1", turn_start_index=0,
                  messages=[Message(role="user", content="q")])
    assert await mem.save(ctx) == 1
    assert cold.flushed[0][1] == ctx.messages


@pytest.mark.asyncio
async def test_flush_turn_through_dialog_history_writes_user_row_with_agent_id(tmp_path):
    from agent.dialog_history import DialogHistory
    from agent.redaction import Redactor

    class _DB:
        def __init__(self):
            self.calls = []

        def begin_dialog_turn(self, session_id, agent_id, user_id, record):
            self.calls.append(("begin", session_id, agent_id, user_id, record))
            return 5, 501

        def save_dialog_turn(self, session_id, turn_id, agent_id, user_id, records):
            self.calls.append(("save", session_id, turn_id, agent_id, user_id, records))
            return turn_id, [1, 2]

    class _Blob:
        def save(self, data, path, content_type=""):
            return path

        def delete(self, path):
            return True

    db = _DB()
    store = DialogHistory(db, Redactor(), _Blob(), outbox_dir=str(tmp_path))
    mem = LongTermMemory(None, memory_id="role-1",
                         agent_id="role-1", dialog_history=store, user_id="owner")
    ctx = Context(session_id="1", agent_id="role-1", user_id="owner",
                  turn_start_index=0)
    user_msg = Message(role="user", content="hello")
    await mem.begin_turn(ctx, user_msg)
    ctx.messages = [user_msg, Message(role="assistant", content="hi")]
    await mem.save(ctx)
    begin_call, save_call = db.calls
    assert begin_call[0] == "begin"
    assert begin_call[1:4] == (1, "role-1", "owner")
    assert save_call[0] == "save"
    assert save_call[1:5] == (1, 5, "role-1", "owner")
    assert [r["role"] for r in save_call[5]] == ["assistant"]
