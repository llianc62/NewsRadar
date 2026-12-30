"""FactService tests: injection, validation, versioning, consolidation."""
import datetime
import json
import logging

import pytest

from agent.data import Context
from agent.facts import FactService


def _fact(fid, scope, content, conflict=False, created="2026-12-27T10:00:00"):
    return {
        "fact_id": fid, "user_id": "owner", "scope": scope,
        "content": content, "status": "active", "source_message_ids": [1],
        "version": 1, "superseded_by": None, "conflict_flag": conflict,
        "created_at": created, "updated_at": created,
    }


class FakeDB:
    def __init__(self, facts=None):
        self.facts = facts or []
        self.fact_ops = []
        self.deadletters = []
        self.events = []
        self.device_calls = []

    def list_active_facts(self, user_id, scopes):
        return [f for f in self.facts
                if f["user_id"] == user_id and f["scope"] in scopes
                and f["status"] == "active"]

    def apply_fact_operations(self, user_id, operations):
        self.fact_ops.extend(operations)
        ids = []
        for op in operations:
            if op["op"] in ("add", "conflict", "legacy"):
                fid = f"new-{len(ids)}"
                ids.append(fid)
                self.facts.append(_fact(fid, op["scope"], op["content"]))
            else:
                ids.append(op.get("fact_id") or "new")
        return {"applied": len(operations), "conflicts": 0, "fact_ids": ids}

    def record_deadletter(self, kind, session_id, scope, reason, attempts,
                          payload_ref="", message_start_id=None,
                          message_end_id=None):
        self.deadletters.append({
            "kind": kind, "session_id": session_id, "scope": scope,
            "reason": reason, "attempts": attempts,
        })
        return len(self.deadletters)

    def record_agent_context_event(self, session_id, event, tokens=0,
                                   latency_ms=0, detail=None,
                                   turn_id=None, agent_id="0",
                                   user_id="owner"):
        self.events.append({"event": event, "detail": detail or {},
                            "session_id": session_id})
        return len(self.events)

    def get_last_fact_consolidation(self, user_id, scope):
        return None


@pytest.mark.asyncio
async def test_inject_global_then_role_facts():
    db = FakeDB([
        _fact("f-role", "role-a", "角色偏好"),
        _fact("f-global", "__user__", "全局规则"),
    ])
    svc = FactService(db)
    ctx = Context(session_id="1", agent_id="role-a")
    await svc.inject_blocks(ctx)
    blocks = [b.content for b in ctx.memories if b.source == "facts"]
    assert len(blocks) == 1
    assert "全局规则" in blocks[0] and "角色偏好" in blocks[0]
    assert blocks[0].index("全局规则") < blocks[0].index("角色偏好")
    assert "[__user__]" in blocks[0] and "[role-a]" in blocks[0]


@pytest.mark.asyncio
async def test_inject_excludes_other_role_and_is_idempotent():
    db = FakeDB([
        _fact("f-a", "role-a", "A 偏好"),
        _fact("f-b", "role-b", "B 秘密"),
    ])
    svc = FactService(db)
    ctx = Context(session_id="1", agent_id="role-a")
    await svc.inject_blocks(ctx)
    await svc.inject_blocks(ctx)
    blocks = [b for b in ctx.memories if b.source == "facts"]
    assert len(blocks) == 1
    assert "A 偏好" in blocks[0].content
    assert "B 秘密" not in blocks[0].content


@pytest.mark.asyncio
async def test_invalid_scope_fact_is_rejected():
    db = FakeDB()
    svc = FactService(db)
    res = await svc.apply_operations("owner", "role-a", [
        {"op": "add", "scope": "role-b", "content": "越权",
         "source_message_ids": [1]},
    ], [1])
    assert res["applied"] == 0 and db.fact_ops == []
    assert res["rejected"] == 1


@pytest.mark.asyncio
async def test_fact_with_source_outside_batch_rejected():
    db = FakeDB()
    svc = FactService(db)
    res = await svc.apply_operations("owner", "role-a", [
        {"op": "add", "scope": "__user__", "content": "合法", "source_message_ids": [9]},
    ], [1, 2])
    assert res["applied"] == 0 and db.fact_ops == []


@pytest.mark.asyncio
async def test_update_other_scope_fact_rejected():
    db = FakeDB([
        _fact("f-a", "role-a", "A 事实"),
        _fact("f-b", "role-b", "B 事实"),
    ])
    svc = FactService(db)
    res = await svc.apply_operations("owner", "role-a", [
        {"op": "update", "fact_id": "f-b", "scope": "role-a",
         "content": "篡改", "source_message_ids": [1]},
        {"op": "supersede", "fact_id": "f-b", "scope": "role-b",
         "content": "篡改", "source_message_ids": [1]},
    ], [1])
    assert res["applied"] == 0 and db.fact_ops == []


@pytest.mark.asyncio
async def test_apply_valid_operations_redacts_and_keeps_sources():
    db = FakeDB([_fact("f-a", "__user__", "旧偏好")])
    svc = FactService(db)
    res = await svc.apply_operations("owner", "role-a", [
        {"op": "add", "scope": "__user__", "content": "电话 13800138000",
         "source_message_ids": [1]},
        {"op": "update", "fact_id": "f-a", "scope": "__user__",
         "content": "新偏好", "source_message_ids": [2], "reason": "明确更正"},
        {"op": "bogus", "scope": "__user__", "content": "x"},
    ], [1, 2])
    assert res["applied"] == 2
    assert len(db.fact_ops) == 2
    assert "13800138000" not in db.fact_ops[0]["content"]
    assert "[REDACTED:PHONE]" in db.fact_ops[0]["content"]
    assert db.fact_ops[0]["source_message_ids"] == [1]


@pytest.mark.asyncio
async def test_prepare_operations_validates_and_redacts_without_writing():
    db = FakeDB([_fact("f-a", "__user__", "旧偏好")])
    svc = FactService(db)
    res = await svc.prepare_operations("owner", "role-a", [
        {"op": "add", "scope": "__user__", "content": "电话 13800138000",
         "source_message_ids": [1]},
        {"op": "add", "scope": "role-b", "content": "越权",
         "source_message_ids": [1]},
    ], [1])
    assert res["rejected"] == 1
    assert len(res["operations"]) == 1
    assert res["operations"][0]["content"] == "电话 [REDACTED:PHONE]"
    assert db.fact_ops == []


@pytest.mark.asyncio
async def test_injection_caps_and_warns_without_silent_drop(caplog):
    db = FakeDB([
        _fact("f1", "__user__", "全局规则" * 20),
        _fact("f2", "role-a", "角色偏好" * 20),
    ])
    svc = FactService(db, max_tokens=10)
    ctx = Context(session_id="1", agent_id="role-a")
    with caplog.at_level(logging.WARNING, logger="agent.facts"):
        await svc.inject_blocks(ctx)
    assert "facts.truncated" in caplog.text
    block = next(b for b in ctx.memories if b.source == "facts")
    from agent.observability import estimate_tokens
    assert estimate_tokens(block.content) <= 10


@pytest.mark.asyncio
async def test_consolidation_failure_deadletters_and_keeps_facts():
    facts = [
        _fact("f1", "__user__", "喜欢 A"),
        _fact("f2", "__user__", "喜欢 B", conflict=True),
    ]
    db = FakeDB(facts)
    calls = []

    async def llm(messages):
        calls.append(messages)
        return "not json"

    svc = FactService(db, llm_chat=llm)
    res = await svc.consolidate("owner", "__user__")
    assert res["applied"] == 0
    assert len(calls) == 2  # invalid JSON retried once
    assert db.fact_ops == []
    assert len(db.deadletters) == 1
    assert db.deadletters[0]["kind"] == "consolidate"
    assert db.deadletters[0]["scope"] == "__user__"
    assert any(e["event"] == "fact_consolidate" for e in db.events)
    assert len(db.facts) == 2


@pytest.mark.asyncio
async def test_consolidation_success_applies_valid_ops():
    db = FakeDB([
        _fact("f1", "__user__", "喜欢 A"),
        _fact("f2", "__user__", "喜欢 B", conflict=True),
    ])

    async def llm(messages):
        return json.dumps({"operations": [{
            "op": "consolidate", "fact_ids": ["f1", "f2"],
            "scope": "__user__", "content": "用户同时喜欢 A 和 B",
            "source_message_ids": [1], "reason": "合并",
        }]})

    svc = FactService(db, llm_chat=llm)
    res = await svc.consolidate("owner", "__user__")
    assert res["applied"] == 1
    assert db.deadletters == []
    assert db.fact_ops[0]["op"] == "consolidate"
    assert db.fact_ops[0]["fact_ids"] == ["f1", "f2"]


@pytest.mark.asyncio
async def test_needs_consolidation_budget_conflict_or_interval():
    db = FakeDB([_fact("f1", "__user__", "很长" * 50, conflict=True)])
    svc = FactService(db, max_tokens=5, conflict_threshold=1,
                      interval_hours=24)
    assert await svc.needs_consolidation("owner", "__user__") is True

    db2 = FakeDB([_fact("f1", "__user__", "短", conflict=False)])
    svc2 = FactService(db2, max_tokens=3000, conflict_threshold=3,
                       interval_hours=24)

    def recent(user_id, scope):
        return {"created_at": datetime.datetime.now(
            datetime.timezone.utc).isoformat()}
    db2.get_last_fact_consolidation = recent
    assert await svc2.needs_consolidation("owner", "__user__") is False


@pytest.mark.asyncio
async def test_needs_consolidation_uses_conflict_threshold_and_interval_config():
    facts = [_fact("f1", "__user__", "A", conflict=True),
             _fact("f2", "__user__", "B", conflict=True)]
    db = FakeDB(facts)
    svc_below = FactService(db, max_tokens=3000, conflict_threshold=3,
                            interval_hours=24)
    recent = datetime.datetime.now(datetime.timezone.utc).isoformat()
    db.get_last_fact_consolidation = lambda u, s: {"created_at": recent}
    assert await svc_below.needs_consolidation("owner", "__user__") is False

    svc_at = FactService(db, max_tokens=3000, conflict_threshold=2,
                         interval_hours=24)
    assert await svc_at.needs_consolidation("owner", "__user__") is True

    old = (datetime.datetime.now(datetime.timezone.utc)
           - datetime.timedelta(hours=25)).isoformat()
    db.get_last_fact_consolidation = lambda u, s: {"created_at": old}
    svc_interval = FactService(db, max_tokens=3000, conflict_threshold=10,
                               interval_hours=24)
    assert await svc_interval.needs_consolidation("owner", "__user__") is True

    fresh = (datetime.datetime.now(datetime.timezone.utc)
             - datetime.timedelta(hours=23)).isoformat()
    db.get_last_fact_consolidation = lambda u, s: {"created_at": fresh}
    assert await svc_interval.needs_consolidation("owner", "__user__") is False

    db_empty = FakeDB([])
    svc_empty = FactService(db_empty)
    assert await svc_empty.needs_consolidation("owner", "__user__") is False


class _FactsObserver:
    def __init__(self):
        self.events = []
        self.usage = []

    async def record_event(self, ctx, event, **kwargs):
        self.events.append((ctx, event, kwargs))

    async def record_usage(self, ctx, **kwargs):
        self.usage.append((ctx, kwargs))


@pytest.mark.asyncio
async def test_consolidation_observer_records_usage_and_event_latency_tokens():
    from agent.observability import LLMReply

    db = FakeDB([_fact("f1", "__user__", "喜欢 A")])
    obs = _FactsObserver()

    async def llm(messages):
        return LLMReply(
            json.dumps({"operations": []}),
            usage={"prompt_tokens": 7, "completion_tokens": 2,
                   "cached_tokens": 0},
            model="cons-model",
        )

    svc = FactService(db, llm_chat=llm, observer=obs)
    await svc.consolidate("owner", "__user__")
    assert obs.usage
    ctx, kwargs = obs.usage[0]
    assert kwargs["purpose"] == "consolidate"
    assert kwargs["model"] == "cons-model"
    assert kwargs["usage"]["prompt_tokens"] == 7
    events = [e for e in obs.events if e[1] == "fact_consolidate"]
    assert events
    kw = events[0][2]
    assert kw["latency_ms"] >= 0 and kw["tokens"] > 0
    assert kw["detail"]["scope"] == "__user__"
