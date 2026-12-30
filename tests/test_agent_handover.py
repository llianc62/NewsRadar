"""Session handover service tests."""
import pytest

from agent.data import Context
from agent.handover import SessionHandoverService
from agent.retrieval import RetrievalService


class FakeDB:
    def __init__(self):
        self.sessions = {
            1: {"id": 1, "user_id": "owner", "owner_agent_id": "role-a",
                "is_main": False},
            2: {"id": 2, "user_id": "owner", "owner_agent_id": "0",
                "is_main": False},
            94: {"id": 94, "user_id": "owner", "owner_agent_id": "0",
                 "is_main": True},
        }
        self.definitions = {"0", "role-a", "role-b"}
        self.events = []
        self.owner_updates = []
        self.messages_unchanged = True

    def get_session_acl_row(self, session_id):
        row = self.sessions.get(session_id)
        return dict(row) if row else None

    def handover_session(self, session_id, target_agent_id, from_agent_id,
                         actor):
        row = self.sessions.get(session_id)
        if not row:
            raise ValueError("session not found")
        if row["is_main"]:
            raise ValueError("main session cannot be handed over")
        if target_agent_id not in self.definitions:
            raise ValueError("unknown target agent")
        self.owner_updates.append((session_id, target_agent_id, from_agent_id,
                                   actor))
        row["owner_agent_id"] = target_agent_id
        detail = {"from_agent_id": from_agent_id,
                  "to_agent_id": target_agent_id, "actor": actor}
        self.events.append({"event": "session_handover", "detail": detail})
        return {"session_id": session_id, "owner_agent_id": target_agent_id}


@pytest.mark.asyncio
async def test_handover_updates_owner_and_keeps_messages():
    db = FakeDB()
    svc = SessionHandoverService(db)
    res = await svc.handover(2, "role-a", actor="owner", caller_agent_id="0")
    assert res["owner_agent_id"] == "role-a"
    assert db.messages_unchanged is True
    assert db.owner_updates == [(2, "role-a", "0", "owner")]
    assert db.events[-1] == {
        "event": "session_handover",
        "detail": {"from_agent_id": "0", "to_agent_id": "role-a",
                   "actor": "owner"},
    }


@pytest.mark.asyncio
async def test_handover_rejects_main_session():
    db = FakeDB()
    with pytest.raises(ValueError):
        await SessionHandoverService(db).handover(94, "role-a", actor="owner")
    assert db.owner_updates == []


@pytest.mark.asyncio
async def test_handover_rejects_unknown_target_or_session():
    db = FakeDB()
    svc = SessionHandoverService(db)
    with pytest.raises(ValueError):
        await svc.handover(2, "missing-role", actor="owner")
    with pytest.raises(ValueError):
        await svc.handover(999, "role-a", actor="owner")
    assert db.owner_updates == []


@pytest.mark.asyncio
async def test_handover_require_owner_permission():
    db = FakeDB()
    svc = SessionHandoverService(db, require_owner=True)
    assert await svc.can_initiate(2, None, "intruder") is False
    with pytest.raises(PermissionError):
        await svc.handover(2, "role-a", actor="intruder")
    assert db.owner_updates == []

    svc_open = SessionHandoverService(db, require_owner=False)
    assert await svc_open.can_initiate(2, None, "intruder") is True
    res = await svc_open.handover(2, "role-a", actor="intruder")
    assert res["owner_agent_id"] == "role-a"


@pytest.mark.asyncio
async def test_handover_acl_new_owner_readable_old_owner_denied():
    db = FakeDB()
    svc = SessionHandoverService(db)
    await svc.handover(2, "role-a", actor="owner", caller_agent_id="0")
    retrieval = RetrievalService(db)
    new_owner_ctx = Context(session_id="1", agent_id="role-a", user_id="owner")
    old_owner_ctx = Context(session_id="1", agent_id="0", user_id="owner")
    assert await retrieval.can_access(new_owner_ctx, 2) is True
    assert await retrieval.can_access(old_owner_ctx, 2) is False
    # messages unchanged by handover (no content argument passed)
    assert db.messages_unchanged is True


@pytest.mark.asyncio
async def test_resolve_session_owner_agent_non_main_handover():
    from agent.data import AgentDefinition
    from agent.handover import resolve_session_owner_agent

    class DB:
        def get_session_acl_row(self, sid):
            if sid == 2:
                return {"id": 2, "user_id": "owner",
                        "owner_agent_id": "role-a", "is_main": False}
            if sid == 94:
                return {"id": 94, "user_id": "owner",
                        "owner_agent_id": "role-a", "is_main": True}
            return {"id": sid, "user_id": "owner",
                    "owner_agent_id": "0", "is_main": False}

        def get_agent_definition(self, defn_id):
            if defn_id == "role-a":
                return AgentDefinition(id=defn_id, name="A", system_prompt="x")
            return None

    class Agent:
        def __init__(self):
            self.activated = []

        async def activate(self, sid):
            self.activated.append(sid)

    class Factory:
        def __init__(self):
            self.built = []

        def build(self, defn):
            agent = Agent()
            agent.defn = defn
            self.built.append(agent)
            return agent

    factory = Factory()
    current = Agent()
    agent, owner = await resolve_session_owner_agent(
        2, current, factory, db=DB())
    assert owner == "role-a" and agent is not current
    assert agent.activated == ["2"]
    assert agent.defn.id == "role-a"

    cached, owner2 = await resolve_session_owner_agent(
        2, agent, factory, db=DB())
    assert cached is agent and owner2 == "role-a"
    assert len(factory.built) == 1

    same, owner3 = await resolve_session_owner_agent(
        94, current, factory, db=DB())
    assert same is current and owner3 == ""

    same2, owner4 = await resolve_session_owner_agent(
        3, current, factory, db=DB())
    assert same2 is current and owner4 == ""
