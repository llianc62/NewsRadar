"""Tests for agent CRUD methods in storage/postgres.py."""
import pytest
from unittest.mock import MagicMock, call
from storage.postgres import PostgreSQL
from tests.conftest_db import capture_sql


@pytest.fixture
def pg_agent():
    """PostgreSQL instance with pool mocked, ready for agent CRUD tests."""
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


class TestCreateAgentSession:
    def test_create_returns_valid_id(self, pg_agent):
        pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value.fetchone.return_value = [7]
        session_id = pg_agent.create_agent_session()
        assert session_id == 7
        assert isinstance(session_id, int)

    def test_create_with_custom_title(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.fetchone.return_value = [1]
        pg_agent.create_agent_session(title="Custom Title")
        sql, params = capture_sql(mock_cursor)
        assert "INSERT INTO agent_sessions" in sql
        assert params == ("Custom Title",)

    def test_create_default_title(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.fetchone.return_value = [1]
        pg_agent.create_agent_session()
        sql, params = capture_sql(mock_cursor)
        assert params == ("新会话",)


class TestGetAgentSessions:
    def test_returns_list(self, pg_agent):
        result = pg_agent.get_agent_sessions()
        assert isinstance(result, list)
        assert result == []

    def test_returns_sessions_with_correct_fields(self, pg_agent):
        import datetime
        now = datetime.datetime(2026, 7, 7, 12, 0, 0)
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.fetchall.return_value = [
            (1, "Session 1", 5, now, now),
            (2, "Session 2", 3, now, now),
        ]
        result = pg_agent.get_agent_sessions()
        assert len(result) == 2
        assert result[0]["id"] == 1
        assert result[0]["title"] == "Session 1"
        assert result[0]["message_count"] == 5
        assert "created_at" in result[0]
        assert "updated_at" in result[0]

    def test_respects_limit_offset(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.get_agent_sessions(limit=10, offset=5)
        sql, params = capture_sql(mock_cursor)
        assert params == (10, 5)


class TestDeleteAgentSession:
    def test_delete_returns_true_when_found(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.rowcount = 1
        result = pg_agent.delete_agent_session(1)
        assert result is True

    def test_delete_returns_false_for_nonexistent(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.rowcount = 0
        result = pg_agent.delete_agent_session(999)
        assert result is False


class TestGetAgentMessages:
    def test_returns_empty_for_new_session(self, pg_agent):
        result = pg_agent.get_agent_messages(1)
        assert isinstance(result, list)
        assert result == []

    def test_returns_messages_with_correct_fields(self, pg_agent):
        import datetime
        now = datetime.datetime(2026, 7, 7, 12, 0, 0)
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.fetchall.return_value = [
            (1, 1, "user", "0", "", "Hello", now),
            (2, 1, "assistant", "0", "", "Hi there!", now),
        ]
        result = pg_agent.get_agent_messages(1)
        assert len(result) == 2
        assert result[0]["role"] == "user"
        assert result[0]["content"] == "Hello"
        assert result[1]["role"] == "assistant"
        assert result[1]["content"] == "Hi there!"

    def test_respects_limit(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.get_agent_messages(1, limit=10)
        sql, params = capture_sql(mock_cursor)
        assert params == (1, 10)

    def test_limit_takes_most_recent_in_asc_order(self, pg_agent):
        """limit 语义为「最近 N 条」:内层 DESC 取最新,外层 ASC 正序返回。"""
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.get_agent_messages(1, limit=10)
        sql, _ = capture_sql(mock_cursor)
        assert "ORDER BY created_at DESC" in sql
        assert "ORDER BY created_at ASC" in sql

    def test_none_limit_omits_limit_clause(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.get_agent_messages(1, limit=None)
        sql, params = capture_sql(mock_cursor)
        assert "LIMIT" not in sql
        assert "ORDER BY created_at ASC" in sql
        assert params == (1,)


class TestSaveAgentMessage:
    def test_inserts_and_returns_id(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.fetchone.return_value = [42]
        msg_id = pg_agent.save_agent_message(1, "user", "Hello world")
        assert msg_id == 42

    def test_sets_title_on_first_user_message(self, pg_agent):
        """First user message should update the session title from default."""
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.fetchone.return_value = [1]
        pg_agent.save_agent_message(1, "user", "What is the market trend today?")
        # Check that the title update SQL was executed
        executes = [str(c[0][0]) for c in mock_cursor.execute.call_args_list if c[0]]
        title_updates = [s for s in executes if "SET title = LEFT" in s]
        assert len(title_updates) == 1
        assert "title = '新会话'" in title_updates[0]

    def test_does_not_set_title_for_assistant_message(self, pg_agent):
        """Assistant messages should NOT trigger title update."""
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.fetchone.return_value = [1]
        pg_agent.save_agent_message(1, "assistant", "The market trend is positive.")
        executes = [str(c[0][0]) for c in mock_cursor.execute.call_args_list if c[0]]
        title_updates = [s for s in executes if "SET title = LEFT" in s]
        assert len(title_updates) == 0

    def test_increments_message_count(self, pg_agent):
        """Message count should be incremented on every save."""
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.fetchone.return_value = [1]
        pg_agent.save_agent_message(1, "user", "Hello")
        executes = [str(c[0][0]) for c in mock_cursor.execute.call_args_list if c[0]]
        count_updates = [s for s in executes if "message_count = message_count + 1" in s]
        assert len(count_updates) == 1

    def test_raises_valueerror_for_invalid_role(self, pg_agent):
        with pytest.raises(ValueError, match="role must be 'user' or 'assistant'"):
            pg_agent.save_agent_message(1, "admin", "content")

    def test_raises_valueerror_for_empty_content(self, pg_agent):
        with pytest.raises(ValueError, match="content must not be empty"):
            pg_agent.save_agent_message(1, "user", "")

    def test_raises_valueerror_for_whitespace_only_content(self, pg_agent):
        with pytest.raises(ValueError, match="content must not be empty"):
            pg_agent.save_agent_message(1, "user", "   ")

    def test_raises_valueerror_for_negative_session_id(self, pg_agent):
        with pytest.raises(ValueError, match="session_id must be positive"):
            pg_agent.save_agent_message(-1, "user", "content")

    def test_raises_valueerror_for_zero_session_id(self, pg_agent):
        with pytest.raises(ValueError, match="session_id must be positive"):
            pg_agent.save_agent_message(0, "user", "content")


class TestMemoryLayering:
    def test_recent_memories_filters_and_orders(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.get_recent_memories("__user__", limit=3)
        sql, params = capture_sql(mock_cursor)
        assert "memory_id = %s" in sql
        assert "ORDER BY created_at DESC" in sql
        assert "LIMIT %s" in sql
        assert params == ("__user__", None, None, 3)

    def test_recent_memories_filters_memory_type(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.get_recent_memories("m1", limit=1, memory_type="summary")
        sql, params = capture_sql(mock_cursor)
        assert "memory_type = %s" in sql
        assert params == ("m1", "summary", "summary", 1)

    def test_recent_memories_rejects_removed_exclude_param(self, pg_agent):
        """「历史记忆 top5」块删除后 exclude_session_id 已无调用方,参数已移除。"""
        with pytest.raises(TypeError):
            pg_agent.get_recent_memories("agent-1", limit=5,
                                         exclude_session_id="9")

class TestMemoryExtractionCursor:
    """按 session 的提炼游标查询（替代旧的 agent 级时间水位）。"""

    def test_sessions_with_new_messages_compares_cursor(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        mock_cursor.fetchall.return_value = [(1, 10, 4), (2, 20, 20)]
        rows = pg_agent.get_sessions_with_new_messages()
        sql, _ = capture_sql(mock_cursor)
        assert "MAX(id)" in sql
        assert "LEFT JOIN memory_extract_cursor" in sql
        assert "COALESCE(c.last_message_id, 0) <" in sql
        assert rows == [
            {"session_id": 1, "max_id": 10, "last_message_id": 4},
            {"session_id": 2, "max_id": 20, "last_message_id": 20},
        ]

    def test_session_messages_since_filters_by_id_not_agent(self, pg_agent):
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.get_session_messages_since(7, 100, limit=200)
        sql, params = capture_sql(mock_cursor)
        # 关键:WHERE 不过滤 agent_id,混会话的全部轮次都进提炼上下文
        assert "agent_id = %s" not in sql
        assert "session_id = %s" in sql
        assert "id > %s" in sql
        assert "ORDER BY id ASC" in sql
        assert "LIMIT %s" in sql
        assert params == (7, 100, 200)

    def test_commit_writes_facts_and_advances_cursor(self, pg_agent, monkeypatch):
        import psycopg2.extras
        from storage.postgres import _vec_to_str

        captured = {}
        def fake_execute_values(cur, sql, values, template=None):
            captured["sql"] = sql
            captured["values"] = list(values)
            captured["template"] = template
        monkeypatch.setattr(psycopg2.extras, "execute_values", fake_execute_values)

        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        records = [{
            "session_id": "7", "memory_id": "__user__", "memory_type": "fact",
            "content": "用户偏好价值投资", "created_at": None,
            "embedding": [0.1, 0.2],
        }]
        pg_agent.commit_memory_extraction(7, 100, records)

        assert "INSERT INTO agent_memories" in captured["sql"]
        assert "ON CONFLICT (memory_id, content) DO NOTHING" in captured["sql"]
        assert _vec_to_str([0.1, 0.2]) in captured["values"][0]

        sql, params = capture_sql(mock_cursor)  # 最后一次 execute = 游标 upsert
        assert "INSERT INTO memory_extract_cursor" in sql
        assert "GREATEST(" in sql
        assert "memory_extract_cursor.last_message_id" in sql
        assert "EXCLUDED.last_message_id" in sql
        assert params == (7, 100)

    def test_commit_zero_facts_still_advances_cursor(self, pg_agent, monkeypatch):
        import psycopg2.extras
        calls = []
        monkeypatch.setattr(
            psycopg2.extras, "execute_values",
            lambda *a, **k: calls.append(a),
        )
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.commit_memory_extraction(7, 100, [])
        assert calls == []  # 无 fact 不写记忆表
        sql, params = capture_sql(mock_cursor)
        assert "INSERT INTO memory_extract_cursor" in sql
        assert params == (7, 100)  # 但游标照推

    def test_commit_null_embedding(self, pg_agent, monkeypatch):
        import psycopg2.extras
        captured = {}
        monkeypatch.setattr(
            psycopg2.extras, "execute_values",
            lambda cur, sql, values, template=None: captured.setdefault("values", list(values)),
        )
        records = [{
            "session_id": "7", "memory_id": "a1", "memory_type": "fact",
            "content": "事实", "created_at": None, "embedding": None,
        }]
        pg_agent.commit_memory_extraction(7, 100, records)
        assert captured["values"][0][-1] is None


class TestSemanticMemorySearch:
    def test_semantic_search_filters_null_and_orders_by_distance(self, pg_agent):
        from storage.postgres import _vec_to_str
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.search_memories_semantic([0.1, 0.2], ["__user__", "a1"], top_k=5)
        sql, params = capture_sql(mock_cursor)
        assert "memory_id = ANY(%s)" in sql
        assert "embedding IS NOT NULL" in sql
        assert "ORDER BY embedding <=>" in sql
        q = _vec_to_str([0.1, 0.2])
        assert params == (["__user__", "a1"], q, 5)

    def test_get_memories_without_embedding(self, pg_agent):
        pg_agent.get_memories_without_embedding(limit=50)
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        sql, params = capture_sql(mock_cursor)
        assert "embedding IS NULL" in sql
        assert "LIMIT %s" in sql
        assert params == (50,)

    def test_update_memory_embeddings_writes_vector_literal(self, pg_agent):
        from storage.postgres import _vec_to_str
        mock_cursor = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        pg_agent.update_memory_embeddings([("11111111-1111-1111-1111-111111111111", [0.1, 0.2])])
        sql, params = capture_sql(mock_cursor)
        assert "UPDATE agent_memories SET embedding = %s::vector WHERE id = %s" in sql
        assert params == (_vec_to_str([0.1, 0.2]), "11111111-1111-1111-1111-111111111111")

class TestRecordAgentUsage:
    def test_inserts_usage_and_returns_id(self, pg_agent):
        cur = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = [9]
        result = pg_agent.record_agent_usage(
            "94", "deepseek-flash", "chat",
            prompt_tokens=1200, completion_tokens=80, cached_tokens=300,
            latency_ms=456, context_breakdown={"system": 100, "total": 1200},
            ephemeral=False,
        )
        assert result == 9
        sql, params = capture_sql(cur)
        assert "INSERT INTO agent_usage" in sql
        assert params[0] == "94"
        assert params[1] == "deepseek-flash"
        assert params[2] == "chat"
        assert params[3] == 1200
        assert params[4] == 80
        assert params[5] == 300
        assert params[6] == 456
        assert getattr(params[7], "adapted", params[7]) == {"system": 100, "total": 1200}
        assert params[8] is False


class TestRecordAgentContextEvent:
    def test_inserts_event_and_returns_id(self, pg_agent):
        cur = pg_agent._pool.getconn.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = [10]
        result = pg_agent.record_agent_context_event(
            "94", "compaction", tokens=128000, latency_ms=90,
            detail={"phase": "trigger", "summarize_calls": 1},
        )
        assert result == 10
        sql, params = capture_sql(cur)
        assert "INSERT INTO agent_context_events" in sql
        assert params[:4] == ("94", "compaction", 128000, 90)
        assert getattr(params[4], "adapted", params[4]) == {
            "phase": "trigger", "summarize_calls": 1,
        }