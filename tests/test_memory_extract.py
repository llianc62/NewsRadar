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

        async def save(self, session_id, content, memory_type="summary"):
            captured.append({
                "memory_id": self._memory_id,
                "session_id": session_id,
                "content": content,
                "memory_type": memory_type,
            })

    monkeypatch.setattr("agent.memory_extract.PgMemoryStorage", FakeStorage)
    return captured


# ── tests ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_extract_only_new_messages(saves):
    rows = [
        {"session_id": "s1", "role": "user", "content": "我喜欢价值投资"},
        {"session_id": "s1", "role": "assistant", "content": "好的"},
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
        {"session_id": "s1", "role": "user", "content": "A"},
        {"session_id": "s2", "role": "user", "content": "B"},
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
    rows = [{"session_id": "s1", "role": "user", "content": "hi"}]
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
        {"session_id": "s1", "role": "user", "content": "a1-s1"},
        {"session_id": "s2", "role": "user", "content": "a1-s2"},
    ]
    rows_a2 = [{"session_id": "s3", "role": "user", "content": "ok"}]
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
