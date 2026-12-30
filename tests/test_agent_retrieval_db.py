"""P1 retrieval chunk/cold-search/cursor DB tests."""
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


def _chunk():
    return {
        "user_id": "owner", "session_id": 7, "agent_id": "role-a",
        "source_kind": "message", "source_message_ids": [11],
        "message_start_id": 11, "message_end_id": 11,
        "offset_start": 0, "offset_end": 5,
        "content": "热点新闻", "search_tokens": "热点 新闻",
        "token_count": 4, "embedding": [0.1, 0.2],
        "embedding_model": "embed-x",
    }


def test_insert_retrieval_chunks_sets_tsv(pg_agent):
    n = pg_agent.insert_retrieval_chunks([_chunk()])
    assert n == 1
    sql, params = _executed(pg_agent)[-1]
    assert "INSERT INTO retrieval_chunks" in sql
    assert "ON CONFLICT DO NOTHING" in sql
    assert "to_tsvector('simple', %s)" in sql
    assert params[10] == "热点 新闻"
    assert params[12] == "[0.1,0.2]"


def test_search_chunks_requires_user_filter(pg_agent):
    now = datetime.datetime(2026, 12, 27, 10, 0, 0)
    pg_agent._cursor.fetchall.return_value = [
        ("c1", "owner", 7, "role-a", "message", [11], 11, 11, 0, 5,
         "热点新闻", 4, now, 0.5),
    ]
    rows = pg_agent.search_retrieval_chunks("owner", [7], ["热点"], 5)
    assert rows[0]["chunk_id"] == "c1"
    sql, params = _executed(pg_agent)[-1]
    assert "user_id = %s" in sql
    assert "session_id = ANY(%s)" in sql
    assert "plainto_tsquery" in sql
    assert params[1] == "owner"
    assert params[2] == [7]


def test_search_chunks_empty_session_list_returns_empty(pg_agent):
    assert pg_agent.search_retrieval_chunks("owner", [], ["热点"], 5) == []
    assert pg_agent._cursor.execute.call_count == 0


def test_search_chunks_source_kind_filter(pg_agent):
    pg_agent.search_retrieval_chunks(
        "owner", [7], ["热点"], 5, source_kind="session_summary")
    sql, params = _executed(pg_agent)[-1]
    assert "source_kind = %s" in sql
    assert "session_summary" in params


def test_search_chunks_semantic_filters_user_and_uses_vector(pg_agent):
    now = datetime.datetime(2026, 12, 28, 10, 0, 0)
    pg_agent._cursor.fetchall.return_value = [
        ("c1", "owner", 7, "role-a", "message", [11], 11, 11, 0, 5,
         "热点新闻", 4, now, 0.8),
    ]
    rows = pg_agent.search_retrieval_chunks_semantic(
        "owner", [7], [0.1, 0.2], 5)
    assert rows[0]["chunk_id"] == "c1"
    assert rows[0]["score"] == 0.8
    sql, params = _executed(pg_agent)[-1]
    assert "user_id = %s" in sql
    assert "session_id = ANY(%s)" in sql
    assert "embedding IS NOT NULL" in sql
    assert "embedding <=> %s::vector" in sql
    assert "ORDER BY embedding <=> %s::vector" in sql
    assert params == ("[0.1,0.2]", "owner", [7], "[0.1,0.2]", 5)


def test_search_chunks_semantic_source_kind_filter(pg_agent):
    pg_agent.search_retrieval_chunks_semantic(
        "owner", [7], [0.1, 0.2], 5, source_kind="session_summary")
    sql, params = _executed(pg_agent)[-1]
    assert "source_kind = %s" in sql
    assert params == ("[0.1,0.2]", "owner", [7], "session_summary",
                      "[0.1,0.2]", 5)


def test_search_chunks_semantic_empty_session_list_returns_empty(pg_agent):
    assert pg_agent.search_retrieval_chunks_semantic(
        "owner", [], [0.1, 0.2], 5) == []
    assert pg_agent._cursor.execute.call_count == 0


def test_get_retrieval_chunks_without_embedding_filters_and_orders(pg_agent):
    now = datetime.datetime(2026, 12, 28, 10, 0, 0)
    pg_agent._cursor.fetchall.return_value = [
        ("c1", "待回填内容", "message", 7, "owner", now),
    ]
    rows = pg_agent.get_retrieval_chunks_without_embedding()
    assert rows == [{
        "chunk_id": "c1", "content": "待回填内容",
        "source_kind": "message", "session_id": 7,
        "user_id": "owner", "created_at": now.isoformat(),
    }]
    sql, params = _executed(pg_agent)[-1]
    assert "FROM retrieval_chunks" in sql
    assert "embedding IS NULL" in sql
    assert "ORDER BY created_at ASC" in sql
    assert params == (50,)


def test_update_retrieval_chunk_embeddings_writes_vectors(pg_agent):
    pg_agent._cursor.rowcount = 1
    updated = pg_agent.update_retrieval_chunk_embeddings([
        ("c1", [0.1, 0.2], "embed-x"),
        ("c2", [0.3, 0.4], "embed-x"),
    ])
    assert updated == 2
    executed = _executed(pg_agent)
    assert len(executed) == 2
    for sql, params in executed:
        assert "UPDATE retrieval_chunks" in sql
        assert "embedding = %s::vector" in sql
        assert "embedding_model = %s" in sql
        assert "chunk_id = %s" in sql
    assert executed[0][1] == ("[0.1,0.2]", "embed-x", "c1")
    assert executed[1][1] == ("[0.3,0.4]", "embed-x", "c2")
    pg_agent._conn.commit.assert_called_once()


def test_update_retrieval_chunk_embeddings_empty_noop(pg_agent):
    assert pg_agent.update_retrieval_chunk_embeddings([]) == 0
    assert pg_agent._cursor.execute.call_count == 0


def test_list_chunk_signatures_filters_user_and_kind(pg_agent):
    pg_agent._cursor.fetchall.return_value = [
        (7, "a1", "旧摘要", 0, 4),
    ]
    rows = pg_agent.list_chunk_signatures("owner", "legacy_summary")
    assert rows == [{"session_id": 7, "agent_id": "a1",
                     "content": "旧摘要", "offset_start": 0, "offset_end": 4}]
    sql, params = _executed(pg_agent)[-1]
    assert "FROM retrieval_chunks" in sql
    assert params == ("owner", "legacy_summary")


def test_search_dialog_history_filters_user_and_keeps_tool_rows(pg_agent):
    now = datetime.datetime(2026, 12, 27, 10, 0, 0)
    pg_agent._cursor.fetchall.return_value = [
        (3, 7, 2, "tool", "role-a", "owner", "工具结果热点", None,
         "search_news", "tc1", 5, now),
    ]
    rows = pg_agent.search_dialog_history("owner", [7], "热点", 5)
    assert rows[0]["role"] == "tool"
    sql, params = _executed(pg_agent)[-1]
    assert "user_id = %s" in sql
    assert "ILIKE" in sql
    assert "role IN" not in sql
    assert params[1] == [7]
    assert params[2] == "%热点%"


def test_commit_extraction_progress_same_tx_and_cursor(pg_agent):
    pg_agent.commit_extraction_progress(7, 11, [_chunk()])
    sql = _sql(pg_agent)
    assert "INSERT INTO retrieval_chunks" in sql
    assert "memory_extract_cursor" in sql
    pg_agent._conn.commit.assert_called_once()


def test_get_session_acl_row(pg_agent):
    pg_agent._cursor.fetchone.return_value = [94, "owner", "0", True]
    row = pg_agent.get_session_acl_row(94)
    assert row == {"id": 94, "session_id": 94, "user_id": "owner",
                   "owner_agent_id": "0", "is_main": True}
    pg_agent._cursor.fetchone.return_value = None
    assert pg_agent.get_session_acl_row(1) is None


def test_list_sessions_for_retrieval(pg_agent):
    pg_agent._cursor.fetchall.return_value = [
        (1, "0", True), (2, "role-a", False),
    ]
    rows = pg_agent.list_sessions_for_retrieval("owner", "role-a")
    assert rows[1]["owner_agent_id"] == "role-a"
    sql, params = _executed(pg_agent)[-1]
    assert "owner_agent_id = %s" in sql
    assert params == ("owner", "role-a")


def test_get_dialog_messages_by_ids_and_between(pg_agent):
    now = datetime.datetime(2026, 12, 27, 10, 0, 0)
    row = (11, 7, 2, "assistant", "role-a", "owner", "", "回答",
           None, None, None, None, None, None, 4, True, now)
    pg_agent._cursor.fetchall.return_value = [row]
    rows = pg_agent.get_dialog_messages_by_ids([11])
    assert rows[0]["id"] == 11 and rows[0]["role"] == "assistant"
    sql, params = _executed(pg_agent)[-1]
    assert "id = ANY(%s)" in sql
    assert params == ([11],)

    pg_agent._cursor.fetchall.return_value = [row]
    rows = pg_agent.get_dialog_messages_between(7, 10, 12)
    assert rows[0]["id"] == 11
    sql, params = _executed(pg_agent)[-1]
    assert "id BETWEEN %s AND %s" in sql
    assert params == (7, 10, 12)


def test_legacy_memories_listing(pg_agent):
    now = datetime.datetime(2026, 12, 1, 10, 0, 0)
    pg_agent._cursor.fetchall.return_value = [
        ("m1", "5", "__user__", "fact", "画像", now),
    ]
    rows = pg_agent.list_legacy_memories()
    assert rows[0]["memory_type"] == "fact"
    assert "FROM agent_memories" in _sql(pg_agent)


def test_get_last_fact_consolidation(pg_agent):
    now = datetime.datetime(2026, 12, 27, 10, 0, 0)
    pg_agent._cursor.fetchone.return_value = [now]
    row = pg_agent.get_last_fact_consolidation("owner", "__user__")
    assert row["created_at"] == now.isoformat()
    sql, params = _executed(pg_agent)[-1]
    assert "fact_consolidate" in sql
    assert params == ("owner", "__user__")
