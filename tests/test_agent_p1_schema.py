"""P1 schema/config tests: facts, retrieval chunks, deadletter, migration state."""
from unittest.mock import MagicMock

import pytest

from storage.postgres import PostgreSQL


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


@pytest.fixture
def fake_db():
    pg = PostgreSQL({
        "host": "localhost", "port": 5432, "database": "test",
        "user": "test", "password": "test",
    })
    pg._pool = MagicMock()
    conn = MagicMock()
    cursor = _RecordingCursor()
    conn.cursor.return_value.__enter__.return_value = cursor
    pg._pool.getconn.return_value = conn
    pg.executed_sql = cursor.executed
    return pg


@pytest.fixture
def load_config():
    from config import load_config as _load
    return _load


def test_p1_schema_creates_fact_and_retrieval_tables(fake_db):
    fake_db.init_schema()
    sql = "\n".join(fake_db.executed_sql)
    for name in ("agent_facts", "agent_fact_versions", "retrieval_chunks",
                 "agent_memory_deadletter", "agent_migration_state"):
        assert f"CREATE TABLE IF NOT EXISTS {name}" in sql
    assert "conflict_flag BOOLEAN NOT NULL DEFAULT false" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_tsv" in sql
    assert "idx_agent_messages_content_trgm" in sql and "gin_trgm_ops" in sql


def test_p1_config_defaults(load_config):
    c = load_config()
    assert c["retrieval"]["trigger"] == "tool"
    assert c["retrieval"]["allow_main_session_read"] is False
    assert c["facts"]["max_tokens"] == 3000
    assert c["facts"]["consolidate_conflict_threshold"] == 3
    assert c["facts"]["consolidate_interval_hours"] == 24
    assert c["retrieval"]["chunk_max_tokens"] == 800
    assert c["retrieval"]["snippet_max_tokens"] == 120
    assert c["retrieval"]["read_max_tokens"] == 8000
    assert c["retrieval"]["embedding_enabled"] is False
    assert c["retrieval"]["embedding_model"] == ""
    assert c["session_handover"]["require_owner"] is True
    assert c["extraction"]["interval_minutes"] == 5
