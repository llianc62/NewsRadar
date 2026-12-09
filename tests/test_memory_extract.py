"""Tests for agent.memory（记忆提炼区节）— session 级增量记忆提炼。"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime

import pytest

from agent.memory import (
    MemoryExtractor,
    USER_MEMORY_ID,
    _commit_failures,
    extract_new_memories,
)

T1 = datetime(2026, 11, 24, 10, 0, 0)
T2 = datetime(2026, 11, 24, 10, 5, 0)


# ── fakes ────────────────────────────────────────────────────────


class FakeDefn:
    def __init__(self, id, name):
        self.id = id
        self.name = name


class FakeDB:
    """Exposes the session-cursor queries the extractor consumes."""

    def __init__(self, sessions=None, messages=None, definitions=None,
                 pending_backfill=None):
        self.sessions = sessions or []
        self.messages = messages or {}
        self.definitions = definitions or []
        self.pending_backfill = pending_backfill or []
        self.commits = []            # (session_id, last_message_id, records)
        self.since_calls = []        # (session_id, after_id, limit)
        self.backfill_calls = []     # limit
        self.updated_embeddings = []

    def get_sessions_with_new_messages(self):
        return self.sessions

    def get_session_messages_since(self, session_id, after_id, limit):
        self.since_calls.append((session_id, after_id, limit))
        rows = [r for r in self.messages.get(session_id, []) if r["id"] > after_id]
        return rows[:limit]

    def list_agent_definitions(self):
        return self.definitions

    def commit_memory_extraction(self, session_id, last_message_id, records):
        self.commits.append((session_id, last_message_id, records))
        # 落库即推进游标:该 session 不再有积压(drain 测试依赖此行为)
        self.sessions = [
            s for s in self.sessions if s["session_id"] != session_id
        ]

    def get_memories_without_embedding(self, limit):
        self.backfill_calls.append(limit)
        return self.pending_backfill

    def update_memory_embeddings(self, rows):
        self.updated_embeddings.extend(rows)


class FakeEmbedding:
    def __init__(self, dim=2, error=None):
        self._dim = dim
        self._error = error
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        if self._error is not None:
            raise self._error
        return [[0.1 * (i + 1), 0.2] for i, _ in enumerate(texts)]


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
        {"scope": scope, "content": content} for scope, content in facts
    ]})


def summary_reply(scope, content, *facts):
    return json.dumps({
        "memories": [{"scope": s, "content": c} for s, c in facts],
        "session_summary": {"scope": scope, "content": content},
    })


def rows_mixed_session():
    return [
        {"id": 1, "session_id": 5, "role": "user", "agent_id": "0",
         "content": "我长期做价投", "created_at": T1},
        {"id": 2, "session_id": 5, "role": "assistant", "agent_id": "0",
         "content": "好的", "created_at": T1},
        {"id": 3, "session_id": 5, "role": "user", "agent_id": "a1",
         "content": "盯白酒", "created_at": T2},
        {"id": 4, "session_id": 5, "role": "assistant", "agent_id": "a1",
         "content": "记下了", "created_at": T2},
    ]


def one_session(sid=5, rows=None):
    return [{"session_id": sid, "max_id": 99, "last_message_id": 0}], \
        {sid: rows if rows is not None else rows_mixed_session()}


# ── tests ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_sessions_skips_llm():
    calls = []
    db = FakeDB(sessions=[])
    n = await extract_new_memories(db, {}, llm_chat=make_llm("{}", calls))
    assert n == 0
    assert calls == []
    assert db.commits == []


@pytest.mark.asyncio
async def test_empty_batch_still_advances_cursor():
    """零 fact 也必须提交游标，否则同批消息会被永久重提炼。"""
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    n = await extract_new_memories(db, {}, llm_chat=make_llm(json_reply()))

    assert n == 0
    assert len(db.commits) == 1
    sid, last_id, records = db.commits[0]
    assert (sid, last_id, records) == (5, 4, [])
    assert db.since_calls == [(5, 0, 200)]  # 从游标处、上限 200 续读


@pytest.mark.asyncio
async def test_mixed_session_labels_speakers_and_routes_scope():
    """混会话整段转写带主体标记；scope 分别路由画像与角色记忆。"""
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    calls = []

    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(
            json_reply(("user", "用户长期做价值投资"), ("巴菲特", "用户请巴菲特盯白酒")),
            calls,
        )
    )

    transcript = calls[0][1]["content"]
    assert "用户: 我长期做价投" in transcript
    assert "[助手]: 好的" in transcript
    assert "[巴菲特]: 记下了" in transcript

    assert n == 2
    _, last_id, records = db.commits[0]
    assert last_id == 4
    assert [(r["memory_id"], r["content"]) for r in records] == [
        (USER_MEMORY_ID, "用户长期做价值投资"),
        ("a1", "用户请巴菲特盯白酒"),
    ]
    assert all(r["memory_type"] == "fact" for r in records)
    assert all(r["created_at"] == T2 for r in records)  # 批次内最新源消息时间


@pytest.mark.asyncio
async def test_unknown_scope_dropped_but_cursor_advances():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(json_reply(("不存在", "丢弃"))))
    assert n == 0
    assert db.commits[0][2] == []


@pytest.mark.asyncio
async def test_non_json_output_advances_cursor_without_facts():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    n = await extract_new_memories(db, {}, llm_chat=make_llm("没有值得记的东西"))
    assert n == 0
    assert db.commits[0][2] == []


@pytest.mark.asyncio
async def test_json_inside_code_fence_is_parsed():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    raw = "```json\n" + json_reply(("user", "用户偏好价投")) + "\n```"
    n = await extract_new_memories(db, {}, llm_chat=make_llm(raw))
    assert n == 1


@pytest.mark.asyncio
async def test_llm_failure_keeps_those_cursors_and_others_continue():
    sessions = [
        {"session_id": 1, "max_id": 2, "last_message_id": 0},
        {"session_id": 2, "max_id": 2, "last_message_id": 0},
    ]
    messages = {
        1: [{"id": 2, "session_id": 1, "role": "user", "agent_id": "0",
             "content": "boom", "created_at": T1}],
        2: [{"id": 2, "session_id": 2, "role": "user", "agent_id": "0",
             "content": "ok", "created_at": T1}],
    }
    db = FakeDB(sessions=sessions, messages=messages)

    async def llm_chat(messages_):
        if "boom" in messages_[1]["content"]:
            raise RuntimeError("llm down")
        return json_reply(("user", "事实"))

    n = await extract_new_memories(db, {}, llm_chat=llm_chat)
    assert n == 1
    assert [c[0] for c in db.commits] == [2]  # 失败会话游标不动


@pytest.mark.asyncio
async def test_embedding_written_when_available():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    emb = FakeEmbedding()

    await extract_new_memories(
        db, {}, llm_chat=make_llm(json_reply(("user", "事实一"), ("user", "事实二"))),
        embedding=emb,
    )

    records = db.commits[0][2]
    assert emb.calls[0] == ["事实一", "事实二"]
    assert records[0]["embedding"] == [0.1, 0.2]
    assert records[1]["embedding"] == [0.2, 0.2]


@pytest.mark.asyncio
async def test_embedding_failure_still_commits_null():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    emb = FakeEmbedding(error=RuntimeError("ollama down"))

    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(json_reply(("user", "事实"))), embedding=emb,
    )
    assert n == 1
    assert db.commits[0][2][0]["embedding"] is None


@pytest.mark.asyncio
async def test_backfill_runs_after_extraction():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                pending_backfill=[{"id": "m-1", "content": "旧事实"}])
    emb = FakeEmbedding()

    await extract_new_memories(db, {}, llm_chat=make_llm(json_reply()), embedding=emb)

    assert db.backfill_calls == [50]
    assert db.updated_embeddings == [("m-1", [0.1, 0.2])]


@pytest.mark.asyncio
async def test_backfill_skipped_without_embedding_client():
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    await extract_new_memories(db, {}, llm_chat=make_llm(json_reply()))
    assert db.backfill_calls == []
    assert db.updated_embeddings == []


@pytest.mark.asyncio
async def test_unparseable_output_logs_warning(caplog):
    """非空但解析不了的输出要留日志，否则丢批与"确实没内容"无法区分。"""
    import logging

    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)

    with caplog.at_level(logging.WARNING, logger="agent.memory_extract"):
        n = await extract_new_memories(db, {}, llm_chat=make_llm("这不是 JSON"))

    assert n == 0
    assert any("unparseable" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_commit_failure_advances_cursor_after_retries(caplog):
    """commit 持续失败 → 第 3 轮降级只推游标，避免同批消息无限重提 LLM。"""
    import logging
    from agent.memory import _commit_failures

    _commit_failures.clear()

    class BrokenCommitDB(FakeDB):
        def commit_memory_extraction(self, session_id, last_message_id, records):
            if records:
                raise RuntimeError("vector dimension mismatch")
            super().commit_memory_extraction(
                session_id, last_message_id, records)

    sessions, messages = one_session(sid=77)
    db = BrokenCommitDB(sessions=sessions, messages=messages)
    llm = make_llm(json_reply(("user", "事实")))

    with caplog.at_level(logging.ERROR, logger="agent.memory_extract"):
        for _ in range(3):
            await extract_new_memories(db, {}, llm_chat=llm)

    assert [c[2] for c in db.commits] == [[]]  # 只有第 3 轮的降级提交落地
    assert db.commits[0][:2] == (77, 4)        # 游标推进到本批最后一条
    assert any("advancing cursor" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_batch_limit_truncates_and_cursor_resumes():
    """超过 200 条时游标停在截断处，下一轮从游标续跑剩余消息。"""
    rows = [
        {"id": i, "session_id": 88, "role": "user", "agent_id": "0",
         "content": f"m{i}", "created_at": T1}
        for i in range(1, 251)
    ]
    db = FakeDB(
        sessions=[{"session_id": 88, "max_id": 250, "last_message_id": 0}],
        messages={88: rows},
    )
    calls = []
    llm = make_llm(json_reply(("user", "事实")), calls)

    n1 = await extract_new_memories(db, {}, llm_chat=llm)
    assert n1 == 1
    assert db.commits[-1][1] == 200  # 游标停在截断处

    # 模拟数据库发现查询返回推进后的游标
    db.sessions = [{"session_id": 88, "max_id": 250,
                    "last_message_id": db.commits[-1][1]}]
    n2 = await extract_new_memories(db, {}, llm_chat=llm)
    assert n2 == 1
    assert db.commits[-1][1] == 250  # 剩余消息续跑完
    assert "m201" in calls[1][1]["content"]
    assert "m250" in calls[1][1]["content"]
    assert "m200" not in calls[1][1]["content"]


# ── 会话小结 + 字符预算分批 ────────────────────────────────────────


@pytest.mark.asyncio
async def test_summary_stored_as_summary_record():
    """同一次 LLM 调用的 session_summary 落成 memory_type='summary' 记录。"""
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(
            summary_reply("巴菲特", "用户请巴菲特点评市场",
                          ("user", "用户长期做价投"))))

    assert n == 2  # fact + summary
    sid, cursor, records = db.commits[0]
    types = {(r["memory_type"], r["memory_id"]) for r in records}
    assert ("fact", USER_MEMORY_ID) in types
    assert ("summary", "a1") in types        # scope 角色名 → 角色定义 id
    summary = next(r for r in records if r["memory_type"] == "summary")
    assert summary["content"] == "用户请巴菲特点评市场"
    assert summary["session_id"] == "5"
    assert summary["created_at"] == T2       # 批次内最新源消息时间


@pytest.mark.asyncio
async def test_summary_user_scope_routes_to_user_memory():
    """scope='user'（纯默认助手会话）→ 全局用户画像 memory_id。"""
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(summary_reply("user", "纯助手会话小结")))

    assert n == 1
    (record,) = db.commits[0][2]
    assert (record["memory_type"], record["memory_id"]) == (
        "summary", USER_MEMORY_ID)


@pytest.mark.asyncio
async def test_summary_unknown_scope_dropped():
    """未知 scope 的小结丢弃，fact 照常写入，游标仍推进。"""
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages,
                definitions=[FakeDefn("a1", "巴菲特")])
    n = await extract_new_memories(
        db, {}, llm_chat=make_llm(
            summary_reply("格雷厄姆", "无关小结", ("user", "用户长期做价投"))))

    assert n == 1
    records = db.commits[0][2]
    assert all(r["memory_type"] != "summary" for r in records)
    assert ("fact", USER_MEMORY_ID) in {
        (r["memory_type"], r["memory_id"]) for r in records}


@pytest.mark.asyncio
async def test_huge_message_capped_and_own_batch():
    """单条超长消息渲染取头+尾封顶，整段不进 LLM；自成一批只 commit 一次。"""
    huge = "头" * 2000 + "中" * 46000 + "尾" * 2000  # 50k
    sessions, messages = one_session(rows=[
        {"id": 1, "session_id": 5, "role": "user", "agent_id": "0",
         "content": huge, "created_at": T1},
    ])
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []
    await extract_new_memories(db, {}, llm_chat=make_llm(json_reply(), calls))

    transcript = calls[0][1]["content"]
    assert "…[中段省略]" in transcript
    assert len(transcript) < 5000            # 50k 全文没有进 LLM
    assert len(db.commits) == 1
    assert db.commits[0][1] == 1             # 游标 = 该消息 id


@pytest.mark.asyncio
async def test_char_budget_splits_batches():
    """累计渲染字符超预算时在消息边界切批，逐批 commit，游标无遗漏无重叠。"""
    # 每条 5002 字符 → 渲染封顶约 4k；16 条累计约 64k → 按 30k 预算切 3 批
    rows = [
        {"id": i, "session_id": 90, "role": "user", "agent_id": "0",
         "content": f"m{i}" + "x" * 5000, "created_at": T1}
        for i in range(1, 17)
    ]
    db = FakeDB(
        sessions=[{"session_id": 90, "max_id": 16, "last_message_id": 0}],
        messages={90: rows},
    )
    calls = []
    await extract_new_memories(
        db, {}, llm_chat=make_llm(json_reply(("user", "事实")), calls))

    assert len(calls) == len(db.commits) == 3
    assert [c[1] for c in db.commits] == [7, 14, 16]   # 消息边界游标
    assert "用户: m1" in calls[0][1]["content"]
    assert "用户: m8" not in calls[0][1]["content"]    # 第一批不含第二批首条
    assert all(c[2] for c in db.commits)               # 每批 records 独立非空


# ── MemoryExtractor ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_close_awaits_pending_task(caplog):
    """close 先等 wait_for 落库完再扫,不并发读取未落库的消息。"""
    order = []

    async def pending():
        await asyncio.sleep(0.01)   # 若不 await wait_for,llm 会先跑
        order.append("task-done")

    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)

    async def llm_chat(messages_):
        order.append("llm")
        return json_reply()

    t = asyncio.get_running_loop().create_task(pending())
    extractor = MemoryExtractor(db, {}, llm_chat=llm_chat)

    with caplog.at_level(logging.INFO, logger="agent.memory_extract"):
        await extractor.poke("close", 5, wait_for=t)

    assert order == ["task-done", "llm"]
    assert db.since_calls                       # 等落库后才真正扫
    assert len([r for r in caplog.records if "trigger fired" in r.message]) == 1


@pytest.mark.asyncio
async def test_drain_until_empty():
    """commit 后 backlog 清空 → 单次 drain 只跑一遍 extract。"""
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []
    extractor = MemoryExtractor(
        db, {}, llm_chat=make_llm(json_reply(), calls))

    await extractor.poke("open", 5)

    assert len(calls) == 1
    assert len(db.commits) == 1
    assert db.get_sessions_with_new_messages() == []   # 已移出积压


@pytest.mark.asyncio
async def test_drain_cap_warns_with_remaining(monkeypatch, caplog):
    """drain 打满 pass 上限且仍有积压 → warning 带剩余 session 数。"""
    monkeypatch.setattr("agent.memory._DRAIN_MAX_PASSES", 2)

    class NeverDrainsDB(FakeDB):
        def commit_memory_extraction(self, session_id, last_message_id, records):
            self.commits.append((session_id, last_message_id, records))  # 不清 backlog

    sessions, messages = one_session(sid=79)
    db = NeverDrainsDB(sessions=sessions, messages=messages)
    extractor = MemoryExtractor(db, {}, llm_chat=make_llm(json_reply()))

    with caplog.at_level(logging.WARNING, logger="agent.memory_extract"):
        await extractor.poke("close", 79)

    assert any("drain hit 2 passes" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_scheduled_task_strongly_referenced():
    """任务在跑时由 _tasks 强引用（asyncio 只持弱引用），完成后自动清空。"""
    sessions, messages = one_session()
    extractor = MemoryExtractor(
        FakeDB(sessions=sessions, messages=messages), {},
        llm_chat=make_llm(json_reply()))

    task = extractor.poke("open", 5)
    assert task in extractor._tasks

    await task
    await asyncio.sleep(0)              # done callback 经 call_soon 调度
    assert extractor._tasks == set()


@pytest.mark.asyncio
async def test_drain_terminates_on_commit_failures(caplog):
    """commit 恒抛 → 第 3 pass 降级推游标,backlog 清空,drain 终止且 llm 恰好 3 次。"""
    _commit_failures.clear()

    class BrokenCommitDB(FakeDB):
        def commit_memory_extraction(self, session_id, last_message_id, records):
            if records:
                raise RuntimeError("vector dimension mismatch")
            super().commit_memory_extraction(
                session_id, last_message_id, records)

    sessions, messages = one_session(sid=78)
    db = BrokenCommitDB(sessions=sessions, messages=messages)
    calls = []
    extractor = MemoryExtractor(
        db, {}, llm_chat=make_llm(json_reply(("user", "事实")), calls))

    with caplog.at_level(logging.INFO, logger="agent.memory_extract"):
        await extractor.poke("close", 78)

    assert len(calls) == 3                      # 3 次失败后退化,不是无限
    assert [c[2] for c in db.commits] == [[]]   # 仅第 3 pass 降级提交落地
    assert len([r for r in caplog.records if "trigger fired" in r.message]) == 3


@pytest.mark.asyncio
async def test_serialized_by_lock():
    """并发两次触发:第二次等锁后扫到空积压,llm 只调一次。"""
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []
    extractor = MemoryExtractor(
        db, {}, llm_chat=make_llm(json_reply(), calls))

    await asyncio.gather(extractor.poke("close", 5), extractor.poke("switch", 5))

    assert len(calls) == 1
    assert len(db.commits) == 1


@pytest.mark.asyncio
async def test_cancelling_trigger_propagates_and_leaves_waited_task_alive():
    """取消触发任务:自身 cancelled 向上传播,不连带取消被等待的会话任务,也不提炼。"""
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []

    wait_for = asyncio.get_running_loop().create_future()
    extractor = MemoryExtractor(
        db, {}, llm_chat=make_llm(json_reply(), calls))

    task = extractor.poke("close", 5, wait_for=wait_for)
    await asyncio.sleep(0)              # 让 _run 进入 await shield(wait_for)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert not wait_for.cancelled()     # 被等待任务未被连带取消
    assert calls == []                  # 未进入提炼
    assert db.commits == []
    wait_for.cancel()


@pytest.mark.asyncio
async def test_cancelled_wait_for_still_drains():
    """被等待的会话任务被取消(用户 stop):不传播取消,照常提炼。"""
    sessions, messages = one_session()
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []

    async def pending():
        await asyncio.sleep(1)

    wait_for = asyncio.get_running_loop().create_task(pending())
    extractor = MemoryExtractor(
        db, {}, llm_chat=make_llm(json_reply(), calls))

    task = extractor.poke("close", 5, wait_for=wait_for)
    await asyncio.sleep(0)              # 进入 await shield(wait_for)
    wait_for.cancel()

    await task                          # 触发任务不 cancelled,正常收尾

    assert wait_for.cancelled()
    assert len(calls) == 1
    assert len(db.commits) == 1


@pytest.mark.asyncio
async def test_db_failure_logged_not_raised(caplog):
    """DB 读取失败只留日志,不冒泡成无人检索的后台 Task 异常。"""

    class BoomDB(FakeDB):
        def get_sessions_with_new_messages(self):
            raise RuntimeError("db down")

    extractor = MemoryExtractor(
        BoomDB(), {}, llm_chat=make_llm(json_reply()))

    with caplog.at_level(logging.ERROR, logger="agent.memory_extract"):
        await extractor.poke("open", 5)           # 不得抛

    assert any("failed" in r.message for r in caplog.records)


# ── 定时报告整轮过滤（Task 11） ─────────────────────────────────

from agent.agent import REPORT_PREFIX
from agent.memory import _drop_report_turns


def _report_rows():
    return [
        {"id": 1, "session_id": 5, "role": "user", "agent_id": "0",
         "content": "问题", "created_at": T1},
        {"id": 2, "session_id": 5, "role": "assistant", "agent_id": "0",
         "content": "回答", "created_at": T1},
        {"id": 3, "session_id": 5, "role": "user",
         "agent_id": "default", "content": REPORT_PREFIX + "指令",
         "created_at": T2},
        {"id": 4, "session_id": 5, "role": "assistant",
         "agent_id": "default", "content": "报告本体", "created_at": T2},
        {"id": 5, "session_id": 5, "role": "user", "agent_id": "0",
         "content": "新问题", "created_at": T2},
    ]


def test_drop_report_turns_keeps_only_human_turns():
    kept = _drop_report_turns(_report_rows())
    assert [r["id"] for r in kept] == [1, 2, 5]


@pytest.mark.asyncio
async def test_report_turns_excluded_from_extraction():
    sessions, messages = one_session(rows=_report_rows())
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []

    await extract_new_memories(db, {}, llm_chat=make_llm(json_reply(), calls))

    rendered = calls[0][1]["content"]
    assert "问题" in rendered and "新问题" in rendered
    assert "报告本体" not in rendered
    assert REPORT_PREFIX not in rendered
    # 尾部无报告行：普通批提交即可覆盖全部已读
    assert db.commits[-1][1] == 5


@pytest.mark.asyncio
async def test_all_report_rows_removed_still_advances_cursor():
    rows = _report_rows()[2:4]  # 仅报告指令 + 报告本体
    sessions, messages = one_session(rows=rows)
    db = FakeDB(sessions=sessions, messages=messages)
    calls = []

    n = await extract_new_memories(db, {}, llm_chat=make_llm(json_reply(), calls))

    assert n == 0
    assert calls == [], "全报告轮不得调 LLM"
    assert db.commits == [(5, 4, [])], "游标仍推进到最后一条已读"


@pytest.mark.asyncio
async def test_trailing_report_turn_advances_cursor_to_raw_tail():
    """报告轮在尾部：先提交普通批，再把游标推到尾部报告消息。"""
    rows = _report_rows()[:4]  # 普通轮 + 报告轮
    sessions, messages = one_session(rows=rows)
    db = FakeDB(sessions=sessions, messages=messages)

    await extract_new_memories(db, {}, llm_chat=make_llm(json_reply()))

    assert db.commits[-1] == (5, 4, [])
    assert [c[1] for c in db.commits] == [2, 4]
