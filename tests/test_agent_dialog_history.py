"""DialogHistory: redaction, blob offload, retry/outbox, replay, TTL and delete."""
import datetime
import json
from pathlib import Path

import pytest

from agent.dialog_history import DialogHistory, DialogHistoryError
from agent.data import Context, Message, ToolResult
from agent.redaction import Redactor


class FakeBlob:
    def __init__(self):
        self.objects = {}
        self.deleted = []

    def save(self, data: bytes, path: str, content_type: str = "") -> str:
        self.objects[path] = data
        return path

    def read(self, path: str) -> str:
        return self.objects[path].decode("utf-8")

    def delete(self, path: str) -> bool:
        self.deleted.append(path)
        return self.objects.pop(path, None) is not None


class FakeDB:
    def __init__(self):
        self.records = []
        self.messages = []
        self.turns = []
        self.turn_states = {}
        self.turn_users = {}
        self.save_calls = []
        self.dirty_turns = []
        self.fail_save_times = 0
        self.save_attempts = 0
        self.deleted_sessions = []
        self.blob_refs = []
        self.cleanup_result = {
            "deleted_message_ids": [],
            "cleared_reasoning_message_ids": [],
            "blob_refs": [],
        }
        self.cleanup_calls = []
        self.reconciled = 2

    def begin_dialog_turn(self, session_id, agent_id, user_id, record):
        self.turns.append((session_id, agent_id, user_id))
        turn_id = 10 + len(self.turns)
        msg_id = 500 + turn_id
        self.messages.append({
            **record, "session_id": session_id, "turn_id": turn_id,
            "agent_id": agent_id, "user_id": user_id,
        })
        self.turn_states[turn_id] = "running"
        self.turn_users[turn_id] = msg_id
        return turn_id, msg_id

    def save_dialog_turn(self, session_id, turn_id, agent_id, user_id, records):
        self.save_attempts += 1
        self.save_calls.append((session_id, turn_id, agent_id, user_id,
                                [r.get("role") for r in records]))
        if turn_id is not None and self.turn_states.get(turn_id) == "completed":
            return turn_id, []
        if self.fail_save_times > 0:
            self.fail_save_times -= 1
            raise RuntimeError("db down")
        if turn_id is None:
            turn_id = 99
        existing_user = self.turn_users.get(turn_id)
        base = len(self.records) + 100
        saved_ids = []
        for rec in records:
            if rec.get("role") == "user" and existing_user is not None:
                continue
            self.records.append(rec)
            self.messages.append({
                **rec, "session_id": session_id, "turn_id": turn_id,
                "agent_id": agent_id, "user_id": user_id,
            })
            saved_ids.append(base + len(saved_ids))
        self.turn_states[turn_id] = "completed"
        return turn_id, saved_ids

    def set_agent_turn_state(self, turn_id, state, user_message_id=None):
        self.turn_states[turn_id] = state
        if state == "dirty":
            self.dirty_turns.append(turn_id)

    def get_session_blob_refs(self, session_id):
        return list(self.blob_refs)

    def delete_agent_session(self, session_id):
        self.deleted_sessions.append(session_id)
        return True

    def cleanup_dialog_history(self, now, message_days, tool_days):
        self.cleanup_calls.append((now, message_days, tool_days))
        return self.cleanup_result

    def reconcile_interrupted_turns(self):
        return self.reconciled


class FakeObserver:
    def __init__(self):
        self.events = []

    async def record_event(self, ctx, event, **kwargs):
        self.events.append((event, kwargs))


@pytest.fixture
def fake_db():
    return FakeDB()


@pytest.fixture
def fake_blob():
    return FakeBlob()


@pytest.mark.asyncio
async def test_flush_persists_full_tool_result_and_reasoning(fake_db, fake_blob, tmp_path):
    store = DialogHistory(
        fake_db, Redactor(), fake_blob,
        outbox_dir=str(tmp_path), blob_threshold_tokens=1000,
        retry_delays=(0, 0),
    )
    ctx = Context(session_id="1", agent_id="0", user_id="owner", turn_id=7)
    msg = Message(
        role="tool", content="truncated",
        tool_result=ToolResult("t", {}, result="truncated", raw_result="FULL" * 5000),
    )
    written = await store.flush_turn(ctx, [Message(role="user", content="q"), msg])
    assert written == 2
    rec = fake_db.records[1]
    assert rec["role"] == "tool" and rec["content_ref"]
    assert fake_blob.read(rec["content_ref"]) == "FULL" * 5000
    assert len(rec["content"]) <= 500
    assert ctx.turn_id is None


@pytest.mark.asyncio
async def test_flush_redacts_content_tool_calls_reasoning_and_blob(fake_db, fake_blob, tmp_path):
    store = DialogHistory(
        fake_db, Redactor(), fake_blob,
        outbox_dir=str(tmp_path), blob_threshold_tokens=10,
        retry_delays=(0, 0),
    )
    ctx = Context(session_id="1")
    long_reasoning = "邮箱 a@b.com " + "x" * 100
    msg = Message(
        role="assistant", content="电话 13800138000",
        tool_calls=[{"id": "1", "name": "t", "args": {"token": "sk-abc123"}}],
        reasoning_content=long_reasoning,
    )
    await store.flush_turn(ctx, [Message(role="user", content="我的卡号 6222020202020202"), msg])
    user_rec, assistant_rec = fake_db.records
    assert "[REDACTED:BANK]" in user_rec["content"]
    assert "[REDACTED:PHONE]" in assistant_rec["content"]
    assert assistant_rec["tool_calls"][0]["args"]["token"] == "[REDACTED:SECRET]"
    assert assistant_rec["reasoning_ref"]
    assert fake_blob.read(assistant_rec["reasoning_ref"]).startswith("邮箱 [REDACTED:EMAIL]")
    assert "13800138000" not in user_rec["content"] + assistant_rec["content"]


@pytest.mark.asyncio
async def test_flush_retries_then_writes_redacted_outbox(fake_db, fake_blob, tmp_path):
    fake_db.fail_save_times = 3
    observer = FakeObserver()
    store = DialogHistory(
        fake_db, Redactor(), fake_blob,
        outbox_dir=str(tmp_path), retry_delays=(0, 0),
    )
    ctx = Context(session_id="1", agent_id="a1", user_id="owner", turn_id=7,
                  observer=observer)
    written = await store.flush_turn(ctx, [Message(role="user", content="13800138000")])
    files = list(tmp_path.glob("*.json"))
    assert written == 1
    assert fake_db.save_attempts == 3
    assert len(files) == 1 and "13800138000" not in files[0].read_text()
    assert "[REDACTED:PHONE]" in files[0].read_text()
    assert fake_db.dirty_turns == [7]
    assert fake_db.records == []
    assert observer.events[0][0] == "dialog_history_write_failed"
    assert observer.events[0][1]["detail"]["message_count"] == 1
    assert ctx.turn_id is None


@pytest.mark.asyncio
async def test_flush_retries_once_then_succeeds(fake_db, fake_blob, tmp_path):
    fake_db.fail_save_times = 1
    store = DialogHistory(
        fake_db, Redactor(), fake_blob,
        outbox_dir=str(tmp_path), retry_delays=(0, 0),
    )
    ctx = Context(session_id="1", turn_id=7)
    written = await store.flush_turn(ctx, [Message(role="user", content="q")])
    assert written == 1
    assert fake_db.save_attempts == 2
    assert list(tmp_path.glob("*.json")) == []
    assert ctx.turn_id is None


@pytest.mark.asyncio
async def test_replay_outbox_restores_and_deletes_file(fake_db, fake_blob, tmp_path):
    fake_db.fail_save_times = 3
    store = DialogHistory(
        fake_db, Redactor(), fake_blob,
        outbox_dir=str(tmp_path), retry_delays=(0, 0),
    )
    ctx = Context(session_id="1", turn_id=7)
    await store.flush_turn(ctx, [Message(role="user", content="13800138000")])
    assert len(list(tmp_path.glob("*.json"))) == 1

    restored = await store.replay_outbox()
    assert restored == 1
    assert list(tmp_path.glob("*.json")) == []
    assert fake_db.records[0]["content"] == "[REDACTED:PHONE]"
    assert await store.replay_outbox() == 0


@pytest.mark.asyncio
async def test_outbox_write_failure_raises_dialog_history_error(fake_db, fake_blob, tmp_path):
    fake_db.fail_save_times = 3
    blocker = tmp_path / "outbox-is-a-file"
    blocker.write_text("x")
    store = DialogHistory(
        fake_db, Redactor(), fake_blob,
        outbox_dir=str(blocker), retry_delays=(0, 0),
    )
    ctx = Context(session_id="1", turn_id=7)
    with pytest.raises(DialogHistoryError):
        await store.flush_turn(ctx, [Message(role="user", content="q")])
    assert ctx.turn_id == 7
    assert fake_db.dirty_turns == [7]


@pytest.mark.asyncio
async def test_flush_noop_for_persist_false_and_empty(fake_db, fake_blob, tmp_path):
    store = DialogHistory(fake_db, Redactor(), fake_blob, outbox_dir=str(tmp_path))
    ephem = Context(session_id="1", persist=False)
    assert await store.flush_turn(ephem, [Message(role="user", content="q")]) == 0
    real = Context(session_id="1", turn_id=7)
    assert await store.flush_turn(real, []) == 0
    assert fake_db.save_attempts == 0


@pytest.mark.asyncio
async def test_begin_turn_noop_and_failure_fallback(fake_db, fake_blob, tmp_path):
    store = DialogHistory(fake_db, Redactor(), fake_blob, outbox_dir=str(tmp_path))
    ephem = Context(session_id="1", persist=False)
    assert await store.begin_turn(ephem, Message(role="user", content="q")) is None
    assert fake_db.turns == []

    real = Context(session_id="1", agent_id="a1", user_id="owner")
    turn_id = await store.begin_turn(real, Message(role="user", content="q"))
    assert turn_id == 11 and real.turn_id == 11
    assert real.turn_user_message_id == fake_db.turn_users[11]
    assert fake_db.turns == [(1, "a1", "owner")]
    assert len(fake_db.messages) == 1 and fake_db.messages[0]["content"] == "q"

    def boom(*a, **k):
        raise RuntimeError("db down")
    fake_db.begin_dialog_turn = boom
    ctx = Context(session_id="1")
    assert await store.begin_turn(ctx, Message(role="user", content="q")) is None
    assert ctx.turn_id is None


@pytest.mark.asyncio
async def test_begin_turn_persists_redacted_user_row_immediately(fake_db, fake_blob, tmp_path):
    store = DialogHistory(fake_db, Redactor(), fake_blob, outbox_dir=str(tmp_path))
    ctx = Context(session_id="1", agent_id="a1", user_id="u1")
    user = Message(role="user", content="call 13800138000")
    turn_id = await store.begin_turn(ctx, user)
    assert turn_id == 11 and ctx.turn_id == 11
    assert ctx.turn_user_message_id == fake_db.turn_users[11]
    rows = fake_db.messages
    assert len(rows) == 1
    assert rows[0]["role"] == "user" and rows[0]["turn_id"] == 11
    assert rows[0]["content"] == "call [REDACTED:PHONE]"
    assert rows[0]["agent_id"] == "a1" and rows[0]["user_id"] == "u1"
    # Simulated crash before finalize: user row remains, turn still running.
    assert fake_db.turn_states[11] == "running"
    assert fake_db.records == []


@pytest.mark.asyncio
async def test_normal_finalize_does_not_duplicate_persisted_user(fake_db, fake_blob, tmp_path):
    store = DialogHistory(fake_db, Redactor(), fake_blob, outbox_dir=str(tmp_path))
    ctx = Context(session_id="1", agent_id="a1")
    user = Message(role="user", content="q")
    await store.begin_turn(ctx, user)
    written = await store.flush_turn(
        ctx, [user, Message(role="assistant", content="a")])
    assert written == 1
    assert fake_db.save_calls[-1][4] == ["assistant"]
    assert [m["role"] for m in fake_db.messages] == ["user", "assistant"]
    assert [r["role"] for r in fake_db.records] == ["assistant"]
    assert ctx.turn_id is None and ctx.turn_user_message_id is None


@pytest.mark.asyncio
async def test_outbox_replay_does_not_duplicate_persisted_user(fake_db, fake_blob, tmp_path):
    store = DialogHistory(fake_db, Redactor(), fake_blob,
                      outbox_dir=str(tmp_path), retry_delays=(0, 0))
    ctx = Context(session_id="1", agent_id="a1")
    user = Message(role="user", content="q")
    turn_id = await store.begin_turn(ctx, user)
    fake_db.fail_save_times = 3
    await store.flush_turn(
        ctx, [user, Message(role="assistant", content="a")])
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    payload = json.loads(files[0].read_text())
    assert payload["turn_id"] == turn_id
    assert [r["role"] for r in payload["records"]] == ["assistant"]
    assert [m["role"] for m in fake_db.messages] == ["user"]

    restored = await store.replay_outbox()
    assert restored == 1
    assert [m["role"] for m in fake_db.messages] == ["user", "assistant"]
    assert len([m for m in fake_db.messages if m["role"] == "user"]) == 1
    assert await store.replay_outbox() == 0


@pytest.mark.asyncio
async def test_replay_skips_completed_turn_after_lost_ack(fake_db, fake_blob, tmp_path):
    store = DialogHistory(fake_db, Redactor(), fake_blob, outbox_dir=str(tmp_path))
    ctx = Context(session_id="1")
    user = Message(role="user", content="q")
    turn_id = await store.begin_turn(ctx, user)
    assistant_rec = store._build_record(Message(role="assistant", content="a"))
    fake_db.save_dialog_turn(1, turn_id, "0", "owner", [assistant_rec])
    assert [m["role"] for m in fake_db.messages] == ["user", "assistant"]

    payload = {
        "session_id": 1, "turn_id": turn_id, "agent_id": "0",
        "user_id": "owner", "created_at": "2026-12-27T00:00:00+00:00",
        "records": [assistant_rec],
    }
    (tmp_path / "lost-ack.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    assert await store.replay_outbox() == 1
    assert [m["role"] for m in fake_db.messages] == ["user", "assistant"]
    assert list(tmp_path.glob("*.json")) == []


@pytest.mark.asyncio
async def test_cleanup_expired_calls_db_and_deletes_blobs(fake_db, fake_blob, tmp_path):
    fake_blob.objects = {"ref1": b"a", "ref2": b"b"}
    fake_db.cleanup_result = {
        "deleted_message_ids": [1],
        "cleared_reasoning_message_ids": [2],
        "blob_refs": ["ref1", "ref2"],
    }
    store = DialogHistory(fake_db, Redactor(), fake_blob,
                      outbox_dir=str(tmp_path), retention_message_days=30,
                      retention_tool_days=7)
    now = datetime.datetime(2026, 12, 27, tzinfo=datetime.timezone.utc)
    result = await store.cleanup_expired(now=now)
    assert result["blob_refs"] == ["ref1", "ref2"]
    assert fake_db.cleanup_calls == [(now, 30, 7)]
    assert fake_blob.deleted == ["ref1", "ref2"]


@pytest.mark.asyncio
async def test_delete_session_deletes_blob_outbox_and_db(fake_db, fake_blob, tmp_path):
    fake_db.blob_refs = ["ref1"]
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    (outbox / "a.json").write_text(json.dumps({"session_id": 7, "records": []}))
    (outbox / "b.json").write_text(json.dumps({"session_id": 8, "records": []}))
    store = DialogHistory(fake_db, Redactor(), fake_blob, outbox_dir=str(outbox))
    await store.delete_session(7)
    assert fake_blob.deleted == ["ref1"]
    assert fake_db.deleted_sessions == [7]
    assert [p.name for p in outbox.glob("*.json")] == ["b.json"]


@pytest.mark.asyncio
async def test_reconcile_interrupted_turns_delegates(fake_db, fake_blob, tmp_path):
    store = DialogHistory(fake_db, Redactor(), fake_blob, outbox_dir=str(tmp_path))
    assert await store.reconcile_interrupted_turns() == 2


@pytest.mark.asyncio
async def test_replay_outbox_falls_back_to_legacy_dir_when_new_empty(fake_db, fake_blob, tmp_path):
    new_dir = tmp_path / "new"
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    payload = {
        "session_id": 1, "turn_id": None, "agent_id": "0",
        "user_id": "owner", "created_at": "2026-12-27T00:00:00+00:00",
        "records": [{
            "role": "user", "content": "legacy question", "content_ref": None,
            "tool_calls": None, "tool_call_id": None, "tool_name": None,
            "reasoning": None, "reasoning_ref": None, "token_count": 1,
            "redacted": True, "model_version": "",
        }],
    }
    legacy_file = legacy_dir / "old.json"
    legacy_file.write_text(json.dumps(payload), encoding="utf-8")
    store = DialogHistory(
        fake_db, Redactor(), fake_blob, outbox_dir=str(new_dir),
        legacy_outbox_dirs=(str(legacy_dir),), retry_delays=(0, 0))
    assert await store.replay_outbox() == 1
    assert fake_db.records[0]["content"] == "legacy question"
    assert not legacy_file.exists()


@pytest.mark.asyncio
async def test_replay_outbox_prefers_new_dir_over_legacy(fake_db, fake_blob, tmp_path):
    new_dir = tmp_path / "new"
    legacy_dir = tmp_path / "legacy"
    new_dir.mkdir()
    legacy_dir.mkdir()
    rec = {
        "role": "user", "content": "old", "content_ref": None,
        "tool_calls": None, "tool_call_id": None, "tool_name": None,
        "reasoning": None, "reasoning_ref": None, "token_count": 1,
        "redacted": True, "model_version": "",
    }
    payload = {"session_id": 1, "turn_id": None, "agent_id": "0",
               "user_id": "owner", "records": [rec]}
    (new_dir / "new.json").write_text(json.dumps(payload), encoding="utf-8")
    legacy_file = legacy_dir / "old.json"
    legacy_file.write_text(json.dumps(payload), encoding="utf-8")
    store = DialogHistory(
        fake_db, Redactor(), fake_blob, outbox_dir=str(new_dir),
        legacy_outbox_dirs=(str(legacy_dir),), retry_delays=(0, 0))
    assert await store.replay_outbox() == 1
    assert fake_db.records[0]["content"] == "old"
    assert legacy_file.exists()
    assert not (new_dir / "new.json").exists()
