# coding=utf-8
"""新闻提炼派生层集成测试 — 真实 PostgreSQL（docker compose up -d）。

覆盖：DDL 幂等、upsert/检索全链路、content_hash 失效、水合摘要副表
优先、backfill 反连接、以及 Crawler._distill_article 写入链（mock LLM）。

运行: pytest -m integration tests/test_news_distill_integration.py -v
"""

from __future__ import annotations

import hashlib
import os
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from config import load_config
from storage.postgres import KNOWLEDGE_EMBEDDING_DIM, PostgreSQL, _vec_to_str

URL_PREFIX = "https://distill-int-test.example.com/"


@pytest.fixture(scope="module")
def pg_db():
    config = load_config("config/config.yaml")
    pg_config = deepcopy(config["postgresql"])
    pg_config["database"] = os.environ.get("PG_TEST_DATABASE", "newsradar_test")
    db = PostgreSQL(pg_config)
    db.connect()
    db.init_schema()
    yield db
    db.close()


def _cleanup(db, *urls):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM failed_tasks "
                        "WHERE context->>'url' LIKE %s", (URL_PREFIX + "%",))
            cur.execute("DELETE FROM distill_claims WHERE url LIKE %s",
                        (URL_PREFIX + "%",))
            cur.execute("DELETE FROM news_distilled WHERE url LIKE %s",
                        (URL_PREFIX + "%",))
            cur.execute("DELETE FROM news_embeddings WHERE url LIKE %s",
                        (URL_PREFIX + "%",))
            cur.execute("DELETE FROM news_articles WHERE url LIKE %s",
                        (URL_PREFIX + "%",))


@pytest.fixture(autouse=True)
def clean_rows(pg_db):
    _cleanup(pg_db)
    yield pg_db
    _cleanup(pg_db)


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _insert_article(db, url, title="测试标题", content="正文内容", summary="站点摘要"):
    """直接 INSERT 一篇文章（绕过 save_news_data 的模板路由）。"""
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO news_articles
                       (title, source_id, source_name, source_type, url,
                        published_at, crawled_at, summary, content, tags,
                        crawled_from, heat_score, sentiment_score)
                   VALUES (%s, 'int-test', '集成测试', 'rss', %s, %s, %s,
                           %s, %s, %s, 'local', 50, 50)""",
                (title, url, _now_iso(), _now_iso(), summary, content, []),
            )


def _insert_distilled(db, url, content, summary="LLM 摘要",
                      event_type="market", significance=80,
                      entities=None, key_facts=None):
    db.upsert_distilled([{
        "url": url,
        "content_hash": hashlib.sha256(content[:4000].encode()).hexdigest(),
        "summary": summary,
        "event_type": event_type,
        "entities": entities or [{"name": "阿里巴巴", "type": "company"}],
        "key_facts": key_facts or ["沪指涨2.1%"],
        "significance": significance,
        "model": "int-test-model",
    }])


@pytest.mark.integration
class TestDistillSchema:
    def test_init_schema_is_idempotent(self, pg_db):
        """重复 init_schema（含新 DDL）不抛错——幂等。"""
        pg_db.init_schema()
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_name IN ('news_distilled', 'news_embeddings')")
                assert cur.rowcount == 2

    def test_embeddings_dim_matches_env(self, pg_db):
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT character_maximum_length FROM information_schema.columns
                       WHERE table_name='news_embeddings' AND column_name='embedding'""")
                # pgvector 通过 typmod 记维度，information_schema 拿不到；
                # 用插入+查询行为验证：正确维度向量可写入可检索
                vec = [0.1] * KNOWLEDGE_EMBEDDING_DIM
                cur.execute(
                    "INSERT INTO news_embeddings (url, embedding) VALUES (%s, %s::vector)"
                    " ON CONFLICT (url) DO UPDATE SET embedding = EXCLUDED.embedding",
                    (URL_PREFIX + "dim-check", _vec_to_str(vec)))


@pytest.mark.integration
class TestDistillRoundTrip:
    def test_upsert_distilled_and_get_news_content(self, pg_db):
        url = URL_PREFIX + "rt-1"
        _insert_article(pg_db, url, content="央行降准释放万亿流动性")
        _insert_distilled(pg_db, url, "央行降准释放万亿流动性")

        row = pg_db.get_news_content(url)
        assert row["title"] == "测试标题"
        assert row["content"] == "央行降准释放万亿流动性"

        # 二次 upsert 覆盖（重提炼就地更新）
        _insert_distilled(pg_db, url, "央行降准释放万亿流动性",
                          summary="LLM 摘要 v2")
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT summary FROM news_distilled WHERE url = %s",
                            (url,))
                assert cur.fetchone()[0] == "LLM 摘要 v2"

    def test_get_news_content_missing_or_empty(self, pg_db):
        assert pg_db.get_news_content(URL_PREFIX + "nope") is None
        url = URL_PREFIX + "rt-empty"
        _insert_article(pg_db, url, content="")
        assert pg_db.get_news_content(url) is None


@pytest.mark.integration
class TestSemanticSearch:
    def test_keyword_only_channel_finds_and_hydrates(self, pg_db):
        url = URL_PREFIX + "sem-1"
        _insert_article(pg_db, url, title="放量上攻 沪指大涨",
                        content="沪指放量上攻")
        _insert_distilled(pg_db, url, "沪指放量上攻")

        result = pg_db.search_news("沪指", query_embedding=None, days=30)
        assert result["mode"] == "keyword-only"
        assert any(i["url"] == url for i in result["items"])
        item = next(i for i in result["items"] if i["url"] == url)
        # 水合：副表 summary 优先
        assert item["summary"] == "LLM 摘要"
        assert item["event_type"] == "market"

    def test_days_zero_searches_full_history(self, pg_db):
        """days=0 → 不限时间：40 天前的老文章可搜；days=7 窗口内不可见。"""
        url_old = URL_PREFIX + "sem-old"
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO news_articles
                           (title, source_id, source_name, source_type, url,
                            published_at, crawled_at, summary, content, tags,
                            crawled_from, heat_score, sentiment_score)
                       VALUES (%s, 'int-test', '集成测试', 'rss', %s,
                               NOW() - interval '40 days',
                               NOW() - interval '40 days', %s, %s, %s,
                               'local', 50, 50)""",
                    ("四十年一遇的老新闻", url_old, "老摘要", "老正文关键词", []))
        # 默认 days=0：全量命中
        result = pg_db.search_news("老正文关键词", query_embedding=None)
        assert any(i["url"] == url_old for i in result["items"])
        # days=7：窗口外不可见
        result = pg_db.search_news("老正文关键词", query_embedding=None, days=7)
        assert all(i["url"] != url_old for i in result["items"])

    def test_stale_content_hash_returns_row_with_empty_distilled(self, pg_db):
        """refetch 后哈希失配 → 该行仍返回，提炼字段置空（§4.5 修订）。

        词面命中绝不静默丢：聚合工具才排除失配行，search_news
        用 LEFT JOIN 保留主表字段。
        """
        url = URL_PREFIX + "sem-stale"
        _insert_article(pg_db, url, title="旧文", content="旧正文",
                        summary="旧站点摘要")
        # 提炼行基于另一个 content → 失配
        _insert_distilled(pg_db, url, "完全不同的新正文")

        result = pg_db.search_news("旧正文", query_embedding=None, days=30)
        item = next(i for i in result["items"] if i["url"] == url)
        assert item["event_type"] is None
        assert item["significance"] is None
        assert item["summary"] == "旧站点摘要"  # 回退主表

    def test_keyword_hit_without_distilled_row_is_returned(self, pg_db):
        """回归：关键词命中但无提炼行 → 不被 INNER JOIN 静默过滤。

        jieba 模式全库、agent 模式 backfill 未补齐期间，该工具
        必须仍返回结果（主表字段照常、提炼字段为空）。
        """
        url = URL_PREFIX + "sem-undistilled"
        _insert_article(pg_db, url, title="沪指放量上攻",
                        content="沪指放量上攻", summary="站点原文摘要")
        # 不插入任何 distilled 行

        result = pg_db.search_news("沪指", query_embedding=None, days=30)
        item = next(i for i in result["items"] if i["url"] == url)
        assert item["title"] == "沪指放量上攻"
        assert item["summary"] == "站点原文摘要"
        assert item["event_type"] is None
        assert item["entities"] is None
        assert item["key_facts"] is None
        assert item["significance"] is None

    def test_event_type_filter_still_requires_distilled(self, pg_db):
        """event_type 过滤要求有提炼行——无提炼行的命中不返回。"""
        url = URL_PREFIX + "sem-undistilled-2"
        _insert_article(pg_db, url, title="市场文", content="市场内容")
        # 无 distilled 行
        result = pg_db.search_news(
            "市场内容", query_embedding=None, days=30, event_type="market")
        assert all(i["url"] != url for i in result["items"])

    def test_event_type_filter(self, pg_db):
        url_market = URL_PREFIX + "sem-market"
        url_policy = URL_PREFIX + "sem-policy"
        _insert_article(pg_db, url_market, title="市场", content="市场内容")
        _insert_distilled(pg_db, url_market, "市场内容", event_type="market")
        _insert_article(pg_db, url_policy, title="政策", content="政策内容")
        _insert_distilled(pg_db, url_policy, "政策内容", event_type="policy")

        result = pg_db.search_news(
            "内容", query_embedding=None, days=30, event_type="policy")
        urls = [i["url"] for i in result["items"]]
        assert url_policy in urls
        assert url_market not in urls

    def test_vector_channel_orders_by_cosine(self, pg_db):
        url_near = URL_PREFIX + "vec-near"
        url_far = URL_PREFIX + "vec-far"
        _insert_article(pg_db, url_near, title="近", content="近文")
        _insert_article(pg_db, url_far, title="远", content="远文")
        base = [0.0] * KNOWLEDGE_EMBEDDING_DIM
        near = list(base)
        near[0] = 1.0
        far = list(base)
        far[1] = 1.0
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                for u, v in ((url_near, near), (url_far, far)):
                    cur.execute(
                        "INSERT INTO news_embeddings (url, embedding)"
                        " VALUES (%s, %s::vector)", (u, _vec_to_str(v)))
        _insert_distilled(pg_db, url_near, "近文")
        _insert_distilled(pg_db, url_far, "远文")

        result = pg_db.search_news(
            "向量", query_embedding=near, days=30)
        assert result["mode"] == "vector+keyword"
        urls = [i["url"] for i in result["items"]]
        if url_near in urls and url_far in urls:
            # 双通道都命中时，RRF 保证更近的排前
            assert urls.index(url_near) < urls.index(url_far)


@pytest.mark.integration
class TestEntityAndMarket:
    def test_get_entity_news_timeline_and_normalization(self, pg_db):
        for i in (1, 2):
            url = f"{URL_PREFIX}ent-{i}"
            _insert_article(pg_db, url, title=f"阿里新闻{i}",
                            content="阿里巴巴发布新品")
            _insert_distilled(pg_db, url, "阿里巴巴发布新品",
                              entities=[{"name": "阿里巴巴", "type": "company"}])

        rows = pg_db.get_entity_news("阿里巴巴", days=30, limit=10)["items"]
        assert len(rows) >= 2
        # 时间线旧→新
        pub = [str(r["published_at"]) for r in rows]
        assert pub == sorted(pub)
        assert rows[0]["summary"] == "LLM 摘要"  # 副表优先

    def test_get_market_summary_aggregates(self, pg_db):
        url = URL_PREFIX + "mkt-1"
        _insert_article(pg_db, url, title="央行降准", content="降准")
        _insert_distilled(pg_db, url, "降准", event_type="policy",
                          significance=95, key_facts=["降准0.5个百分点"])

        result = pg_db.get_market_summary(days=30)
        policy = next(
            (s for s in result["stats"] if s["event_type"] == "policy"), None)
        assert policy is not None and policy["count"] >= 1
        assert result["must_read"][0]["title"] == "央行降准"
        assert "降准0.5个百分点" in result["must_read"][0]["key_facts"]

    def test_get_market_summary_topic_filter(self, pg_db):
        url_hit = URL_PREFIX + "mkt-chip"
        url_miss = URL_PREFIX + "mkt-other"
        _insert_article(pg_db, url_hit, title="芯片出口管制升级",
                        content="芯片")
        _insert_distilled(pg_db, url_hit, "芯片", event_type="policy")
        _insert_article(pg_db, url_miss, title="天气", content="天气")
        _insert_distilled(pg_db, url_miss, "天气", event_type="other")

        result = pg_db.get_market_summary(topic="芯片", days=30)
        titles = [m["title"] for m in result["must_read"]]
        assert "芯片出口管制升级" in titles
        assert "天气" not in titles


@pytest.mark.integration
class TestBackfillAntiJoin:
    def test_missing_distilled_candidates(self, pg_db):
        url_orphan = URL_PREFIX + "bf-orphan"
        url_done = URL_PREFIX + "bf-done"
        url_pending = URL_PREFIX + "bf-pending"
        _insert_article(pg_db, url_orphan, content="孤儿正文")
        _insert_article(pg_db, url_done, content="已提炼正文")
        _insert_distilled(pg_db, url_done, "已提炼正文")
        _insert_article(pg_db, url_pending, content="排队中正文")
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO failed_tasks (task_type, context, max_retry)"
                    " VALUES ('distill', %s::jsonb, 3)",
                    (f'{{"url": "{url_pending}", "error": "x"}}',))

        rows = pg_db.get_missing_distilled_articles(days=30, limit=100)
        urls = {r["url"] for r in rows}
        assert url_orphan in urls          # 无提炼行 → 待补
        assert url_done not in urls        # 新鲜行 → 跳过
        assert url_pending not in urls      # pending 任务 → 跳过

    def test_stale_hash_is_candidate(self, pg_db):
        """refetch 后失配的行也要能被 backfill 捞出重提炼。"""
        url = URL_PREFIX + "bf-stale"
        _insert_article(pg_db, url, content="新正文")
        _insert_distilled(pg_db, url, "旧正文")  # hash 失配
        rows = pg_db.get_missing_distilled_articles(days=30, limit=100)
        assert url in {r["url"] for r in rows}


@pytest.mark.integration
@pytest.mark.integration
class TestSentimentConflictOverwrite:
    """复评③：UPSERT 冲突分支必须更新 sentiment_score——否则 refetch /
    jieba→agent 切换后主表永久停在首次插入值，get_market_summary 的
    avg_sentiment 聚合随之失真。"""

    def test_rss_upsert_conflict_updates_sentiment(self, pg_db):
        from news.models import NewsData, NewsItem

        def _data(sent):
            return NewsData(date="2026-12-01", items={"int-test": [NewsItem(
                title="冲突覆盖", source_id="int-test", source_name="集成测试",
                source_type="rss", tier=4, priority=0,
                url=URL_PREFIX + "ups-sent", mobile_url="", rank=0,
                guid="ups-sent-guid", published_at=_now_iso(),
                summary="s", content="c", author="", category="",
                tags=[], ranks=[], heat_score=50, sentiment_score=sent,
            )]})

        pg_db.save_news_data(_data(40))
        pg_db.save_news_data(_data(85))
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT sentiment_score FROM news_articles"
                    " WHERE guid = %s", ("ups-sent-guid",))
                assert cur.fetchone()[0] == 85


class TestCrawlerDistillChain:
    """Crawler._distill_article 全链（真 PG + mock LLM analyzer）。"""

    def test_distill_article_writes_both_tables(self, pg_db, monkeypatch):
        from news.crawler import Crawler

        url = URL_PREFIX + "chain-1"
        _insert_article(pg_db, url, title="链路标题",
                        content="链路正文内容", summary="站点摘要")

        config = {
            "crawler": {"newsnow": {"sources": []}, "rss": {"sources": []}},
            "storage": {}, "app": {"timezone": "UTC"}, "knowledge": {},
        }

        distilled = {
            "summary": "LLM 摘要", "event_type": "market",
            "entities": [{"name": "阿里", "type": "company"}],
            "key_facts": ["事实"], "keywords": ["关键词"],
            "sentiment": 70, "significance": 65, "model": "mock",
        }

        class FakeAgentAnalyzer:
            def distill_batch(self, items):
                return [dict(distilled)]

        crawler = Crawler(config, pg_db=pg_db)
        analyzer = FakeAgentAnalyzer()
        row = {
            "url": url, "title": "链路标题", "source_name": "集成测试",
            "published_at": None, "content": "链路正文内容",
        }
        result = crawler._distill_article(pg_db, row, analyzer)
        assert result == distilled
        # 提炼层不落库；单篇事务入口写入 distilled + COALESCE 覆盖主表
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM news_distilled WHERE url = %s",
                            (url,))
                assert cur.fetchone()[0] == 0
        assert pg_db.apply_distill_result(
            url, hashlib.sha256("链路正文内容".encode()).hexdigest(),
            result) is True

        # news_distilled 已写入且 hash 匹配 → 反连接不再捞到
        rows = pg_db.get_missing_distilled_articles(days=30, limit=100)
        assert url not in {r["url"] for r in rows}
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT summary FROM news_articles WHERE url = %s",
                            (url,))
                assert cur.fetchone()[0] == "LLM 摘要"
        # 无 embedding 配置 → news_embeddings 跳过（不炸）
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM news_embeddings WHERE url = %s",
                            (url,))
                assert cur.fetchone()[0] == 0

    def test_distill_failure_counts_and_releases_claim(self, pg_db):
        from news.crawler import Crawler

        url = URL_PREFIX + "chain-2"
        _insert_article(pg_db, url, content="重试正文")

        config = {
            "crawler": {"newsnow": {"sources": []}, "rss": {"sources": []},
                        "retry_batch_size": 10},
            "storage": {}, "app": {"timezone": "UTC"}, "knowledge": {},
        }

        class FailingAnalyzer:
            def distill_batch(self, items):
                return [None]

        crawler = Crawler(config, pg_db=pg_db)
        result = crawler.backfill_distilled(pg_db, FailingAnalyzer(), days=30)
        assert result["total"] >= 1
        assert result["failed"] >= 1
        # 提炼前不再预写 failed_tasks（由 analyzer 语义失败时记录），claim 已释放
        with pg_db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM distill_claims WHERE url = %s",
                            (url,))
                assert cur.fetchone()[0] == 0


@pytest.mark.integration
class TestHotNewsSearchCoversDistilled:
    """hot-news 搜索命中文本覆盖新鲜提炼行 summary/key_facts（spec:
    docs/specs/2026-12-02-hot-news-search-distilled.md）。搜索词带唯一尾标
    X7q 防库内其他数据串扰。
    """

    def test_cjk_word_only_in_distilled_summary(self, pg_db):
        url = URL_PREFIX + "search-cjk-summary"
        _insert_article(pg_db, url)  # 默认 title/summary/content 均不含该词
        _insert_distilled(pg_db, url, "正文内容",
                          summary="某团队实现量子纠错突破X7q")

        word = "量子纠错突破X7q"
        rows = pg_db.get_recent_news(search=word)
        assert any(r["url"] == url for r in rows)
        assert pg_db.get_news_count(search=word) == 1

    def test_cjk_word_only_in_key_facts(self, pg_db):
        url = URL_PREFIX + "search-cjk-facts"
        _insert_article(pg_db, url)
        _insert_distilled(pg_db, url, "正文内容",
                          key_facts=["深海锂矿储量X7q创新高"])

        rows = pg_db.get_recent_news(search="深海锂矿储量X7q创新高")
        assert any(r["url"] == url for r in rows)

    def test_stale_hash_distilled_not_matched(self, pg_db):
        """refetch 后 hash 失配的提炼行不给假命中。"""
        url = URL_PREFIX + "search-stale"
        _insert_article(pg_db, url)
        _insert_distilled(pg_db, url, "完全不同的正文",  # hash 失配
                          summary="哈希失配X7q被发现")

        assert pg_db.get_news_count(search="哈希失配X7q") == 0

    def test_ascii_word_only_in_distilled_summary(self, pg_db):
        url = URL_PREFIX + "search-ascii"
        _insert_article(pg_db, url)  # 主表三字段纯中文
        _insert_distilled(pg_db, url, "正文内容",
                          summary="supply chain disruption reported")

        rows = pg_db.get_recent_news(search="disruption")
        assert any(r["url"] == url for r in rows)  # tsvector 分支

    def test_no_distilled_row_main_title_still_matches(self, pg_db):
        """回归：无提炼行、词只在主表标题 → 照常命中（LEFT JOIN 不破坏主路径）。"""
        url = URL_PREFIX + "search-main-only"
        _insert_article(pg_db, url, title="独家财报解读X7q")
        # 不插提炼行

        rows = pg_db.get_recent_news(search="独家财报解读X7q")
        assert any(r["url"] == url for r in rows)
