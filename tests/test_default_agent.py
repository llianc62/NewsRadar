"""agent/agent.py 默认助手常驻包活生命周期单元测试（fake db / fake factory）。"""
import asyncio

import pytest

from agent.agent import (
    REPORT_PREFIX,
    archive_default_agent,
    archive_title,
    create_default_agent,
    ensure_default_agent,
    rebuild_default_agent,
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
        self.default_agent = None
        self.default_session_id = 0
        self.default_lock = asyncio.Lock()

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
        self.deleted = []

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

    def delete_agent_session(self, sid):
        self.deleted.append(sid)
        if self.main and self.main.get("id") == sid:
            self.main = None
        return True

    def get_first_user_message(self, sid, exclude_prefix=""):
        for s, role, content in self.messages:
            if s != sid or role != "user":
                continue
            if exclude_prefix and content.startswith(exclude_prefix):
                continue
            return content
        return None


# ── create_default_agent ────────────────────────────────────────

def test_create_default_agent_uses_factory():
    factory = FakeFactory()
    agent = create_default_agent(factory)
    assert factory.built[0][1] is agent
    assert factory.built[0][0]  # 默认助手 defn id（固定 uuid5）


# ── ensure_default_agent ────────────────────────────────────────

@pytest.mark.asyncio
async def test_ensure_creates_when_missing():
    db, factory = FakeDB(main=None), FakeFactory()
    sid = await ensure_default_agent(factory, db)
    assert db.created == [(sid, "主会话")]
    assert db.set_main_calls == [sid]
    assert factory.default_session_id == sid
    assert factory.default_agent is not None
    assert factory.default_agent.activated == [str(sid)]


@pytest.mark.asyncio
async def test_ensure_reuses_existing():
    db, factory = FakeDB(main={"id": 7, "title": "主会话"}), FakeFactory()
    sid = await ensure_default_agent(factory, db)
    assert sid == 7
    assert db.created == [] and db.set_main_calls == []
    assert factory.default_session_id == 7
    assert factory.default_agent.activated == ["7"]


@pytest.mark.asyncio
async def test_ensure_skips_rebuild_when_unchanged():
    """常驻实例已挂且 session 未变 → 不重建（包活语义）。"""
    db, factory = FakeDB(main={"id": 7, "title": "主会话"}), FakeFactory()
    old = FakeAgent("old")
    factory.default_session_id, factory.default_agent = 7, old
    await ensure_default_agent(factory, db)
    assert factory.default_agent is old
    assert old.frozen == 0


# ── rebuild_default_agent ───────────────────────────────────────

@pytest.mark.asyncio
async def test_rebuild_freezes_old_and_activates_new():
    db, factory = FakeDB(), FakeFactory()
    old = FakeAgent("old")
    old.freeze_error = RuntimeError("freeze 失败降级")
    factory.default_session_id, factory.default_agent = 7, old
    await rebuild_default_agent(factory)
    assert old.frozen == 0  # freeze 抛错被吞，不阻断重建
    assert factory.default_agent is not old
    assert factory.default_agent.activated == ["7"]


# ── archive_default_agent / archive_title ──────────────────────

@pytest.mark.asyncio
async def test_archive_full_flow():
    db = FakeDB(main={"id": 7, "title": "主会话"},
                messages=[(7, "user", "聊聊最近的AI新闻")])
    factory = FakeFactory()
    factory.default_session_id = 7
    factory.default_agent = FakeAgent("old")
    await archive_default_agent(factory, db, 9)
    assert db.title_updates == [(7, "聊聊最近的AI新闻")]
    assert db.set_main_calls == [9]
    assert factory.default_session_id == 9
    assert factory.default_agent is factory.built[0][1], "必须重建绑定新实例"
    assert factory.default_agent.activated == ["9"]


@pytest.mark.asyncio
async def test_archive_deletes_empty_old_session():
    """旧主会话无任何消息 → 直接删除，不产生"已归档"壳子。"""
    db = FakeDB(main={"id": 7, "title": "主会话"})
    factory = FakeFactory()
    factory.default_session_id = 7
    factory.default_agent = FakeAgent("old")
    await archive_default_agent(factory, db, 9)
    assert db.deleted == [7]
    assert db.title_updates == [], "空会话不改写 title"
    assert factory.default_session_id == 9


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





def test_report_prefix_constant():
    assert REPORT_PREFIX == "【定时报告】"
