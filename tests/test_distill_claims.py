# coding=utf-8
"""滚动窗口候选 / 停摆窗口收口 / 向量补齐 单元测试（mock cursor，无真实 PG）。"""
from __future__ import annotations
import pytest
from tests.conftest_db import capture_sql


class TestMissingCandidatesWindow:
    def test_window_params_and_exclusions(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = [
            ("https://a/1", "s1", "rss", "来源A", "标题1", "2026-12-16", "正文" * 50),
        ]
        rows = db.get_missing_distilled_articles(
            days=7, limit=5, skip_sources=["观察者网"])
        assert rows == [{
            "url": "https://a/1", "source_id": "s1", "source_type": "rss",
            "source_name": "来源A", "title": "标题1",
            "published_at": "2026-12-16", "content": "正文" * 50,
        }]
        sql, params = capture_sql(mock_cursor)
        assert "make_interval(days => %s)" in sql
        assert "NOT EXISTS" in sql and "news_distilled" in sql
        assert "failed_tasks" in sql and "task_type = 'distill'" in sql
        assert "a.source_name != ALL(%s)" in sql
        assert "ORDER BY created_at DESC" in sql and "LIMIT %s" in sql
        assert params == (7, ["观察者网"], 5)

    def test_date_range_conditions(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.get_missing_distilled_articles(
            date_from="2026-12-01", date_to="2026-12-10", limit=5)
        sql, params = capture_sql(mock_cursor)
        assert "created_at >= %s::date" in sql
        assert "created_at < %s::date + interval '1 day'" in sql
        assert params == ("2026-12-01", "2026-12-10", 5)

    def test_empty_returns_without_extra_queries(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        assert db.get_missing_distilled_articles(days=7, limit=5) == []
        assert len(mock_cursor.execute.call_args_list) == 1


class TestStalledWindow:
    def test_stalled_reads_exists_with_rolling_window_and_skip_sources(
            self, db, mock_cursor):
        mock_cursor.fetchone.return_value = (True,)
        assert db.distill_stalled(3.0, skip_sources=["观察者网"]) is True
        sql, params = capture_sql(mock_cursor)
        assert "EXISTS" in sql and "news_distilled" in sql and "published_at" in sql
        assert "a.created_at >= NOW() - make_interval(days => %s)" in sql
        assert 7 in params and 3.0 in params
        assert "source_name != ALL" in sql and "观察者网" in str(params)

    def test_stalled_custom_window_days_parameterized(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = (False,)
        assert db.distill_stalled(3.0, window_days=14) is False
        sql, params = capture_sql(mock_cursor)
        assert "a.created_at >= NOW() - make_interval(days => %s)" in sql
        assert 14 in params and 3.0 in params


class TestEmbeddingDimAndMissing:
    def test_check_embedding_dim_mismatch_reported(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = ("vector(1536)",)
        msg = db.check_embedding_dim(768)
        assert msg and "1536" in msg and "768" in msg

    def test_check_embedding_dim_match_or_missing_table_ok(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = ("vector(768)",)
        assert db.check_embedding_dim(768) is None
        mock_cursor.fetchone.return_value = None
        assert db.check_embedding_dim(768) is None

    def test_get_missing_embedding_articles_joins_fresh_distilled(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = [
            ("https://a/1", "标题", "来源", "2026-12-16", "正文", "摘要"),
        ]
        rows = db.get_missing_embedding_articles(10)
        assert rows[0]["summary"] == "摘要" and rows[0]["url"] == "https://a/1"
        sql, params = capture_sql(mock_cursor)
        assert "news_distilled" in sql and "news_embeddings" in sql
        assert "NOT EXISTS" in sql and 10 in params
