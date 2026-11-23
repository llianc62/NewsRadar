"""Tests for agent/memory.py - MemoryModule hierarchy."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.data import Context, Message
from agent.memory import (
    LongTermMemory,
    MemoryModule,
    NullMemory,
    PgMemoryStorage,
    ShortTermMemory,
)


# ── Fixtures ──────────────────────────────────────────────────


@pytest.fixture
def mock_db():
    """Mock db with get_agent_messages / save_agent_message."""
    db = MagicMock()
    db.get_agent_messages.return_value = []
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
    mock_db.save_agent_message.assert_called_once_with(1, "assistant", "a")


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
    mock_db.save_agent_message.assert_called_once_with(1, "assistant", "a1")

    # 新一轮消息追加后,只写新增 assistant(跳过 user/tool)
    ctx.messages += [
        Message(role="user", content="q2"),
        Message(role="tool", tool_call_id="c1", content="res", name="t"),
        Message(role="assistant", content="a2"),
    ]
    assert await m.save(ctx) == 1
    assert mock_db.save_agent_message.call_count == 2
    mock_db.save_agent_message.assert_called_with(1, "assistant", "a2")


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
async def test_long_term_load_history_and_memories(mock_db, mock_mem_storage):
    mock_db.get_agent_messages.return_value = [{"role": "user", "content": "q"}]
    mock_mem_storage.search.return_value = [{"memory_type": "fact", "content": "remembered"}]
    m = LongTermMemory(mock_db, mock_mem_storage)
    ctx = Context(session_id="1", user_input="hi")
    await m.load(ctx)
    assert len(ctx.messages) == 1
    assert len(ctx.memories) == 1
    assert ctx.memories[0].source == "memory"
    assert ctx.memories[0].order == 10


@pytest.mark.asyncio
async def test_long_term_load_no_user_input(mock_db, mock_mem_storage):
    mock_db.get_agent_messages.return_value = []
    m = LongTermMemory(mock_db, mock_mem_storage)
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)
    assert ctx.memories == []


@pytest.mark.asyncio
async def test_long_term_load_reinjects_existing_summary(mock_db, mock_mem_storage):
    """activate() 重建 ctx 后,实例持有的旧摘要必须重新注入 memories。

    Regression: activate() 建新 ctx(memories=[]),但 _summary 仍在实例上;
    若续轮未触发压缩,摘要块永远不到 LLM。load 必须补回。
    """
    mock_db.get_agent_messages.return_value = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a"},
    ]
    m = LongTermMemory(mock_db, mock_mem_storage)
    m._summary = "旧摘要"
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    blocks = [b for b in ctx.memories if b.title == "对话摘要"]
    assert len(blocks) == 1
    assert blocks[0].content == "旧摘要"
    assert blocks[0].source == "memory"
    assert blocks[0].order == 5


# ── LongTermMemory.save extraction path (C-1 regression) ──────


@pytest.mark.asyncio
async def test_long_term_save_extracts_on_long_output(mock_db, mock_mem_storage):
    """save() with long assistant output triggers _extract_and_store (fact).

    Regression: ctx.assistant_output was deleted (Task 2), replaced by
    ctx.final_output property.  _should_extract / _extract_and_store /
    _batch_merge must use final_output, not assistant_output.
    """
    from agent.data import Message

    m = LongTermMemory(mock_db, mock_mem_storage)
    ctx = Context(session_id="1", user_input="普通问题")
    ctx.messages = [
        Message(role="assistant", content="A" * 101),  # >100 chars -> _should_extract True
    ]
    await m.save(ctx)
    # _extract_and_store called -> mem_storage.save with memory_type="fact"
    mock_mem_storage.save.assert_awaited_once()
    args = mock_mem_storage.save.call_args
    assert args.kwargs.get("memory_type") == "fact"
    assert args.kwargs.get("session_id") == "1"


@pytest.mark.asyncio
async def test_long_term_save_extracts_on_long_output_no_entity(mock_db, mock_mem_storage):
    """save() with long output triggers extraction even without named entities."""
    from agent.data import Message

    m = LongTermMemory(mock_db, mock_mem_storage)
    ctx = Context(session_id="1", user_input="普通问题没有命名实体")
    ctx.messages = [Message(role="assistant", content="X" * 101)]  # >100 chars
    await m.save(ctx)
    mock_mem_storage.save.assert_awaited_once()
    assert mock_mem_storage.save.call_args.kwargs.get("memory_type") == "fact"


@pytest.mark.asyncio
async def test_long_term_save_no_reextract_when_already_saved(mock_db, mock_mem_storage):
    """freeze 重调(本轮已存)不重复落库、不重复提炼长期记忆。"""
    from agent.data import Message

    m = LongTermMemory(mock_db, mock_mem_storage)
    ctx = Context(session_id="1", user_input="普通问题")
    ctx.messages = [Message(role="assistant", content="A" * 150)]
    await m.save(ctx)   # _finalize: 存 assistant + 提炼
    await m.save(ctx)   # freeze 重调: 幂等跳过,不重复提炼
    assert mock_db.save_agent_message.call_count == 1
    assert mock_mem_storage.save.await_count == 1


@pytest.mark.asyncio
async def test_long_term_save_no_attribute_error(mock_db, mock_mem_storage):
    """Regression: save() must not raise AttributeError for ctx.assistant_output.

    ctx.final_output is a property reading ctx.messages; if _should_extract /
    _extract_and_store / _batch_merge referenced the deleted assistant_output
    field, the error would be swallowed by executor._finalize try/except,
    silently breaking long-term memory extraction.
    """
    from agent.data import Message

    m = LongTermMemory(mock_db, mock_mem_storage)
    ctx = Context(session_id="1", user_input="巴菲特投资苹果")
    ctx.messages = [Message(role="assistant", content="B" * 150)]
    # Must not raise AttributeError
    await m.save(ctx)
    assert not hasattr(ctx, "assistant_output")  # field deleted (spec 2.2)


# ── LongTermMemory.compress (context compression) ──────────────


@pytest.mark.asyncio
async def test_compress_noop_under_threshold(mock_db):
    calls = []

    async def summarize(s, o):
        calls.append(1)
        return ""

    mem = LongTermMemory(mock_db, PgMemoryStorage(mock_db), summarize=summarize,
                         window_size=20, compress_threshold=0.9)
    ctx = Context(session_id="1", max_context_tokens=100000)
    msgs = [Message(role="user", content="hi"),
            Message(role="assistant", content="yo")]
    ctx.messages = msgs
    await mem.compress(ctx)
    # 未超阈值：ctx.messages 原样，summarize 未被调
    assert calls == []
    assert ctx.messages == msgs
    assert ctx.memories == []


@pytest.mark.asyncio
async def test_compress_does_not_mutate_messages(mock_db):
    async def summarize(s, o):
        return "摘要文本"

    mem = LongTermMemory(mock_db, PgMemoryStorage(mock_db), summarize=summarize,
                         window_size=2, min_window=1,
                         compress_threshold=0.9, compress_target=0.1)
    ctx = Context(session_id="1", max_context_tokens=100000)
    ctx.last_input_tokens = 95000  # 触发压缩
    ctx.messages = [
        Message(role="user", content="q1"),
        Message(role="assistant", content="a1", tool_calls=[{"id": "c1"}]),
        Message(role="tool", tool_call_id="c1", name="t", content="结果"),
        Message(role="assistant", content="final1"),
        Message(role="user", content="q2"),
        Message(role="assistant", content="a2"),
        Message(role="user", content="q3"),
        Message(role="assistant", content="a3"),
    ]
    before = ctx.messages
    await mem.compress(ctx)

    # ctx.messages 全量 append-only，内容不变
    assert ctx.messages is before
    assert [m.content for m in ctx.messages] == \
        ["q1", "a1", "结果", "final1", "q2", "a2", "q3", "a3"]
    # summary 写入 ctx.memories、raw_turns 被设为有效窗口
    summaries = [b for b in ctx.memories if b.title == "对话摘要"]
    assert len(summaries) == 1
    assert summaries[0].content == "摘要文本"
    assert summaries[0].source == "memory"
    assert summaries[0].order == 5
    assert ctx.raw_turns == 2

    # 二次压缩不重复追加摘要块（replace 语义）
    await mem.compress(ctx)
    assert len([b for b in ctx.memories if b.title == "对话摘要"]) == 1


@pytest.mark.asyncio
async def test_compress_summarizes_overflow_once(mock_db):
    calls = []

    async def summarize(s, o):
        calls.append((s, len(o)))
        return "摘要"

    mem = LongTermMemory(mock_db, PgMemoryStorage(mock_db), summarize=summarize,
                         window_size=2, min_window=1,
                         compress_threshold=0.9, compress_target=0.1)
    ctx = Context(session_id="1", max_context_tokens=100000)
    ctx.last_input_tokens = 95000  # 触发压缩
    ctx.messages = [
        Message(role="user", content="q1"),
        Message(role="assistant", content="a1"),
        Message(role="user", content="q2"),
        Message(role="assistant", content="a2"),
        Message(role="user", content="q3"),
        Message(role="assistant", content="a3"),
    ]
    await mem.compress(ctx)
    assert calls == [("", 1)]  # 只折一次、只折溢出
    await mem.compress(ctx)     # 再压无新增溢出 → 不再调
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_compress_summary_failure_degrades(mock_db):
    async def boom(s, o):
        raise RuntimeError("llm down")

    mem = LongTermMemory(mock_db, PgMemoryStorage(mock_db), summarize=boom,
                         window_size=2, min_window=1,
                         compress_threshold=0.9, compress_target=0.1)
    ctx = Context(session_id="1", max_context_tokens=100000)
    ctx.last_input_tokens = 95000
    ctx.messages = [
        Message(role="user", content="q1"),
        Message(role="assistant", content="a1"),
        Message(role="user", content="q2"),
        Message(role="assistant", content="a2"),
        Message(role="user", content="q3"),
        Message(role="assistant", content="a3"),
    ]
    await mem.compress(ctx)     # 不抛
    assert mem._summary == ""           # 保留旧摘要(空)
    assert mem._summarized_turns == 0   # 水位移未动
    assert ctx.memories == []           # 无摘要块


@pytest.mark.asyncio
async def test_compress_empty_summary_keeps_turns_in_window(mock_db):
    """空摘要不得推进水位:那些轮必须留在 raw 窗口,不静默丢结论。"""
    async def empty_summarize(s, o):
        return ""

    mem = LongTermMemory(mock_db, PgMemoryStorage(mock_db),
                         summarize=empty_summarize, window_size=2, min_window=1,
                         compress_threshold=0.9, compress_target=0.1)
    ctx = Context(session_id="1", max_context_tokens=100000)
    ctx.last_input_tokens = 95000  # 触发压缩
    for i in range(3):
        ctx.messages += [Message(role="user", content=f"q{i}"),
                         Message(role="assistant", content=f"a{i}")]

    await mem.compress(ctx)

    assert mem._summarized_turns == 0     # 水位未动
    assert ctx.raw_turns == 3             # 全部 3 轮仍在 raw 窗口
    assert not [b for b in ctx.memories if b.title == "对话摘要"]


@pytest.mark.asyncio
async def test_compress_no_gap_after_halving(mock_db):
    """收缩窗口后必须满覆盖:未摘要的轮都在 raw 窗口内(不丢结论)。

    window_size=4 -> halve 到 min_window=2,但只折到 total-4;若 raw_turns
    只用 halve 后的 2,中间 2 轮会消失。修复后 raw_turns 必须等于
    max(window, total - _summarized_turns)。
    """
    calls = []

    async def summarize(s, texts):
        calls.append((s, list(texts)))
        return "摘要"

    mem = LongTermMemory(mock_db, PgMemoryStorage(mock_db), summarize=summarize,
                         window_size=4, min_window=2,
                         compress_threshold=0.9, compress_target=0.1)
    ctx = Context(session_id="1", max_context_tokens=100000)
    ctx.last_input_tokens = 95000  # 触发压缩
    for i in range(6):
        ctx.messages += [Message(role="user", content=f"q{i}"),
                         Message(role="assistant", content=f"a{i}")]

    await mem.compress(ctx)

    # 只折了越过 window=4 的最老 2 轮,且已投影为纯文本(工具结果丢弃)
    assert calls == [("", ["用户: q0\n助手: a0", "用户: q1\n助手: a1"])]
    assert mem._summarized_turns == 2
    # 不变式: 6 轮 - 已摘要 2 轮 = 4 轮必须留在 raw 窗口
    assert ctx.raw_turns == 4
