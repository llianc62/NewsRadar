"""P1 fact/cursor/deadletter/migration DB tests."""
import datetime
from unittest.mock import MagicMock

import pytest

from storage.postgres import PostgreSQL


@pytest.fixture
def pg_agent():
    pg = PostgreSQL({
        "host": "localhost", "port": 5432, "database": "test",
        "user": "test", "password": "test",
    })
    pg._pool = MagicMock()
    conn = MagicMock()
    cursor = MagicMock()
    pg._pool.getconn.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchone.return_value = None
    cursor.fetchall.return_value = []
    pg._conn = conn
    pg._cursor = cursor
    return pg


def _executed(pg):
    return [(c.args[0] if c.args else "", c.args[1] if len(c.args) > 1 else None)
            for c in pg._cursor.execute.call_args_list]


def _sql(pg):
    return "\n".join(s for s, _ in _executed(pg))


def test_apply_fact_operations_writes_version_and_conflict(pg_agent):
    pg_agent._cursor.fetchone.return_value = ["fact-1"]
    res = pg_agent.apply_fact_operations("owner", [
        {"op": "add", "scope": "__user__", "content": "偏好简洁",
         "source_message_ids": [1, 2]},
    ])
    assert res["applied"] == 1 and res["fact_ids"] == ["fact-1"]
    sql = _sql(pg_agent)
    assert "INSERT INTO agent_facts" in sql
    assert "INSERT INTO agent_fact_versions" in sql


def test_apply_fact_operations_conflict_flag(pg_agent):
    pg_agent._cursor.fetchone.return_value = ["fact-c"]
    res = pg_agent.apply_fact_operations("owner", [
        {"op": "add", "scope": "role-a", "content": "冲突事实",
         "source_message_ids": [3], "conflict_flag": True},
    ])
    assert res["applied"] == 1
    assert res["conflicts"] == 1
    sql = _sql(pg_agent)
    assert "conflict_flag" in sql


def test_apply_fact_operations_rolls_back_on_invalid_op(pg_agent):
    pg_agent._cursor.fetchone.return_value = ["fact-1"]
    with pytest.raises(ValueError):
        pg_agent.apply_fact_operations("owner", [
            {"op": "add", "scope": "__user__", "content": "ok",
             "source_message_ids": [1]},
            {"op": "bogus", "scope": "__user__", "content": "bad"},
        ])
    pg_agent._conn.rollback.assert_called_once()
    pg_agent._conn.commit.assert_not_called()


def test_apply_fact_operations_update_and_supersede(pg_agent):
    fact_id = "11111111-1111-1111-1111-111111111111"
    new_id = "22222222-2222-2222-2222-222222222222"
    pg_agent._cursor.fetchone.side_effect = [
        [fact_id, "__user__", "active", 1, "旧内容", []],  # update lock
        [fact_id, "__user__", "active", 2, "旧内容", []],  # supersede lock
        [new_id],                                          # new fact id
    ]
    res = pg_agent.apply_fact_operations("owner", [
        {"op": "update", "fact_id": fact_id, "scope": "__user__",
         "content": "新内容", "source_message_ids": [5], "reason": "update"},
        {"op": "supersede", "fact_id": fact_id, "scope": "__user__",
         "content": "更正内容", "source_message_ids": [6],
         "reason": "correction"},
    ])
    assert res["applied"] == 2
    assert new_id in res["fact_ids"]
    sql = _sql(pg_agent)
    assert "UPDATE agent_facts" in sql
    assert "superseded_by" in sql


def test_list_fact_signatures_for_migration_dedup(pg_agent):
    pg_agent._cursor.fetchall.return_value = [("__user__", "旧事实")]
    rows = pg_agent.list_fact_signatures("owner")
    assert rows == [{"scope": "__user__", "content": "旧事实"}]
    sql, params = _executed(pg_agent)[-1]
    assert "FROM agent_facts" in sql
    assert params == ("owner",)


def test_list_active_facts_filters_user_scope_status(pg_agent):
    now = datetime.datetime(2026, 12, 27, 10, 0, 0)
    pg_agent._cursor.fetchall.return_value = [
        (fact_id := "00000000-0000-0000-0000-000000000001",
         "owner", "__user__", "全局规则", "active", [1],
         1, None, False, now, now),
    ]
    rows = pg_agent.list_active_facts("owner", ["__user__", "role-a"])
    assert rows[0]["fact_id"] == fact_id
    assert rows[0]["source_message_ids"] == [1]
    sql, params = _executed(pg_agent)[-1]
    assert "user_id = %s" in sql
    assert "scope = ANY(%s)" in sql
    assert "status = 'active'" in sql
    assert params[0] == "owner"
    assert params[1] == ["__user__", "role-a"]


def test_handover_session_rejects_main_before_update(pg_agent):
    pg_agent._cursor.fetchone.return_value = [94, True, "0", "owner", "主会话"]
    with pytest.raises(ValueError, match="main"):
        pg_agent.handover_session(94, "role-a", "0", "owner")
    sql = _sql(pg_agent)
    assert "UPDATE agent_sessions" not in sql
    assert "session_handover" not in sql
    assert pg_agent._conn.rollback.called


def test_handover_session_updates_owner_and_events(pg_agent):
    pg_agent._cursor.fetchone.side_effect = [
        [2, False, "0", "owner", "会话"],  # lock session
        [1],                               # target definition exists
        [2, "role-a", False, "owner", "会话"],  # returning update
    ]
    res = pg_agent.handover_session(2, "role-a", "0", "owner")
    assert res["owner_agent_id"] == "role-a"
    sql = _sql(pg_agent)
    assert "UPDATE agent_sessions" in sql
    assert "INSERT INTO agent_context_events" in sql
    assert "session_handover" in sql


def test_handover_session_rejects_unknown_session_or_target(pg_agent):
    pg_agent._cursor.fetchone.return_value = None
    with pytest.raises(ValueError):
        pg_agent.handover_session(999, "role-a", "0", "owner")
    pg_agent._cursor.fetchone.side_effect = [
        [2, False, "0", "owner", "会话"],
        None,
    ]
    with pytest.raises(ValueError):
        pg_agent.handover_session(2, "missing-role", "0", "owner")


def test_apply_fact_operations_dedupes_active_content(pg_agent):
    cursor = pg_agent._cursor
    cursor.fetchone.return_value = None  # WHERE NOT EXISTS inserted no row
    res = pg_agent.apply_fact_operations("owner", [
        {"op": "add", "scope": "__user__", "content": "已有事实",
         "source_message_ids": [1]},
    ])
    assert res["applied"] == 0 and res["fact_ids"] == []
    sql = _sql(pg_agent)
    assert "WHERE NOT EXISTS" in sql
    assert "INSERT INTO agent_fact_versions" not in sql


def test_commit_extraction_batch_applies_facts_chunks_cursor_in_one_tx(pg_agent):
    cursor = pg_agent._cursor
    cursor.fetchone.return_value = ["fact-1"]
    chunks = [{
        "user_id": "owner", "session_id": 7, "agent_id": "role-a",
        "source_kind": "message", "source_message_ids": [11],
        "message_start_id": 11, "message_end_id": 11,
        "offset_start": 0, "offset_end": 5,
        "content": "热点新闻", "search_tokens": "热点 新闻",
        "token_count": 4, "embedding": None, "embedding_model": "",
    }]
    res = pg_agent.commit_extraction_batch(
        7, 11, chunks,
        [{"user_id": "owner", "operations": [{
            "op": "add", "scope": "__user__", "content": "用户偏好",
            "source_message_ids": [11]}]}])
    assert res["applied"] == 1 and res["chunks_inserted"] == 1
    sql = _sql(pg_agent)
    assert "INSERT INTO agent_facts" in sql
    assert "INSERT INTO retrieval_chunks" in sql
    assert "ON CONFLICT DO NOTHING" in sql
    assert "memory_extract_cursor" in sql
    pg_agent._conn.commit.assert_called_once()


def test_commit_extraction_batch_rolls_back_on_fact_error(pg_agent):
    cursor = pg_agent._cursor
    cursor.fetchone.return_value = None  # update target missing -> raise
    with pytest.raises(ValueError):
        pg_agent.commit_extraction_batch(
            7, 11,
            [{
                "user_id": "owner", "session_id": 7, "agent_id": "role-a",
                "source_kind": "message", "source_message_ids": [11],
                "message_start_id": 11, "message_end_id": 11,
                "offset_start": 0, "offset_end": 5,
                "content": "热点", "search_tokens": "热点",
                "token_count": 2, "embedding": None, "embedding_model": "",
            }],
            [{"user_id": "owner", "operations": [{
                "op": "update", "fact_id": "f1", "scope": "__user__",
                "content": "新内容", "source_message_ids": [11]}]}])
    pg_agent._conn.rollback.assert_called_once()
    pg_agent._conn.commit.assert_not_called()
    sql = _sql(pg_agent)
    assert "memory_extract_cursor" not in sql


def test_deadletter_record_list_mark(pg_agent):
    pg_agent._cursor.fetchone.return_value = [7]
    did = pg_agent.record_deadletter(
        "extract", 5, "", "llm down", 3,
        message_start_id=1, message_end_id=4)
    assert did == 7
    assert "INSERT INTO agent_memory_deadletter" in _sql(pg_agent)

    pg_agent._cursor.fetchall.return_value = [
        (7, "extract", 5, "", 1, 4, "llm down", 3, "", None, None),
    ]
    rows = pg_agent.list_deadletters()
    assert rows[0]["id"] == 7
    assert rows[0]["kind"] == "extract"

    pg_agent.mark_deadletter_replayed(7)
    assert "UPDATE agent_memory_deadletter" in _sql(pg_agent)


def test_migration_state_guard(pg_agent):
    pg_agent._cursor.fetchone.return_value = [1]
    assert pg_agent.get_migration_state("p1_legacy_agent_memories") is True
    pg_agent.set_migration_state("p1_legacy_agent_memories")
    sql = _sql(pg_agent)
    assert "INSERT INTO agent_migration_state" in sql
    assert "ON CONFLICT" in sql


def test_sessions_pending_and_messages_since_include_tool_rows(pg_agent):
    pg_agent._cursor.fetchall.return_value = [(5, 9, 4)]
    rows = pg_agent.get_sessions_with_pending_dialog_messages()
    assert rows == [{"session_id": 5, "max_id": 9, "last_message_id": 4}]
    sql = _sql(pg_agent)
    assert "memory_extract_cursor" in sql
    assert "role IN" not in sql

    pg_agent._cursor.fetchall.return_value = []
    pg_agent.get_dialog_messages_since(5, 4, 200)
    sql = _sql(pg_agent)
    assert "role IN" not in sql
    assert "content_ref" in sql and "reasoning" in sql
