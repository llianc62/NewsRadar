# coding=utf-8
"""领取/租约/停摆/向量补齐 单元测试（mock cursor，无真实 PG）。"""
from __future__ import annotations
import pytest
from tests.conftest_db import capture_sql


class TestClaimMissingDistilled:
    def test_claim_is_atomic_insert_on_conflict_do_nothing(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = [
            ("https://a/1", "s1", "rss", "来源A", "标题1", "2026-12-16", "正文" * 50),
        ]
        rows = db.claim_missing_distilled_articles(
            limit=5, since="2026-12-16 00:00", skip_sources=["观察者网"],
            lease_seconds=7200, claimed_by="daemon")
        assert rows == [{
            "url": "https://a/1", "source_id": "s1", "source_type": "rss",
            "source_name": "来源A", "title": "标题1",
            "published_at": "2026-12-16", "content": "正文" * 50,
        }]
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert any("DELETE FROM distill_claims" in s for s in sqls)
        claim_sql = next(s for s in sqls if "INSERT INTO distill_claims" in s)
        assert "ON CONFLICT (url) DO NOTHING" in claim_sql
        assert "RETURNING url" in claim_sql
        # LIMIT 前先排除已被 claimed 的行，防并发领取时饿死（CTO 重要 8）
        assert "NOT EXISTS (SELECT 1 FROM distill_claims" in claim_sql
        join_sql = next(s for s in sqls if "FROM news_articles" in s)
        assert "NOT EXISTS" in join_sql and "news_distilled" in join_sql
        assert "failed_tasks" in join_sql
        assert "created_at >= %s" in join_sql

    def test_claim_date_range_conditions(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.claim_missing_distilled_articles(limit=5, date_from="2026-12-01", date_to="2026-12-10")
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        claim_sql = next(s for s in sqls if "INSERT INTO distill_claims" in s)
        assert "created_at >= %s::date" in claim_sql
        assert "created_at < %s::date + interval '1 day'" in claim_sql

    def test_claim_empty_short_circuits(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        assert db.claim_missing_distilled_articles(limit=5) == []
        # 没有 claim 行时不应有 SELECT 文章语句
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert not any("FROM news_articles" in s for s in sqls)


class TestReleaseAndSince:
    def test_release_deletes_claims(self, db, mock_cursor):
        db.release_distill_claims(["u1", "u2"])
        sql, params = capture_sql(mock_cursor)
        assert "DELETE FROM distill_claims" in sql
        assert list(params[0]) == ["u1", "u2"]

    def test_get_or_init_inserts_then_selects(self, db, mock_cursor):
        # INSERT 走 execute 不消费 fetchone；SELECT value 才 fetchone（CTO 建议 13）
        mock_cursor.fetchone.return_value = ("2026-12-16 00:00",)
        val = db.get_or_init_distill_since("2026-12-16 00:00")
        assert val == "2026-12-16 00:00"
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert any("INSERT INTO distill_state" in s for s in sqls)
        assert any("SELECT value FROM distill_state" in s for s in sqls)
        assert len(sqls) == 2

    def test_check_embedding_dim_mismatch_reported(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = ("vector(1536)",)
        msg = db.check_embedding_dim(768)
        assert msg and "1536" in msg and "768" in msg

    def test_check_embedding_dim_match_or_missing_table_ok(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = ("vector(768)",)
        assert db.check_embedding_dim(768) is None
        mock_cursor.fetchone.return_value = None
        assert db.check_embedding_dim(768) is None


class TestStalledAndMissingEmbeddings:
    def test_distill_stalled_reads_exists(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = (True,)
        assert db.distill_stalled(3.0, skip_sources=["观察者网"]) is True
        sql, params = capture_sql(mock_cursor)
        assert "EXISTS" in sql and "news_distilled" in sql and "published_at" in sql
        assert 3.0 in params
        # 黑名单源不计入积压（CTO 阻塞 3）
        assert "source_name != ALL" in sql and "观察者网" in str(params)

    def test_get_missing_embedding_articles_joins_fresh_distilled(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = [
            ("https://a/1", "标题", "来源", "2026-12-16", "正文", "摘要"),
        ]
        rows = db.get_missing_embedding_articles(10)
        assert rows[0]["summary"] == "摘要" and rows[0]["url"] == "https://a/1"
        sql, params = capture_sql(mock_cursor)
        assert "news_distilled" in sql and "news_embeddings" in sql
        assert "NOT EXISTS" in sql and 10 in params


class TestDistillStalledSinceScope:
    def test_distill_stalled_applies_since_from_state(self, db, mock_cursor):
        """停摆积压只统计 distill_state('since') 之后创建的文章（与 claim 同口径）。"""
        mock_cursor.fetchone.side_effect = [("2026-12-16 00:00",), (False,)]
        assert db.distill_stalled(3.0, skip_sources=["观察者网"]) is False
        first_sql = mock_cursor.execute.call_args_list[0][0][0]
        assert "SELECT value FROM distill_state WHERE key = 'since'" in first_sql
        sql, params = capture_sql(mock_cursor)
        assert "a.created_at >= %s" in sql
        assert "2026-12-16 00:00" in params
        assert 3.0 in params and "观察者网" in str(params)

    def test_distill_stalled_without_since_keeps_legacy_scope(self, db, mock_cursor):
        """distill_state 尚未初始化时保持旧口径：不加 since 条件。"""
        mock_cursor.fetchone.side_effect = [None, (True,)]
        assert db.distill_stalled(3.0) is True
        sql, params = capture_sql(mock_cursor)
        assert "a.created_at >= %s" not in sql
        assert 3.0 in params
