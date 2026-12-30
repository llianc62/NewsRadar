"""P0 cold-memory DB methods in storage/postgres.py."""
import datetime
from unittest.mock import MagicMock

import pytest

from storage.postgres import PostgreSQL
from tests.conftest_db import capture_sql


@pytest.fixture
def pg_agent():
    pg = PostgreSQL({
        "host": "localhost", "port": 5432, "database": "test",
        "user": "test", "password": "test",
    })
    pg._pool = MagicMock()
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    pg._pool.getconn.return_value = mock_conn
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mock_cursor.fetchone.return_value = None
    mock_cursor.fetchall.return_value = []
    return pg


def _cursor(pg_agent):
    return pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value


def test_get_agent_messages_filters_user_and_assistant(pg_agent):
    pg_agent.get_agent_messages(1)
    sql, _ = capture_sql(_cursor(pg_agent))
    assert "role IN ('user', 'assistant')" in sql


def test_get_session_messages_since_filters_user_and_assistant(pg_agent):
    pg_agent.get_session_messages_since(7, 100)
    sql, _ = capture_sql(_cursor(pg_agent))
    assert "role IN ('user', 'assistant')" in sql


def test_get_sessions_with_new_messages_filters_user_and_assistant(pg_agent):
    pg_agent.get_sessions_with_new_messages()
    sql, _ = capture_sql(_cursor(pg_agent))
    assert "role IN ('user', 'assistant')" in sql


def test_create_agent_turn_returns_id(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchone.return_value = [10]
    turn_id = pg_agent.create_agent_turn(1, "agent-1", "owner")
    assert turn_id == 10
    sql, params = capture_sql(cur)
    assert "INSERT INTO agent_turns" in sql
    assert "running" in sql
    assert params[:3] == (1, "agent-1", "owner")


def test_set_agent_turn_state_validates_and_updates(pg_agent):
    cur = _cursor(pg_agent)
    pg_agent.set_agent_turn_state(10, "dirty")
    sql, params = capture_sql(cur)
    assert "UPDATE agent_turns" in sql and "state = %s" in sql
    assert "dirty" in params
    with pytest.raises(ValueError):
        pg_agent.set_agent_turn_state(10, "bogus")


def test_save_dialog_turn_inserts_turn_and_messages(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchone.side_effect = [[10], [101], [102]]
    turn_id, ids = pg_agent.save_dialog_turn(1, None, "0", "owner", [
        {"role": "user", "content": "q", "content_ref": None,
         "tool_calls": None, "tool_call_id": None, "tool_name": None,
         "reasoning": None, "reasoning_ref": None, "token_count": 1,
         "redacted": True, "model_version": ""},
        {"role": "tool", "content": "r", "content_ref": None,
         "tool_calls": None, "tool_call_id": "tc1", "tool_name": "search_news",
         "reasoning": None, "reasoning_ref": None, "token_count": 1,
         "redacted": True, "model_version": ""},
    ])
    assert turn_id == 10 and ids == [101, 102]
    sqls = " ".join(str(c[0][0]) for c in cur.execute.call_args_list if c[0])
    assert "INSERT INTO agent_turns" in sqls
    assert "INSERT INTO agent_messages" in sqls
    assert "UPDATE agent_sessions" in sqls
    assert "state = 'completed'" in sqls
    # message_count only counts user/assistant (one of the two rows)
    session_updates = [
        c for c in cur.execute.call_args_list
        if c[0] and "UPDATE agent_sessions" in str(c[0][0])
    ]
    assert session_updates
    assert any(1 in c[0][1] for c in session_updates)


def test_begin_dialog_turn_persists_user_in_same_transaction(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchone.side_effect = [[10], [101]]
    turn_id, msg_id = pg_agent.begin_dialog_turn(7, "a1", "owner", {
        "role": "user", "content": "hello", "content_ref": None,
        "tool_calls": None, "tool_call_id": None, "tool_name": None,
        "reasoning": None, "reasoning_ref": None, "token_count": 1,
        "redacted": True, "model_version": "",
    })
    assert (turn_id, msg_id) == (10, 101)
    sqls = " ".join(str(c[0][0]) for c in cur.execute.call_args_list if c[0])
    assert "INSERT INTO agent_turns" in sqls
    assert "INSERT INTO agent_messages" in sqls
    assert "UPDATE agent_turns" in sqls and "user_message_id" in sqls
    assert "message_count = message_count + 1" in sqls
    assert "SET title = LEFT" in sqls
    msg_inserts = [
        c for c in cur.execute.call_args_list
        if c[0] and "INSERT INTO agent_messages" in str(c[0][0])
    ]
    assert len(msg_inserts) == 1
    assert msg_inserts[0][0][1][2] == "user"
    assert msg_inserts[0][0][1][3] == "hello"


def test_save_dialog_turn_reuses_turn_id(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchone.side_effect = [["running", None], [101]]
    turn_id, ids = pg_agent.save_dialog_turn(1, 9, "0", "owner", [
        {"role": "assistant", "content": "a", "content_ref": None,
         "tool_calls": None, "tool_call_id": None, "tool_name": None,
         "reasoning": None, "reasoning_ref": None, "token_count": 1,
         "redacted": True, "model_version": ""},
    ])
    assert turn_id == 9 and ids == [101]
    sqls = " ".join(str(c[0][0]) for c in cur.execute.call_args_list if c[0])
    assert "INSERT INTO agent_turns" not in sqls
    assert "SELECT state, user_message_id" in sqls
    assert "FOR UPDATE" in sqls
    assert "state = 'completed'" in sqls


def test_save_dialog_turn_is_idempotent_after_completed(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchone.side_effect = [["running", None], [201], ["completed", 55]]
    recs = [{
        "role": "assistant", "content": "a", "content_ref": None,
        "tool_calls": None, "tool_call_id": None, "tool_name": None,
        "reasoning": None, "reasoning_ref": None, "token_count": 1,
        "redacted": True, "model_version": "",
    }]
    assert pg_agent.save_dialog_turn(7, 9, "0", "owner", recs) == (9, [201])
    assert pg_agent.save_dialog_turn(7, 9, "0", "owner", recs) == (9, [])
    sqls = [str(c[0][0]) for c in cur.execute.call_args_list if c[0]]
    assert len([s for s in sqls if "INSERT INTO agent_messages" in s]) == 1
    assert len([s for s in sqls if "SET state = 'completed'" in s]) == 1


def test_save_dialog_turn_skips_user_when_turn_already_has_one(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchone.side_effect = [["running", 55], [201]]
    user_rec = {
        "role": "user", "content": "q", "content_ref": None,
        "tool_calls": None, "tool_call_id": None, "tool_name": None,
        "reasoning": None, "reasoning_ref": None, "token_count": 1,
        "redacted": True, "model_version": "",
    }
    assistant_rec = {
        "role": "assistant", "content": "a", "content_ref": None,
        "tool_calls": None, "tool_call_id": None, "tool_name": None,
        "reasoning": None, "reasoning_ref": None, "token_count": 1,
        "redacted": True, "model_version": "",
    }
    turn_id, ids = pg_agent.save_dialog_turn(
        7, 9, "0", "owner", [user_rec, assistant_rec])
    assert turn_id == 9 and ids == [201]
    inserts = [
        c for c in cur.execute.call_args_list
        if c[0] and "INSERT INTO agent_messages" in str(c[0][0])
    ]
    assert len(inserts) == 1
    assert inserts[0][0][1][2] == "assistant"
    session_updates = [
        c for c in cur.execute.call_args_list
        if c[0] and "UPDATE agent_sessions" in str(c[0][0])
    ]
    assert session_updates and 1 in session_updates[0][0][1]


def test_get_dialog_messages_filters_and_returns_full_fields(pg_agent):
    cur = _cursor(pg_agent)
    now = datetime.datetime(2026, 12, 27, 12, 0, 0)
    cur.fetchall.return_value = [
        (7, 1, 10, "tool", "0", "owner", "", "preview", "ref",
         {"name": "t"}, "tc1", "t", None, None, 5, True, now),
    ]
    rows = pg_agent.get_dialog_messages(
        1, after_id=3, limit=10, roles=("tool", "user"))
    sql, params = capture_sql(cur)
    assert "role = ANY(%s)" in sql
    assert "id > %s" in sql
    assert "LIMIT %s" in sql
    assert "ORDER BY id ASC" in sql
    assert rows[0]["role"] == "tool" and rows[0]["content_ref"] == "ref"
    assert rows[0]["token_count"] == 5 and rows[0]["redacted"] is True
    assert params[0] == 1


def test_get_session_blob_refs_unions_content_and_reasoning(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchall.return_value = [("ref1",), ("ref2",)]
    refs = pg_agent.get_session_blob_refs(7)
    assert refs == ["ref1", "ref2"]
    sql, params = capture_sql(cur)
    assert "content_ref" in sql and "reasoning_ref" in sql
    assert params == (7, 7)


def test_cleanup_dialog_history_returns_ids_and_blob_refs(pg_agent):
    cur = _cursor(pg_agent)
    cur.rowcount = 1
    cur.fetchall.side_effect = [
        [(11, "tool-content-ref", None, "owner", 7)],
        [(21, "reasoning-ref", None, "owner", 7)],
        [(31, "old-content-ref", "old-reasoning-ref", "owner", 7)],
        [],
    ]
    now = datetime.datetime(2026, 12, 27, tzinfo=datetime.timezone.utc)
    result = pg_agent.cleanup_dialog_history(now, 365, 90)
    assert result["deleted_message_ids"] == [11, 31]
    assert result["cleared_reasoning_message_ids"] == [21]
    assert result["blob_refs"] == [
        "tool-content-ref", "reasoning-ref",
        "old-content-ref", "old-reasoning-ref",
    ]
    sqls = [str(c[0][0]) for c in cur.execute.call_args_list if c[0]]
    joined = "\n".join(sqls)
    assert "ttl_override_days" in joined
    assert "DELETE FROM agent_messages" in joined
    assert "SET reasoning = NULL" in joined
    assert "DELETE FROM agent_turns" in joined
    assert "DELETE FROM retrieval_chunks" in joined
    assert "DELETE FROM context_blocks" in joined
    assert "DELETE FROM agent_memory_deadletter" in joined
    assert "DELETE FROM agent_memories" in joined
    assert "UPDATE agent_facts" in joined


def test_cleanup_dialog_history_skips_derived_cleanup_without_deleted_messages(pg_agent):
    cur = _cursor(pg_agent)
    cur.rowcount = 1
    cur.fetchall.side_effect = [[], [], [], []]
    now = datetime.datetime(2026, 12, 27, tzinfo=datetime.timezone.utc)
    pg_agent.cleanup_dialog_history(now, 365, 90)
    joined = "\n".join(
        str(c[0][0]) for c in cur.execute.call_args_list if c[0])
    assert "DELETE FROM retrieval_chunks" not in joined
    assert "DELETE FROM context_blocks" not in joined
    assert "UPDATE agent_facts" not in joined


def test_cleanup_facts_helper_deletes_orphans_and_trims_mixed_sources(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchall.return_value = [("fact-gone",)]
    result = pg_agent._cleanup_facts_for_deleted_messages(
        cur, "owner", [11, 12])
    assert result["deleted_facts"] == 1
    sqls = [str(c[0][0]) for c in cur.execute.call_args_list if c[0]]
    joined = "\n".join(sqls)
    assert "source_message_ids <@ %s::bigint[]" in joined
    assert "DELETE FROM agent_fact_versions" in joined and "fact_id = ANY" in joined
    assert "DELETE FROM agent_facts WHERE" in joined and "fact_id = ANY" in joined
    assert "UPDATE agent_facts" in joined
    assert "status = 'active'" in joined
    # partial trim only removes deleted ids and preserves other sources
    update_calls = [
        c for c in cur.execute.call_args_list
        if c[0] and "UPDATE agent_facts" in str(c[0][0])
    ]
    assert update_calls
    params = update_calls[0][0][1]
    assert list(params[0]) == [11, 12]


def test_cleanup_facts_helper_noop_for_empty_deleted_ids(pg_agent):
    cur = _cursor(pg_agent)
    result = pg_agent._cleanup_facts_for_deleted_messages(cur, "owner", [])
    assert result == {"deleted_facts": 0, "deleted_versions": 0,
                      "updated_facts": 0}
    assert cur.execute.call_count == 0


def test_reconcile_interrupted_turns_marks_only_running(pg_agent):
    cur = _cursor(pg_agent)
    cur.rowcount = 2
    assert pg_agent.reconcile_interrupted_turns() == 2
    sql, _ = capture_sql(cur)
    assert "UPDATE agent_turns" in sql
    assert "state = 'interrupted'" in sql
    assert "WHERE state = 'running'" in sql


def test_delete_agent_session_deletes_session_memories(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchone.return_value = ["owner"]
    cur.fetchall.side_effect = [[(11,), (31,)], []]
    cur.rowcount = 1
    assert pg_agent.delete_agent_session(7) is True
    sqls = [str(c[0][0]) for c in cur.execute.call_args_list if c[0]]
    joined = "\n".join(sqls)
    assert "DELETE FROM agent_memories WHERE session_id = %s" in joined
    assert "DELETE FROM agent_sessions WHERE id = %s" in joined
    assert "DELETE FROM context_blocks WHERE session_id = %s" in joined
    assert "DELETE FROM retrieval_chunks WHERE session_id = %s" in joined
    assert "DELETE FROM agent_memory_deadletter WHERE session_id = %s" in joined
    assert "DELETE FROM agent_usage WHERE session_id = %s" in joined
    assert "DELETE FROM agent_context_events WHERE session_id = %s" in joined
    assert "source_message_ids <@ %s::bigint[]" in joined
    assert "UPDATE agent_facts" in joined


def test_delete_agent_session_returns_false_when_missing(pg_agent):
    cur = _cursor(pg_agent)
    cur.fetchone.return_value = None
    cur.fetchall.return_value = []
    cur.rowcount = 0
    assert pg_agent.delete_agent_session(999) is False
    sqls = "\n".join(str(c[0][0]) for c in cur.execute.call_args_list if c[0])
    assert "UPDATE agent_facts" not in sqls
