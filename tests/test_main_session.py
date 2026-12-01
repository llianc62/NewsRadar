"""agent/main_session.py 单元测试 — 主会话运行时（fake db / fake factory）。"""
import asyncio

import pytest

from agent.main_session import (
    REPORT_PREFIX,
    MainSessionRuntime,
    archive_main,
    archive_title,
    ensure_main,
    rebuild_agent,
)


class FakeAgent:
    def __init__(self, name="agent"):
        self.name = name
        self.activated = []
        self.frozen = 0
        self.freeze_error = None

    async def activate(self, session_id):
        self.activated.append(session_id)

    async def freeze(self):
        if self.freeze_error:
            raise self.freeze_error
        self.frozen += 1


class FakeFactory:
    def __init__(self):
        self.built = []

    def build(self, defn):
        agent = FakeAgent(f"agent-{len(self.built)}")
        self.built.append((defn.id, agent))
        return agent


class FakeDB:
    def __init__(self, main=None, messages=()):
        self.main = main
        self.messages = list(messages)  # (sid, role, content)
        self.created = []
        self.set_main_calls = []
        self.title_updates = []

    def get_main_session(self):
        return self.main

    def create_agent_session(self, title="新会话"):
        sid = 100 + len(self.created)
        self.created.append((sid, title))
        return sid

    def set_main_session(self, sid):
        self.set_main_calls.append(sid)
        self.main = {"id": sid, "title": "主会话"}

    def update_session_title(self, sid, title):
        self.title_updates.append((sid, title))

    def get_first_user_message(self, sid, exclude_prefix=""):
        for s, role, content in self.messages:
            if s != sid or role != "user":
                continue
            if exclude_prefix and content.startswith(exclude_prefix):
                continue
            return content
        return None


def _rt(db, factory=None):
    return MainSessionRuntime(db=db, agent_factory=factory or FakeFactory())


# ── ensure_main ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ensure_main_creates_when_missing():
    db = FakeDB(main=None)
    rt = _rt(db)
    sid = await ensure_main(rt)
    assert db.created == [(sid, "主会话")]
    assert db.set_main_calls == [sid]
    assert rt.session_id == sid
    assert rt.agent is not None
    assert rt.agent.activated == [str(sid)]


@pytest.mark.asyncio
async def test_ensure_main_reuses_existing():
    db = FakeDB(main={"id": 7, "title": "主会话"})
    rt = _rt(db)
    sid = await ensure_main(rt)
    assert sid == 7
    assert db.created == [] and db.set_main_calls == []
    assert rt.session_id == 7
    assert rt.agent.activated == ["7"]


@pytest.mark.asyncio
async def test_ensure_main_skips_rebuild_when_unchanged():
    """agent 已挂且 session 未变 → 不重建（常驻语义）。"""
    db = FakeDB(main={"id": 7, "title": "主会话"})
    rt = _rt(db)
    old = FakeAgent("old")
    rt.session_id, rt.agent = 7, old
    await ensure_main(rt)
    assert rt.agent is old
    assert old.frozen == 0


# ── rebuild_agent ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rebuild_agent_freezes_old_and_activates_new():
    db = FakeDB()
    factory = FakeFactory()
    rt = _rt(db, factory)
    old = FakeAgent("old")
    old.freeze_error = RuntimeError("freeze 失败降级")
    rt.session_id, rt.agent = 7, old
    await rebuild_agent(rt)
    assert old.frozen == 0  # freeze 抛错被吞，不阻断重建
    assert rt.agent is not old
    assert rt.agent.activated == ["7"]
    assert factory.built[0][0]  # 默认助手 defn id


# ── archive_main / archive_title ────────────────────────────────

@pytest.mark.asyncio
async def test_archive_main_full_flow():
    db = FakeDB(main={"id": 7, "title": "主会话"},
                messages=[(7, "user", "聊聊最近的AI新闻")])
    rt = _rt(db)
    rt.session_id = 7
    old_agent = rt.agent = FakeAgent("old")
    await archive_main(rt, 9)
    assert db.title_updates == [(7, "聊聊最近的AI新闻")]
    assert db.set_main_calls == [9]
    assert rt.session_id == 9
    assert rt.agent is not old_agent
    assert rt.agent.activated == ["9"]


def test_archive_title_skips_report_prefix():
    db = FakeDB(messages=[
        (7, "user", REPORT_PREFIX + "早报 · 11-30 09:00 – 12-01 09:00 · 5 条"),
        (7, "assistant", "报告正文……"),
        (7, "user", "第二条真人消息" + "长" * 40),
    ])
    title = archive_title(db, 7)
    assert title == ("第二条真人消息" + "长" * 40)[:30]


def test_archive_title_all_reports_falls_back():
    """全是报告指令 → 退化为首条报告（含前缀）截 30 字。"""
    first = REPORT_PREFIX + "早报 · 11-30 20:00 – 12-01 09:00 · 5 条"
    db = FakeDB(messages=[(7, "user", first)])
    assert archive_title(db, 7) == first[:30]


def test_archive_title_empty_messages():
    db = FakeDB(messages=[])
    assert archive_title(db, 7) == "已归档"


def test_report_prefix_constant():
    assert REPORT_PREFIX == "【定时报告】"
