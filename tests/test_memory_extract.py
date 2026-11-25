"""Tests for agent.memory_extract — 增量记忆提炼定时任务。"""

from __future__ import annotations

from datetime import datetime

import pytest

from agent.memory_extract import extract_new_memories

T1 = datetime(2026, 11, 24, 10, 0, 0)


# ── fakes ────────────────────────────────────────────────────────


class FakeDB:
    """Minimal db exposing the three cron-支撑 queries."""

    def __init__(self, agent_ids, watermarks=None, messages=None):
        self.agent_ids = agent_ids
        self.watermarks = watermarks or {}
        self.messages = messages or {}
        self.since_calls = {}

    def get_distinct_agent_ids(self):
        return self.agent_ids

    def get_memory_watermark(self, memory_id):
        return self.watermarks.get(memory_id)

    def get_messages_since(self, agent_id, since):
        self.since_calls[agent_id] = since
        return self.messages.get(agent_id, [])


def make_llm(reply, calls=None):
    async def llm_chat(messages):
        if calls is not None:
            calls.append(messages)
        return reply

    return llm_chat


@pytest.fixture
def saves(monkeypatch):
    """Replace PgMemoryStorage with a recorder; returns the captured list."""
    captured: list[dict] = []

    class FakeStorage:
        def __init__(self, db, memory_id):
            self._db = db
            self._memory_id = memory_id

        async def batch_save(self, records):
            for r in records:
                captured.append({
                    "memory_id": self._memory_id,
                    "session_id": r["session_id"],
                    "content": r["content"],
                    "memory_type": r.get("memory_type", "summary"),
                    "created_at": r.get("created_at"),
                })

    monkeypatch.setattr("agent.memory_extract.PgMemoryStorage", FakeStorage)
    return captured


# ── tests ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_extract_only_new_messages(saves):
    rows = [
        {"session_id": "s1", "role": "user", "content": "我喜欢价值投资",
         "created_at": T1},
        {"session_id": "s1", "role": "assistant", "content": "好的",
         "created_at": T1},
    ]
    db = FakeDB(["a1"], watermarks={"a1": T1}, messages={"a1": rows})
    llm = make_llm("喜欢价值投资\n关注巴菲特")

    n = await extract_new_memories(db, {}, llm_chat=llm)

    assert n == 2
    assert db.since_calls["a1"] == T1  # 只取新于水位的消息
    assert [s["content"] for s in saves] == ["喜欢价值投资", "关注巴菲特"]
    assert all(s["memory_id"] == "a1" for s in saves)
    assert all(s["session_id"] == "s1" for s in saves)
    assert all(s["memory_type"] == "fact" for s in saves)


@pytest.mark.asyncio
async def test_extract_groups_by_session(saves):
    rows = [
        {"session_id": "s1", "role": "user", "content": "A", "created_at": T1},
        {"session_id": "s2", "role": "user", "content": "B", "created_at": T1},
    ]
    db = FakeDB(["a1"], watermarks={}, messages={"a1": rows})

    replies = iter(["fact-s1", "fact-s2"])

    async def llm_chat(messages):
        return next(replies)

    n = await extract_new_memories(db, {}, llm_chat=llm_chat)

    assert n == 2
    assert {(s["session_id"], s["content"]) for s in saves} == {
        ("s1", "fact-s1"), ("s2", "fact-s2"),
    }


@pytest.mark.asyncio
async def test_extract_empty_output_writes_nothing(saves):
    rows = [{"session_id": "s1", "role": "user", "content": "hi",
             "created_at": T1}]
    db = FakeDB(["a1"], watermarks={"a1": T1}, messages={"a1": rows})
    llm = make_llm("  \n\t  ")

    n = await extract_new_memories(db, {}, llm_chat=llm)

    assert n == 0
    assert saves == []


@pytest.mark.asyncio
async def test_extract_skips_agent_without_new_messages(saves):
    db = FakeDB(["a1"], watermarks={"a1": T1}, messages={"a1": []})
    calls = []
    llm = make_llm("x", calls=calls)

    n = await extract_new_memories(db, {}, llm_chat=llm)

    assert n == 0
    assert calls == []  # 无增量 → 不调 LLM
    assert saves == []


@pytest.mark.asyncio
async def test_extract_agent_failure_isolated(saves):
    # a1 has two sessions; s1's LLM call succeeds, s2's raises. Because facts
    # are buffered until all sessions of an agent finish, s1's fact must NOT be
    # written (otherwise the watermark advances and s2 is lost forever).
    rows_a1 = [
        {"session_id": "s1", "role": "user", "content": "a1-s1",
         "created_at": T1},
        {"session_id": "s2", "role": "user", "content": "a1-s2",
         "created_at": T1},
    ]
    rows_a2 = [{"session_id": "s3", "role": "user", "content": "ok",
                "created_at": T1}]
    db = FakeDB(
        ["a1", "a2"],
        watermarks={"a1": T1, "a2": T1},
        messages={"a1": rows_a1, "a2": rows_a2},
    )

    async def llm_chat(messages):
        if "a1-s2" in messages[1]["content"]:
            raise RuntimeError("llm boom")
        return "记住这个"

    n = await extract_new_memories(db, {}, llm_chat=llm_chat)  # 不抛

    assert n == 1
    assert saves == [{
        "memory_id": "a2",
        "session_id": "s3",
        "content": "记住这个",
        "memory_type": "fact",
        "created_at": T1,
    }]


@pytest.mark.asyncio
async def test_extract_no_agents(saves):
    db = FakeDB([])
    calls = []
    llm = make_llm("x", calls=calls)

    n = await extract_new_memories(db, {}, llm_chat=llm)

    assert n == 0
    assert calls == []
    assert saves == []


@pytest.mark.asyncio
async def test_stop_event_halts_before_next_agent(saves):
    """关闭信号置位后不再开始下一个 agent（已完成者按水位落库）。"""
    import threading

    ev = threading.Event()
    rows = [{"session_id": "s1", "role": "user", "content": "x",
             "created_at": T1}]
    db = FakeDB(["a1", "a2"], watermarks={"a1": T1, "a2": T1},
                messages={"a1": rows, "a2": rows})
    calls = []

    async def llm_chat(messages):
        calls.append(messages)
        ev.set()          # 第一个 agent 处理完即收到关闭信号
        return "fact"

    n = await extract_new_memories(db, {}, llm_chat=llm_chat, stop_event=ev)

    assert len(calls) == 1
    assert n == 1
    assert [s["memory_id"] for s in saves] == ["a1"]


@pytest.mark.asyncio
async def test_watermark_uses_batch_message_time_not_insert_time(saves):
    """轮1 提炼期间到达的新消息不得被 INSERT 时间水位跳过。

    水位必须等于批次内最新源消息时间 T_batch,这样 created_at=T_batch+1
    的消息在轮2 以 since=T_batch 查询时仍可见(否则永久漏提炼)。
    """
    t_batch = datetime(2026, 11, 24, 10, 0, 0)
    t_new = datetime(2026, 11, 24, 10, 0, 1)
    old_row = {"session_id": "s1", "role": "user",
               "content": "旧消息", "created_at": t_batch.isoformat()}
    new_row = {"session_id": "s1", "role": "user",
               "content": "新消息", "created_at": t_new}

    class RoundDB:
        def __init__(self):
            self.rows = [old_row]      # 轮1 fetch 时新消息尚未落库
            self.since_calls = []

        def get_distinct_agent_ids(self):
            return ["a1"]

        def get_memory_watermark(self, memory_id):
            return max((s["created_at"] for s in saves), default=None)

        def get_messages_since(self, agent_id, since):
            self.since_calls.append(since)
            return [r for r in self.rows if self._ts(r) > since]

        @staticmethod
        def _ts(r):
            v = r["created_at"]
            return v if isinstance(v, datetime) else datetime.fromisoformat(v)

    replies = iter(["fact1", "fact2"])
    prompts = []

    async def llm_chat(messages):
        prompts.append(messages[1]["content"])
        return next(replies)

    db = RoundDB()
    n1 = await extract_new_memories(db, {}, llm_chat=llm_chat)
    db.rows.append(new_row)                  # 轮1 提炼期间到达
    n2 = await extract_new_memories(db, {}, llm_chat=llm_chat)

    assert (n1, n2) == (1, 1)
    assert saves[0]["created_at"] == t_batch       # 水位=源消息时间
    assert db.since_calls[-1] == t_batch           # 轮2 用 T_batch 查
    assert "新消息" in prompts[-1]
    assert "旧消息" not in prompts[-1]
    assert [s["content"] for s in saves] == ["fact1", "fact2"]
