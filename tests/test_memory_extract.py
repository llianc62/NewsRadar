"""P1 extraction tests: facts ops, summary chunks, retries/deadletters."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime

import pytest

import agent.memory as memory_mod
from agent.memory import MemoryExtractor, extract_new_memories
from agent.retrieval import RetrievalService

T1 = datetime(2026, 11, 24, 10, 0, 0)
T2 = datetime(2026, 11, 24, 10, 5, 0)


class FakeDefn:
    def __init__(self, id, name):
        self.id = id
        self.name = name


def _row(mid, sid, role="user", agent="0", content="内容", created=T1,
         tool_name=None, tool_call_id=None, user_id="owner",
         content_ref=None):
    return {
        "id": mid, "session_id": sid, "turn_id": 1, "role": role,
        "agent_id": agent, "user_id": user_id, "model_version": "",
        "content": content, "content_ref": content_ref, "tool_calls": None,
        "tool_call_id": tool_call_id, "tool_name": tool_name,
        "reasoning": None, "reasoning_ref": None, "token_count": 4,
        "redacted": True, "created_at": created,
    }


class FakeDB:
    def __init__(self, sessions=None, messages=None, definitions=None,
                 facts=None, deadletters=None):
        self.sessions = sessions or []
        self.messages = messages or {}
        self.definitions = definitions or []
        self.facts = facts or []
        self.deadletters_in = deadletters or []
        self.commits = []
        self.deadletters = []
        self.fact_ops = []
        self.versions = []
        self.since_calls = []
        self.replayed = []
        self.events = []

    def pending(self):
        return [
            s for s in self.sessions
            if any(r["id"] > s["last_message_id"]
                   for r in self.messages.get(s["session_id"], []))
        ]

    def get_sessions_with_pending_dialog_messages(self):
        return self.pending()

    def get_dialog_messages_since(self, session_id, after_id, limit):
        self.since_calls.append((session_id, after_id, limit))
        rows = [r for r in self.messages.get(session_id, [])
                if r["id"] > after_id]
        return rows[:limit]

    def list_agent_definitions(self):
        return self.definitions

    def list_active_facts(self, user_id, scopes):
        return [f for f in self.facts if f.get("scope") in scopes]

    def apply_fact_operations(self, user_id, operations):
        self.fact_ops.extend(operations)
        ids = []
        for op in operations:
            if op["op"] in ("add", "conflict", "legacy"):
                fid = f"new-{len(self.facts)}"
                self.facts.append({
                    "fact_id": fid, "user_id": user_id,
                    "scope": op["scope"], "content": op["content"],
                    "status": "active", "version": 1, "conflict_flag": False,
                })
                ids.append(fid)
            else:
                ids.append(op.get("fact_id") or "f")
                for f in self.facts:
                    if f["fact_id"] == op.get("fact_id"):
                        f["content"] = op["content"]
            self.versions.append({
                "op": op["op"], "fact_id": ids[-1],
                "content": op.get("content"),
                "scope": op["scope"],
            })
        return {"applied": len(operations), "conflicts": 0, "fact_ids": ids}

    def _advance_cursor(self, session_id, last_message_id):
        for s in self.sessions:
            if s["session_id"] == session_id:
                s["last_message_id"] = max(
                    s["last_message_id"], last_message_id)

    def commit_extraction_progress(self, session_id, last_message_id,
                                   chunks=None):
        self.commits.append((session_id, last_message_id, chunks))
        self._advance_cursor(session_id, last_message_id)

    def commit_extraction_batch(self, session_id, last_message_id,
                                chunks=None, fact_operation_groups=None):
        self.commits.append((session_id, last_message_id, chunks))
        applied = 0
        for group in fact_operation_groups or []:
            ops = group.get("operations") or []
            if not ops:
                continue
            res = self.apply_fact_operations(
                group.get("user_id", "owner"), ops)
            applied += int(res.get("applied", 0))
        self._advance_cursor(session_id, last_message_id)
        return {"applied": applied, "conflicts": 0, "fact_ids": [],
                "chunks_inserted": len(chunks or [])}

    def record_deadletter(self, kind, session_id, scope, reason, attempts,
                          payload_ref="", message_start_id=None,
                          message_end_id=None):
        self.deadletters.append({
            "kind": kind, "session_id": session_id, "scope": scope,
            "reason": reason, "attempts": attempts,
            "message_start_id": message_start_id,
            "message_end_id": message_end_id,
        })
        return len(self.deadletters)

    def list_deadletters(self, limit=100, unreplayed_only=True):
        return list(self.deadletters_in)

    def mark_deadletter_replayed(self, deadletter_id):
        self.replayed.append(deadletter_id)

    def record_agent_context_event(self, session_id, event, tokens=0,
                                   latency_ms=0, detail=None, turn_id=None,
                                   agent_id="0", user_id="owner"):
        self.events.append({"session_id": session_id, "event": event,
                            "tokens": tokens, "detail": detail or {},
                            "user_id": user_id, "agent_id": agent_id})
        return len(self.events)


def make_llm(reply, calls=None):
    async def llm_chat(messages):
        if calls is not None:
            calls.append(messages)
        if callable(reply):
            return reply(messages)
        return reply

    return llm_chat


def json_reply(*facts):
    return json.dumps({"memories": [
        {"op": "add", "scope": scope, "content": content,
         "source_message_ids": [1]}
        for scope, content in facts
    ]})


def summary_reply(scope, content, *facts):
    return json.dumps({
        "memories": [{"op": "add", "scope": s, "content": c,
                      "source_message_ids": [1]} for s, c in facts],
        "session_summary": {"scope": scope, "content": content},
    })


def one_session(sid=5, rows=None):
    rows = rows if rows is not None else [
        _row(1, 5, "user", "0", "我长期做价投", T1),
        _row(2, 5, "assistant", "0", "好的", T1),
        _row(3, 5, "user", "0", "盯白酒", T2),
        _row(4, 5, "assistant", "a1", "记下了", T2),
    ]
    return [{"session_id": sid, "max_id": rows[-1]["id"] if rows else 0,
             "last_message_id": 0}], {sid: rows}


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch):
    monkeypatch.setattr(memory_mod, "_LLM_RETRY_DELAYS", (0.0, 0.0))


@pytest.mark.asyncio
async def test_no_sessions_skips_llm():
    calls = []
    db = FakeDB()
    assert await extract_new_memories(db, {}, llm_chat=make_llm("{}", calls)) == 0
    assert calls == [] and db.commits == []


@pytest.mark.asyncio
async def test_empty_batch_still_advances_cursor():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(json.dumps({"memories": []})))
    assert n == 0
    assert db.commits[0][:2] == (5, 4)
    chunks = db.commits[0][2]
    assert len(chunks) == 4
    assert all(c["source_kind"] == "message" for c in chunks)
    assert [c["source_message_ids"][0] for c in chunks] == [1, 2, 3, 4]
    assert db.since_calls == [(5, 0, 200)]


@pytest.mark.asyncio
async def test_mixed_session_labels_speakers_and_routes_scope():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    calls = []
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(
            json_reply(("__user__", "用户长期做价值投资"),
                       ("巴菲特", "用户请巴菲特盯白酒")), calls))
    transcript = calls[0][1]["content"]
    assert "[id=1] 用户: 我长期做价投" in transcript
    assert "[id=2] [助手]: 好的" in transcript
    assert "[id=4] [巴菲特]: 记下了" in transcript
    assert n == 2
    assert [(o["scope"], o["content"]) for o in db.fact_ops] == [
        ("__user__", "用户长期做价值投资"),
        ("a1", "用户请巴菲特盯白酒"),
    ]
    assert db.commits[0][:2] == (5, 4)


@pytest.mark.asyncio
async def test_tool_rows_included_in_transcript():
    sessions, messages = one_session(rows=[
        _row(1, 5, "user", "0", "查新闻"),
        _row(2, 5, "tool", "a1", "热点新闻结果", tool_name="search_news",
             tool_call_id="tc1"),
    ])
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    calls = []
    await extract_new_memories(db, {}, llm_chat=make_llm(json_reply(), calls))
    assert "[id=2] [工具(search_news)]: 热点新闻结果" in calls[0][1]["content"]


@pytest.mark.asyncio
async def test_unknown_scope_dropped_but_cursor_advances():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(json_reply(("不存在", "丢弃"))))
    assert n == 0 and db.fact_ops == []
    assert db.commits[0][:2] == (5, 4)


@pytest.mark.asyncio
async def test_invalid_json_retries_once_then_deadletters():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm("没有值得记的东西", calls))
    assert n == 0
    assert len(calls) == 2
    assert len(db.deadletters) == 1
    assert db.deadletters[0]["kind"] == "extract"
    assert db.deadletters[0]["attempts"] == 2
    assert db.deadletters[0]["session_id"] == 5
    assert db.commits == [(5, 4, None)]


@pytest.mark.asyncio
async def test_invalid_schema_retries_once_then_deadletters():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []
    bad = json.dumps({"memories": "not-a-list"})
    n = await extract_new_memories(db, {}, llm_chat=make_llm(bad, calls))
    assert n == 0 and len(calls) == 2
    assert db.deadletters[0]["reason"] == "invalid schema"


@pytest.mark.asyncio
async def test_json_inside_code_fence_is_parsed():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    raw = "```json\n" + json_reply(("__user__", "用户偏好价投")) + "\n```"
    n = await extract_new_memories(db, {}, llm_chat=make_llm(raw))
    assert n == 1


@pytest.mark.asyncio
async def test_llm_failure_retries_3_deadletters_advances_and_others_continue():
    sessions = [
        {"session_id": 1, "max_id": 2, "last_message_id": 0},
        {"session_id": 2, "max_id": 2, "last_message_id": 0},
    ]
    messages = {
        1: [_row(2, 1, "user", "0", "boom", T1)],
        2: [_row(2, 2, "user", "0", "ok", T1)],
    }
    db = FakeDB(sessions=sessions, messages=messages)
    calls = {"boom": 0}

    async def llm_chat(messages_):
        if "boom" in messages_[1]["content"]:
            calls["boom"] += 1
            raise RuntimeError("llm down")
        return json.dumps({"memories": [{
            "op": "add", "scope": "__user__", "content": "事实",
            "source_message_ids": [2]}]})

    n = await extract_new_memories(db, {}, llm_chat=llm_chat)
    assert calls["boom"] == 3
    assert n == 1
    assert db.deadletters[0]["kind"] == "extract"
    assert db.deadletters[0]["attempts"] == 3
    assert db.deadletters[0]["message_start_id"] == 2
    assert [c[0] for c in db.commits] == [1, 2]
    assert db.commits[0][2] is None


@pytest.mark.asyncio
async def test_add_update_supersede_routed_with_sources():
    fact_old = {
        "fact_id": "f-old", "user_id": "owner", "scope": "__user__",
        "content": "旧偏好", "status": "active", "version": 1,
        "conflict_flag": False,
    }
    fact_upd = {
        "fact_id": "f-upd", "user_id": "owner", "scope": "__user__",
        "content": "原偏好", "status": "active", "version": 1,
        "conflict_flag": False,
    }
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                facts=[fact_old, fact_upd])
    reply = json.dumps({"memories": [
        {"op": "add", "scope": "__user__", "content": "新增事实",
         "source_message_ids": [1, 2]},
        {"op": "update", "fact_id": "f-upd", "scope": "__user__",
         "content": "更新事实", "source_message_ids": [3], "reason": "更正"},
        {"op": "supersede", "fact_id": "f-old", "scope": "__user__",
         "content": "覆盖事实", "source_message_ids": [4], "reason": "覆盖"},
    ]})
    n = await extract_new_memories(db, {}, llm_chat=make_llm(reply))
    assert n == 3
    assert [o["op"] for o in db.fact_ops] == ["add", "update", "supersede"]
    assert db.fact_ops[0]["source_message_ids"] == [1, 2]
    assert db.fact_ops[1]["fact_id"] == "f-upd"
    assert db.fact_ops[2]["fact_id"] == "f-old"
    assert db.facts[0]["status"] == "active"  # fake DB keeps versions


@pytest.mark.asyncio
async def test_summary_chunk_indexed_with_source_kind():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(
            summary_reply("巴菲特", "用户请巴菲特点评市场",
                          ("__user__", "用户长期做价投"))))
    assert n == 2
    chunks = db.commits[0][2]
    summaries = [c for c in chunks if c["source_kind"] == "session_summary"]
    assert len(summaries) == 1
    chunk = summaries[0]
    assert chunk["agent_id"] == "a1"
    assert chunk["message_start_id"] == 1
    assert chunk["message_end_id"] == 4
    assert chunk["session_id"] == 5
    assert chunk["content"] == "用户请巴菲特点评市场"
    messages = [c for c in chunks if c["source_kind"] == "message"]
    assert [c["source_message_ids"][0] for c in messages] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_summary_user_scope_routes_to_user_scope():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(summary_reply("__user__", "纯助手会话小结")))
    assert n == 1
    summaries = [c for c in db.commits[0][2]
                 if c["source_kind"] == "session_summary"]
    assert len(summaries) == 1
    assert summaries[0]["agent_id"] == "__user__"


@pytest.mark.asyncio
async def test_summary_unknown_scope_dropped_fact_still_applied():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(summary_reply(
            "格雷厄姆", "无关小结", ("__user__", "用户长期做价投"))))
    assert n == 1
    chunks = db.commits[0][2]
    assert chunks and all(c["source_kind"] == "message" for c in chunks)


@pytest.mark.asyncio
async def test_huge_message_capped_and_own_batch():
    huge = "头" * 2000 + "中" * 46000 + "尾" * 2000
    sessions, messages = one_session(rows=[
        _row(1, 5, "user", "0", huge, T1),
    ])
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []
    await extract_new_memories(db, {}, llm_chat=make_llm(
        json.dumps({"memories": []}), calls))
    transcript = calls[0][1]["content"]
    assert "…[中段省略]" in transcript
    assert len(transcript) < 5000
    assert len(db.commits) == 1 and db.commits[0][1] == 1


@pytest.mark.asyncio
async def test_char_budget_splits_batches():
    rows = [_row(i, 90, "user", "0", f"m{i}" + "x" * 5000, T1)
            for i in range(1, 17)]
    db = FakeDB(
        sessions=[{"session_id": 90, "max_id": 16, "last_message_id": 0}],
        messages={90: rows},
    )
    calls = []

    def reply(messages_):
        import re as _re
        match = _re.search(r"\[id=(\d+)\]", messages_[1]["content"])
        return json.dumps({"memories": [{
            "op": "add", "scope": "__user__", "content": "事实",
            "source_message_ids": [int(match.group(1))]}]})

    n = await extract_new_memories(db, {}, llm_chat=make_llm(reply, calls))
    assert len(calls) == len(db.commits) == 3
    assert [c[1] for c in db.commits] == [7, 14, 16]
    assert "用户: m1" in calls[0][1]["content"]
    assert "用户: m8" not in calls[0][1]["content"]
    assert n == 3


@pytest.mark.asyncio
async def test_extraction_indexes_message_chunks_with_tool_blob_and_redaction():
    class FakeBlob:
        def __init__(self, data):
            self.data = data

        def get_bytes(self, ref):
            return self.data[ref]

    class FakeDialogHistory:
        def __init__(self):
            self._blob = FakeBlob({
                "blob/1": "完整正文 13800138000 热点内容".encode("utf-8"),
            })

    sessions, messages = one_session(sid=6, rows=[
        _row(1, 6, "user", "0", "简短预览 13800138000", content_ref="blob/1"),
        _row(2, 6, "tool", "a1", "工具结果热点", tool_name="search_news",
             tool_call_id="tc1"),
    ])
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    retrieval = RetrievalService(db, dialog_history=FakeDialogHistory())
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(
            summary_reply("a1", "会话小结 热点", ("__user__", "用户偏好"))),
        retrieval_service=retrieval)
    assert n == 2
    chunks = db.commits[0][2]
    msg_chunks = [c for c in chunks if c["source_kind"] == "message"]
    by_id = {c["source_message_ids"][0]: c for c in msg_chunks}
    assert set(by_id) == {1, 2}
    # blob 全文读取 + 先脱敏
    assert "完整正文" in by_id[1]["content"]
    assert "热点内容" in by_id[1]["content"]
    assert "13800138000" not in by_id[1]["content"]
    assert "[REDACTED:PHONE]" in by_id[1]["content"]
    # tool 行同样入索引
    assert "工具结果热点" in by_id[2]["content"]
    assert by_id[2]["source_message_ids"] == [2]
    assert any(c["source_kind"] == "session_summary" for c in chunks)


@pytest.mark.asyncio
async def test_extractor_triggers_consolidation_after_extraction_and_on_timer():
    class TriggerFacts:
        def __init__(self):
            self.needs = []
            self.consolidated = []

        async def apply_operations(self, user_id, agent_id, ops, batch_ids):
            return {"applied": 0, "conflicts": 0, "fact_ids": []}

        async def needs_consolidation(self, user_id, scope):
            self.needs.append((user_id, scope))
            return scope == "__user__"

        async def consolidate(self, user_id, scope):
            self.consolidated.append((user_id, scope))
            return {"applied": 0, "deadlettered": False}

    sessions, messages = one_session(sid=61)
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("role-a", "角色A")])
    facts = TriggerFacts()
    extractor = MemoryExtractor(
        db, {}, llm_chat=make_llm(json.dumps({"memories": []})),
        fact_service=facts, user_id="u1")
    await extractor.poke("close", 61)
    assert facts.needs == [("u1", "__user__"), ("u1", "role-a")]
    assert facts.consolidated == [("u1", "__user__")]

    # 无待提炼会话时，定时触发仍检查并执行 consolidation
    facts.needs.clear()
    facts.consolidated.clear()
    empty_db = FakeDB(definitions=[FakeDefn("role-a", "角色A")])
    extractor2 = MemoryExtractor(
        empty_db, {}, llm_chat=make_llm("{}"),
        fact_service=facts, user_id="u1")
    await extractor2.poke("timer")
    assert facts.needs == [("u1", "__user__"), ("u1", "role-a")]
    assert facts.consolidated == [("u1", "__user__")]


@pytest.mark.asyncio
async def test_consolidation_failure_deadletters_and_keeps_facts():
    from agent.facts import FactService

    facts = [
        {"fact_id": "f1", "user_id": "owner", "scope": "__user__",
         "content": "喜欢 A", "status": "active", "version": 1,
         "conflict_flag": True},
        {"fact_id": "f2", "user_id": "owner", "scope": "__user__",
         "content": "喜欢 B", "status": "active", "version": 1,
         "conflict_flag": True},
    ]
    db = FakeDB(facts=facts)
    fact_service = FactService(
        db, conflict_threshold=1, interval_hours=24,
        llm_chat=make_llm("not json"))
    extractor = MemoryExtractor(db, {}, fact_service=fact_service)
    await extractor.poke("timer")
    assert len(db.deadletters) == 1
    assert db.deadletters[0]["kind"] == "consolidate"
    assert db.deadletters[0]["scope"] == "__user__"
    assert [f["content"] for f in db.facts] == ["喜欢 A", "喜欢 B"]
    assert any(e["event"] == "fact_consolidate" and
               e["detail"].get("deadlettered") is True for e in db.events)


@pytest.mark.asyncio
async def test_existing_facts_passed_to_llm_and_redaction():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages, facts=[{
        "fact_id": "f1", "user_id": "owner", "scope": "__user__",
        "content": "旧偏好", "status": "active", "version": 1,
        "conflict_flag": False,
    }])
    calls = []
    await extract_new_memories(
        db, {}, llm_chat=make_llm(
            json_reply(("__user__", "联系 13800138000")), calls))
    prompt = calls[0][1]["content"]
    assert "fact_id=f1" in prompt and "旧偏好" in prompt
    assert "13800138000" not in db.fact_ops[0]["content"]
    assert "[REDACTED:PHONE]" in db.fact_ops[0]["content"]


@pytest.mark.asyncio
async def test_commit_failure_deadletters_and_leaves_cursor():
    class BrokenBatchDB(FakeDB):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.batch_attempts = 0

        def commit_extraction_batch(self, session_id, last_message_id,
                                    chunks=None, fact_operation_groups=None):
            self.batch_attempts += 1
            raise RuntimeError("vector dimension mismatch")

    sessions, messages = one_session(sid=77)
    db = BrokenBatchDB(sessions=sessions, messages=messages)
    llm = make_llm(json.dumps({"memories": []}))
    await extract_new_memories(db, {}, llm_chat=llm)
    assert db.batch_attempts == 1
    assert db.commits == []
    assert sessions[0]["last_message_id"] == 0
    assert len(db.deadletters) == 1
    assert db.deadletters[0]["kind"] == "extract"
    assert "commit failed" in db.deadletters[0]["reason"]
    assert db.deadletters[0]["message_end_id"] == 4


@pytest.mark.asyncio
async def test_close_awaits_pending_task(caplog):
    order = []

    async def pending():
        await asyncio.sleep(0.01)
        order.append("task-done")

    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)

    async def llm_chat(messages_):
        order.append("llm")
        return json.dumps({"memories": []})

    t = asyncio.get_running_loop().create_task(pending())
    extractor = MemoryExtractor(db, {}, llm_chat=llm_chat)
    with caplog.at_level(logging.INFO, logger="agent.memory_extract"):
        await extractor.poke("close", 5, wait_for=t)
    assert order == ["task-done", "llm"]
    assert len([r for r in caplog.records if "trigger fired" in r.message]) == 1


@pytest.mark.asyncio
async def test_drain_until_empty():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []
    extractor = MemoryExtractor(db, {}, llm_chat=make_llm(
        json.dumps({"memories": []}), calls))
    await extractor.poke("open", 5)
    assert len(calls) == 1 and len(db.commits) == 1
    assert db.pending() == []


@pytest.mark.asyncio
async def test_drain_stops_when_cursor_does_not_advance(caplog):
    class NeverDrainsDB(FakeDB):
        def commit_extraction_batch(self, session_id, last_message_id,
                                    chunks=None, fact_operation_groups=None):
            self.commits.append((session_id, last_message_id, chunks))

    sessions, messages = one_session(sid=79)
    db = NeverDrainsDB(sessions=sessions, messages=messages)
    extractor = MemoryExtractor(db, {}, llm_chat=make_llm(
        json.dumps({"memories": []})))
    with caplog.at_level(logging.WARNING, logger="agent.memory_extract"):
        await extractor.poke("close", 79)
    assert len(db.commits) == 1
    assert any("no progress" in r.message.lower() for r in caplog.records)


@pytest.mark.asyncio
async def test_drain_terminates_on_commit_failures():
    class BrokenBatchDB(FakeDB):
        def commit_extraction_batch(self, session_id, last_message_id,
                                    chunks=None, fact_operation_groups=None):
            raise RuntimeError("vector dimension mismatch")

    sessions, messages = one_session(sid=78)
    db = BrokenBatchDB(sessions=sessions, messages=messages)
    calls = []
    extractor = MemoryExtractor(db, {}, llm_chat=make_llm(
        json.dumps({"memories": []}), calls))
    await extractor.poke("close", 78)
    # Commit failure leaves the cursor unchanged, so the drain loop must stop
    # after one no-progress pass instead of retrying LLM forever.
    assert len(calls) == 1
    assert db.commits == []
    assert db.pending()
    assert len(db.deadletters) == 1


@pytest.mark.asyncio
async def test_serialized_by_lock():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []
    extractor = MemoryExtractor(db, {}, llm_chat=make_llm(
        json.dumps({"memories": []}), calls))
    await asyncio.gather(extractor.poke("close", 5), extractor.poke("switch", 5))
    assert len(calls) == 1 and len(db.commits) == 1


@pytest.mark.asyncio
async def test_cancelling_trigger_propagates_and_leaves_waited_task_alive():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []
    wait_for = asyncio.get_running_loop().create_future()
    extractor = MemoryExtractor(db, {}, llm_chat=make_llm(
        json.dumps({"memories": []}), calls))
    task = extractor.poke("close", 5, wait_for=wait_for)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not wait_for.cancelled()
    assert calls == [] and db.commits == []
    wait_for.cancel()


@pytest.mark.asyncio
async def test_db_failure_logged_not_raised(caplog):
    class BoomDB(FakeDB):
        def get_sessions_with_pending_dialog_messages(self):
            raise RuntimeError("db down")

    extractor = MemoryExtractor(BoomDB(), {}, llm_chat=make_llm("{}"))
    with caplog.at_level(logging.ERROR, logger="agent.memory_extract"):
        await extractor.poke("open", 5)
    assert any("failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_timer_start_and_stop():
    extractor = MemoryExtractor(FakeDB(), {}, interval_minutes=1)
    extractor.start_timer()
    assert extractor._timer_task is not None
    await extractor.stop_timer()
    assert extractor._timer_task is None


@pytest.mark.asyncio
async def test_extractor_runs_backfill_after_extraction():
    class FakeRetrieval:
        def __init__(self):
            self.calls = 0

        async def backfill_embeddings(self):
            self.calls += 1
            return {"processed": 0, "updated": 0, "failed": 0,
                    "skipped": False}

    sessions, messages = one_session(sid=63)
    db = FakeDB(sessions=sessions, messages=messages)
    retrieval = FakeRetrieval()
    extractor = MemoryExtractor(
        db, {}, llm_chat=make_llm(json.dumps({"memories": []})),
        retrieval_service=retrieval)
    await extractor.poke("close", 63)
    assert retrieval.calls == 1
    assert db.commits

    empty = FakeDB()
    extractor2 = MemoryExtractor(
        empty, {}, llm_chat=make_llm("{}"), retrieval_service=retrieval)
    await extractor2.poke("timer")
    assert retrieval.calls == 2


@pytest.mark.asyncio
async def test_extractor_backfill_failure_logged_not_raised(caplog):
    class FailingRetrieval:
        async def backfill_embeddings(self):
            raise RuntimeError("embed down")

    sessions, messages = one_session(sid=64)
    db = FakeDB(sessions=sessions, messages=messages)
    extractor = MemoryExtractor(
        db, {}, llm_chat=make_llm(json.dumps({"memories": []})),
        retrieval_service=FailingRetrieval())
    with caplog.at_level(logging.WARNING, logger="agent.memory_extract"):
        await extractor.poke("close", 64)
    assert db.commits
    assert any("backfill" in r.getMessage().lower()
               for r in caplog.records)


@pytest.mark.asyncio
async def test_replay_deadletters_consolidate():
    class FakeFacts:
        def __init__(self):
            self.calls = []

        async def consolidate(self, user_id, scope):
            self.calls.append((user_id, scope))
            return {"applied": 1, "deadlettered": False}

    db = FakeDB(deadletters=[{
        "id": 9, "kind": "consolidate", "session_id": None,
        "scope": "__user__", "attempts": 2,
    }])
    facts = FakeFacts()
    extractor = MemoryExtractor(db, {}, fact_service=facts)
    assert await extractor.replay_deadletters() == 1
    assert facts.calls == [("owner", "__user__")]
    assert db.replayed == [9]


class _RecordingObserver:
    def __init__(self):
        self.events = []
        self.usage = []

    async def record_event(self, ctx, event, **kwargs):
        self.events.append((ctx, event, kwargs))

    async def record_usage(self, ctx, **kwargs):
        self.usage.append((ctx, kwargs))


@pytest.mark.asyncio
async def test_extraction_observer_records_event_and_usage():
    from agent.observability import LLMReply

    sessions, messages = one_session(sid=66)
    db = FakeDB(sessions=sessions, messages=messages)
    obs = _RecordingObserver()
    reply = LLMReply(
        json.dumps({
            "memories": [{"op": "add", "scope": "__user__",
                          "content": "事实", "source_message_ids": [1]}],
            "session_summary": {"scope": "__user__", "content": "小结"},
        }),
        usage={"prompt_tokens": 11, "completion_tokens": 5,
               "cached_tokens": 2},
        model="extract-model",
    )
    n = await extract_new_memories(db, {}, llm_chat=make_llm(reply),
                                   observer=obs)
    assert n == 2
    assert obs.usage
    ctx, kwargs = obs.usage[0]
    assert kwargs["purpose"] == "extract"
    assert kwargs["model"] == "extract-model"
    assert kwargs["usage"]["prompt_tokens"] == 11
    assert ctx.session_id == "66"

    events = [e for e in obs.events if e[1] == "extraction"]
    assert len(events) == 1
    kw = events[0][2]
    detail = kw["detail"]
    assert detail["session_id"] == 66 and detail["cursor"] == 4
    assert detail["message_count"] == 4
    assert detail["facts_applied"] == 1
    assert detail["chunks_inserted"] >= 1
    assert detail["error"] is None
    assert kw["latency_ms"] >= 0


@pytest.mark.asyncio
async def test_extraction_observer_records_error_event():
    sessions, messages = one_session(sid=67)
    db = FakeDB(sessions=sessions, messages=messages)
    obs = _RecordingObserver()

    async def boom(messages_):
        raise RuntimeError("llm down")

    n = await extract_new_memories(db, {}, llm_chat=boom, observer=obs)
    assert n == 0
    events = [e for e in obs.events if e[1] == "extraction"]
    assert events and "llm down" in events[0][2]["detail"]["error"]
    assert events[0][2]["detail"]["facts_applied"] == 0
    assert events[0][2]["detail"]["chunks_inserted"] == 0


@pytest.mark.asyncio
async def test_memory_extractor_passes_observer_to_extraction():
    sessions, messages = one_session(sid=68)
    db = FakeDB(sessions=sessions, messages=messages)
    obs = _RecordingObserver()
    extractor = MemoryExtractor(
        db, {}, llm_chat=make_llm(json.dumps({"memories": []})),
        observer=obs)
    await extractor.poke("open", 68)
    assert [e[1] for e in obs.events if e[1] == "extraction"]
