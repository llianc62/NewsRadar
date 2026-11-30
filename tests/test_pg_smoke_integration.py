"""写入路径真库冒烟（integration）— UPSERT / pgvector / 坏行。

需要运行中的 PostgreSQL（docker compose up -d）；测试库名通过
PG_TEST_DATABASE 配置，默认 newsradar_test。

运行: pytest tests/test_pg_smoke_integration.py -m integration -v
"""

from __future__ import annotations

import os
import uuid
from copy import deepcopy

import pytest

from config import load_config
from news.models import NewsData, NewsItem
from storage.postgres import KNOWLEDGE_EMBEDDING_DIM, PostgreSQL

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def pg_db():
    """真实 PostgreSQL 测试库（模块级共享，schema 幂等初始化）。"""
    config = load_config("config/config.yaml")
    pg_config = deepcopy(config["postgresql"])
    pg_config["database"] = os.environ.get("PG_TEST_DATABASE", "newsradar_test")
    db = PostgreSQL(pg_config)
    db.connect()
    db.init_schema()
    yield db
    db.close()


def _cleanup_articles(db, category: str) -> None:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM news_articles WHERE category = %s", (category,))


def _item(source_id: str, source_type: str, url: str, guid: str,
          category: str, heat: int, sentiment: int) -> NewsItem:
    return NewsItem(
        title=f"PG smoke {source_type}",
        source_id=source_id,
        source_name="Smoke Source",
        source_type=source_type,
        tier=2,
        priority=5,
        url=url,
        mobile_url="",
        rank=1,
        guid=guid,
        summary="smoke summary",
        content="smoke content",
        author="smoke",
        category=category,
        tags=["smoke"],
        ranks=[[1, 10]],
        heat_score=heat,
        sentiment_score=sentiment,
        published_at="2026-11-30 10:00:00",
        crawled_at="2026-11-30 10:05:00",
    )


class TestSaveNewsDataSmoke:
    def test_batch_upsert_and_idempotent_rerun(self, pg_db):
        category = f"smoke-{uuid.uuid4()}"
        hot = _item(
            "smoke_hotlist", "hotlist",
            "https://example.com/smoke/hotlist", "",
            category, 88, 70,
        )
        rss = _item(
            "smoke_rss", "rss",
            "https://example.com/smoke/rss", "smoke-guid-1",
            category, 42, 50,
        )
        data = NewsData(
            date="2026-11-30",
            items={"smoke_hotlist": [hot], "smoke_rss": [rss]},
        )
        tiers = {
            "smoke_hotlist": {"tier": 2, "priority": 5},
            "smoke_rss": {"tier": 3, "priority": 2},
        }
        try:
            res = pg_db.save_news_data(data, source_tiers=tiers)
            assert res["processed"] == 2
            assert res["skipped"] == 0

            first_count = pg_db.get_news_count(category=category)
            assert first_count == 2

            # 同数据再次写入：行数不变（hotlist DO NOTHING / rss UPSERT）
            pg_db.save_news_data(data, source_tiers=tiers)
            assert pg_db.get_news_count(category=category) == first_count
        finally:
            _cleanup_articles(pg_db, category)


class TestKnowledgeVectorSmoke:
    def test_ingest_and_search_vector(self, pg_db):
        namespace = f"smoke/{uuid.uuid4()}"
        vec = [0.1] * KNOWLEDGE_EMBEDDING_DIM
        chunk = {
            "source": "smoke.md",
            "namespace": namespace,
            "content": "smoke knowledge content",
            "embedding": vec,
            "metadata": {"kind": "smoke"},
        }
        try:
            assert pg_db.ingest_knowledge([chunk]) == 1
            results = pg_db.search_knowledge(
                vec, namespace, top_k=1,
            )
            assert len(results) >= 1
            assert results[0]["content"] == "smoke knowledge content"
        finally:
            with pg_db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM knowledge_chunks WHERE namespace = %s",
                        (namespace,),
                    )


class TestBadRowSmoke:
    def test_check_violation_is_skipped_not_fatal(self, pg_db):
        category = f"smoke-{uuid.uuid4()}"
        bad = _item(
            "smoke_bad", "hotlist",
            "https://example.com/smoke/bad", "",
            category, 999, 50,   # heat_score CHECK BETWEEN 0 AND 100
        )
        data = NewsData(date="2026-11-30", items={"smoke_bad": [bad]})
        try:
            res = pg_db.save_news_data(data)
            assert res == {"processed": 0, "skipped": 1}
            assert pg_db.get_news_count(category=category) == 0
        finally:
            _cleanup_articles(pg_db, category)
