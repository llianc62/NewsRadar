"""Tests for lifecycle methods in storage/postgres.py."""
import re

import pytest
from unittest.mock import MagicMock, patch
from storage.postgres import PostgreSQL


@pytest.fixture
def pg_unconnected():
    """未连接状态的 PostgreSQL 实例。"""
    return PostgreSQL({
        "host": "localhost", "port": 5432, "database": "test",
        "user": "test", "password": "test",
    })


class _ExistingSchemaCursor:
    """模拟已有旧 agent_messages 表的 cursor，对缺失列建索引抛 PostgreSQL 式错误。"""

    def __init__(self, columns):
        self.columns = set(columns)
        self.indexes = set()
        self.executed = []
        self.fetchone_values = []
        self.fetchall_values = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        text = str(sql)
        self.executed.append(text)
        if "ALTER TABLE agent_messages" in text:
            for name in re.findall(r"ADD COLUMN IF NOT EXISTS\s+(\w+)", text):
                self.columns.add(name)
        match = re.search(
            r"CREATE INDEX IF NOT EXISTS (\w+)\s+"
            r"ON agent_messages\s*\(([^)]*)\)", text)
        if match:
            name, cols = match.group(1), match.group(2)
            for col in cols.split(","):
                col = col.strip().split()[0]
                if col not in self.columns:
                    raise RuntimeError(f'column "{col}" does not exist')
            self.indexes.add(name)

    def fetchone(self):
        if self.fetchone_values:
            return self.fetchone_values.pop(0)
        return [True]

    def fetchall(self):
        if self.fetchall_values:
            return self.fetchall_values.pop(0)
        return []


class TestConnectClose:
    def test_connect_creates_pool(self, pg_unconnected):
        with patch("storage.postgres.ThreadedConnectionPool") as mock_pool_cls:
            pg_unconnected.connect()
            assert pg_unconnected._pool is not None
            mock_pool_cls.assert_called_once()

    def test_connect_idempotent(self, pg_unconnected):
        with patch("storage.postgres.ThreadedConnectionPool") as mock_pool_cls:
            pg_unconnected.connect()
            pg_unconnected.connect()  # 第二次调用
            assert mock_pool_cls.call_count == 1

    def test_close(self, pg_unconnected):
        with patch("storage.postgres.ThreadedConnectionPool") as mock_pool_cls:
            pg_unconnected.connect()
            pg_unconnected.close()
            assert pg_unconnected._pool is None
            mock_pool_cls.return_value.closeall.assert_called_once()

    def test_close_when_not_connected(self, pg_unconnected):
        """未连接时 close 不抛异常。"""
        pg_unconnected.close()  # 不应抛异常
        assert pg_unconnected._pool is None

    def test_is_connected(self, pg_unconnected):
        assert pg_unconnected.is_connected is False
        with patch("storage.postgres.ThreadedConnectionPool"):
            pg_unconnected.connect()
        assert pg_unconnected.is_connected is True


class TestSchemaReady:
    def test_tables_exist(self, pg_unconnected):
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        pg_unconnected._pool.getconn.return_value = mock_conn
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_cursor.fetchone.return_value = [True]

        assert pg_unconnected._schema_ready() is True

    def test_tables_not_exist(self, pg_unconnected):
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        pg_unconnected._pool.getconn.return_value = mock_conn
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_cursor.fetchone.return_value = [False]

        assert pg_unconnected._schema_ready() is False


class TestInitSchema:
    def test_init_on_empty_database(self, pg_unconnected):
        """表不存在时执行 DDL。"""
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        pg_unconnected._pool.getconn.return_value = mock_conn
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        # _schema_ready → False, 然后 _run_migrations 也需要 cursor
        mock_cursor.fetchone.side_effect = [
            [False],   # _schema_ready: tables don't exist
            [True],    # migration 001: idx_fulltext has content
            [True],    # migration 002: idx_fulltext_trgm exists
            [True],    # migration 003: failed_tasks table exists
            [True],    # dedup 索引已是 COALESCE 表达式（无需重建）
            ["jsonb"], # migration 004: ranks column already JSONB
            [False],   # migration 006: idx_dedup_hotlist already on (url) only
            [False],   # migration 007: crawled_at column not yet added
            [False],   # migration 009: agent_id column not yet added
            [False],   # migration 011: embedding column not yet added
            [False],   # migration 011: unique constraint not yet added
            [False],   # migration 011: extract cursor not yet seeded
            [True],    # migration 012: image_origins table exists
            ["bigint"],  # migration 013: agent_messages.id already bigint
            [False],   # migration 013: no legacy rows missing turn_id
        ]

        pg_unconnected.init_schema()
        # 验证 DDL 被执行
        executes = [c[0][0] for c in mock_cursor.execute.call_args_list if c[0]]
        ddl_calls = [s for s in executes if "CREATE TABLE" in str(s)]
        assert len(ddl_calls) >= 1

    def test_init_existing_agent_messages_without_turn_id(self, pg_unconnected):
        """已有 agent_messages 无 turn_id 时，先迁移加列再建依赖列索引。"""
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        cursor = _ExistingSchemaCursor(
            columns={"id", "session_id", "role", "agent_id",
                     "model_version", "content", "created_at"})
        cursor.fetchone_values = [
            [True],    # _schema_ready: tables exist
            [True],    # migration 001
            [True],    # migration 002
            [True],    # migration 003
            [True],    # dedup index
            ["jsonb"], # migration 004
            [False],   # migration 006
            [False],   # migration 007
            [True],    # migration 009
            [True],    # migration 011 embedding
            [True],    # migration 011 constraint
            [True],    # migration 011 cursor
            [True],    # migration 012
            ["bigint"],# migration 013 id
            [False],   # migration 013 no legacy rows missing turn_id
        ]
        cursor.fetchall_values = [
            [("memory_id",)],
            [("agent_messages_role_check",
              "CHECK (role IN ('user', 'assistant', 'tool'))")],
        ]
        mock_conn.cursor.return_value.__enter__.return_value = cursor
        pg_unconnected._pool.getconn.return_value = mock_conn

        pg_unconnected.init_schema()

        assert "turn_id" in cursor.columns
        assert "user_id" in cursor.columns
        assert "idx_agent_messages_turn" in cursor.indexes
        assert "idx_agent_messages_user_session" in cursor.indexes
        alter_idx = next(
            i for i, sql in enumerate(cursor.executed)
            if "ALTER TABLE agent_messages" in sql and "turn_id" in sql
        )
        index_idx = next(
            i for i, sql in enumerate(cursor.executed)
            if "CREATE INDEX IF NOT EXISTS idx_agent_messages_turn" in sql
        )
        assert alter_idx < index_idx

    def test_init_when_schema_exists(self, pg_unconnected):
        """表存在时跳过 DDL，仍执行 migration。"""
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        pg_unconnected._pool.getconn.return_value = mock_conn
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_cursor.fetchone.side_effect = [
            [True],   # _schema_ready: tables exist
            [True],   # migration 001: ok
            [True],   # migration 002: ok
            [True],   # migration 003: ok
            [True],   # dedup 索引已是 COALESCE 表达式（无需重建）
            ["jsonb"], # migration 004: ranks column already JSONB
            [False],   # migration 006: idx_dedup_hotlist already on (url)
            [False],   # migration 007: crawled_at column not yet added
            [True],   # migration 009: agent_id column already exists
            [True],   # migration 011: embedding column already exists
            [True],   # migration 011: unique constraint already exists
            [True],   # migration 011: extract cursor already seeded
            [True],   # migration 012: image_origins table exists
            ["bigint"],  # migration 013: agent_messages.id already bigint
            [False],   # migration 013: no legacy rows missing turn_id
        ]

        pg_unconnected.init_schema()
        executes = [str(c[0][0]) for c in mock_cursor.execute.call_args_list if c[0]]
        ddl_calls = [s for s in executes if "CREATE TABLE" in s]
        # Schema DDL is skipped, but _init_agent_schema() creates agent_sessions
        # + agent_messages + agent_memories + knowledge_chunks (Phase 3 pgvector)
        # + agent_definitions + agent_knowledge (Role System)
        # + memory_extract_cursor（记忆提炼游标）
        # + news_distilled + news_embeddings（新闻提炼派生层）
        # + agent_usage + agent_context_events（观测基线）
        # + agent_turns（冷记忆轮次）
        # + context_blocks（P2 分层上下文块）
        assert len(ddl_calls) == 18
        assert any("agent_turns" in s for s in ddl_calls)
        assert any("agent_facts" in s for s in ddl_calls)
        assert any("agent_fact_versions" in s for s in ddl_calls)
        assert any("retrieval_chunks" in s for s in ddl_calls)
        assert any("agent_memory_deadletter" in s for s in ddl_calls)
        assert any("agent_migration_state" in s for s in ddl_calls)
        assert any("context_blocks" in s for s in ddl_calls)
        assert any("memory_extract_cursor" in s for s in ddl_calls)
        assert any("agent_sessions" in s for s in ddl_calls)
        assert any("agent_messages" in s for s in ddl_calls)
        assert any("agent_memories" in s for s in ddl_calls)
        assert any("knowledge_chunks" in s for s in ddl_calls)
        assert any("agent_definitions" in s for s in ddl_calls)
        assert any("agent_knowledge" in s for s in ddl_calls)
        assert any("news_distilled" in s for s in ddl_calls)
        assert any("news_embeddings" in s for s in ddl_calls)
        assert any("agent_usage" in s for s in ddl_calls)
        assert any("agent_context_events" in s for s in ddl_calls)


    def test_agent_schema_uses_separate_retrieval_dimension(
        self, pg_unconnected, monkeypatch,
    ):
        import storage.postgres as pg

        monkeypatch.setattr(pg, "KNOWLEDGE_EMBEDDING_DIM", 768)
        monkeypatch.setattr(pg, "RETRIEVAL_EMBEDDING_DIM", 1024)
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        pg_unconnected._pool.getconn.return_value = mock_conn
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        pg_unconnected._init_agent_schema()
        mock_cursor.fetchone.side_effect = [
            [True], [True], [True], [True], ["jsonb"], [False], [False],
            [True], [True], [True], [True], [True], ["bigint"], [False],
        ]
        pg_unconnected._run_migrations()
        executes = [str(c[0][0]) for c in mock_cursor.execute.call_args_list
                    if c[0]]
        retrieval = next(s for s in executes if "retrieval_chunks" in s
                         and "CREATE TABLE" in s)
        knowledge = next(s for s in executes if "knowledge_chunks" in s
                         and "CREATE TABLE" in s)
        news = next(s for s in executes if "news_embeddings" in s
                    and "CREATE TABLE" in s)
        assert "vector(1024)" in retrieval
        assert "vector(768)" in knowledge
        assert "vector(768)" in news


class TestRunMigrations:
    def _setup_pg_for_migration(self, pg_unconnected,
                                 idx_fulltext_with_content=True,
                                 idx_trgm_exists=True):
        """辅助：设置 mock pool/cursor，返回 mock_cursor。"""
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        pg_unconnected._pool.getconn.return_value = mock_conn
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
        mock_cursor.fetchone.side_effect = [
            [idx_fulltext_with_content],
            [idx_trgm_exists],
            [True],  # migration 003: failed_tasks table exists
            [True],  # dedup 索引已是 COALESCE 表达式（无需重建）
            ["jsonb"],  # migration 004: ranks column already JSONB
            [False],   # migration 006: idx_dedup_hotlist already on (url)
            [False],   # migration 007: crawled_at column not yet added
            [True],   # migration 009: agent_id column already exists
            [True],   # migration 011: embedding column already exists
            [True],   # migration 011: unique constraint already exists
            [True],   # migration 011: extract cursor already seeded
            [True],   # migration 012: image_origins table exists
            ["bigint"],  # migration 013: agent_messages.id already bigint
            [False],   # migration 013: no legacy rows missing turn_id
        ]
        return mock_cursor


    def test_migration_012_creates_image_origins_when_missing(self, pg_unconnected):
        mock_cur = self._setup_pg_for_migration(pg_unconnected, True, True)
        side = list(mock_cur.fetchone.side_effect)
        side[11] = [False]  # migration 012 response (before migration 013 pair)
        mock_cur.fetchone.side_effect = side
        pg_unconnected._run_migrations()
        executes = [str(c[0][0]) for c in mock_cur.execute.call_args_list]
        assert any("CREATE TABLE IF NOT EXISTS image_origins" in s for s in executes)
        assert any("idx_image_origins_pending" in s for s in executes)
        assert any("idx_image_origins_storage_key" in s for s in executes)

    def test_migration_001_skips_when_content_present(self, pg_unconnected):
        mock_cur = self._setup_pg_for_migration(pg_unconnected, True, True)
        pg_unconnected._run_migrations()
        executes = [str(c[0][0]) for c in mock_cur.execute.call_args_list]
        # 不应该有任何 DROP INDEX（含 failed_tasks 去重索引——守卫下
        # 已是 COALESCE 表达式时不再重建）
        drop_calls = [s for s in executes if "DROP INDEX" in s]
        assert len(drop_calls) == 0

    def test_migration_001_rebuilds_when_content_missing(self, pg_unconnected):
        mock_cur = self._setup_pg_for_migration(pg_unconnected, False, True)
        pg_unconnected._run_migrations()
        executes = [str(c[0][0]) for c in mock_cur.execute.call_args_list]
        # 应该有 DROP INDEX + CREATE INDEX
        assert any("DROP INDEX" in s for s in executes)
        assert any("CREATE INDEX idx_fulltext" in s for s in executes)

    def test_migration_002_creates_pg_trgm_and_index(self, pg_unconnected):
        mock_cur = self._setup_pg_for_migration(pg_unconnected, True, False)
        pg_unconnected._run_migrations()
        executes = [str(c[0][0]) for c in mock_cur.execute.call_args_list]
        assert any("CREATE EXTENSION IF NOT EXISTS pg_trgm" in s for s in executes)
        assert any("idx_fulltext_trgm" in s for s in executes)

    def test_migration_002_skips_when_index_exists(self, pg_unconnected):
        mock_cur = self._setup_pg_for_migration(pg_unconnected, True, True)
        pg_unconnected._run_migrations()
        executes = [str(c[0][0]) for c in mock_cur.execute.call_args_list]
        # idx_fulltext_trgm 不应该被重复创建
        create_trgm_calls = [s for s in executes if "CREATE INDEX idx_fulltext_trgm" in s]
        assert len(create_trgm_calls) == 0

    def test_migration_011_creates_embedding_index_when_column_exists(self, pg_unconnected):
        """embedding 列已存在（如手工加列/半途状态）时也必须补 HNSW 索引。"""
        mock_cur = self._setup_pg_for_migration(pg_unconnected, True, True)
        pg_unconnected._run_migrations()
        executes = [str(c[0][0]) for c in mock_cur.execute.call_args_list]
        assert any("idx_memories_embedding" in s for s in executes)

    def test_migration_016_creates_retrieval_chunks_embedding_index(
        self, pg_unconnected,
    ):
        mock_cur = self._setup_pg_for_migration(pg_unconnected, True, True)
        pg_unconnected._run_migrations()
        executes = [str(c[0][0]) for c in mock_cur.execute.call_args_list]
        assert any(
            "idx_retrieval_chunks_embedding" in s
            and "hnsw" in s.lower()
            and "vector_cosine_ops" in s
            for s in executes)

    def test_dedup_index_rebuilds_when_old_expression(self, pg_unconnected):
        """去重索引缺失或仍是旧表达式时才 DROP+CREATE（守卫生效）。"""
        mock_cur = self._setup_pg_for_migration(pg_unconnected, True, True)
        # 第 4 个 fetchone（dedup 索引 COALESCE 检查）返回 False → 重建
        side = list(mock_cur.fetchone.side_effect)
        side[3] = [False]
        mock_cur.fetchone.side_effect = side
        pg_unconnected._run_migrations()
        executes = [str(c[0][0]) for c in mock_cur.execute.call_args_list]
        assert any("DROP INDEX IF EXISTS idx_failed_tasks_dedup" in s
                   for s in executes)
        assert any("UNIQUE INDEX idx_failed_tasks_dedup" in s
                   and "COALESCE" in s for s in executes)

    def test_migrations_idempotent(self, pg_unconnected):
        """两次调用 _run_migrations 第二次无变化。"""
        mock_cur = self._setup_pg_for_migration(pg_unconnected, True, True)
        pg_unconnected._run_migrations()
        first_count = len(mock_cur.execute.call_args_list)

        # Reset mock for second call
        mock_cur2 = MagicMock()
        mock_cur2.fetchone.side_effect = [
            [True], [True], [True], [True], ["jsonb"], [False], [True],
            [True], [True], [True], [True], [True],
            ["bigint"], [False],
        ]
        mock_cur2.fetchall.return_value = [
            ("agent_messages_role_check",
             "CHECK (role IN ('user', 'assistant', 'tool'))"),
        ]
        pg_unconnected._pool.getconn.return_value.cursor.return_value.__enter__.return_value = mock_cur2

        pg_unconnected._run_migrations()
        # 第二次调用只有 SELECT EXISTS（检查索引状态），不应该有 DDL
        # CREATE INDEX IF NOT EXISTS 本身幂等，只禁止非幂等 DDL
        # failed_tasks 去重索引在 init 时每轮 DROP+CREATE（表达式迁移，
        # 幂等重建），不计入「非幂等 DDL」判定。
        ddl_calls = [
            str(c[0][0]) for c in mock_cur2.execute.call_args_list
            if "idx_failed_tasks_dedup" not in str(c[0][0])
            and (
                ("CREATE INDEX" in str(c[0][0]) and "IF NOT EXISTS" not in str(c[0][0]))
                or "DROP INDEX" in str(c[0][0])
            )
        ]
        assert len(ddl_calls) == 0


class TestGetConn:
    def test_raises_when_not_connected(self, pg_unconnected):
        with pytest.raises(RuntimeError, match="not connected"):
            with pg_unconnected.get_conn():
                pass

    def test_commits_on_success(self, pg_unconnected):
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        pg_unconnected._pool.getconn.return_value = mock_conn

        with pg_unconnected.get_conn() as conn:
            assert conn is mock_conn
        mock_conn.commit.assert_called_once()

    def test_rollback_on_exception(self, pg_unconnected):
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        pg_unconnected._pool.getconn.return_value = mock_conn

        with pytest.raises(ValueError):
            with pg_unconnected.get_conn():
                raise ValueError("test error")
        mock_conn.rollback.assert_called_once()

    def test_putconn_in_finally(self, pg_unconnected):
        pg_unconnected._pool = MagicMock()
        mock_conn = MagicMock()
        pg_unconnected._pool.getconn.return_value = mock_conn

        try:
            with pg_unconnected.get_conn():
                raise ValueError("test")
        except ValueError:
            pass
        pg_unconnected._pool.putconn.assert_called_once_with(mock_conn)
