"""P2 Task 4: Compactor state machine, summary cap and async scheduling."""
import asyncio

import pytest

from agent.context import ActiveContext, BudgetConfig, Compactor, TokenCounter
from agent.data import Context, MemoryBlock, Message
from agent.observability import estimate_tokens


def _budget(**over):
    context = {
        "working_budget_preset": "128k",
        "fixed_overhead_tokens": 10,
        "target_tokens": 100,
        "summary_max_tokens": 20,
        "max_blocks_per_compaction": 2,
        "summary_merge_min_blocks": 2,
        "summary_merge_max_depth": 2,
    }
    context.update(over)
    return BudgetConfig.from_config({"context": context})


class FakeBlockDB:
    def __init__(self, blocks=None):
        self.blocks = {b["block_id"]: dict(b) for b in (blocks or [])}
        self.next_id = max(self.blocks) + 1 if self.blocks else 1
        self.summary_updates = []
        self.merges = []
        self.evictions = []
        self.list_calls = []

    def list_context_blocks(self, session_id, user_id, *, active_only=True):
        self.list_calls.append((session_id, user_id, active_only))
        rows = [dict(b) for b in self.blocks.values()
                if b.get("active", True) or not active_only]
        return sorted(rows, key=lambda b: (b["ordinal"], b["block_id"]))

    def update_context_block_summary(self, block_id, summary, token_count,
                                     summarizer_version):
        self.summary_updates.append(
            (block_id, summary, token_count, summarizer_version))
        b = self.blocks.get(block_id)
        if not b or not b.get("active", True) or b.get("state") != "raw":
            return False
        b["summary"] = summary
        b["token_count"] = token_count
        b["summarizer_version"] = summarizer_version
        b["state"] = "compressed"
        return True

    def merge_context_blocks(self, session_id, user_id, source_block_ids,
                             summary, token_count, summarizer_version,
                             merge_depth, max_depth=None):
        self.merges.append(list(source_block_ids))
        blk_id = self.next_id
        self.next_id += 1
        srcs = [self.blocks[i] for i in source_block_ids]
        merged = {
            "block_id": blk_id, "session_id": session_id,
            "user_id": user_id, "ordinal": min(s["ordinal"] for s in srcs),
            "state": "merged", "summary": summary,
            "token_count": token_count, "source_block_ids": list(source_block_ids),
            "merge_depth": merge_depth, "active": True,
            "replaced_by_block_id": None,
            "message_start_id": min(s.get("message_start_id", 0) for s in srcs),
            "message_end_id": max(s.get("message_end_id", 0) for s in srcs),
        }
        for i in source_block_ids:
            self.blocks[i]["active"] = False
            self.blocks[i]["replaced_by_block_id"] = blk_id
        self.blocks[blk_id] = merged
        return dict(merged)

    def evict_context_block(self, block_id):
        self.evictions.append(block_id)
        b = self.blocks.get(block_id)
        if not b or not b.get("active", True):
            return False
        b["active"] = False
        return True

    def get_context_block(self, block_id):
        b = self.blocks.get(block_id)
        return dict(b) if b else None

    def get_context_block_messages(self, block_id):
        return []

    def replace_context_block_summary(self, block_id, summary, token_count,
                                      summarizer_version):
        b = self.blocks.get(block_id)
        if not b or not b.get("active", True):
            return False
        b["summary"] = summary
        b["token_count"] = token_count
        b["summarizer_version"] = summarizer_version
        return True


def _block(block_id, state="raw", ordinal=None, token_count=1000,
           summary=None, active=True, merge_depth=0, **extra):
    return {
        "block_id": block_id, "session_id": 1, "user_id": "owner",
        "ordinal": block_id if ordinal is None else ordinal,
        "state": state,
        "summary": summary or (f"用户: 问题{block_id}\n助手: 答复{block_id} "
                               + "长" * 200),
        "token_count": token_count, "source_block_ids": [],
        "summarizer_version": "", "merge_depth": merge_depth,
        "active": active, "replaced_by_block_id": None,
        "message_start_id": block_id * 10, "message_end_id": block_id * 10 + 3,
        **extra,
    }


class FakeSummarize:
    def __init__(self, reply="阶段摘要", reply_long=False):
        self.calls = []
        self.fail = False
        self.empty_times = 0
        self.reply = reply
        self.reply_long = reply_long
        self.delay_event = None
        self.active = 0
        self.max_active = 0

    async def __call__(self, text, max_tokens=None, **kwargs):
        self.calls.append((text, max_tokens))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay_event is not None:
                await self.delay_event.wait()
            if self.fail:
                raise RuntimeError("llm down")
            if self.empty_times > 0:
                self.empty_times -= 1
                return ""
            if self.reply_long:
                return "长" * max(1, (max_tokens or 20) * 6)
            return self.reply
        finally:
            self.active -= 1


class FakeObserver:
    def __init__(self):
        self.events = []
        self.usage = []

    async def record_event(self, ctx, event, **kwargs):
        self.events.append((ctx, event, kwargs))

    async def record_usage(self, ctx, **kwargs):
        self.usage.append((ctx, kwargs))


def _compactor(blocks=None, summarize=None, observer=None, **budget_over):
    db = FakeBlockDB(blocks or [])
    summarize = summarize or FakeSummarize()
    budget = _budget(**budget_over)
    active = ActiveContext(db, budget, TokenCounter())
    comp = Compactor(db, budget, summarize, active, TokenCounter(),
                     observer=observer or FakeObserver())
    return db, summarize, comp


@pytest.mark.asyncio
async def test_compaction_summarizes_oldest_raw_block_and_caps_output():
    db, summarize, comp = _compactor([_block(1), _block(2)])
    result = await comp.run_compaction("1", user_id="owner", trigger="manual")
    assert result["triggered"] is True and result["summarized"] >= 1
    assert result["error"] is None
    prompt, max_tokens = summarize.calls[0]
    assert prompt.startswith("阶段") or "用户" in prompt
    assert max_tokens == comp.budget.summary_max_tokens
    blk = db.blocks[1]
    assert blk["state"] == "compressed"
    assert blk["summary"]
    assert estimate_tokens(blk["summary"]) <= comp.budget.summary_max_tokens
    assert db.summary_updates[0][0] == 1


@pytest.mark.asyncio
async def test_failed_summary_keeps_raw_block_and_records_event():
    obs = FakeObserver()
    summarize = FakeSummarize()
    summarize.fail = True
    db, summarize, comp = _compactor([_block(1)], summarize, obs)
    result = await comp.run_compaction("1", user_id="owner", trigger="auto")
    assert result["error"] is not None
    assert db.blocks[1]["state"] == "raw"
    assert any(e[1] == "compaction_failed" for e in obs.events)
    assert any(e[1] == "compaction" for e in obs.events)


@pytest.mark.asyncio
async def test_merge_only_after_no_raw_and_depth_limit():
    summarize = FakeSummarize()
    db, summarize, comp = _compactor(
        [_block(1, state="compressed"), _block(2, state="compressed")],
        summarize)
    result = await comp.run_compaction("1", user_id="owner", trigger="manual")
    assert result["merged"] == 1
    last = db.blocks[max(db.blocks)]
    assert last["state"] == "merged"
    assert last["source_block_ids"] == [1, 2]
    assert all(b["active"] is False for b in (db.blocks[1], db.blocks[2]))

    # raw present -> no merge before raw summarized; max_blocks=1 caps LLM call
    summarize2 = FakeSummarize()
    db2, _, comp2 = _compactor(
        [_block(1, state="raw"), _block(2, state="compressed")],
        summarize2, max_blocks_per_compaction=1)
    r2 = await comp2.run_compaction("1", user_id="owner", trigger="manual")
    assert r2["summarized"] == 1 and r2["merged"] == 0
    assert db2.merges == []

    # depth limit: depth 2 sources cannot merge to depth 3
    summarize3 = FakeSummarize()
    db3, _, comp3 = _compactor(
        [_block(1, state="compressed", merge_depth=2),
         _block(2, state="compressed", merge_depth=2)],
        summarize3, summary_merge_max_depth=2)
    r3 = await comp3.run_compaction("1", user_id="owner", trigger="manual")
    assert r3["merged"] == 0
    assert db3.merges == []
    assert db3.evictions  # still over target -> evicts without depth violation
    assert all(b["merge_depth"] <= 2 for b in db3.blocks.values())


@pytest.mark.asyncio
async def test_max_blocks_per_compaction_limits_llm_calls():
    summarize = FakeSummarize()
    db, summarize, comp = _compactor(
        [_block(1), _block(2), _block(3)], summarize,
        max_blocks_per_compaction=2)
    result = await comp.run_compaction("1", user_id="owner", trigger="manual")
    assert result["summarized"] == 2
    assert len(summarize.calls) == 2
    assert db.blocks[3]["state"] == "raw"


@pytest.mark.asyncio
async def test_compressed_blocks_are_not_re_summarized():
    summarize = FakeSummarize()
    db, summarize, comp = _compactor(
        [_block(1, state="compressed"), _block(2, state="compressed")],
        summarize, summary_merge_min_blocks=5)
    await comp.run_compaction("1", user_id="owner", trigger="manual")
    assert db.summary_updates == []


@pytest.mark.asyncio
async def test_empty_summary_retries_once_then_keeps_raw():
    summarize = FakeSummarize()
    summarize.empty_times = 5
    db, sumfn, comp = _compactor([_block(1)], summarize)
    result = await comp.run_compaction("1", user_id="owner", trigger="manual")
    assert result["error"] is not None
    assert len(sumfn.calls) == 2
    assert db.blocks[1]["state"] == "raw"

    summarize2 = FakeSummarize()
    summarize2.empty_times = 1
    db2, sumfn2, comp2 = _compactor([_block(1)], summarize2)
    result2 = await comp2.run_compaction("1", user_id="owner", trigger="manual")
    assert result2["error"] is None
    assert len(sumfn2.calls) == 2
    assert db2.blocks[1]["state"] == "compressed"


@pytest.mark.asyncio
async def test_overcap_retries_once_then_truncates_and_keeps_block():
    summarize = FakeSummarize(reply_long=True)
    db, sumfn, comp = _compactor([_block(1)], summarize)
    result = await comp.run_compaction("1", user_id="owner", trigger="manual")
    assert result["error"] is None
    assert len(sumfn.calls) == 2
    assert db.blocks[1]["state"] == "compressed"
    assert estimate_tokens(db.blocks[1]["summary"]) <= comp.budget.summary_max_tokens
    assert db.blocks[1]["summary"]


@pytest.mark.asyncio
async def test_maybe_schedule_false_for_ephemeral_and_dedupe():
    summarize = FakeSummarize()
    db, sumfn, comp = _compactor([_block(1)], summarize)
    eph = Context(session_id="1", persist=False, last_input_tokens=999_999)
    assert comp.maybe_schedule(eph) is False
    assert sumfn.calls == []

    ctx = Context(session_id="1", persist=True,
                  last_input_tokens=comp.budget.trigger_tokens)
    assert comp.maybe_schedule(ctx) is True
    assert comp.maybe_schedule(ctx) is False  # single-flight
    assert await comp.await_pending("1", timeout=1.0) is True
    assert len(sumfn.calls) >= 1
    await comp.close()


@pytest.mark.asyncio
async def test_await_pending_timeout_and_failure():
    gate = asyncio.Event()
    summarize = FakeSummarize()
    summarize.delay_event = gate
    db, sumfn, comp = _compactor([_block(1)], summarize)
    ctx = Context(session_id="1", persist=True,
                  last_input_tokens=comp.budget.trigger_tokens)
    assert comp.maybe_schedule(ctx) is True
    assert await comp.await_pending("1", timeout=0.01) is False
    assert comp.last_fallback == "sync"
    gate.set()
    assert await comp.await_pending("1", timeout=1.0) is True
    # failure path
    comp._tasks.clear()
    db.blocks[1] = _block(1)
    summarize.fail = True
    assert comp.maybe_schedule(ctx) is True
    assert await comp.await_pending("1", timeout=1.0) is False
    await comp.close()


@pytest.mark.asyncio
async def test_manual_compaction_joins_in_flight_without_second_summarizer():
    gate = asyncio.Event()
    summarize = FakeSummarize()
    summarize.delay_event = gate
    db, sumfn, comp = _compactor([_block(1)], summarize)
    ctx = Context(session_id="1", persist=True,
                  last_input_tokens=comp.budget.trigger_tokens)
    assert comp.maybe_schedule(ctx) is True
    manual_task = asyncio.create_task(comp.manual_compact("1"))
    await asyncio.sleep(0.01)
    assert sumfn.max_active == 1
    assert len(sumfn.calls) == 1
    gate.set()
    result = await manual_task
    assert result["triggered"] is True
    assert sumfn.max_active == 1
    assert db.blocks[1]["state"] == "compressed"
    await comp.close()


@pytest.mark.asyncio
async def test_canceled_turn_still_schedules_synchronously_and_manual_below_trigger():
    summarize = FakeSummarize()
    db, sumfn, comp = _compactor([_block(1, token_count=1)], summarize)
    # below trigger: manual still runs even though sync estimate low
    small_ctx = Context(session_id="1", persist=True, last_input_tokens=0)
    assert comp.maybe_schedule(small_ctx) is False
    result = await comp.manual_compact("1")
    assert result["triggered"] is True and result["summarized"] == 1

    # schedule sync returns before task runs
    summarize.delay_event = asyncio.Event()
    db2, sumfn2, comp2 = _compactor([_block(1)], summarize)
    big_ctx = Context(session_id="1", persist=True,
                      last_input_tokens=comp2.budget.trigger_tokens)
    assert comp2.maybe_schedule(big_ctx) is True
    assert any(not t.done() for t in comp2._tasks.values())
    summarize.delay_event.set()
    assert await comp2.await_pending("1", timeout=1.0) is True
    await comp2.close()


@pytest.mark.asyncio
async def test_block_summarizer_records_usage_through_observer():
    from langchain_core.messages import AIMessage
    from agent.factory import _build_block_summarizer
    from agent.observability import UsageObserver

    class UsageDB(FakeBlockDB):
        def __init__(self):
            super().__init__([_block(1)])
            self.usage = []

        def record_agent_usage(self, *args, **kwargs):
            self.usage.append((args, kwargs))
            return len(self.usage)

        def record_agent_context_event(self, *args, **kwargs):
            return 1

    class Client:
        async def chat(self, messages, **kwargs):
            return AIMessage(content="阶段摘要", usage_metadata={
                "input_tokens": 30, "output_tokens": 5, "total_tokens": 35})

    class Hub:
        def get(self, name):
            return Client()

        def get_model_version(self, name):
            return "stub"

    db = UsageDB()
    budget = _budget()
    active = ActiveContext(db, budget, TokenCounter())
    comp = Compactor(
        db, budget, _build_block_summarizer(Hub()), active,
        TokenCounter(), observer=UsageObserver(db))
    result = await comp.run_compaction("1", user_id="owner", trigger="manual")
    assert result["summarized"] == 1
    assert db.usage
    args, _ = db.usage[0]
    assert args[2] == "summarize"
    assert args[3] == 30 and args[4] == 5


@pytest.mark.asyncio
async def test_manual_compact_times_out_waiting_in_flight_without_killing():
    gate = asyncio.Event()
    summarize = FakeSummarize()
    summarize.delay_event = gate
    db, sumfn, comp = _compactor([_block(1)], summarize)
    ctx = Context(session_id="1", persist=True,
                  last_input_tokens=comp.budget.trigger_tokens)
    assert comp.maybe_schedule(ctx) is True
    await asyncio.sleep(0.01)  # in-flight background task starts summarize
    result = await comp.manual_compact("1", timeout=0.01)
    assert result["triggered"] is False
    assert "timeout" in (result["error"] or "").lower()
    assert result["summarized"] == 0
    task = comp._tasks["1"]
    assert not task.done()  # in-flight task was not killed
    gate.set()
    assert await comp.await_pending("1", timeout=1.0) is True
    assert db.blocks[1]["state"] == "compressed"
    await comp.close()


@pytest.mark.asyncio
async def test_rebuild_summary_explicit_and_close_cancels_tasks():
    summarize = FakeSummarize(reply="重建摘要")
    db, _, comp = _compactor([_block(1, state="compressed")], summarize)
    result = await comp.rebuild_summary(1)
    assert result["rebuilt"] is True
    assert result["summary"] == "重建摘要"
    assert db.blocks[1]["summary"] == "重建摘要"

    gate = asyncio.Event()
    slow = FakeSummarize()
    slow.delay_event = gate
    db2, sumfn, comp2 = _compactor([_block(1)], slow)
    ctx = Context(session_id="1", persist=True,
                  last_input_tokens=comp2.budget.trigger_tokens)
    assert comp2.maybe_schedule(ctx) is True
    await asyncio.sleep(0.01)
    task = list(comp2._tasks.values())[0]
    await comp2.close()
    assert task.done()
