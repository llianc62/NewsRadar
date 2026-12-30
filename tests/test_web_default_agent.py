"""web/agent.py 主会话化单元测试 — 跨端锁/归档升主/恢复驱逐/兜底重建。

直接调用内部函数 + stub request（不走 TestClient），fake db/factory
（常驻默认助手 = factory.default_agent/default_session_id/default_lock）。
"""
import asyncio
import dataclasses

import pytest
from fastapi import Response

import web.agent as web_agent
from web.agent import (
    ChatSession,
    ChatTask,
    _drive,
    _evict_other_resumed,
    _finish_pending_destroy,
    _start_chat,
    _switch_agent,
    destroy_session,
    get_session,
)


# ── Fakes ────────────────────────────────────────────────────────

class FakeExecutor:
    _approval_callback = None


class FakeAgent:
    def __init__(self, name="agent", reply="ok"):
        self.name = name
        self.reply = reply
        self.executor = FakeExecutor()
        self.activated = []
        self.frozen = 0
        self.running_mode = "normal"
        self.chat_calls = []

    async def activate(self, session_id):
        self.activated.append(session_id)

    async def freeze(self):
        self.frozen += 1

    def get_conversation(self):
        return []

    async def chat_stream(self, message, *, session_id, model_name):
        self.chat_calls.append((message, session_id, model_name))
        for token in self.reply:
            yield token


class FakeFactory:
    def __init__(self):
        self.built = []
        self.default_agent = None
        self.default_session_id = 0
        self.default_lock = asyncio.Lock()

    def build(self, defn):
        agent = FakeAgent(f"built-{len(self.built)}")
        self.built.append(agent)
        return agent


class FakeDB:
    def __init__(self, main=None):
        self.main = main
        self.saved = []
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
        return None

    def save_agent_message(self, sid, role, content, agent_id="0",
                           model_version=""):
        self.saved.append((sid, role, content, agent_id))

    def get_agent_sessions(self, limit=20, offset=0):
        return [{"id": 7, "title": "主会话", "message_count": 0,
                 "created_at": "t", "updated_at": "t"},
                {"id": 8, "title": "旧", "message_count": 0,
                 "created_at": "t", "updated_at": "t"}]

    def get_agent_messages(self, sid, limit=None):
        return []

    def get_agent_definition(self, defn_id):
        return None


class StubState:
    def __init__(self, db, factory):
        self.db = db
        self.agent_factory = factory


class StubApp:
    def __init__(self, state):
        self.state = state


class StubRequest:
    def __init__(self, state):
        self.app = StubApp(state)


def _wire_default(factory, db):
    """把常驻默认助手挂到 factory（默认助手 = FakeAgent("main-agent")）。"""
    factory.default_agent = FakeAgent("main-agent")
    factory.default_session_id = 7
    factory.default_lock = asyncio.Lock()
    db.main = {"id": 7, "title": "主会话"}
    return factory


def _state(db=None, factory=None):
    db = db or FakeDB()
    return StubState(db, factory or FakeFactory())


@pytest.fixture(autouse=True)
def _clean_sessions(monkeypatch):
    monkeypatch.setattr(web_agent, "_sessions", {})
    yield


# ── _start_chat: 主会话用常驻默认助手 + 锁内 user 落库 ────────────

@pytest.mark.asyncio
async def test_main_session_uses_default_agent():
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(7, db=db)
    ct = await _start_chat(sess, "hi", model_name="quick",
                           running_mode="normal", app_state=state)
    assert sess.current_agent is factory.default_agent
    assert factory.built == []  # 不自建
    assert factory.default_agent.activated == []  # 常驻实例不再 activate
    await ct.task
    assert db.saved == []          # 接口层不再直接落库 user
    assert factory.default_agent.chat_calls == [("hi", "7", "quick")]


@pytest.mark.asyncio
async def test_start_chat_waits_for_main_lock():
    """推送轮持锁时 web 消息排队等锁，user 落库不重复且发生在锁内。"""
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(7, db=db)

    async with factory.default_lock:  # 模拟推送报告轮在跑
        ct = await _start_chat(sess, "queued", model_name="quick",
                               running_mode="normal", app_state=state)
        await asyncio.sleep(0.05)
        assert factory.default_agent.chat_calls == [], "锁被占时轮必须排队"
        assert db.saved == []
        assert not ct.done
    await ct.task
    assert factory.default_agent.chat_calls == [("queued", "7", "quick")]
    assert db.saved == []
    assert ct.done


@pytest.mark.asyncio
async def test_start_chat_realigns_stale_current_agent():
    """主 agent 归档重建后，旧引用必须被对齐回 rt.agent。"""
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(7, db=db)
    sess.current_agent = FakeAgent("stale")  # 旧实例残留
    ct = await _start_chat(sess, "hi", model_name="quick",
                           running_mode="normal", app_state=state)
    assert sess.current_agent is factory.default_agent
    await ct.task


@pytest.mark.asyncio
async def test_non_main_session_evicts_others():
    """恢复会话新消息 → 其它非主恢复会话空闲运行时被销毁（LRU=1）。"""
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    keep = get_session(8, db=db)      # 即将发消息的归档会话
    idle = get_session(9, db=db)      # 另一个归档会话（空闲）
    main = get_session(7, db=db)      # 主会话不驱逐
    _evict_other_resumed(state, 8)
    assert 9 not in web_agent._sessions
    assert 7 in web_agent._sessions  # 主会话常驻不驱逐


@pytest.mark.asyncio
async def test_evict_running_session_waits_for_turn():
    """在跑轮不取消：驱逐标记 pending_destroy，轮完成后清。"""
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(9, db=db)
    release = asyncio.Event()

    class _SlowAgent(FakeAgent):
        async def chat_stream(self, message, *, session_id, model_name):
            yield "o"
            await release.wait()
            yield "k"

    ct = ChatTask(session_id=9)
    ct.task = asyncio.create_task(_drive(sess, ct, _SlowAgent(), "hi", 9,
                                          "quick"))
    sess.chat_task = ct
    await asyncio.sleep(0.02)  # 让轮启动并挂在 release 上

    _evict_other_resumed(state, 8)
    assert 9 in web_agent._sessions, "在跑轮不取消"
    assert sess.pending_destroy is True

    release.set()
    await ct.task
    assert 9 not in web_agent._sessions, "轮完成后清理运行时"


# ── _switch_agent: 主会话锁内切换 + 切回默认同步主 agent ──────────

@pytest.mark.asyncio
async def test_switch_agent_waits_for_main_lock():
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(7, db=db)

    async with factory.default_lock:
        t = asyncio.create_task(_switch_agent(sess, "", state))
        await asyncio.sleep(0.05)
        assert not t.done(), "锁被占时切换必须等待"
    key = await t
    assert key == "chat"
    assert sess.current_agent is factory.default_agent


@pytest.mark.asyncio
async def test_switch_back_default_reactivates_main_agent():
    """切回默认必须 activate(主会话) 同步主 agent。"""
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(7, db=db)
    sess.current_agent = FakeAgent("role-agent")
    sess.current_key = "agent:role"

    await _switch_agent(sess, "", state)
    assert sess.current_agent is factory.default_agent
    assert factory.default_agent.activated == ["7"]


@pytest.mark.asyncio
async def test_switch_main_to_role_uses_lock_and_same_session():
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)

    class _DefnDB(FakeDB):
        def get_agent_definition(self, defn_id):
            from agent.data import AgentDefinition
            return AgentDefinition(id=defn_id, name="角色",
                                   system_prompt="x", tools=[],
                                   knowledge_id=None, memory_type="short")

    state = StubState(_DefnDB(), factory)
    sess = get_session(7, db=state.db)
    key = await _switch_agent(sess, "role-1", state)
    assert key == "agent:role-1"
    assert sess.current_agent.activated == ["7"], "角色轮同主会话"


# ── 路由: create_session 归档 / delete 兜底 / list is_main ─────────

@pytest.mark.asyncio
async def test_create_session_archives_old_main():
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    old_agent = factory.default_agent
    state = _state(db, factory)
    web_agent._sessions[7] = ChatSession(session_id=7, db=db)  # 旧 web 运行时

    resp = Response()
    result = await web_agent.create_session(StubRequest(state), resp)
    new_id = result["id"]
    # 新主会话固定名"主会话"（首条消息不改名——哨兵只匹配"新会话"）
    assert db.created == [(new_id, "主会话")]
    # 空旧主会话直接删除，不产生"已归档"壳子
    assert db.deleted == [7]
    assert db.title_updates == []
    assert db.set_main_calls == [new_id]
    assert factory.default_session_id == new_id
    assert factory.default_agent is not old_agent, "默认助手必须重建绑定新会话"
    assert factory.default_agent.activated == [str(new_id)]
    assert 7 not in web_agent._sessions, "旧主会话 web 运行时必须销毁"


@pytest.mark.asyncio
async def test_create_session_titles_nonempty_old_main():
    """旧主会话有消息 → 照旧 title 改写保留（不删除）。"""
    class _ChattyDB(FakeDB):
        def get_first_user_message(self, sid, exclude_prefix=""):
            return "聊聊最近的AI新闻"

    db = _ChattyDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    web_agent._sessions[7] = ChatSession(session_id=7, db=db)

    resp = Response()
    result = await web_agent.create_session(StubRequest(state), resp)
    assert db.deleted == [], "有消息的旧主会话不删除"
    assert db.title_updates == [(7, "聊聊最近的AI新闻")]
    assert factory.default_session_id == result["id"]


@pytest.mark.asyncio
async def test_archive_waits_for_running_turn():
    """推送轮持锁时新建会话归档等锁，不与在跑轮并发 activate。"""
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    resp = Response()

    async with factory.default_lock:
        t = asyncio.create_task(
            web_agent.create_session(StubRequest(state), resp))
        await asyncio.sleep(0.05)
        assert not t.done(), "归档切换必须等锁"
        assert db.set_main_calls == []
    result = await t
    assert db.set_main_calls == [result["id"]]


@pytest.mark.asyncio
async def test_delete_main_rebuilds_immediately():
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    web_agent._sessions[7] = ChatSession(session_id=7, db=db)

    await web_agent.delete_session(StubRequest(state), 7)
    assert 7 in db.deleted
    assert factory.default_session_id != 7, "删除主会话后必须立即重建"
    assert db.set_main_calls[-1] == factory.default_session_id
    assert 7 not in web_agent._sessions


@pytest.mark.asyncio
async def test_delete_non_main_keeps_main():
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sid_before = factory.default_session_id
    await web_agent.delete_session(StubRequest(state), 42)
    assert factory.default_session_id == sid_before
    assert db.set_main_calls == []


@pytest.mark.asyncio
async def test_list_sessions_returns_is_main():
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    result = await web_agent.list_sessions(StubRequest(state), page=1,
                                           page_size=20)
    flags = {s["id"]: s.get("is_main") for s in result["sessions"]}
    assert flags == {7: True, 8: False}


# ── 验收修复回归 ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_main_session_role_switch_survives_next_message():
    """主会话切角色后发消息必须由角色回答（_start_chat 不得吞切换状态）。"""
    from agent.data import AgentDefinition

    class _RoleDB(FakeDB):
        def get_agent_definition(self, defn_id):
            return AgentDefinition(id=defn_id, name="角色", system_prompt="x",
                                   tools=[], knowledge_id=None,
                                   memory_type="short")

    db = _RoleDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(7, db=db)

    await _switch_agent(sess, "role-1", state)
    assert sess.current_key == "agent:role-1"

    ct = await _start_chat(sess, "hi", model_name="quick",
                           running_mode="normal", app_state=state)
    await ct.task
    assert sess.current_agent is factory.built[0], "回复者必须是角色实例"
    assert factory.default_agent.chat_calls == [], "常驻助手不得被调用"
    assert factory.built[0].chat_calls == [("hi", "7", "quick")]
    assert db.saved == []          # user 行由 executor/DialogHistory 负责


@pytest.mark.asyncio
async def test_start_chat_realigns_only_default_slot():
    """主 agent 重建后的对齐只发生在默认位（key 为空/chat），角色位不动。"""
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(7, db=db)
    stale = FakeAgent("stale")
    sess.current_agent = stale
    sess.current_key = "agent:role-1"
    await _start_chat(sess, "hi", model_name="quick",
                     running_mode="normal", app_state=state)
    assert sess.current_agent is stale, "角色位不得被强制对齐"
    assert sess.current_key == "agent:role-1"


@pytest.mark.asyncio
async def test_completed_web_turn_dialog_history_persists_user_row(tmp_path):
    """完成的 web 轮通过 DialogHistory.flush_turn 写入 user 行（session/agent id 正确）。"""
    from agent.dialog_history import DialogHistory
    from agent.data import Context, Message
    from agent.memory import ShortTermMemory
    from agent.redaction import Redactor

    class _DialogDB:
        def __init__(self):
            self.calls = []

        def begin_dialog_turn(self, session_id, agent_id, user_id, record):
            self.calls.append(("begin", session_id, agent_id, user_id, record))
            return 5, 501

        def save_dialog_turn(self, session_id, turn_id, agent_id, user_id, records):
            self.calls.append(("save", session_id, turn_id, agent_id, user_id, records))
            return turn_id, list(range(len(records)))

    class _DialogBlob:
        def save(self, data, path, content_type=""):
            return path

        def delete(self, path):
            return True

    class _DialogAgent(FakeAgent):
        def __init__(self, cold_db, agent_id):
            super().__init__("dialog-reply")
            self._dialog_db = cold_db
            self._agent_id = agent_id
            store = DialogHistory(cold_db, Redactor(), _DialogBlob(),
                              outbox_dir=str(tmp_path))
            self._memory = ShortTermMemory(
                cold_db, agent_id=agent_id, dialog_history=store, user_id="owner")

        async def chat_stream(self, message, *, session_id, model_name):
            ctx = Context(session_id=session_id, agent_id=self._agent_id,
                          user_id="owner", persist=True)
            user_msg = Message(role="user", content=message)
            await self._memory.begin_turn(ctx, user_msg)
            ctx.messages = [user_msg, Message(role="assistant", content=self.reply)]
            await self._memory.save(ctx)
            for token in self.reply:
                yield token

    db = FakeDB()
    cold_db = _DialogDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    factory.default_agent = _DialogAgent(cold_db, web_agent.DEFAULT_ASSISTANT_ID)
    state = _state(db, factory)
    sess = get_session(7, db=db)

    ct = await _start_chat(sess, "hi", model_name="quick",
                           running_mode="normal", app_state=state)
    await ct.task

    begin_call, save_call = cold_db.calls
    assert begin_call[0] == "begin"
    assert begin_call[1:4] == (7, web_agent.DEFAULT_ASSISTANT_ID, "owner")
    assert begin_call[4]["role"] == "user"
    assert begin_call[4]["content"] == "hi"
    assert save_call[0] == "save"
    assert save_call[1] == 7 and save_call[2] == 5
    assert save_call[3] == web_agent.DEFAULT_ASSISTANT_ID
    assert [r["role"] for r in save_call[5]] == ["assistant"]
    assert db.saved == []


@pytest.mark.asyncio
async def test_delete_main_waits_for_lock():
    """删除主会话的兜底（destroy + 重建）必须等在跑轮释放锁后进行。"""
    db = FakeDB()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)

    async with factory.default_lock:  # 模拟微信轮/推送报告轮在跑
        t = asyncio.create_task(
            web_agent.delete_session(StubRequest(state), 7))
        await asyncio.sleep(0.05)
        assert not t.done(), "锁被占时删除兜底必须等待"
        assert factory.default_session_id == 7, "锁内不得重建/换 agent"
    result = await t
    assert result["ok"] is True
    assert factory.default_session_id != 7


# ── P4 handover auto-routing by owner_agent_id ───────────────────


def _handover_db(main_owner="0"):
    from agent.data import AgentDefinition

    class _HandoverDB(FakeDB):
        def get_session_acl_row(self, sid):
            return {
                "id": sid, "user_id": "owner",
                "owner_agent_id": main_owner if sid == 7 else "role-1",
                "is_main": sid == 7,
            }

        def get_agent_definition(self, defn_id):
            if defn_id == "role-1":
                return AgentDefinition(
                    id="role-1", name="角色", system_prompt="x", tools=[],
                    knowledge_id=None, memory_type="short")
            return None

    return _HandoverDB()


@pytest.mark.asyncio
async def test_start_chat_routes_handover_owner_and_replaces_stale_cache():
    db = _handover_db()
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(8, db=db)
    stale = FakeAgent("stale")
    sess.current_agent = stale
    sess.current_key = "agent:stale"
    sess.agents["agent:stale"] = stale

    ct = await _start_chat(sess, "hi", model_name="quick",
                           running_mode="normal", app_state=state)
    await ct.task
    assert sess.current_agent is factory.built[0]
    assert sess.current_key == "agent:role-1"
    assert factory.built[0].activated == ["8"]
    assert factory.built[0].chat_calls == [("hi", "8", "quick")]
    assert stale.chat_calls == []


@pytest.mark.asyncio
async def test_main_session_ignores_owner_agent_id_routing():
    db = _handover_db(main_owner="role-1")
    factory = FakeFactory()
    _wire_default(factory, db)
    state = _state(db, factory)
    sess = get_session(7, db=db)

    ct = await _start_chat(sess, "hi", model_name="quick",
                           running_mode="normal", app_state=state)
    await ct.task
    assert sess.current_agent is factory.default_agent
    assert factory.default_agent.chat_calls == [("hi", "7", "quick")]
    assert factory.built == []
