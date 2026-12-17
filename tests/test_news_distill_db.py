# coding=utf-8
"""单元测试 - storage/postgres.py 新闻提炼派生层（mock cursor，无真实 PG）。

仿 test_postgres_knowledge.py 模式：断言生成的 SQL 而非返回值。
"""

from __future__ import annotations

from unittest.mock import patch

import psycopg2.extras
import pytest

from storage.postgres import _vec_to_str
from tests.conftest_db import capture_sql


# ── UPSERT 冲突分支的 sentiment_score 覆盖 ─────────────────────────


class TestUpsertSentimentOverwrite:
    def test_conflict_branch_updates_sentiment_score(self):
        """refetch / jieba→agent 切换后主表 sentiment 必须随新值覆盖。

        get_market_summary 的 avg_sentiment 聚合读的就是这列——
        冲突分支不更新的话它永久停在首次插入值。
        """
        import storage.postgres as pg_mod
        assert "sentiment_score = EXCLUDED.sentiment_score" \
            in pg_mod._UPDATE_SET
        assert "sentiment_score = EXCLUDED.sentiment_score" \
            in pg_mod._UPDATE_SET_OVERWRITE


# ── upsert_distilled ──────────────────────────────────────────────


class TestUpsertDistilled:
    def test_empty_rows_returns_zero_without_db(self, db, mock_cursor):
        assert db.upsert_distilled([]) == 0
        mock_cursor.execute.assert_not_called()

    def test_uses_execute_values_upsert_on_url(self, db):
        rows = [{
            "url": "https://a.cn/1",
            "content_hash": "abc123",
            "summary": "LLM 重写摘要",
            "event_type": "market",
            "entities": [{"name": "阿里巴巴", "type": "company"}],
            "key_facts": ["沪指涨2.1%"],
            "significance": 80,
            "model": "deepseek-v4-flash",
        }]
        with patch("psycopg2.extras.execute_values") as mock_ev:
            n = db.upsert_distilled(rows)
        assert n == 1
        sql = mock_ev.call_args[0][1]
        assert "INSERT INTO news_distilled" in sql
        assert "ON CONFLICT (url) DO UPDATE" in sql
        assert "content_hash = EXCLUDED.content_hash" in sql
        # 行结构 8 列，entities/key_facts 为 Json 包装
        row = mock_ev.call_args[0][2][0]
        assert row[0] == "https://a.cn/1"
        assert row[1] == "abc123"
        assert row[2] == "LLM 重写摘要"
        assert row[3] == "market"
        assert isinstance(row[4], psycopg2.extras.Json)
        assert isinstance(row[5], psycopg2.extras.Json)
        assert row[6] == 80
        assert row[7] == "deepseek-v4-flash"

    def test_null_fields_pass_through(self, db):
        """字段级坏值置 NULL 的行照存——不抛错。"""
        rows = [{
            "url": "u", "content_hash": "h",
            "summary": None, "event_type": None,
            "entities": [], "key_facts": [],
            "significance": None, "model": None,
        }]
        with patch("psycopg2.extras.execute_values") as mock_ev:
            assert db.upsert_distilled(rows) == 1
        assert mock_ev.call_args[0][2][0][2] is None


# ── upsert_news_embeddings ─────────────────────────────────────────


class TestUpsertNewsEmbeddings:
    def test_empty_rows_returns_zero(self, db, mock_cursor):
        assert db.upsert_news_embeddings([]) == 0
        mock_cursor.execute.assert_not_called()

    def test_uses_execute_values_with_vector_cast(self, db):
        with patch("psycopg2.extras.execute_values") as mock_ev:
            n = db.upsert_news_embeddings([("https://a.cn/1", [0.1, 0.2])])
        assert n == 1
        sql = mock_ev.call_args[0][1]
        assert "INSERT INTO news_embeddings" in sql
        assert "ON CONFLICT (url) DO UPDATE" in sql
        assert "::vector" in mock_ev.call_args.kwargs["template"]
        url, vec = mock_ev.call_args[0][2][0]
        assert url == "https://a.cn/1"
        assert vec == _vec_to_str([0.1, 0.2])


# ── get_news_content ──────────────────────────────────────────────


class TestGetNewsContent:
    def test_selects_by_url_with_content_guard(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = {
            "url": "u", "title": "t", "source_name": "s",
            "published_at": None, "content": "c",
        }
        row = db.get_news_content("u")
        sql, params = capture_sql(mock_cursor)
        assert "FROM news_articles" in sql
        assert "content IS NOT NULL" in sql
        assert params == ("u",)
        assert row["title"] == "t"

    def test_missing_row_returns_none(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = None
        assert db.get_news_content("nope") is None


# ── get_missing_distilled_articles ─────────────────────────────────


class TestGetMissingDistilledArticles:
    def test_days_window_anti_join(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = [
            ("u1", "s1", "rss", "源", "标题", None, "正文"),
        ]
        rows = db.get_missing_distilled_articles(days=7, limit=200)
        sql, params = capture_sql(mock_cursor)
        # 反连接两张派生表 + failed_tasks 排除
        assert "NOT EXISTS" in sql
        assert "news_distilled" in sql
        assert "content_hash" in sql
        assert "task_type = 'distill'" in sql
        assert "make_interval(days => %s)" in sql
        assert params == (7, 200)
        assert rows[0]["url"] == "u1"
        assert rows[0]["content"] == "正文"

    def test_date_range_params(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.get_missing_distilled_articles(
            date_from="2026-11-01", date_to="2026-11-30")
        _, params = capture_sql(mock_cursor)
        assert ("2026-11-01", "2026-11-30") == params

    def test_no_limit_omits_limit_clause(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.get_missing_distilled_articles(date_from="2026-11-01")
        sql, _ = capture_sql(mock_cursor)
        assert "LIMIT" not in sql

    def test_skip_sources_excluded_by_source_name(self, db, mock_cursor):
        """堵口: 黑名单源文章无提炼行,backfill 不得每小时捡回烧 LLM。"""
        mock_cursor.fetchall.return_value = []
        db.get_missing_distilled_articles(
            days=7, limit=200, skip_sources=["中国新闻网", "稀土掘金"])
        sql, params = capture_sql(mock_cursor)
        assert "a.source_name != ALL(%s)" in sql
        assert params == (7, ["中国新闻网", "稀土掘金"], 200)

    def test_skip_sources_none_keeps_behavior_unchanged(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.get_missing_distilled_articles(days=7, limit=200)
        sql, params = capture_sql(mock_cursor)
        assert "source_name !=" not in sql
        assert params == (7, 200)

    def test_skip_sources_empty_list_adds_no_condition(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.get_missing_distilled_articles(days=7, skip_sources=[])
        sql, params = capture_sql(mock_cursor)
        assert "source_name !=" not in sql
        assert params == (7,)


# ── search_news（向量+词面双通道，合并后的唯一搜索方法）───────────


class TestSearchNews:
    def test_no_embedding_and_no_hits_returns_keyword_only_empty(
            self, db, mock_cursor):
        mock_cursor.fetchall.side_effect = [[], []]
        result = db.search_news("大涨", query_embedding=None, days=7)
        assert result == {"mode": "keyword-only", "total": 0,
                          "next_offset": None, "items": []}
        sql, params = capture_sql(mock_cursor)
        assert "ILIKE" in sql  # CJK 走 OR-ILIKE 词面通道
        assert "%大涨%" in params

    def test_days_zero_omits_time_window(self, db, mock_cursor):
        """days=0（默认）→ 全量历史，不加任何时间条件。"""
        mock_cursor.fetchall.side_effect = [[], []]
        db.search_news("大涨", query_embedding=None, days=0)
        for call in mock_cursor.execute.call_args_list:
            sql, params = call[0][0], call[0][1]
            assert "make_interval" not in sql
            assert 7 not in params

    def test_days_positive_applies_window_to_both_channels(
            self, db, mock_cursor):
        mock_cursor.fetchall.side_effect = [[], []]
        db.search_news("market rally", query_embedding=[0.1], days=1)
        vec_sql, vec_params = mock_cursor.execute.call_args_list[0][0]
        kw_sql, kw_params = mock_cursor.execute.call_args_list[1][0]
        assert vec_sql.count("make_interval(days => %s)") == 1
        assert kw_sql.count("make_interval(days => %s)") == 1
        assert vec_params[0] == 1
        assert kw_params[-1] == 1

    def test_vector_channel_query_uses_cosine_order(self, db, mock_cursor):
        mock_cursor.fetchall.side_effect = [
            [("u1",)], [], [],
        ]
        db.search_news(
            "market rally", query_embedding=[0.1, 0.2], days=3)
        # 第一条 execute 即向量通道查询
        call = mock_cursor.execute.call_args_list[0]
        first_sql, first_params = call[0][0], call[0][1]
        assert "news_embeddings" in first_sql
        assert "<=>" in first_sql
        assert first_sql.count("make_interval(days => %s)") == 1
        assert first_params[0] == 3
        assert first_params[1] == _vec_to_str([0.1, 0.2])

    def test_rrf_dual_channel_boost_and_order(self, db, mock_cursor):
        """双通道命中的 url 排在单通道命中之前。"""
        # 向量: [u_both, u_vec]; 词面: [u_both, u_kw]
        mock_cursor.fetchall.side_effect = [
            [("u_both",), ("u_vec",)],
            [("u_both",), ("u_kw",)],
            [],  # 水合返回空 → items 为空，只验证融合排序对查询的影响
        ]
        result = db.search_news("x", query_embedding=[0.1], limit=10)
        # 水合查询携带融合后的候选顺序
        sql, params = capture_sql(mock_cursor)
        assert "ANY(%s)" in sql
        # LEFT JOIN：无提炼行的命中不被 INNER JOIN 静默过滤
        assert "LEFT JOIN news_distilled" in sql
        assert params[0] == ["u_both", "u_vec", "u_kw"]
        assert result["mode"] == "vector+keyword"

    def test_event_type_filter_appended_to_hydration(self, db, mock_cursor):
        # 词面通道命中一条 → 水合查询执行，event_type 过滤挂在水合上
        mock_cursor.fetchall.side_effect = [[("u1",)], []]
        db.search_news("x", query_embedding=None, event_type="market")
        sql, params = capture_sql(mock_cursor)
        assert "d.event_type = %s" in sql
        assert "market" in params

    def test_vector_error_degrades_to_keyword_only(self, db, mock_cursor):
        """向量通道抛异常 → 降级词面单通道，不抛错。"""
        mock_cursor.fetchall.side_effect = [
            RuntimeError("pgvector down"),  # 向量通道
            [("u1",)],                       # 词面通道
            [],                             # 水合
        ]
        result = db.search_news("x", query_embedding=[0.1])
        assert result["mode"] == "keyword-only"

    def test_limit_capped_at_100(self, db, mock_cursor):
        """limit 上限 100：水合候选多于上限时只返回前 100 条。"""
        rows = [{"url": f"u{i}", "title": f"t{i}"} for i in range(150)]
        mock_cursor.fetchall.side_effect = [
            [("u%d" % i,) for i in range(150)],  # 词面命中 150 条
            rows,                                # 水合返回 150 行
        ]
        result = db.search_news("x", limit=999)
        assert len(result["items"]) == 100
        assert result["total"] == 150
        assert result["next_offset"] == 100

    def test_offset_slices_candidates(self, db, mock_cursor):
        """offset 翻页：items 取候选集切片，total/next_offset 供步进。"""
        rows = [{"url": f"u{i}", "title": f"t{i}"} for i in range(5)]
        hits = [("u%d" % i,) for i in range(5)]
        mock_cursor.fetchall.side_effect = [hits, rows, hits, rows]
        result = db.search_news("x", limit=2, offset=2)
        assert [it["url"] for it in result["items"]] == ["u2", "u3"]
        assert result["total"] == 5
        assert result["next_offset"] == 4
        tail = db.search_news("x", limit=2, offset=4)
        assert tail["next_offset"] is None  # 4 + 2 >= 5

    def test_start_end_window_applied_to_channels_and_hydrate(
            self, db, mock_cursor):
        """start/end（YYYY-MM-DD HH:MM）窗口条件：双通道 + 水合三处统一。"""
        mock_cursor.fetchall.side_effect = [
            [],                       # 向量通道空
            [("u1",)],                # 词面命中 → 水合执行
            [{"url": "u1", "title": "t"}],
        ]
        db.search_news("大涨", query_embedding=[0.1],
                       start="2026-12-08 20:00", end="2026-12-09 09:00")
        calls = mock_cursor.execute.call_args_list
        assert len(calls) == 3  # 向量 + 词面 + 水合
        for call in calls:
            sql, params = call[0][0], call[0][1]
            assert sql.count("COALESCE(a.published_at, a.created_at) >= %s") \
                + sql.count("COALESCE(published_at, created_at) >= %s") == 1
            assert "< %s" in sql
            assert "2026-12-08 20:00" in params
            assert "2026-12-09 09:00" in params

    def test_empty_start_end_omits_window_conditions(self, db, mock_cursor):
        mock_cursor.fetchall.side_effect = [[], []]
        db.search_news("大涨", query_embedding=None)
        for call in mock_cursor.execute.call_args_list:
            sql = call[0][0]
            assert "2026" not in sql


# ── get_entity_news / get_market_summary ──────────────────────────


class TestGetEntityNews:
    def test_gin_containment_and_timeline_order(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = {"n": 1}
        mock_cursor.fetchall.side_effect = [
            [{"title": "t", "summary": "s", "url": "u"}],  # 时间线查询
        ]
        result = db.get_entity_news("阿里巴巴", days=7, limit=20)
        sql, params = capture_sql(mock_cursor)  # 最后一次 execute = 时间线
        assert "d.entities @> %s" in sql
        assert "ORDER BY a.published_at" in sql
        assert "LIMIT %s OFFSET %s" in sql
        assert params[1].adapted == [{"name": "阿里巴巴"}]
        assert params[0] == 7 and params[2] == 20 and params[3] == 0
        assert result["items"][0]["title"] == "t"
        assert result["total"] == 1
        assert result["next_offset"] is None

    def test_limit_clamped_and_offset_passthrough(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = {"n": 150}
        mock_cursor.fetchall.side_effect = [[]]
        db.get_entity_news("阿里", limit=999, offset=30)
        sql, params = capture_sql(mock_cursor)
        assert params[2] == 100  # limit 钳 100
        assert params[3] == 30

    def test_summary_hydrates_distilled_first(self, db):
        """检索侧水合：副表 summary 优先、主表回退。"""
        import storage.postgres as pg_mod
        assert "COALESCE(NULLIF(d.summary, ''), a.summary)" \
            in pg_mod._SUMMARY_HYDRATE


class TestGetMarketSummary:
    def test_stats_group_by_event_type(self, db, mock_cursor):
        mock_cursor.fetchall.side_effect = [
            [{"event_type": "market", "n": 5,
              "avg_sentiment": 60, "avg_significance": 70}],
            [{"title": "t", "summary": "s", "key_facts": []}],
        ]
        result = db.get_market_summary(days=1)
        sql, params = capture_sql(mock_cursor)
        # capture_sql 取最后一次 execute = must_read 查询
        assert "ORDER BY d.significance DESC NULLS LAST" in sql
        assert "GROUP BY d.event_type" not in sql
        assert params == (1,)
        assert result["stats"][0]["count"] == 5
        assert result["stats"][0]["avg_significance"] == 70
        assert result["must_read"][0]["title"] == "t"

    def test_topic_filter_uses_ilike_and_entities(self, db, mock_cursor):
        mock_cursor.fetchall.side_effect = [[], []]
        db.get_market_summary(topic="芯片", days=1)
        sql, params = capture_sql(mock_cursor)
        assert "a.title ILIKE %s" in sql
        assert "d.entities @> %s" in sql
        # days 在前、topic 参数在后（SQL 占位符顺序）
        assert params[0] == 1
        assert params[1] == "%芯片%"
        assert params[2].adapted == [{"name": "芯片"}]


class TestApplyDistillResult:
    def test_hash_guard_zero_rows_skips_both_writes(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = None   # UPDATE ... RETURNING 0 行
        ok = db.apply_distill_result("https://a/1", "h1", {
            "summary": "摘要", "keywords": ["k"], "sentiment": 60,
            "event_type": "market", "entities": [], "key_facts": [],
            "significance": 50, "model": "qwen3:8b"})
        assert ok is False
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert len(sqls) == 1 and "UPDATE news_articles" in sqls[0]
        assert "COALESCE" in sqls[0] and "RETURNING id" in sqls[0]
        assert not any("news_distilled" in s for s in sqls)

    def test_guard_ok_writes_distilled_in_same_tx(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = (1,)
        with patch("psycopg2.extras.execute_values") as mock_ev:
            ok = db.apply_distill_result("https://a/1", "h1", {
                "summary": "摘要", "keywords": ["k"], "sentiment": 60,
                "event_type": "market", "entities": [], "key_facts": [],
                "significance": 50, "model": "qwen3:8b"})
        assert ok is True
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert "UPDATE news_articles" in sqls[0] and "RETURNING id" in sqls[0]
        assert "INSERT INTO news_distilled" in mock_ev.call_args[0][1]

    def test_none_and_empty_keywords_preserve_main_table(self, db, mock_cursor):
        """LLM 坏值 None 与 keywords=[] 都不覆盖主表已有值（CTO 重要 7）。"""
        mock_cursor.fetchone.return_value = (1,)
        with patch("psycopg2.extras.execute_values"):
            db.apply_distill_result("https://a/1", "h1", {
                "summary": None, "keywords": [], "sentiment": None,
                "event_type": None, "entities": [], "key_facts": [],
                "significance": None, "model": "m"})
        first_params = mock_cursor.execute.call_args_list[0][0][1]
        assert first_params[:3] == (None, None, None)   # COALESCE 三参全 None（[] 已转 None）
