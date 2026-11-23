"""Tests for agent/memory.py - MemoryModule hierarchy."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.data import Context, Message
from agent.memory import (
    LongTermMemory,
    Memory,
    NullMemory,
    PgMemoryStorage,
    ShortTermMemory,
)
from tests.conftest_db import capture_sql


# ── Fixtures ──────────────────────────────────────────────────


@pytest.fixture
def mock_db():
    """Mock db with the message/memory queries LongTermMemory touches."""
    db = MagicMock()
    db.get_agent_messages.return_value = []
    db.get_latest_agent_messages.return_value = []
    db.get_recent_memories.return_value = []
    return db


@pytest.fixture
def mock_mem_storage():
    """Mock MemoryStorage with async search/save."""
    storage = MagicMock()
    storage.search = AsyncMock(return_value=[])
    storage.save = AsyncMock(return_value=None)
    return storage


# ── Tests ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_null_memory_noop():
    ctx = Context(user_input="hi", session_id="1")
    m = NullMemory()
    await m.load(ctx)
    assert ctx.messages == []
    await m.save(ctx)  # 不抛


@pytest.mark.asyncio
async def test_short_term_load_from_db(mock_db):
    mock_db.get_agent_messages.return_value = [
        {"role": "user", "content": "old q"},
        {"role": "assistant", "content": "old a"},
    ]
    m = ShortTermMemory(mock_db, window_size=20)
    ctx = Context(session_id="1")
    await m.load(ctx)
    assert len(ctx.messages) == 2
    assert ctx.messages[0].role == "user"
    assert ctx.messages[0].content == "old q"
    mock_db.get_agent_messages.assert_called_once_with(1, None)


@pytest.mark.asyncio
async def test_short_term_load_no_session():
    m = ShortTermMemory(db=None)
    ctx = Context(session_id="")
    await m.load(ctx)
    assert ctx.messages == []


@pytest.mark.asyncio
async def test_short_term_save(mock_db):
    """save 只存 assistant(user 由接口层落库),返回新存条数。"""
    from agent.data import Message

    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1", user_input="q")
    ctx.messages = [Message(role="assistant", content="a")]
    n = await m.save(ctx)
    assert n == 1
    mock_db.save_agent_message.assert_called_once_with(
        1, "assistant", "a", agent_id="0")


@pytest.mark.asyncio
async def test_short_term_save_passes_agent_id(mock_db):
    """save 落库时把构造时的 agent_id 贯通到 save_agent_message。"""
    m = ShortTermMemory(mock_db, agent_id="agent-7")
    ctx = Context(session_id="1", user_input="q")
    m._saved_up_to = 0
    ctx.messages = [Message(role="assistant", content="hi")]
    await m.save(ctx)
    mock_db.save_agent_message.assert_called_once_with(
        1, "assistant", "hi", agent_id="agent-7")


@pytest.mark.asyncio
async def test_short_term_save_incremental_idempotent(mock_db):
    """增量水位:重复 save 无 delta 即 no-op;新消息追加后只写新增 assistant。

    水位是 memory 的私有实例状态(load 建立基线、save 逐条推进),
    freeze 与 _finalize 任意重复调用不重复 INSERT。
    """
    from agent.data import Message

    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1", user_input="q")
    ctx.messages = [Message(role="user", content="q"),
                    Message(role="assistant", content="a1")]
    n = await m.save(ctx)            # _finalize:写 a1(跳过 user)
    assert n == 1
    assert await m.save(ctx) == 0    # freeze 重调:无 delta,no-op
    mock_db.save_agent_message.assert_called_once_with(
        1, "assistant", "a1", agent_id="0")

    # 新一轮消息追加后,只写新增 assistant(跳过 user/tool)
    ctx.messages += [
        Message(role="user", content="q2"),
        Message(role="tool", tool_call_id="c1", content="res", name="t"),
        Message(role="assistant", content="a2"),
    ]
    assert await m.save(ctx) == 1
    assert mock_db.save_agent_message.call_count == 2
    mock_db.save_agent_message.assert_called_with(
        1, "assistant", "a2", agent_id="0")


@pytest.mark.asyncio
async def test_short_term_load_initializes_watermark(mock_db):
    """load 建立水位基线:已加载的历史不被 save 重复写回。"""
    mock_db.get_agent_messages.return_value = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a"},
    ]
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1")
    await m.load(ctx)
    assert m._saved_up_to == 2           # 已加载 = 已在库
    assert await m.save(ctx) == 0
    mock_db.save_agent_message.assert_not_called()


@pytest.mark.asyncio
async def test_short_term_save_partial_failure_retries_remaining(mock_db):
    """多条增量中一条失败:水位停在失败处,重试只补剩余。"""
    from agent.data import Message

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
    assert m._saved_up_to == 1            # a1 已写,水位停在 a2
    assert await m.save(ctx) == 2         # 重试只补 a2/a3
    assert mock_db.save_agent_message.call_count == 4


@pytest.mark.asyncio
async def test_short_term_save_skips_empty_assistant(mock_db):
    """final_output 为空(如异常路径)时跳过,不触发 DB 非空校验。"""
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1", user_input="q")
    n = await m.save(ctx)
    assert n == 0
    mock_db.save_agent_message.assert_not_called()


# ── session_id 类型边界（regression: 会话 title 不更新） ─────────


@pytest.mark.asyncio
async def test_short_term_save_converts_str_session_id_to_int(mock_db):
    """str session_id（来自 WebSocket/Context）应转为 int 传给 DB。

    Regression: ``Context.session_id`` 是 str（WebSocket 调 ``chat_stream``
    时传 ``session_id=str(...)``），但 ``save_agent_message`` 期望 int。
    未转换时 ``session_id < 1`` 对 str 抛 TypeError，被
    ``executor._finalize`` 的 try/except 吞掉，导致 user 消息未落库、
    会话 title 永远停留在"新会话"。
    """
    from agent.data import Message

    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="5", user_input="你好")
    ctx.messages = [Message(role="assistant", content="回复")]
    await m.save(ctx)
    assert mock_db.save_agent_message.call_count == 1  # 仅 assistant
    for call in mock_db.save_agent_message.call_args_list:
        sid = call.args[0]
        assert sid == 5
        assert isinstance(sid, int), f"session_id 应为 int，实际 {type(sid).__name__}"


@pytest.mark.asyncio
async def test_short_term_load_converts_str_session_id_to_int(mock_db):
    """load 同样需把 str session_id 转为 int 传给 get_agent_messages。"""
    mock_db.get_agent_messages.return_value = []
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="5")
    await m.load(ctx)
    mock_db.get_agent_messages.assert_called_once_with(5, None)
    sid = mock_db.get_agent_messages.call_args.args[0]
    assert isinstance(sid, int)


@pytest.mark.asyncio
async def test_short_term_save_skips_non_numeric_session_id(mock_db):
    """非数字 session_id（无法对应 PG SERIAL）时静默降级，不调 DB、不抛。"""
    from agent.data import Message

    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="abc", user_input="你好")
    ctx.messages = [Message(role="assistant", content="回复")]
    await m.save(ctx)  # 不抛
    mock_db.save_agent_message.assert_not_called()


@pytest.mark.asyncio
async def test_short_term_load_skips_non_numeric_session_id(mock_db):
    """非数字 session_id 时 load 静默降级，不调 DB、不抛。"""
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="abc")
    await m.load(ctx)  # 不抛
    mock_db.get_agent_messages.assert_not_called()


# ── LongTermMemory tests ──────────────────────────────────────


@pytest.mark.asyncio
async def test_long_term_load_history_only_loads_transcript(mock_db, mock_mem_storage):
    """load 只还原本会话转写;相关记忆检索已移到 load_turn。"""
    mock_db.get_agent_messages.return_value = [{"role": "user", "content": "q"}]
    mock_mem_storage.search.return_value = [{"memory_type": "fact", "content": "remembered"}]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1")
    ctx = Context(session_id="1", user_input="hi")
    await m.load(ctx)
    assert len(ctx.messages) == 1
    assert ctx.memories == []
    mock_mem_storage.search.assert_not_called()


@pytest.mark.asyncio
async def test_long_load_turn_injects_related_memory(mock_db, mock_mem_storage):
    """load_turn 按本轮输入检索,结果进 ctx.memories(order=10),跨会话搜索。"""
    mock_mem_storage.search.return_value = [{"memory_type": "fact", "content": "remembered"}]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1")
    ctx = Context(session_id="1", user_input="hi")
    await m.load_turn(ctx)
    assert len(ctx.memories) == 1
    assert ctx.memories[0].title == "相关记忆"
    assert ctx.memories[0].source == "memory"
    assert ctx.memories[0].order == 10
    assert "- [fact] remembered" in ctx.memories[0].content
    # 标题由 prompt builder 统一加 "## {title}",块内容不得重复
    assert "## 相关记忆" not in ctx.memories[0].content
    mock_mem_storage.search.assert_awaited_once()
    assert mock_mem_storage.search.await_args.kwargs["session_id"] == ""


@pytest.mark.asyncio
async def test_long_load_turn_clears_stale_block_when_no_results(
        mock_db, mock_mem_storage):
    """本轮检索为空时撤掉上轮遗留块,避免无关问题仍带旧「相关记忆」。"""
    mock_mem_storage.search.return_value = [
        {"memory_type": "fact", "content": "old"}]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1")
    ctx = Context(session_id="1", user_input="hi")
    await m.load_turn(ctx)
    assert any(b.title == "相关记忆" for b in ctx.memories)

    mock_mem_storage.search.return_value = []
    ctx.user_input = "unrelated question"
    await m.load_turn(ctx)
    assert not [b for b in ctx.memories if b.title == "相关记忆"]


@pytest.mark.asyncio
async def test_long_load_turn_replaces_not_piles_up(mock_db, mock_mem_storage):
    """重复轮次同题替换,不累积重复「相关记忆」块。"""
    mock_mem_storage.search.return_value = [{"memory_type": "fact", "content": "first"}]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1")
    ctx = Context(session_id="1", user_input="hi")
    await m.load_turn(ctx)
    mock_mem_storage.search.return_value = [{"memory_type": "fact", "content": "second"}]
    ctx.user_input = "again"
    await m.load_turn(ctx)
    blocks = [b for b in ctx.memories if b.title == "相关记忆"]
    assert len(blocks) == 1
    assert "second" in blocks[0].content
    assert "first" not in blocks[0].content


@pytest.mark.asyncio
async def test_long_term_load_no_user_input(mock_db, mock_mem_storage):
    mock_db.get_agent_messages.return_value = []
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1")
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)
    assert ctx.memories == []


@pytest.mark.asyncio
async def test_long_load_injects_recall_block(mock_db, mock_mem_storage):
    """上一会话回顾进 ctx.memories(order=7),但不污染 ctx.messages。"""
    mock_db.get_agent_messages.return_value = [
        {"role": "user", "content": "this-session"},
    ]
    mock_db.get_latest_agent_messages.return_value = [
        {"session_id": 7, "role": "user", "content": "prev q"},
        {"session_id": 7, "role": "assistant", "content": "prev a"},
    ]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", agent_id="agent-1")
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    blocks = [b for b in ctx.memories if b.title == "上一会话回顾"]
    assert len(blocks) == 1
    assert blocks[0].order == 7
    assert blocks[0].source == "memory"
    assert "用户: prev q" in blocks[0].content
    assert "助手: prev a" in blocks[0].content
    # Review Focus #1: ctx.messages 只含本会话消息
    assert [msg.content for msg in ctx.messages] == ["this-session"]
    mock_db.get_latest_agent_messages.assert_called_once_with("agent-1", 1)


@pytest.mark.asyncio
async def test_long_load_recall_block_truncates_tail(mock_db, mock_mem_storage):
    """超长回顾保尾截断,头部标注省略,尾部保留最新一轮。"""
    mock_db.get_agent_messages.return_value = []
    mock_db.get_latest_agent_messages.return_value = [
        {"session_id": 7, "role": "user", "content": "OLD" * 100},
        {"session_id": 7, "role": "assistant", "content": "NEWEST"},
    ]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", recall_max_chars=50)
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    block = next(b for b in ctx.memories if b.title == "上一会话回顾")
    marker = "…[较早部分已省略]\n"
    assert marker in block.content
    assert block.content.endswith("NEWEST")
    assert len(block.content) <= len(marker) + 50


@pytest.mark.asyncio
async def test_long_load_recall_zero_limit_keeps_full_text(mock_db, mock_mem_storage):
    """recall_max_chars<=0 视为不限:不截断、不加省略标记(避免 [-0:])。"""
    mock_db.get_agent_messages.return_value = []
    mock_db.get_latest_agent_messages.return_value = [
        {"session_id": 7, "role": "user", "content": "x" * 100},
    ]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", recall_max_chars=0)
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    block = next(b for b in ctx.memories if b.title == "上一会话回顾")
    assert "较早部分已省略" not in block.content
    assert block.content == "用户: " + "x" * 100


@pytest.mark.asyncio
async def test_long_load_injects_history_memories_excluding_top1(mock_db, mock_mem_storage):
    """历史记忆块(order=8)排除 top-1 会话,按旧到新渲染。"""
    mock_db.get_agent_messages.return_value = []
    mock_db.get_latest_agent_messages.return_value = [
        {"session_id": 7, "role": "user", "content": "q"},
    ]
    mock_db.get_recent_memories.return_value = [
        {"memory_type": "fact", "content": "fact newer"},
        {"memory_type": "fact", "content": "fact older"},
    ]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", agent_id="a")
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    mock_db.get_recent_memories.assert_called_once_with("m1", 5, "7")
    block = next(b for b in ctx.memories if b.title == "历史记忆")
    assert block.order == 8
    assert "- [fact] fact newer" in block.content
    assert block.content.index("fact older") < block.content.index("fact newer")


@pytest.mark.asyncio
async def test_long_load_no_prior_session_no_blocks(mock_db, mock_mem_storage):
    """无上一会话:回顾/历史块都不追加,exclude_session_id 传 None。"""
    mock_db.get_agent_messages.return_value = []
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1")
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    titles = {b.title for b in ctx.memories}
    assert "上一会话回顾" not in titles
    assert "历史记忆" not in titles
    mock_db.get_recent_memories.assert_called_once_with("m1", 5, None)


@pytest.mark.asyncio
async def test_long_save_is_short_save(mock_db, mock_mem_storage):
    """save 只做转写落库(assistant),不触发任何提炼/记忆写入。"""
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", agent_id="a1")
    ctx = Context(session_id="1", user_input="q")
    ctx.messages = [Message(role="assistant", content="A" * 200)]
    n = await m.save(ctx)

    assert n == 1
    mock_db.save_agent_message.assert_called_once_with(
        1, "assistant", "A" * 200, agent_id="a1")
    mock_mem_storage.save.assert_not_called()


def _mock_pg_db():
    """Fake PostgreSQL whose get_conn()/cursor() chain feeds a capturable cursor."""
    db = MagicMock()
    conn = MagicMock()
    cur = MagicMock()
    db.get_conn.return_value.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchall.return_value = []
    return db, cur


@pytest.mark.asyncio
async def test_long_memory_id_isolation():
    """PgMemoryStorage 把构造的 memory_id 贯通到 search/save 的 SQL 参数。"""
    db, cur = _mock_pg_db()
    store = PgMemoryStorage(db, memory_id="m1")

    await store.search("x")
    _, params = capture_sql(cur)
    assert params[0] == "m1"

    await store.save(session_id="1", content="f")
    _, params = capture_sql(cur)
    assert params[1] == "m1"
