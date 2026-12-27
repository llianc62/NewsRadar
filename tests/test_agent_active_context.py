"""P2 Task 3: ActiveContext Top N materialization and layered view assembly."""
import pytest

from agent.context import ActiveContext, BudgetConfig
from agent.data import Context, MemoryBlock, Message


def _cfg(**over):
    context = {
        "working_budget_preset": "128k",
        "top_n_turns": 2,
    }
    context.update(over)
    return {"context": context,
            "agent": {"models": {"default": {"context_window_tokens": 1_000_000}}}}


class FakeDB:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.blocks = []
        self.block_calls = []
        self.list_calls = []
        self.completed_calls = []
        self.fail_insert = False
        self._next_id = 1

    def list_completed_turn_messages(self, session_id, *,
                                      exclude_turn_id=None):
        self.completed_calls.append((session_id, exclude_turn_id))
        return [dict(r) for r in self.rows
                if r.get("turn_id") != exclude_turn_id]

    def max_context_block_end(self, session_id, user_id):
        ends = [b["message_end_id"] for b in self.blocks
                if b.get("message_end_id") is not None]
        return max(ends) if ends else None

    def list_context_blocks(self, session_id, user_id, *,
                            active_only=True):
        self.list_calls.append((session_id, user_id, active_only))
        rows = [b for b in self.blocks if b.get("active", True)]
        return [dict(b) for b in sorted(
            rows, key=lambda b: (b["ordinal"], b["block_id"]))]

    def insert_raw_context_block(self, session_id, user_id, ordinal,
                                 message_start_id, message_end_id,
                                 turn_start_id, turn_end_id, token_count,
                                 raw_text):
        self.block_calls.append({
            "session_id": session_id, "user_id": user_id, "ordinal": ordinal,
            "message_start_id": message_start_id,
            "message_end_id": message_end_id,
            "turn_start_id": turn_start_id, "turn_end_id": turn_end_id,
            "token_count": token_count, "raw_text": raw_text,
        })
        if self.fail_insert:
            raise RuntimeError("insert failed")
        if ordinal < 0:
            ordinal = len(self.blocks)
        blk = {
            "block_id": self._next_id, "session_id": session_id,
            "user_id": user_id, "ordinal": ordinal, "state": "raw",
            "message_start_id": message_start_id,
            "message_end_id": message_end_id,
            "turn_start_id": turn_start_id, "turn_end_id": turn_end_id,
            "token_count": token_count, "summary": raw_text,
            "source_block_ids": [], "summarizer_version": "",
            "merge_depth": 0, "active": True, "replaced_by_block_id": None,
        }
        self._next_id += 1
        self.blocks.append(blk)
        return dict(blk)


def _turn_rows(turn_id, *, with_tool=True, reasoning="思考"):
    base = turn_id * 44
    filler = "长" * 2100
    rows = [
        {"id": base + 1, "session_id": 1, "turn_id": turn_id,
         "role": "user", "content": f"问题{turn_id}{filler}",
         "agent_id": "0", "tool_calls": None, "tool_call_id": None,
         "tool_name": None, "reasoning": None, "created_at": None},
    ]
    if with_tool:
        rows += [
            {"id": base + 2, "session_id": 1, "turn_id": turn_id,
             "role": "assistant", "content": "",
             "agent_id": "0",
             "tool_calls": [{"name": "search_news", "args": {"q": "x"},
                             "id": f"c{turn_id}"}],
             "tool_call_id": None, "tool_name": None,
             "reasoning": reasoning, "created_at": None},
            {"id": base + 3, "session_id": 1, "turn_id": turn_id,
             "role": "tool", "content": f"工具结果{turn_id}",
             "agent_id": "0", "tool_calls": None,
             "tool_call_id": f"c{turn_id}", "tool_name": "search_news",
             "reasoning": None, "created_at": None},
        ]
    rows.append({
        "id": base + 4, "session_id": 1, "turn_id": turn_id,
        "role": "assistant", "content": f"答复{turn_id}{filler}",
        "agent_id": "0", "tool_calls": None, "tool_call_id": None,
        "tool_name": None, "reasoning": reasoning, "created_at": None,
    })
    return rows


def _rows(*turn_ids, **kw):
    rows = []
    for tid in turn_ids:
        rows.extend(_turn_rows(tid, **kw))
    return rows


def _ctx(**over):
    kw = dict(
        user_input="当前问题", session_id="1", user_id="owner",
        agent_id="0", turn_id=5, turn_start_index=0, persist=True,
        messages=[Message(role="user", content="当前问题")],
    )
    kw.update(over)
    return Context(**kw)


@pytest.fixture
def env():
    db = FakeDB(_rows(1, 2, 3, 4))
    active = ActiveContext(db, BudgetConfig.from_config(_cfg()))
    return db, active, _ctx()


@pytest.mark.asyncio
async def test_top_n_moves_oldest_completed_turn_to_raw_block(env):
    db, active, ctx = env
    created = await active.ensure_top_n_blocks(ctx)
    assert created == 2
    blocks = db.list_context_blocks(1, "owner")
    assert [b["turn_end_id"] for b in blocks] == [1, 2]
    assert "工具" not in blocks[0]["summary"]
    assert "reasoning" not in blocks[0]["summary"]
    assert blocks[0]["message_start_id"] < blocks[0]["message_end_id"]
    assert "问题1" in blocks[0]["summary"] and "答复1" in blocks[0]["summary"]


@pytest.mark.asyncio
async def test_view_order_system_facts_blocks_topn_current(env):
    db, active, ctx = env
    ctx.system_prompt = "系统提示"
    ctx.memories = [MemoryBlock(title="长期事实", content="偏好价值投资",
                                source="facts", order=5)]
    msgs = await active.build_messages(ctx)
    roles = [m["role"] for m in msgs]
    assert roles[0] == "system" and "系统提示" == msgs[0]["content"]
    assert "长期事实" in msgs[1]["content"]
    assert "历史阶段" in msgs[2]["content"]
    assert "历史阶段" in msgs[3]["content"]
    # Top N turns 3,4 follow blocks with full tool structure
    assert msgs[4]["role"] == "user"
    assert msgs[4]["content"].startswith("问题3")
    assert any(m.get("tool_calls") for m in msgs)
    assert any(m["role"] == "tool" for m in msgs)
    assert msgs[-1]["role"] == "user"
    assert msgs[-1]["content"] == ctx.user_input
    _ = roles
    # completed-turn reasoning omitted
    assert all("reasoning_content" not in m for m in msgs
               if m.get("role") == "assistant")


@pytest.mark.asyncio
async def test_current_turn_never_materialized_and_ephemeral_no_db(env):
    db, active, ctx = env
    db.rows = _rows(1, 2, 3, 4) + _turn_rows(5)
    await active.ensure_top_n_blocks(ctx)
    assert [b["turn_end_id"] for b in db.blocks] == [1, 2]
    assert all(b["turn_end_id"] != 5 for b in db.blocks)
    assert db.completed_calls[-1] == (1, 5)

    eph_db = FakeDB(_rows(1, 2, 3))
    eph_active = ActiveContext(eph_db, BudgetConfig.from_config(_cfg()))
    eph = _ctx(persist=False)
    assert await eph_active.ensure_top_n_blocks(eph) == 0
    msgs = await eph_active.build_messages(eph)
    assert msgs[-1]["content"] == "当前问题"
    assert eph_db.block_calls == [] and eph_db.list_calls == [] \
        and eph_db.completed_calls == []


@pytest.mark.asyncio
async def test_materialization_failure_leaves_turns_in_view():
    db = FakeDB(_rows(1, 2, 3, 4))
    db.fail_insert = True
    active = ActiveContext(db, BudgetConfig.from_config(_cfg()))
    ctx = _ctx()
    msgs = await active.build_messages(ctx)
    # old overflow turns must still be visible when block insert fails
    joined = "\n".join(str(m.get("content")) for m in msgs)
    assert "问题1" in joined and "答复2" in joined
    assert "工具结果1" in joined  # full top-N structure retained


@pytest.mark.asyncio
async def test_no_duplicate_blocks_after_second_ensure(env):
    db, active, ctx = env
    assert await active.ensure_top_n_blocks(ctx) == 2
    assert await active.ensure_top_n_blocks(ctx) == 0
    assert len(db.blocks) == 2
    assert len(db.block_calls) == 2


@pytest.mark.asyncio
async def test_oversized_single_turn_is_its_own_block():
    huge = "长" * 5000
    rows = [
        {"id": 1, "session_id": 1, "turn_id": 1, "role": "user",
         "content": huge, "tool_calls": None, "reasoning": None},
        {"id": 2, "session_id": 1, "turn_id": 1, "role": "assistant",
         "content": "答1", "tool_calls": None, "reasoning": None},
        {"id": 3, "session_id": 1, "turn_id": 2, "role": "user",
         "content": "问题2", "tool_calls": None, "reasoning": None},
        {"id": 4, "session_id": 1, "turn_id": 2, "role": "assistant",
         "content": "答2", "tool_calls": None, "reasoning": None},
        {"id": 5, "session_id": 1, "turn_id": 3, "role": "user",
         "content": "新问题", "tool_calls": None, "reasoning": None},
        {"id": 6, "session_id": 1, "turn_id": 3, "role": "assistant",
         "content": "新答", "tool_calls": None, "reasoning": None},
    ]
    db = FakeDB(rows)
    cfg = _cfg(top_n_turns=1, block_target_tokens=4000)
    active = ActiveContext(db, BudgetConfig.from_config(cfg))
    created = await active.ensure_top_n_blocks(_ctx(turn_id=4))
    assert created == 2
    assert db.blocks[0]["turn_start_id"] == 1
    assert db.blocks[0]["turn_end_id"] == 1
    assert db.blocks[1]["turn_start_id"] == 2


@pytest.mark.asyncio
async def test_top_n_max_tokens_moves_extra_oldest_turn():
    db = FakeDB(_rows(1, 2, 3))
    cfg = _cfg(top_n_turns=3, top_n_max_tokens=20)
    active = ActiveContext(db, BudgetConfig.from_config(cfg))
    created = await active.ensure_top_n_blocks(_ctx(turn_id=4))
    # each turn >20 tokens after raw rendering, so all completed turns overflow
    assert created == 3


@pytest.mark.asyncio
async def test_completed_topn_omits_reasoning_keeps_tool_pairing_and_current_reasoning(env):
    db, active, ctx = env
    ctx.messages = [
        Message(role="user", content="当前问题"),
        Message(role="assistant", content="", reasoning_content="当前思考",
                tool_calls=[{"name": "search_news", "args": {}, "id": "cc"}]),
        Message(role="tool", tool_call_id="cc", content="当前工具结果",
                name="search_news"),
        Message(role="assistant", content="当前答复"),
    ]
    msgs = await active.build_messages(ctx)
    completed_assistants = [m for m in msgs if m["role"] == "assistant"
                            and m.get("tool_calls")]
    # 2 completed turns (3,4) + current turn tool call
    assert len(completed_assistants) == 3
    assert all("reasoning_content" not in m
               for m in completed_assistants[:-1])
    current_tool_call = completed_assistants[-1]
    assert current_tool_call["reasoning_content"] == "当前思考"
    assert current_tool_call["tool_calls"][0]["function"]["name"] == "search_news"
    # tool pairing: every tool message follows an assistant call with same id
    ids = {tc["id"] for m in msgs for tc in (m.get("tool_calls") or [])}
    for m in msgs:
        if m["role"] == "tool":
            assert m["tool_call_id"] in ids


@pytest.mark.asyncio
async def test_interrupted_turn_orphan_tool_call_is_dropped_from_view():
    rows = [
        {"id": 1, "session_id": 1, "turn_id": 1, "role": "user",
         "content": "问题", "tool_calls": None, "reasoning": None},
        {"id": 2, "session_id": 1, "turn_id": 1, "role": "assistant",
         "content": "", "tool_calls": [{"name": "t", "args": {}, "id": "c1"}],
         "reasoning": None},
        {"id": 3, "session_id": 1, "turn_id": 1, "role": "tool",
         "content": "孤儿工具结果", "tool_calls": None, "tool_call_id": "other",
         "tool_name": "t", "reasoning": None},
    ]
    db = FakeDB(rows)
    active = ActiveContext(db, BudgetConfig.from_config(_cfg()))
    ctx = _ctx(turn_id=9)
    msgs = await active.build_messages(ctx)
    assert not any(m.get("tool_calls") for m in msgs)
    assert not any(m.get("role") == "tool" for m in msgs)
    assert any(m.get("content") == "问题" for m in msgs)


@pytest.mark.asyncio
async def test_ephemeral_view_never_reads_blocks_and_estimate(env):
    db, active, ctx = env
    eph = _ctx(persist=False)
    msgs = await active.build_messages(eph)
    assert [m["role"] for m in msgs] == ["user"]
    assert db.list_calls == []
    est = await active.estimate_input_tokens(ctx)
    assert est > 0
    # blocks/current contribute to estimate
    assert (await active.breakdown(ctx))["current"] > 0
