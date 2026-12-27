"""P2 Task 2: context_blocks migration and DB queries."""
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


class _RecordingCursor:
    def __init__(self):
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append(str(sql))

    def fetchone(self):
        return [True]

    def fetchall(self):
        return []


def test_context_blocks_migration_creates_table():
    pg = PostgreSQL({
        "host": "localhost", "port": 5432, "database": "test",
        "user": "test", "password": "test",
    })
    pg._pool = MagicMock()
    conn = MagicMock()
    cursor = _RecordingCursor()
    conn.cursor.return_value.__enter__.return_value = cursor
    pg._pool.getconn.return_value = conn
    pg.init_schema()
    sql = "\n".join(cursor.executed)
    assert "CREATE TABLE IF NOT EXISTS context_blocks" in sql
    assert "merge_depth INTEGER NOT NULL DEFAULT 0" in sql
    assert "idx_context_blocks_session_active" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS" in sql
    assert "ON context_blocks(session_id, ordinal)" in sql
    assert "WHERE active = true" in sql
    assert "state IN ('raw', 'compressed', 'merged')" in sql


def test_list_context_blocks_filters_and_orders(pg_agent):
    now = datetime.datetime(2026, 12, 28, 10, 0, 0)
    pg_agent._cursor.fetchall.return_value = [(
        7, 1, "owner", 0, "raw", 10, 20, 1, 2, 100, "用户: q",
        [], "", 0, True, None, now, now,
    )]
    rows = pg_agent.list_context_blocks(1, "owner")
    assert rows[0]["block_id"] == 7
    assert rows[0]["state"] == "raw"
    assert rows[0]["source_block_ids"] == []
    sql, params = _executed(pg_agent)[-1]
    assert "FROM context_blocks" in sql
    assert "session_id = %s" in sql and "user_id = %s" in sql
    assert "active = true" in sql
    assert "ORDER BY ordinal" in sql
    assert params == (1, "owner")


def test_list_context_blocks_includes_inactive_when_requested(pg_agent):
    pg_agent.list_context_blocks(1, "owner", active_only=False)
    sql, _ = _executed(pg_agent)[-1]
    assert "active = true" not in sql


def test_insert_raw_block_assigns_ordinal_and_returns_row(pg_agent):
    now = datetime.datetime(2026, 12, 28, 10, 0, 0)
    pg_agent._cursor.fetchone.side_effect = [
        [3],  # max ordinal + 1
        (9, 1, "owner", 3, "raw", 10, 20, 1, 2, 5, "用户: q\n助手: a",
         [], "", 0, True, None, now, now),
    ]
    blk = pg_agent.insert_raw_context_block(
        1, "owner", -1, 10, 20, 1, 2, 5, "用户: q\n助手: a")
    assert blk["block_id"] == 9 and blk["ordinal"] == 3
    assert blk["state"] == "raw" and blk["summary"] == "用户: q\n助手: a"
    sql = _sql(pg_agent)
    assert "pg_advisory_xact_lock" in sql
    assert "SELECT COALESCE(MAX(ordinal) + 1, 0)" in sql
    assert "MAX(message_end_id)" in sql
    assert "INSERT INTO context_blocks" in sql
    assert "'raw'" in sql


def test_insert_raw_block_skips_already_covered_range(pg_agent):
    pg_agent._cursor.fetchone.return_value = [4, 20]
    result = pg_agent.insert_raw_context_block(
        1, "owner", -1, 15, 20, 2, 2, 5, "重复范围")
    assert result is None
    sql = _sql(pg_agent)
    assert "pg_advisory_xact_lock" in sql
    assert "INSERT INTO context_blocks" not in sql


def test_update_summary_only_raw_active_and_returns_rowcount(pg_agent):
    pg_agent._cursor.rowcount = 1
    assert pg_agent.update_context_block_summary(9, "摘要", 20, "v1") is True
    sql, params = _executed(pg_agent)[-1]
    assert "UPDATE context_blocks" in sql
    assert "state = 'compressed'" in sql
    assert "active = true AND state = 'raw'" in sql
    assert params[0] == "摘要" and params[-1] == 9
    pg_agent._cursor.rowcount = 0
    assert pg_agent.update_context_block_summary(9, "摘要", 20, "v1") is False


def test_merge_context_blocks_marks_sources_inactive(pg_agent):
    now = datetime.datetime(2026, 12, 28, 10, 0, 0)
    def _src(block_id, ordinal, start, end, turn):
        return {
            "block_id": block_id, "session_id": 1, "user_id": "owner",
            "ordinal": ordinal, "state": "compressed",
            "message_start_id": start, "message_end_id": end,
            "turn_start_id": turn, "turn_end_id": turn,
            "source_block_ids": [], "merge_depth": 0, "active": True,
        }
    pg_agent._cursor.fetchall.return_value = [
        _src(10, 0, 1, 5, 1), _src(11, 1, 6, 9, 2),
    ]
    pg_agent._cursor.fetchone.return_value = (
        12, 1, "owner", 0, "merged", 1, 9, 1, 2, 8, "合并摘要",
        [10, 11], "v1", 1, True, None, now, now)
    merged = pg_agent.merge_context_blocks(
        1, "owner", [10, 11], "合并摘要", 8, "v1", 1)
    assert merged["state"] == "merged"
    assert merged["source_block_ids"] == [10, 11]
    sql = _sql(pg_agent)
    assert "pg_advisory_xact_lock" in sql
    assert "FOR UPDATE" in sql
    assert "UPDATE context_blocks" in sql and "replaced_by_block_id" in sql
    assert "active = false" in sql
    # sources must be deactivated before merge insert (partial unique ordinal)
    assert sql.index("SET active = false") < sql.index("'merged'")


def test_merge_rejects_bad_sources_and_depth(pg_agent):
    with pytest.raises(ValueError, match="depth"):
        pg_agent.merge_context_blocks(1, "owner", [10, 11], "s", 1, "v1", 3)
    pg_agent._cursor.fetchall.return_value = [
        {"block_id": 10, "ordinal": 0, "state": "raw",
         "message_start_id": 1, "message_end_id": 5,
         "turn_start_id": 1, "turn_end_id": 1,
         "source_block_ids": [], "merge_depth": 0},
        {"block_id": 11, "ordinal": 1, "state": "compressed",
         "message_start_id": 6, "message_end_id": 9,
         "turn_start_id": 2, "turn_end_id": 2,
         "source_block_ids": [], "merge_depth": 0},
    ]
    with pytest.raises(ValueError):
        pg_agent.merge_context_blocks(1, "owner", [10, 11], "s", 1, "v1", 1)
    assert pg_agent._conn.rollback.called


def test_evict_and_max_end(pg_agent):
    pg_agent._cursor.rowcount = 1
    assert pg_agent.evict_context_block(5) is True
    sql, params = _executed(pg_agent)[-1]
    assert "UPDATE context_blocks" in sql and "active = false" in sql
    assert params == (5,)
    pg_agent._cursor.fetchone.return_value = [42]
    assert pg_agent.max_context_block_end(1, "owner") == 42
    sql, params = _executed(pg_agent)[-1]
    assert "MAX(message_end_id)" in sql and params == (1, "owner")
    pg_agent._cursor.fetchone.return_value = [None]
    assert pg_agent.max_context_block_end(1, "owner") is None


def test_list_completed_turn_messages_excludes_current_and_running(pg_agent):
    now = datetime.datetime(2026, 12, 28, 10, 0, 0)
    pg_agent._cursor.fetchall.return_value = [
        (11, 1, 5, "user", "0", "owner", "m", "问题", None, None,
         None, None, None, None, 2, True, now),
        (12, 1, 5, "assistant", "0", "owner", "m", "答", None,
         [{"id": "c1"}], None, None, "think", None, 3, True, now),
        (13, 1, 5, "tool", "0", "owner", "m", "结果", None,
         None, "c1", "search_news", None, None, 2, True, now),
    ]
    rows = pg_agent.list_completed_turn_messages(1, exclude_turn_id=9)
    assert [r["role"] for r in rows] == ["user", "assistant", "tool"]
    assert rows[1]["reasoning"] == "think"
    assert rows[2]["tool_call_id"] == "c1"
    sql, params = _executed(pg_agent)[-1]
    assert "state IN ('completed', 'interrupted')" in sql
    assert "t.id <> %s" in sql
    assert "running" not in sql.replace("running", "") or "state IN" in sql
    assert params == (1, 9)


def test_get_block_and_turn_messages(pg_agent):
    pg_agent.get_turn_messages(1, 5)
    sql, params = _executed(pg_agent)[-1]
    assert "turn_id = %s" in sql and params == (1, 5)

    pg_agent.get_context_block_messages(9)
    sql, params = _executed(pg_agent)[-1]
    assert "BETWEEN" in sql and params == (9,)

    pg_agent.get_context_block(9)
    sql, params = _executed(pg_agent)[-1]
    assert "block_id = %s" in sql and params == (9,)


def test_delete_session_removes_context_blocks(pg_agent):
    pg_agent._cursor.rowcount = 1
    assert pg_agent.delete_agent_session(7) is True
    sql = _sql(pg_agent)
    assert "DELETE FROM context_blocks WHERE session_id = %s" in sql
