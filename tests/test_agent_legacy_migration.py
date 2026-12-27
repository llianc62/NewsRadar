"""Legacy agent_memories one-time migration tests."""
import datetime

import pytest

from agent.memory import migrate_legacy_memories
from agent.retrieval import RetrievalService


class FakeDB:
    def __init__(self, rows):
        self.rows = rows
        self.state = set()
        self.fact_ops = []
        self.chunks = []
        self.fail_insert_once = False
        self.fail_state_once = False

    def get_migration_state(self, name):
        return name in self.state

    def set_migration_state(self, name):
        if self.fail_state_once:
            self.fail_state_once = False
            raise RuntimeError("state write failed")
        self.state.add(name)

    def list_legacy_memories(self, memory_type=None):
        return [r for r in self.rows
                if memory_type is None or r["memory_type"] == memory_type]

    def apply_fact_operations(self, user_id, operations):
        self.fact_ops.extend(operations)
        return {"applied": len(operations), "conflicts": 0,
                "fact_ids": [f"legacy-{i}" for i in range(len(operations))]}

    def list_fact_signatures(self, user_id):
        return [{"scope": op["scope"], "content": op["content"]}
                for op in self.fact_ops]

    def list_chunk_signatures(self, user_id, source_kind="legacy_summary"):
        return [
            {"session_id": c["session_id"], "agent_id": c["agent_id"],
             "content": c["content"], "offset_start": c.get("offset_start", 0),
             "offset_end": c.get("offset_end", 0)}
            for c in self.chunks if c.get("source_kind") == source_kind
        ]

    def insert_retrieval_chunks(self, chunks):
        if self.fail_insert_once:
            self.fail_insert_once = False
            raise RuntimeError("chunk insert failed")
        self.chunks.extend(chunks)
        return len(chunks)

    def record_agent_context_event(self, *args, **kwargs):
        return 1


class FakeRetrieval:
    def __init__(self):
        self.calls = []

    async def index_summary(self, user_id, session_id, agent_id, content,
                            start, end):
        self.calls.append((user_id, session_id, agent_id, content, start, end))
        return 1


class FakeFacts:
    pass


def _rows():
    now = datetime.datetime(2026, 12, 1, 10, 0, 0)
    return [
        {"id": "m1", "session_id": "5", "memory_id": "__user__",
         "memory_type": "fact", "content": "用户偏好价投 13800138000",
         "created_at": now.isoformat()},
        {"id": "m2", "session_id": "5", "memory_id": "a1",
         "memory_type": "fact", "content": "角色偏好白酒",
         "created_at": now.isoformat()},
        {"id": "m3", "session_id": "5", "memory_id": "a1",
         "memory_type": "summary", "content": "上次聊白酒",
         "created_at": now.isoformat()},
        {"id": "m4", "session_id": "bad", "memory_id": "a1",
         "memory_type": "summary", "content": "无数字会话",
         "created_at": now.isoformat()},
    ]


@pytest.mark.asyncio
async def test_legacy_migration_is_idempotent():
    db = FakeDB(_rows()[:3])
    facts = FakeFacts()
    retrieval = FakeRetrieval()
    first = await migrate_legacy_memories(db, facts, retrieval)
    second = await migrate_legacy_memories(db, facts, retrieval)
    assert first == {"facts": 2, "summaries": 1}
    assert second == {"facts": 0, "summaries": 0}
    assert len(db.fact_ops) == 2
    assert all(op["op"] == "legacy" for op in db.fact_ops)
    assert all(op["source_message_ids"] == [] for op in db.fact_ops)
    assert [op["scope"] for op in db.fact_ops] == ["__user__", "a1"]
    assert "13800138000" not in db.fact_ops[0]["content"]
    assert "[REDACTED:PHONE]" in db.fact_ops[0]["content"]
    assert retrieval.calls == [("owner", 5, "a1", "上次聊白酒", None, None)]


@pytest.mark.asyncio
async def test_legacy_migration_real_retrieval_marks_legacy_summary():
    db = FakeDB(_rows()[2:])
    retrieval = RetrievalService(db)
    first = await migrate_legacy_memories(db, FakeFacts(), retrieval)
    assert first == {"facts": 0, "summaries": 1}
    assert len(db.chunks) == 1
    chunk = db.chunks[0]
    assert chunk["source_kind"] == "legacy_summary"
    assert chunk["agent_id"] == "a1"
    assert chunk["content"] == "上次聊白酒"


@pytest.mark.asyncio
async def test_legacy_migration_redacts_summary_content():
    rows = [{"id": "m1", "session_id": "5", "memory_id": "__user__",
             "memory_type": "summary", "content": "电话 13800138000",
             "created_at": None}]
    db = FakeDB(rows)
    await migrate_legacy_memories(db, FakeFacts(), RetrievalService(db))
    assert "[REDACTED:PHONE]" in db.chunks[0]["content"]
    assert "13800138000" not in db.chunks[0]["content"]


@pytest.mark.asyncio
async def test_legacy_migration_rerun_after_chunk_failure_no_duplicates():
    db = FakeDB(_rows()[:3])
    retrieval = RetrievalService(db)
    db.fail_insert_once = True
    with pytest.raises(RuntimeError):
        await migrate_legacy_memories(db, FakeFacts(), retrieval)
    assert "p1_legacy_agent_memories" not in db.state
    assert len(db.fact_ops) == 2
    assert db.chunks == []

    second = await migrate_legacy_memories(db, FakeFacts(), retrieval)
    assert second["facts"] == 0
    assert second["summaries"] == 1
    assert len(db.fact_ops) == 2
    assert len(db.chunks) == 1
    assert "p1_legacy_agent_memories" in db.state


@pytest.mark.asyncio
async def test_legacy_migration_rerun_after_state_write_failure_no_duplicates():
    db = FakeDB(_rows()[:3])
    retrieval = RetrievalService(db)
    db.fail_state_once = True
    with pytest.raises(RuntimeError):
        await migrate_legacy_memories(db, FakeFacts(), retrieval)
    assert len(db.fact_ops) == 2
    assert len(db.chunks) == 1

    second = await migrate_legacy_memories(db, FakeFacts(), retrieval)
    assert second == {"facts": 0, "summaries": 0}
    assert len(db.fact_ops) == 2
    assert len(db.chunks) == 1
    assert "p1_legacy_agent_memories" in db.state
