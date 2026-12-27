"""Tests for agent/memory.py - MemoryModule hierarchy."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.data import Context, Message
from agent.memory import (
    USER_MEMORY_ID,
    LongTermMemory,
    Memory,
    NullMemory,
    PgMemoryStorage,
    ShortTermMemory,
)
from tests.conftest_db import capture_sql


# ── Fixtures ──────────────────────────────────────────────────


def _recent_memories(profile=None, summary=None):
    """按调用参数分派 get_recent_memories：画像查询 vs 小结查询。"""
    def dispatch(memory_id, limit=5, memory_type=None):
        if memory_type == "summary":
            return summary or []
        return profile or []
    return dispatch


@pytest.fixture
def mock_db():
    """Mock db with the message/memory queries LongTermMemory touches."""
    db = MagicMock()
    db.get_agent_messages.return_value = []
    db.get_recent_memories.side_effect = _recent_memories()
    return db


@pytest.fixture
def mock_mem_storage():
    """Mock MemoryStorage with async search/save."""
    storage = MagicMock()
    storage.search = AsyncMock(return_value=[])
    storage.semantic_search = AsyncMock(return_value=[])
    storage.save = AsyncMock(return_value=None)
    return storage


class FakeEmbedding:
    """同步 embed 的可控 fake（真实 EmbeddingClient.embed 也是同步实现）。"""

    def __init__(self, vectors=None, error=None):
        self._vectors = vectors if vectors is not None else [[0.1, 0.2]]
        self._error = error
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        if self._error is not None:
            raise self._error
        return self._vectors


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
async def test_long_load_injects_summary_block(mock_db, mock_mem_storage):
    """上一会话小结进 ctx.memories(order=7),旧会话转写不再注入。"""
    mock_db.get_agent_messages.return_value = [
        {"role": "user", "content": "this-session"},
    ]
    mock_db.get_recent_memories.side_effect = _recent_memories(
        summary=[{"memory_type": "summary", "content": "上次聊了白酒"}])
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", agent_id="agent-1")
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    blocks = [b for b in ctx.memories if b.title == "上一会话小结"]
    assert len(blocks) == 1
    assert blocks[0].order == 7
    assert blocks[0].source == "memory"
    assert blocks[0].content == "上次聊了白酒"
    # ctx.messages 只含本会话消息;旧转写回顾块已废弃
    assert [msg.content for msg in ctx.messages] == ["this-session"]
    assert not [b for b in ctx.memories if b.title == "上一会话回顾"]
    assert mock_db.get_recent_memories.call_args_list[-1].args == (
        "m1", 1, "summary")


@pytest.mark.asyncio
async def test_long_load_truncates_huge_summary(mock_db, mock_mem_storage):
    """超长小结保尾截断,头部标注省略;存库文本不截断(仅注入侧兜底)。"""
    mock_db.get_agent_messages.return_value = []
    mock_db.get_recent_memories.side_effect = _recent_memories(
        summary=[{"memory_type": "summary", "content": "旧" * 3000 + "最新收尾"}])
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1")
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    block = next(b for b in ctx.memories if b.title == "上一会话小结")
    marker = "…[前段省略]\n"
    assert block.content.startswith(marker)
    assert block.content.endswith("最新收尾")
    assert len(block.content) == len(marker) + 2000


@pytest.mark.asyncio
async def test_long_load_no_summary_no_block(mock_db, mock_mem_storage):
    """有画像但无 summary 记录 → 无小结块。"""
    mock_db.get_agent_messages.return_value = []
    mock_db.get_recent_memories.side_effect = _recent_memories(
        profile=[{"memory_type": "fact", "content": "画像"}])
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1")
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    titles = {b.title for b in ctx.memories}
    assert "上一会话小结" not in titles
    assert "用户画像" in titles


@pytest.mark.asyncio
async def test_long_load_injects_user_profile_block(mock_db, mock_mem_storage):
    """全局用户画像块(order=8):最近 3 条,旧→新;角色历史 top5 块已移除。"""
    mock_db.get_agent_messages.return_value = []
    mock_db.get_recent_memories.side_effect = _recent_memories(profile=[
        {"memory_type": "fact", "content": "画像 newer"},
        {"memory_type": "fact", "content": "画像 older"},
    ])
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", agent_id="a")
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    assert (USER_MEMORY_ID, 3, "fact") in [
        c.args for c in mock_db.get_recent_memories.call_args_list]
    titles = [b.title for b in ctx.memories]
    assert titles.count("用户画像") == 1
    block = next(b for b in ctx.memories if b.title == "用户画像")
    assert block.order == 8
    assert block.source == "memory"
    assert block.content.index("画像 older") < block.content.index("画像 newer")
    assert "历史记忆" not in titles


@pytest.mark.asyncio
async def test_long_load_no_prior_session_no_blocks(mock_db, mock_mem_storage):
    """无上一会话小结且无画像:两个跨会话块都不追加。"""
    mock_db.get_agent_messages.return_value = []
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1")
    ctx = Context(session_id="1", user_input="")
    await m.load(ctx)

    titles = {b.title for b in ctx.memories}
    assert "上一会话小结" not in titles
    assert "用户画像" not in titles
    assert [c.args for c in mock_db.get_recent_memories.call_args_list] == [
        (USER_MEMORY_ID, 3, "fact"), ("m1", 1, "summary"),
    ]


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
    # 词面检索同时覆盖全局画像与角色记忆
    assert params[0] == [USER_MEMORY_ID, "m1"]

    await store.save(session_id="1", content="f")
    _, params = capture_sql(cur)
    assert params[1] == "m1"


@pytest.mark.asyncio
async def test_pg_storage_semantic_search_scopes_user_and_role():
    """语义检索范围 = 全局画像 ∪ 当前角色。"""
    db, _ = _mock_pg_db()
    db.search_memories_semantic = MagicMock(return_value=[])
    store = PgMemoryStorage(db, memory_id="m1")

    await store.semantic_search([0.1, 0.2], top_k=3)

    db.search_memories_semantic.assert_called_once_with(
        [0.1, 0.2], [USER_MEMORY_ID, "m1"], top_k=3)


# ── Semantic recall + user profile ────────────────────────────


@pytest.mark.asyncio
async def test_long_load_turn_prefers_semantic_search(mock_db, mock_mem_storage):
    """有 embedding 时走向量检索,不再走词面检索。"""
    emb = FakeEmbedding([[0.1, 0.2]])
    mock_mem_storage.semantic_search.return_value = [
        {"memory_type": "fact", "content": "semantic hit"}]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", embedding=emb)
    ctx = Context(session_id="1", user_input="我喜欢什么投资")
    await m.load_turn(ctx)

    assert emb.calls == [["我喜欢什么投资"]]
    mock_mem_storage.semantic_search.assert_awaited_once_with([0.1, 0.2], top_k=5)
    mock_mem_storage.search.assert_not_called()
    block = next(b for b in ctx.memories if b.title == "相关记忆")
    assert "semantic hit" in block.content


@pytest.mark.asyncio
async def test_long_load_turn_falls_back_when_embedding_fails(mock_db, mock_mem_storage):
    """embedding 服务不可用 → 词面检索兜底。"""
    emb = FakeEmbedding(error=RuntimeError("ollama down"))
    mock_mem_storage.search.return_value = [
        {"memory_type": "fact", "content": "lexical hit"}]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", embedding=emb)
    ctx = Context(session_id="1", user_input="hi")
    await m.load_turn(ctx)

    mock_mem_storage.semantic_search.assert_not_called()
    mock_mem_storage.search.assert_awaited_once()
    assert "lexical hit" in ctx.memories[0].content


@pytest.mark.asyncio
async def test_long_load_turn_falls_back_when_semantic_empty(mock_db, mock_mem_storage):
    """向量检索空结果（如回填未完成）→ 词面兜底。"""
    emb = FakeEmbedding()
    mock_mem_storage.semantic_search.return_value = []
    mock_mem_storage.search.return_value = [
        {"memory_type": "fact", "content": "lexical"}]
    m = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1", embedding=emb)
    ctx = Context(session_id="1", user_input="hi")
    await m.load_turn(ctx)

    mock_mem_storage.semantic_search.assert_awaited_once()
    assert "lexical" in ctx.memories[0].content


@pytest.mark.asyncio
async def test_short_load_injects_user_profile(mock_db):
    """默认助手也读全局画像(order=8),但不加回顾/角色记忆。"""
    mock_db.get_agent_messages.return_value = []
    mock_db.get_recent_memories.side_effect = _recent_memories(
        profile=[{"memory_type": "fact", "content": "用户偏好价投"}])
    m = ShortTermMemory(mock_db)
    ctx = Context(session_id="1")
    await m.load(ctx)

    block = next(b for b in ctx.memories if b.title == "用户画像")
    assert block.order == 8
    assert "用户偏好价投" in block.content
    assert mock_db.get_recent_memories.call_args_list[-1].args == (
        USER_MEMORY_ID, 3, "fact")


@pytest.mark.asyncio
async def test_short_load_profile_excludes_summary_rows(mock_mem_storage):
    """__user__ 下的会话小结（memory_type='summary'）不得注入用户画像块。"""
    db = MagicMock()
    db.get_agent_messages.return_value = []
    rows = [{"memory_type": "summary", "content": "纯助手会话小结"}]

    def dispatch(memory_id, limit=5, memory_type=None):
        return [r for r in rows
                if memory_type is None or r["memory_type"] == memory_type]

    db.get_recent_memories.side_effect = dispatch
    ctx = Context(session_id="1")
    await ShortTermMemory(db).load(ctx)

    assert "用户画像" not in {b.title for b in ctx.memories}


@pytest.mark.asyncio
async def test_short_load_turn_without_mem_storage_noop():
    """未注入记忆存储时 load_turn 不抛、不注入。"""
    m = ShortTermMemory(db=None)
    ctx = Context(session_id="1", user_input="hi")
    await m.load_turn(ctx)
    assert ctx.memories == []


@pytest.mark.asyncio
async def test_short_load_turn_semantic_recall(mock_db, mock_mem_storage):
    """默认助手参与语义相关记忆检索。"""
    emb = FakeEmbedding([[0.3, 0.4]])
    mock_mem_storage.semantic_search.return_value = [
        {"memory_type": "fact", "content": "画像命中"}]
    m = ShortTermMemory(mock_db, mem_storage=mock_mem_storage, embedding=emb)
    ctx = Context(session_id="1", user_input="hi")
    await m.load_turn(ctx)

    block = next(b for b in ctx.memories if b.title == "相关记忆")
    assert "画像命中" in block.content
    mock_mem_storage.semantic_search.assert_awaited_once_with([0.3, 0.4], top_k=5)


class _RecDB:
    def __init__(self):
        self.saved = []
    def save_agent_message(self, session_id, role, content, agent_id="0"):
        self.saved.append((session_id, role, content, agent_id))

@pytest.mark.asyncio
async def test_save_skips_write_but_advances_watermark():
    """persist=False：零 DB 写但水位推进；其后真人轮不补写报告轮行。"""
    from agent.data import Context, Message
    mem = ShortTermMemory(_RecDB())
    ctx = Context(session_id="1", persist=False, messages=[
        Message(role="user", content="指令"),
        Message(role="assistant", content="报告"),
    ])
    written = await mem.save(ctx)
    assert written == 0 and mem._db.saved == []
    assert mem._saved_up_to == 2                    # 水位必须推进
    ctx.persist = True                              # 下一真人轮
    ctx.messages.append(Message(role="assistant", content="真人回复"))
    written = await mem.save(ctx)
    assert written == 1
    assert [c for _, _, c, _ in mem._db.saved] == ["真人回复"]  # 只写新增行，不补 delta


# ── P0 cold-store delegation ─────────────────────────────────────


class _RecordingColdStore:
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
async def test_short_term_begin_turn_and_save_delegate_cold_store():
    cold = _RecordingColdStore()
    mem = ShortTermMemory(None, cold_store=cold, user_id="u1", agent_id="a1")
    assert mem.agent_id == "a1" and mem.user_id == "u1"
    ctx = Context(session_id="1", turn_start_index=0)
    user_msg = Message(role="user", content="q")
    assert await mem.begin_turn(ctx, user_msg) == 77
    assert cold.begun == [(ctx, user_msg)]
    ctx.messages = [user_msg, Message(role="assistant", content="a"),
                    Message(role="tool", content="trunc")]
    written = await mem.save(ctx)
    assert written == 3
    assert cold.flushed[0][1] == ctx.messages
    assert ctx.turn_start_index == 3 and ctx.turn_id is None


@pytest.mark.asyncio
async def test_long_term_forwards_cold_store_and_user_id(mock_db, mock_mem_storage):
    cold = _RecordingColdStore()
    mem = LongTermMemory(mock_db, mock_mem_storage, memory_id="m1",
                         agent_id="a1", cold_store=cold, user_id="u1")
    assert mem.agent_id == "a1" and mem.user_id == "u1"
    ctx = Context(session_id="1", turn_start_index=0,
                  messages=[Message(role="user", content="q")])
    assert await mem.save(ctx) == 1
    assert cold.flushed[0][1] == ctx.messages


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
async def test_flush_turn_through_cold_store_writes_user_row_with_agent_id(tmp_path):
    from agent.cold_store import ColdStore
    from agent.redaction import Redactor

    class _DB:
        def __init__(self):
            self.calls = []

        def begin_cold_turn(self, session_id, agent_id, user_id, record):
            self.calls.append(("begin", session_id, agent_id, user_id, record))
            return 5, 501

        def save_cold_turn(self, session_id, turn_id, agent_id, user_id, records):
            self.calls.append(("save", session_id, turn_id, agent_id, user_id, records))
            return turn_id, [1, 2]

    class _Blob:
        def save(self, data, path, content_type=""):
            return path

        def delete(self, path):
            return True

    db = _DB()
    store = ColdStore(db, Redactor(), _Blob(), outbox_dir=str(tmp_path))
    mem = LongTermMemory(None, mock_mem_storage, memory_id="role-1",
                         agent_id="role-1", cold_store=store, user_id="owner")
    ctx = Context(session_id="1", agent_id="role-1", user_id="owner",
                  turn_start_index=0)
    user_msg = Message(role="user", content="hello")
    await mem.begin_turn(ctx, user_msg)
    ctx.messages = [user_msg, Message(role="assistant", content="hi")]
    await mem.save(ctx)
    begin_call, save_call = db.calls
    assert begin_call[0] == "begin"
    assert begin_call[1:4] == (1, "role-1", "owner")
    assert begin_call[4]["role"] == "user"
    assert begin_call[4]["content"] == "hello"
    assert save_call[0] == "save"
    assert save_call[1:5] == (1, 5, "role-1", "owner")
    assert [r["role"] for r in save_call[5]] == ["assistant"]
