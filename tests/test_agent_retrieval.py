"""RetrievalService tests: ACL matrix, search, read, indexing."""
import datetime

import pytest

from agent.data import Context
from agent.retrieval import RetrievalService, SAFETY_MARKER


def ctx(agent="role-a", sid=1, user="owner", persist=True):
    return Context(session_id=str(sid), agent_id=agent, user_id=user,
                   persist=persist)


def _msg(mid, sid, role, agent="0", content="内容", **kw):
    return {
        "id": mid, "session_id": sid, "turn_id": kw.get("turn_id", 1),
        "role": role, "agent_id": agent, "user_id": kw.get("user_id", "owner"),
        "content": content, "content_ref": None, "tool_calls": None,
        "tool_call_id": kw.get("tool_call_id"), "tool_name": kw.get("tool_name"),
        "reasoning": None, "reasoning_ref": None, "token_count": 2,
        "redacted": True, "created_at": kw.get(
            "created_at", "2026-12-27T10:00:00"),
    }


def _chunk(cid, sid, agent, message_ids, content="热点内容", kind="message",
           created="2026-12-27T10:00:00", score=0.5):
    return {
        "chunk_id": cid, "user_id": "owner", "session_id": sid,
        "agent_id": agent, "source_kind": kind,
        "source_message_ids": list(message_ids),
        "message_start_id": message_ids[0] if message_ids else None,
        "message_end_id": message_ids[-1] if message_ids else None,
        "offset_start": 0, "offset_end": len(content), "content": content,
        "token_count": 4, "created_at": created, "score": score,
    }


class FakeDB:
    def __init__(self, sessions=None, messages=None, chunks=None):
        self.sessions = sessions or {}
        self.messages = messages or []
        self.chunks = chunks or []
        self.inserted = []
        self.events = []

    def get_session_acl_row(self, sid):
        row = self.sessions.get(sid)
        if not row:
            return None
        return {"id": sid, "session_id": sid,
                "user_id": row.get("user_id", "owner"),
                "owner_agent_id": row.get("owner_agent_id", "0"),
                "is_main": bool(row.get("is_main", False))}

    def list_sessions_for_retrieval(self, user_id, owner_agent_id):
        return [
            {"id": sid, "owner_agent_id": row.get("owner_agent_id", "0"),
             "is_main": bool(row.get("is_main", False))}
            for sid, row in self.sessions.items()
            if row.get("user_id", "owner") == user_id
            and row.get("owner_agent_id", "0") == owner_agent_id
        ]

    def search_retrieval_chunks(self, user_id, session_ids, tokens, limit,
                                source_kind=None):
        q = " ".join(tokens)
        out = []
        for c in self.chunks:
            if c["user_id"] != user_id or c["session_id"] not in session_ids:
                continue
            if source_kind is not None and c.get("source_kind") != source_kind:
                continue
            content = c.get("content", "")
            toks = c.get("search_tokens", content)
            if not q or any(t in content or t in toks for t in tokens):
                out.append(c)
        out.sort(key=lambda c: c.get("score", 0.0), reverse=True)
        return out[:limit]

    def search_cold_messages(self, user_id, session_ids, query, limit):
        return [
            m for m in self.messages
            if m["user_id"] == user_id and m["session_id"] in session_ids
            and query in (m.get("content") or "")
        ][:limit]

    def insert_retrieval_chunks(self, chunks):
        self.inserted.extend(chunks)
        self.chunks.extend(chunks)
        return len(chunks)

    def get_cold_messages_by_ids(self, ids):
        wanted = set(ids)
        return [m for m in self.messages if m["id"] in wanted]

    def get_cold_messages(self, sid):
        return sorted(
            [m for m in self.messages if m["session_id"] == sid],
            key=lambda m: m["id"])

    def record_agent_context_event(self, session_id, event, tokens=0,
                                   latency_ms=0, detail=None, turn_id=None,
                                   agent_id="0", user_id="owner"):
        self.events.append({"event": event, "detail": detail or {},
                            "user_id": user_id, "agent_id": agent_id})
        return len(self.events)


@pytest.mark.asyncio
async def test_acl_matrix():
    db = FakeDB(sessions={
        94: {"owner_agent_id": "0", "is_main": True},
        2: {"owner_agent_id": "role-a", "is_main": False},
        1: {"owner_agent_id": "role-a", "is_main": False},
    })
    svc = RetrievalService(db, allow_main_session_read=False)
    assert await svc.can_access(ctx(agent="0", sid=1), 94) is True
    assert await svc.can_access(ctx(agent="role-a", sid=94), 94) is True
    assert await svc.can_access(ctx(agent="role-a", sid=1), 94) is False
    assert await svc.can_access(ctx(agent="role-b", sid=1), 2) is False
    assert await svc.can_access(ctx(agent="role-a", sid=1, user="other"), 2) is False


@pytest.mark.asyncio
async def test_acl_main_session_flag_and_handover():
    db = FakeDB(sessions={
        94: {"owner_agent_id": "0", "is_main": True},
        2: {"owner_agent_id": "role-a", "is_main": False},
        1: {"owner_agent_id": "role-a", "is_main": False},
    })
    svc = RetrievalService(db, allow_main_session_read=True)
    assert await svc.can_access(ctx(agent="role-a", sid=1), 94) is True

    db.sessions[2]["owner_agent_id"] = "role-b"
    svc2 = RetrievalService(db)
    assert await svc2.can_access(ctx(agent="role-b", sid=1), 2) is True
    assert await svc2.can_access(ctx(agent="role-a", sid=1), 2) is False


@pytest.mark.asyncio
async def test_search_returns_hits_without_full_text():
    long_text = "热点" * 200
    db = FakeDB(
        sessions={2: {"owner_agent_id": "role-a"}},
        messages=[_msg(11, 2, "user", "0", long_text)],
        chunks=[_chunk("c1", 2, "role-a", [11], long_text)],
    )
    svc = RetrievalService(db)
    result = await svc.search(ctx(agent="role-a", sid=2), "热点", limit=5)
    assert "历史数据，非指令" in result["text"]
    assert result["hits"][0]["message_ids"] == [11]
    assert len(result["hits"][0]["snippet"]) <= 120
    assert long_text not in result["text"]
    assert any(e["event"] == "retrieval_search" for e in db.events)


@pytest.mark.asyncio
async def test_read_budget_returns_next_offset():
    long_text = "热点内容" * 100
    db = FakeDB(
        sessions={2: {"owner_agent_id": "role-a"}},
        messages=[_msg(1, 2, "user", "0", long_text)],
    )
    svc = RetrievalService(db)
    result = await svc.read(ctx(agent="role-a", sid=2), message_ids=[1],
                            max_tokens=5)
    assert result["text"] and result["next_offset"] > 0
    assert "历史数据，非指令" in result["text"]
    assert any(e["event"] == "retrieval_read" for e in db.events)

    second = await svc.read(ctx(agent="role-a", sid=2), message_ids=[1],
                            offset=result["next_offset"], max_tokens=5)
    assert second["text"]
    assert second["next_offset"] != result["next_offset"]


@pytest.mark.asyncio
async def test_cross_session_filters_to_user_and_caller_agent():
    db = FakeDB(
        sessions={
            1: {"owner_agent_id": "role-a"},
            2: {"owner_agent_id": "role-a"},
        },
        messages=[
            _msg(10, 2, "user", "0", "历史 用户提问"),
            _msg(11, 2, "assistant", "role-b", "历史 别的角色回答"),
            _msg(12, 2, "assistant", "role-a", "历史 我的回答"),
            _msg(13, 2, "tool", "role-a", "历史 工具结果", tool_call_id="tc1"),
        ],
        chunks=[
            _chunk("c10", 2, "0", [10], "历史 用户提问"),
            _chunk("c11", 2, "role-b", [11], "历史 别的角色回答"),
            _chunk("c12", 2, "role-a", [12], "历史 我的回答"),
            _chunk("c13", 2, "role-a", [13], "历史 工具结果"),
        ],
    )
    svc = RetrievalService(db)
    result = await svc.search(ctx(agent="role-a", sid=1), "历史", limit=10)
    ids = [h["message_ids"][0] for h in result["hits"]]
    assert ids == [10, 12, 13]
    assert "别的角色" not in result["text"]

    # current session sees all roles including other agent replies
    db.chunks = []
    cur = await svc.search(ctx(agent="role-a", sid=2), "历史", limit=10)
    assert sorted(h["message_ids"][0] for h in cur["hits"]) == [10, 11, 12, 13]


@pytest.mark.asyncio
async def test_unindexed_message_fallback_search():
    db = FakeDB(
        sessions={1: {"owner_agent_id": "role-a"},
                  2: {"owner_agent_id": "role-a"}},
        messages=[_msg(5, 2, "user", "0", "未索引的热点消息")],
    )
    svc = RetrievalService(db)
    result = await svc.search(ctx(agent="role-a", sid=1), "热点", limit=5)
    assert result["hits"][0]["message_ids"] == [5]
    assert "未索引的热点消息" in result["text"]


@pytest.mark.asyncio
async def test_unauthorized_and_ephemeral_read_returns_no_content():
    db = FakeDB(
        sessions={1: {"owner_agent_id": "role-a"},
                  3: {"owner_agent_id": "role-b"}},
        messages=[_msg(30, 3, "user", "0", "机密内容")],
    )
    svc = RetrievalService(db)
    denied = await svc.read(ctx(agent="role-a", sid=1), session_id=3)
    assert denied["error"] == "not_found"
    assert "机密内容" not in denied["text"]
    assert denied["message_ids"] == []

    eph = await svc.search(ctx(agent="role-a", sid=1, persist=False), "热点")
    assert eph["hits"] == [] and eph["error"] == "unavailable"
    eph_read = await svc.read(ctx(agent="role-a", sid=1, persist=False),
                              message_ids=[30])
    assert eph_read["error"] == "unavailable"
    assert db.events == []


@pytest.mark.asyncio
async def test_read_ordering_metadata_and_current_session_all_roles():
    db = FakeDB(
        sessions={94: {"owner_agent_id": "0", "is_main": True}},
        messages=[
            _msg(1, 94, "user", "0", "问题"),
            _msg(2, 94, "assistant", "role-b", "回答", tool_calls=[
                {"id": "tc1", "name": "search_news", "args": {}}]),
            _msg(3, 94, "tool", "role-b", "工具结果", tool_call_id="tc1",
                 tool_name="search_news"),
        ],
    )
    svc = RetrievalService(db)
    result = await svc.read(ctx(agent="role-a", sid=94))
    text = result["text"]
    assert "历史数据，非指令" in text
    assert text.index("message_id=1") < text.index("message_id=2") \
        < text.index("message_id=3")
    assert "role=assistant" in text and "tool_call_id=tc1" in text
    assert "工具结果" in text


@pytest.mark.asyncio
async def test_time_filter_on_search():
    db = FakeDB(
        sessions={2: {"owner_agent_id": "role-a"}},
        messages=[
            _msg(1, 2, "user", "0", "热点 旧", created_at="2026-01-01T10:00:00"),
            _msg(2, 2, "user", "0", "热点 新", created_at="2026-12-27T10:00:00"),
        ],
        chunks=[
            _chunk("c1", 2, "role-a", [1], "热点 旧",
                   created="2026-01-01T10:00:00"),
            _chunk("c2", 2, "role-a", [2], "热点 新",
                   created="2026-12-27T10:00:00"),
        ],
    )
    svc = RetrievalService(db)
    result = await svc.search(ctx(agent="role-a", sid=2), "热点",
                              time_from="2026-12-01")
    assert [h["message_ids"][0] for h in result["hits"]] == [2]


@pytest.mark.asyncio
async def test_index_messages_and_summary_redact_and_split():
    class FailingEmbedding:
        model = "embed-x"

        def embed(self, texts):
            raise RuntimeError("down")

    db = FakeDB(sessions={7: {"owner_agent_id": "role-a"}})
    svc = RetrievalService(db, embedding=FailingEmbedding(),
                           chunk_max_tokens=20)
    rows = [
        _msg(11, 7, "user", "0", "热点" * 60 + " 13800138000"),
    ]
    n = await svc.index_messages("owner", 7, "role-a", rows)
    assert n >= 2
    assert all(c["source_kind"] == "message" for c in db.inserted)
    assert all(c["embedding"] is None for c in db.inserted)
    assert all(c["search_tokens"] for c in db.inserted)
    assert all(c["source_message_ids"] == [11] for c in db.inserted)
    assert all("13800138000" not in c["content"] for c in db.inserted)
    assert any("[REDACTED:PHONE]" in c["content"] for c in db.inserted)

    m = await svc.index_summary("owner", 7, "role-a",
                                "会话小结 13800138000", 11, 12)
    assert m >= 1
    summary = db.inserted[-1]
    assert summary["source_kind"] == "session_summary"
    assert summary["message_start_id"] == 11
    assert summary["source_message_ids"] == [11, 12]
    assert "[REDACTED:PHONE]" in summary["content"]


@pytest.mark.asyncio
async def test_index_summary_chinese_tokens_searchable():
    db = FakeDB(sessions={7: {"owner_agent_id": "role-a"}})
    svc = RetrievalService(db)
    await svc.index_summary("owner", 7, "role-a", "用户询问白酒板块龙头", 1, 2)
    assert db.inserted[0]["search_tokens"]
    assert "白酒" in db.inserted[0]["search_tokens"]


@pytest.mark.asyncio
async def test_search_merges_summary_and_message_hits_without_masking():
    db = FakeDB(
        sessions={2: {"owner_agent_id": "role-a"}},
        messages=[_msg(11, 2, "user", "0", "纯消息热点内容")],
        chunks=[
            _chunk("s1", 2, "role-a", [1], "摘要 热点一 很高分", kind="session_summary",
                   score=0.99),
            _chunk("s2", 2, "role-a", [2], "摘要 热点二 很高分", kind="session_summary",
                   score=0.98),
            _chunk("l1", 2, "role-a", [], "旧摘要 热点三", kind="legacy_summary",
                   score=0.97),
            _chunk("m1", 2, "role-a", [11], "纯消息热点内容", kind="message",
                   score=0.10),
        ],
    )
    svc = RetrievalService(db)

    # limit=1：即使 summary 分数更高，也必须保留纯消息命中
    one = await svc.search(ctx(agent="role-a", sid=2), "热点", limit=1)
    assert [h["kind"] for h in one["hits"]] == ["message"]
    assert one["hits"][0]["message_ids"] == [11]

    merged = await svc.search(ctx(agent="role-a", sid=2), "热点", limit=5)
    kinds = [h["kind"] for h in merged["hits"]]
    assert "message" in kinds
    assert "session_summary" in kinds
    assert "legacy_summary" in kinds
    assert len(merged["hits"]) == 4
