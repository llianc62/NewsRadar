"""Integration tests for PgMemoryStorage — 验证 PG 全文搜索的实际召回效果。

需要运行中的 PostgreSQL 实例（docker compose up -d），
测试数据库名通过 PG_TEST_DATABASE 环境变量配置，默认 newsradar_test。

运行: pytest -m integration tests/test_agent_memory_integration.py -v
"""

from __future__ import annotations

import json
import os
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from agent.memory import USER_MEMORY_ID, PgMemoryStorage
from agent.memory_extract import extract_new_memories
from config import load_config
from storage.postgres import KNOWLEDGE_EMBEDDING_DIM, PostgreSQL


@pytest.fixture(scope="module")
def integration_pg_db():
    """PostgreSQL 测试数据库实例（模块级，所有测试共享）。"""
    config = load_config("config/config.yaml")
    pg_config = deepcopy(config["postgresql"])
    pg_config["database"] = os.environ.get("PG_TEST_DATABASE", "newsradar_test")
    db = PostgreSQL(pg_config)
    db.connect()
    db.init_schema()
    yield db
    db.close()


@pytest.fixture
def storage(integration_pg_db):
    """返回一个 PgMemoryStorage 实例，每测试后清理数据。"""
    _storage = PgMemoryStorage(db=integration_pg_db, memory_id="test_agent")
    yield _storage
    # 测试后清理：删除本 agent 的所有记忆
    with integration_pg_db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM agent_memories WHERE memory_id = %s",
                ("test_agent",),
            )


@pytest.mark.integration
class TestPgMemoryStorageIntegration:
    """PgMemoryStorage 的 PG 全文搜索召回集成测试。"""

    @pytest.mark.asyncio
    async def test_search_empty_returns_empty(self, storage):
        """未存储任何记忆时，搜索应返回空列表。"""
        results = await storage.search("python", top_k=5)
        assert results == []

    @pytest.mark.asyncio
    async def test_save_and_search_english(self, storage):
        """保存英文记忆后，全文搜索应正确命中。"""
        await storage.save(
            session_id="sess-int-1",
            content="The user prefers Python programming for data analysis",
            memory_type="fact",
        )
        results = await storage.search("python programming", top_k=5)
        assert len(results) >= 1
        assert "Python" in results[0]["content"]
        assert results[0]["session_id"] == "sess-int-1"
        assert results[0]["memory_type"] == "fact"

    @pytest.mark.asyncio
    async def test_save_and_search_chinese(self, storage):
        """保存中文记忆后，全文搜索应正确命中。"""
        await storage.save(
            session_id="sess-int-2",
            content="用户喜欢人工智能和机器学习",
            memory_type="fact",
        )
        results = await storage.search("人工智能", top_k=5)
        assert len(results) >= 1
        assert "人工智能" in results[0]["content"]

    @pytest.mark.asyncio
    async def test_search_multiple_memories(self, storage):
        """同 session 的多条记忆都应被检索到。"""
        await storage.save(
            session_id="sess-rank",
            content="Python is a programming language",
            memory_type="fact",
        )
        await storage.save(
            session_id="sess-rank",
            content="The user loves Python for data science",
            memory_type="fact",
        )
        # "python" 能命中两条记录（两条都包含 python）
        results = await storage.search("python", top_k=5)
        assert len(results) >= 2

    @pytest.mark.asyncio
    async def test_search_respects_agent_name(self, storage, integration_pg_db):
        """不同 agent_name 应彼此隔离，互不可见。"""
        other = PgMemoryStorage(db=integration_pg_db, memory_id="other_agent")
        results = await other.search("python", top_k=5)
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_batch_save(self, storage):
        """批量保存多条记忆后，搜索应能命中。"""
        records = [
            {"session_id": "sess-batch", "content": "User likes coffee", "memory_type": "fact"},
            {"session_id": "sess-batch", "content": "User dislikes tea", "memory_type": "fact"},
        ]
        await storage.batch_save(records)
        results = await storage.search("coffee", top_k=5)
        assert len(results) >= 1

    @pytest.mark.asyncio
    async def test_search_with_no_match(self, storage):
        """搜索无关词汇应返回空结果。"""
        results = await storage.search("xyznonexistentterm12345", top_k=5)
        assert results == []

    @pytest.mark.asyncio
    async def test_save_then_save_again(self, storage):
        """多次存储同 session 的记忆，应都能检索到。"""
        await storage.save(
            session_id="sess-multi", content="First memory about Rust", memory_type="fact",
        )
        await storage.save(
            session_id="sess-multi", content="Second memory about Python", memory_type="fact",
        )
        results = await storage.search("Rust", top_k=5)
        assert len(results) >= 1
        results = await storage.search("Python", top_k=5)
        assert len(results) >= 1

    @pytest.mark.asyncio
    async def test_search_chinese_multi_keyword(self, storage):
        """中文多关键词搜索用 OR 语义，匹配任一关键词即返回。"""
        await storage.save(
            session_id="sess-multi-zh",
            content="用户喜欢人工智能和机器学习",
            memory_type="fact",
        )
        # "机器 学习 喜欢" 任一命中即返回
        results = await storage.search("机器 学习 喜欢", top_k=5)
        assert len(results) >= 1
        assert "人工智能" in results[0]["content"]

    @pytest.mark.asyncio
    async def test_search_english_multi_keyword(self, storage):
        """英文多关键词搜索用 OR 语义，匹配任一即返回。"""
        await storage.save(
            session_id="sess-multi-en",
            content="Python is great for data science",
            memory_type="fact",
        )
        # "python" 和 "about" 用 OR 连接，"python" 应该命中
        results = await storage.search("python about", top_k=5)
        assert len(results) >= 1


# ── 提炼游标 / 语义检索 / 端到端（session 级） ──────────────────


def _clean_agent_tables(db):
    """清空 agent 会话/消息/记忆/游标（仅测试库使用）。"""
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM agent_sessions")   # 级联 messages + cursor
            cur.execute("DELETE FROM agent_memories")


def _insert_definition(db, defn_id, name):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO agent_definitions (id, name, system_prompt)
                   VALUES (%s, %s, 'x') ON CONFLICT (id) DO NOTHING""",
                (defn_id, name),
            )


def _count_memories(db, memory_id):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM agent_memories WHERE memory_id = %s",
                (memory_id,),
            )
            return cur.fetchone()[0]


def _unit_vector(index: int, dim: int = KNOWLEDGE_EMBEDDING_DIM):
    vec = [0.0] * dim
    vec[index] = 1.0
    return vec


@pytest.mark.integration
class TestMemoryExtractionIntegration:
    @pytest.fixture(autouse=True)
    def _clean(self, integration_pg_db):
        _clean_agent_tables(integration_pg_db)
        yield

    def test_unique_constraint_dedupes_identical_facts(self, integration_pg_db):
        _insert_definition(integration_pg_db, "it-a1", "巴菲特")
        sid = integration_pg_db.create_agent_session()
        rec = {"session_id": str(sid), "memory_id": "it-a1",
               "memory_type": "fact", "content": "用户偏好价投",
               "created_at": datetime.now(timezone.utc), "embedding": None}
        integration_pg_db.commit_memory_extraction(sid, 1, [rec])
        integration_pg_db.commit_memory_extraction(sid, 2, [rec])

        assert _count_memories(integration_pg_db, "it-a1") == 1

    def test_delete_session_cascades_cursor(self, integration_pg_db):
        sid = integration_pg_db.create_agent_session()
        integration_pg_db.commit_memory_extraction(sid, 5, [])

        with integration_pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM memory_extract_cursor WHERE session_id = %s",
                    (sid,))
                assert cur.fetchone()[0] == 1

        integration_pg_db.delete_agent_session(sid)

        with integration_pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM memory_extract_cursor WHERE session_id = %s",
                    (sid,))
                assert cur.fetchone()[0] == 0

    def test_semantic_search_orders_by_cosine_and_skips_null(self, integration_pg_db):
        _insert_definition(integration_pg_db, "it-mem", "角色")
        sid = integration_pg_db.create_agent_session()
        now = datetime.now(timezone.utc)
        records = [
            {"session_id": str(sid), "memory_id": "it-mem", "memory_type": "fact",
             "content": "最相关", "created_at": now,
             "embedding": _unit_vector(0)},
            {"session_id": str(sid), "memory_id": "it-mem", "memory_type": "fact",
             "content": "次相关", "created_at": now,
             "embedding": [0.7071] + [0.0] * (KNOWLEDGE_EMBEDDING_DIM - 2) + [0.7071]},
            {"session_id": str(sid), "memory_id": "it-mem", "memory_type": "fact",
             "content": "无关", "created_at": now,
             "embedding": _unit_vector(KNOWLEDGE_EMBEDDING_DIM - 1)},
            {"session_id": str(sid), "memory_id": "it-mem", "memory_type": "fact",
             "content": "无向量", "created_at": now, "embedding": None},
        ]
        integration_pg_db.commit_memory_extraction(sid, 4, records)

        rows = integration_pg_db.search_memories_semantic(
            _unit_vector(0), ["it-mem"], top_k=10)

        contents = [r["content"] for r in rows]
        assert contents[:2] == ["最相关", "次相关"]
        assert "无向量" not in contents

    @pytest.mark.asyncio
    async def test_end_to_end_two_rounds(self, integration_pg_db):
        """混 agent 会话：一次提炼产两层 fact，第二轮零 LLM 调用。"""
        _insert_definition(integration_pg_db, "it-a1", "巴菲特")
        sid = integration_pg_db.create_agent_session()
        integration_pg_db.save_agent_message(sid, "user", "我长期做价投", agent_id="0")
        integration_pg_db.save_agent_message(sid, "assistant", "好的", agent_id="0")
        integration_pg_db.save_agent_message(sid, "user", "帮我盯白酒", agent_id="it-a1")
        integration_pg_db.save_agent_message(sid, "assistant", "记下了", agent_id="it-a1")

        prompts = []

        async def llm_chat(messages):
            prompts.append(messages[1]["content"])
            return json.dumps({"memories": [
                {"scope": "user", "content": "用户长期做价值投资"},
                {"scope": "巴菲特", "content": "用户请巴菲特盯白酒"},
            ]})

        n1 = await extract_new_memories(integration_pg_db, {}, llm_chat=llm_chat)

        assert n1 == 2
        assert _count_memories(integration_pg_db, USER_MEMORY_ID) == 1
        assert _count_memories(integration_pg_db, "it-a1") == 1
        assert "[助手]: 好的" in prompts[0]
        assert "[巴菲特]: 记下了" in prompts[0]

        async def llm_should_not_run(messages):
            raise AssertionError("no new messages → extractor must not call LLM")

        n2 = await extract_new_memories(
            integration_pg_db, {}, llm_chat=llm_should_not_run)
        assert n2 == 0


@pytest.mark.integration
def test_init_schema_is_idempotent(integration_pg_db):
    """二次 init_schema 不抛且新增表/列存在。"""
    integration_pg_db.init_schema()
    integration_pg_db.init_schema()

    with integration_pg_db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT EXISTS (
                       SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'agent_memories'
                         AND column_name = 'embedding')""")
            assert cur.fetchone()[0] is True
            cur.execute(
                """SELECT EXISTS (
                       SELECT 1 FROM information_schema.tables
                       WHERE table_name = 'memory_extract_cursor')""")
            assert cur.fetchone()[0] is True
