"""Tests for filter conditions and search routing in PostgreSQL query methods."""
import pytest
from tests.conftest_db import capture_sql


class TestFilterDefaults:
    def test_no_filters_adds_confidence_default(self, db, mock_cursor):
        """无任何过滤时，SQL 含默认 confidence >= 20。"""
        mock_cursor.fetchall.return_value = []
        db.get_recent_news()
        sql, _ = capture_sql(mock_cursor)
        assert "confidence IS NULL OR confidence >= 20" in sql

    def test_tier_filter(self, db, mock_cursor):
        db.get_recent_news(tier=1)
        sql, params = capture_sql(mock_cursor)
        assert "tier = %s" in sql
        assert 1 in params

    def test_category_filter(self, db, mock_cursor):
        db.get_recent_news(category="tech")
        sql, params = capture_sql(mock_cursor)
        assert "category = %s" in sql
        assert "tech" in params

    def test_min_confidence_filter(self, db, mock_cursor):
        db.get_recent_news(min_confidence=50)
        sql, params = capture_sql(mock_cursor)
        assert "confidence >= %s" in sql
        assert 50 in params

    def test_sentiment_positive(self, db, mock_cursor):
        db.get_recent_news(sentiment="positive")
        sql, _ = capture_sql(mock_cursor)
        assert "sentiment_score >= 67" in sql

    def test_sentiment_negative(self, db, mock_cursor):
        db.get_recent_news(sentiment="negative")
        sql, _ = capture_sql(mock_cursor)
        assert "sentiment_score <= 33" in sql

    def test_sentiment_neutral(self, db, mock_cursor):
        db.get_recent_news(sentiment="neutral")
        sql, _ = capture_sql(mock_cursor)
        assert "sentiment_score > 33" in sql
        assert "sentiment_score < 67" in sql

    def test_keyword_filter(self, db, mock_cursor):
        db.get_recent_news(keywords=["芯片"])
        sql, params = capture_sql(mock_cursor)
        assert "ILIKE" in sql
        assert "array_to_string(a.tags, ' ')" in sql
        assert "%芯片%" in params

    def test_date_from_filter(self, db, mock_cursor):
        db.get_recent_news(date_from="2026-06-19")
        sql, params = capture_sql(mock_cursor)
        assert "COALESCE(crawled_at, created_at) >= %s::date" in sql
        assert "2026-06-19" in params

    def test_date_to_filter(self, db, mock_cursor):
        db.get_recent_news(date_to="2026-06-21")
        sql, params = capture_sql(mock_cursor)
        assert "COALESCE(crawled_at, created_at) < %s::date + interval '1 day'" in sql
        assert "2026-06-21" in params

    def test_all_filters_combined(self, db, mock_cursor):
        """全部过滤器同时启用时所有条件都出现在 SQL 中。"""
        mock_cursor.fetchall.return_value = []
        db.get_recent_news(
            tier=1,
            category="tech",
            sentiment="positive",
            keywords=["芯片"],
            search="AI",
            date_from="2026-06-19",
            date_to="2026-06-21",
        )
        sql, params = capture_sql(mock_cursor)
        assert "tier = %s" in sql
        assert "category = %s" in sql
        assert "sentiment_score >= 67" in sql
        assert "ILIKE" in sql
        assert "array_to_string(a.tags, ' ')" in sql
        assert "plainto_tsquery" in sql  # "AI" 不含 CJK → FTS
        assert "published_at" in sql
        # params 包含所有过滤值
        assert 1 in params
        assert "tech" in params
        assert "%芯片%" in params
        assert "AI" in params

    def test_pagination_params_appended_last(self, db, mock_cursor):
        """LIMIT 和 OFFSET 作为最后两个参数追加。"""
        mock_cursor.fetchall.return_value = []
        db.get_recent_news(limit=20, offset=40)
        _, params = capture_sql(mock_cursor)
        assert params[-2] == 20
        assert params[-1] == 40


class TestSearchRouting:
    def test_cjk_search_uses_ilike(self, db, mock_cursor):
        """纯中文搜索应使用 ILIKE，参数包含 % 通配符。"""
        mock_cursor.fetchall.return_value = []
        db.get_recent_news(search="英伟达")
        sql, params = capture_sql(mock_cursor)
        assert "ILIKE" in sql
        assert "plainto_tsquery" not in sql
        assert "%英伟达%" in params

    def test_mixed_cjk_search_uses_ilike(self, db, mock_cursor):
        """混合中英文（含 CJK）搜索应使用 ILIKE。"""
        mock_cursor.fetchall.return_value = []
        db.get_recent_news(search="NVIDIA芯片")
        sql, params = capture_sql(mock_cursor)
        assert "ILIKE" in sql
        assert "%NVIDIA芯片%" in params

    def test_ascii_search_uses_fts(self, db, mock_cursor):
        """纯英文/数字搜索应使用 FTS。"""
        mock_cursor.fetchall.return_value = []
        db.get_recent_news(search="NVIDIA")
        sql, params = capture_sql(mock_cursor)
        assert "plainto_tsquery" in sql
        assert "ILIKE" not in sql
        assert "NVIDIA" in params

    def test_cjk_search_in_get_news_count(self, db, mock_cursor):
        """get_news_count 中文搜索分流。"""
        mock_cursor.fetchone.return_value = [5]
        db.get_news_count(search="英伟达")
        sql, params = capture_sql(mock_cursor)
        assert "ILIKE" in sql
        assert "%英伟达%" in params

    def test_cjk_search_in_get_sentiment_counts(self, db, mock_cursor):
        """get_sentiment_counts 中文搜索分流。"""
        mock_cursor.fetchone.return_value = {"positive": 3, "negative": 1, "neutral": 2}
        db.get_sentiment_counts(search="英伟达")
        sql, params = capture_sql(mock_cursor)
        assert "ILIKE" in sql
        assert "%英伟达%" in params

    def test_cjk_search_in_get_keyword_counts(self, db, mock_cursor):
        """get_keyword_counts 中文搜索分流。"""
        mock_cursor.fetchall.return_value = [{"tag": "芯片", "cnt": 5}]
        db.get_keyword_counts(search="英伟达")
        sql, params = capture_sql(mock_cursor)
        assert "ILIKE" in sql
        assert "%英伟达%" in params

    def test_cjk_search_in_get_high_impact_count(self, db, mock_cursor):
        """get_high_impact_count 中文搜索分流。"""
        mock_cursor.fetchone.return_value = [3]
        db.get_high_impact_count(search="英伟达")
        sql, params = capture_sql(mock_cursor)
        assert "ILIKE" in sql
        assert "%英伟达%" in params

    def test_cjk_search_in_get_stats(self, db, mock_cursor):
        """get_stats 中文搜索分流。"""
        mock_cursor.fetchone.return_value = {
            "t1_count": 0, "t2_count": 0, "t3_count": 0, "t4_count": 0,
            "total_count": 0, "today_count": 0,
        }
        mock_cursor.fetchall.return_value = []
        db.get_stats(search="英伟达")
        sql, params = capture_sql(mock_cursor)
        assert "ILIKE" in sql
        assert "%英伟达%" in params

    def test_no_search_skips_both(self, db, mock_cursor):
        """search 为 None / 未传时，SQL 不含 ILIKE 也不含 to_tsvector。"""
        mock_cursor.fetchall.return_value = []
        db.get_recent_news()
        sql, _ = capture_sql(mock_cursor)
        assert "ILIKE" not in sql
        assert "to_tsvector" not in sql


class TestSourceNamesFilter:
    """source_names 多选过滤：条件统一 source_name = ANY(%s)。

    get_stats 例外（设计文档 §3）：source_names 只进主统计查询，
    by_source 子查询保持仅日期条件——tag 行不随已选源收缩。
    """

    def test_source_names_in_get_recent_news(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.get_recent_news(source_names=["s1", "s2"])
        sql, params = capture_sql(mock_cursor)
        assert "source_name = ANY(%s)" in sql
        assert ["s1", "s2"] in params

    def test_source_names_in_get_news_count(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = [5]
        db.get_news_count(source_names=["s1", "s2"])
        sql, params = capture_sql(mock_cursor)
        assert "source_name = ANY(%s)" in sql
        assert ["s1", "s2"] in params

    def test_source_names_in_get_sentiment_counts(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = {"positive": 1, "negative": 0, "neutral": 2}
        db.get_sentiment_counts(source_names=["s1", "s2"])
        sql, params = capture_sql(mock_cursor)
        assert "source_name = ANY(%s)" in sql
        assert ["s1", "s2"] in params

    def test_source_names_in_get_keyword_counts(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.get_keyword_counts(source_names=["s1", "s2"])
        sql, params = capture_sql(mock_cursor)
        assert "source_name = ANY(%s)" in sql
        assert ["s1", "s2"] in params

    def test_source_names_in_get_high_impact_count(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = [3]
        db.get_high_impact_count(source_names=["s1", "s2"])
        sql, params = capture_sql(mock_cursor)
        assert "source_name = ANY(%s)" in sql
        assert ["s1", "s2"] in params

    def test_source_names_in_get_stats_main_query_only(self, db, mock_cursor):
        """get_stats 主统计查询带 ANY；by_source 子查询不带（仅日期条件）。"""
        mock_cursor.fetchone.return_value = {
            "t1_count": 0, "t2_count": 0, "t3_count": 0, "t4_count": 0,
            "total_count": 0, "today_count": 0,
        }
        mock_cursor.fetchall.return_value = []
        db.get_stats(source_names=["s1"])
        calls = mock_cursor.execute.call_args_list
        main_sql, main_params = calls[0][0][0], calls[0][0][1]
        source_sql, source_params = calls[-1][0][0], calls[-1][0][1]
        assert "source_name = ANY(%s)" in main_sql
        assert ["s1"] in main_params
        assert "source_name = ANY(%s)" not in source_sql
        assert ["s1"] not in source_params

    def test_no_source_names_no_clause(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.get_recent_news()
        sql, _ = capture_sql(mock_cursor)
        assert "ANY(%s)" not in sql

    def test_stats_by_source_groups_by_name(self, db, mock_cursor):
        """by_source 查询改为 GROUP BY source_name（取最后一次 execute）。"""
        mock_cursor.fetchone.return_value = {
            "t1_count": 0, "t2_count": 0, "t3_count": 0, "t4_count": 0,
            "total_count": 0, "today_count": 0,
        }
        mock_cursor.fetchall.return_value = [
            {"source_name": "X", "cnt": 3}
        ]
        db.get_stats()
        sql, _ = capture_sql(mock_cursor)
        assert "GROUP BY source_name" in sql
        assert "ORDER BY cnt DESC" in sql


class TestFacetedCascade:
    """faceted 口径：get_stats 主统计=全部条件含 source_names；by_source=除 source_names 外全部条件。"""

    def _stats_row(self):
        return {
            "t1_count": 0, "t2_count": 0, "t3_count": 0, "t4_count": 0,
            "total_count": 0, "today_count": 0,
        }

    def test_get_stats_faceted_conditions(self, db, mock_cursor):
        """tier/sentiment/keywords/source_names 全选时，两条查询的条件拼装。

        向下级联：tier 只进 by_source；主统计（层级 tab 计数）不含 tier。
        """
        mock_cursor.fetchone.return_value = self._stats_row()
        mock_cursor.fetchall.return_value = []
        db.get_stats(tier=2, sentiment='positive', keywords=['AI'], source_names=['s1'])
        calls = mock_cursor.execute.call_args_list
        main_sql, main_params = calls[0][0][0], calls[0][0][1]
        source_sql, source_params = calls[-1][0][0], calls[-1][0][1]
        # 主统计 = 除 tier 外全部条件（含 source_names），不含 tier
        assert "tier = %s" not in main_sql
        assert 2 not in main_params
        assert "sentiment_score >= 67" in main_sql
        assert "ILIKE" in main_sql
        assert "%AI%" in main_params
        assert "source_name = ANY(%s)" in main_sql
        assert ["s1"] in main_params
        # by_source = 除 source_names 外全部条件（含 tier）
        assert "tier = %s" in source_sql
        assert 2 in source_params
        assert "sentiment_score >= 67" in source_sql
        assert "ILIKE" in source_sql
        assert "%AI%" in source_params
        assert "source_name = ANY(%s)" not in source_sql
        assert ["s1"] not in source_params

    def test_get_stats_by_source_excludes_tier_zero(self, db, mock_cursor):
        """tier=None 时 by_source 不含 tier 条件；neutral 阈值正确。"""
        mock_cursor.fetchone.return_value = self._stats_row()
        mock_cursor.fetchall.return_value = []
        db.get_stats(tier=None, sentiment='neutral', keywords=None)
        calls = mock_cursor.execute.call_args_list
        source_sql = calls[-1][0][0]
        assert "sentiment_score > 33 AND sentiment_score < 67" in source_sql
        assert "tier = %s" not in source_sql

    def test_get_high_impact_count_with_sentiment(self, db, mock_cursor):
        """get_high_impact_count 新增 sentiment 条件。"""
        mock_cursor.fetchone.return_value = [3]
        db.get_high_impact_count(sentiment='negative')
        sql, _ = capture_sql(mock_cursor)
        assert "sentiment_score <= 33" in sql


class TestTodayCount:
    """全局栏「今日热点」：只按日期+搜索词，不含任何 facet（尤其 tier）。"""

    def test_get_today_count_scope(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = [7]
        db.get_today_count(date_from="2026-12-03", search="英伟达")
        sql, params = capture_sql(mock_cursor)
        assert ">= CURRENT_DATE" in sql
        assert "< CURRENT_DATE + interval" in sql
        assert "ILIKE" in sql
        assert "%英伟达%" in params
        assert "COALESCE(crawled_at, created_at) >= %s::date" in sql
        assert "tier = %s" not in sql


class TestSearchNewsPaginationTotal:
    """search_news 的 total 必须是水合过滤后的命中数，翻页元数据不虚高。"""

    def test_total_counts_items_after_hydration_filter(self, db, mock_cursor):
        """event_type 等过滤淘汰候选后，total 取最终 items 长度。"""
        hits = [("u1",), ("u2",), ("u3",)]
        hydrated = [{"url": "u1", "title": "t1"},
                    {"url": "u2", "title": "t2"}]
        mock_cursor.fetchall.side_effect = [hits, hydrated]
        result = db.search_news("x", query_embedding=None,
                                event_type="market")
        assert result["total"] == 2
        assert [it["url"] for it in result["items"]] == ["u1", "u2"]

    def test_next_offset_none_when_offset_plus_limit_equals_total(
            self, db, mock_cursor):
        """offset+limit == 过滤后 total 时无下一页（不得指向空页）。"""
        hits = [("u1",), ("u2",), ("u3",)]
        # 过滤后只剩 2 条：旧语义 total=3 会让 offset=1,limit=1 误报下一页
        hydrated = [{"url": "u1", "title": "t1"},
                    {"url": "u2", "title": "t2"}]
        mock_cursor.fetchall.side_effect = [hits, hydrated]
        result = db.search_news("x", query_embedding=None, limit=1, offset=1)
        assert result["total"] == 2
        assert result["next_offset"] is None

    def test_next_offset_steps_when_more_filtered_items_remain(
            self, db, mock_cursor):
        """offset+limit < 过滤后 total 时 next_offset 按 limit 步进。"""
        hits = [("u%d" % i,) for i in range(3)]
        hydrated = [{"url": f"u{i}", "title": f"t{i}"} for i in range(3)]
        mock_cursor.fetchall.side_effect = [hits, hydrated]
        result = db.search_news("x", query_embedding=None, limit=1, offset=1)
        assert result["total"] == 3
        assert result["next_offset"] == 2


class TestSearchNewsVectorSqlBase:
    """向量通道 SQL 以 WHERE 1=1 基底起步，窗口条件一律 AND 拼接。"""

    def test_days_zero_window_conditions_follow_where_base(
            self, db, mock_cursor):
        mock_cursor.fetchall.side_effect = [[], []]
        db.search_news("大涨", query_embedding=[0.1], days=0,
                       start="2026-12-08 09:00", end="2026-12-09 09:00")
        vec_sql = mock_cursor.execute.call_args_list[0][0][0]
        assert "WHERE 1=1" in vec_sql
        assert "e.url AND" not in vec_sql  # 条件不得挂到 JOIN ... ON 上
        assert ("AND COALESCE(a.published_at, a.created_at) >= %s"
                in vec_sql)
        assert ("AND COALESCE(a.published_at, a.created_at) < %s"
                in vec_sql)

    def test_days_positive_window_also_and_chained(self, db, mock_cursor):
        mock_cursor.fetchall.side_effect = [[], []]
        db.search_news("大涨", query_embedding=[0.1], days=3)
        vec_sql = mock_cursor.execute.call_args_list[0][0][0]
        assert "WHERE 1=1" in vec_sql
        assert ("AND COALESCE(a.published_at, a.created_at)"
                " >= NOW() - make_interval(days => %s)") in vec_sql
