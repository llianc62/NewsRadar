"""Tests for write operations in storage/postgres.py."""
import pytest
from unittest.mock import MagicMock, patch, call
from tests.conftest_db import capture_sql


# 工厂函数：构造最小 NewsItem
def _make_item(source_type="hotlist", url="https://example.com/news/1",
               source_id="src1", guid="", source_name="TestSource", title="Test Title",
               published_at="2026-06-21T08:00:00+08:00", content="content"):
    from news.models import NewsItem
    return NewsItem(
        title=title,
        source_id=source_id,
        source_name=source_name,
        source_type=source_type,
        url=url,
        mobile_url="",
        guid=guid,
        rank=1,
        ranks=[[1, 20]],
        summary="summary",
        author="author",
        content=content,
        category="tech",
        tags=["AI"],
        published_at=published_at,
    )


def _make_news_data(items_by_source, date="2026-06-21"):
    from news.models import NewsData
    return NewsData(date=date, items=items_by_source)


class TestSaveNewsData:
    def test_empty_news_data(self, db):
        """空 NewsData 返回 processed=0, skipped=0。"""
        from news.models import NewsData
        result = db.save_news_data(NewsData(date="2026-06-21", items={}))
        assert result == {"processed": 0, "skipped": 0}

    def test_hotlist_insert(self, db, mock_conn):
        """hotlist 走 _HOTLIST_INSERT_SQL：冲突时仅旧正文为空才回填正文。"""
        from storage.postgres import _HOTLIST_INSERT_SQL
        nd = _make_news_data({"src1": [_make_item("hotlist")]})
        with patch.object(db, "_execute_batch", return_value=(1, 0)) as mock_batch:
            result = db.save_news_data(nd)
            assert result == {"processed": 1, "skipped": 0}
        sql = mock_batch.call_args[0][1]
        assert sql == _HOTLIST_INSERT_SQL
        assert "ON CONFLICT (url)" in sql
        assert "WHERE source_type = 'hotlist' AND url != ''" in sql
        assert "DO UPDATE SET" in sql
        assert "content = EXCLUDED.content" in sql
        assert "updated_at = NOW()" in sql
        assert "(news_articles.content IS NULL OR news_articles.content = '')" in sql
        assert "EXCLUDED.content IS NOT NULL" in sql
        assert "EXCLUDED.content != ''" in sql
        assert "DO NOTHING" not in sql

    def test_rss_insert(self, db, mock_conn):
        """rss 类型走 (source_id, guid) 去重。"""
        nd = _make_news_data({"src1": [
            _make_item("rss", url="", guid="http://example.com/guid/1")
        ]})
        with patch.object(db, "_execute_batch", return_value=(1, 0)):
            result = db.save_news_data(nd)
            assert result["processed"] == 1

    def test_manual_insert(self, db, mock_conn):
        """manual 类型强制覆盖 content。"""
        nd = _make_news_data({"src1": [_make_item("manual")]})
        with patch.object(db, "_execute_batch", return_value=(1, 0)):
            result = db.save_news_data(nd)
            assert result["processed"] == 1

    def test_fallback_insert(self, db, mock_conn):
        """无 url 无 guid 走 fallback 简单 INSERT。"""
        nd = _make_news_data({"src1": [
            _make_item("hotlist", url="", guid="")
        ]})
        with patch.object(db, "_execute_batch", return_value=(1, 0)):
            result = db.save_news_data(nd)
            assert result["processed"] == 1

    def test_skip_existing_mode(self, db):
        """skip_existing=True 时使用 SKIP 变体 SQL。"""
        nd = _make_news_data({"src1": [_make_item("hotlist")]})
        with patch.object(db, "_execute_batch", return_value=(0, 1)):
            result = db.save_news_data(nd, skip_existing=True)
            assert result["skipped"] == 1

    def test_source_tiers_applied(self, db):
        """source_tiers 提供的 tier/priority 写入行。"""
        nd = _make_news_data({"src1": [_make_item("hotlist")]})
        tiers = {"src1": {"tier": 1, "priority": 99}}
        with patch.object(db, "_execute_batch") as mock_batch:
            mock_batch.return_value = (1, 0)
            db.save_news_data(nd, source_tiers=tiers)
            # 验证传入 _execute_batch 的 rows 包含正确的 tier/priority
            call_args = mock_batch.call_args
            rows = call_args[0][2]  # third positional arg
            row = rows[0]
            assert row[4] == 1   # tier (index 4 in _build_row output)
            assert row[5] == 99  # priority (index 5)

    def test_crawled_from_written(self, db):
        """crawled_from 参数写入行数据。"""
        nd = _make_news_data({"src1": [_make_item("hotlist")]})
        with patch.object(db, "_execute_batch") as mock_batch:
            mock_batch.return_value = (1, 0)
            db.save_news_data(nd, crawled_from="cloud")
            rows = mock_batch.call_args[0][2]
            assert rows[0][17] == "cloud"  # crawled_from (index 17)

    def test_mixed_types_in_one_batch(self, db):
        """混合 hotlist + rss + manual + fallback 各行其道。"""
        nd = _make_news_data({
            "src1": [
                _make_item("hotlist", url="http://a.com/1"),
                _make_item("rss", url="", guid="g1"),
                _make_item("manual", url="http://a.com/2"),
                _make_item("hotlist", url="", guid=""),
            ]
        })
        with patch.object(db, "_execute_batch", return_value=(1, 0)):
            result = db.save_news_data(nd)
            assert result["processed"] == 4


class TestUpdateArticleContent:
    def test_update_existing_article(self, db, mock_cursor):
        """更新存在的文章返回 True。"""
        mock_cursor.rowcount = 1
        mock_cursor.fetchone.return_value = ("https://e/1",)
        result = db.update_article_content(1, "new content")
        assert result is True
        sql, params = capture_sql(mock_cursor)
        assert "UPDATE news_articles" in sql
        assert "updated_at = NOW()" in sql
        assert 1 in params
        assert "new content" in params

    def test_update_nonexistent_article(self, db, mock_cursor):
        """文章不存在返回 False。"""
        mock_cursor.rowcount = 0
        mock_cursor.fetchone.return_value = None
        result = db.update_article_content(999, "content")
        assert result is False


class TestUpdateArticleFull:
    def test_update_all_fields(self, db, mock_cursor):
        mock_cursor.rowcount = 1
        mock_cursor.fetchone.return_value = ("https://e/1",)
        result = db.update_article_full(
            article_id=1,
            title="New Title",
            content="New Content",
            published_at="2026-06-21T10:00:00+08:00",
            author="New Author",
            summary="New Summary",
            category="tech",
            tags=["AI"],
        )
        assert result is True
        sql, params = capture_sql(mock_cursor)
        assert "UPDATE news_articles" in sql
        assert "COALESCE(NULLIF" in sql or "title" in sql

    def test_empty_title_preserves_old(self, db, mock_cursor):
        """title 为空时 COALESCE 保留旧值。"""
        mock_cursor.rowcount = 1
        mock_cursor.fetchone.return_value = ("https://e/1",)
        db.update_article_full(article_id=1, title="", content="c")
        sql, params = capture_sql(mock_cursor)
        assert "NULLIF" in sql

    def test_none_tags_preserves_old(self, db, mock_cursor):
        """tags=None 时 COALESCE 保留旧值。"""
        mock_cursor.rowcount = 1
        mock_cursor.fetchone.return_value = ("https://e/1",)
        db.update_article_full(article_id=1, content="c", tags=None)
        sql, params = capture_sql(mock_cursor)
        assert "COALESCE(%s, tags)" in sql
        assert None in params


class TestDeleteNews:
    def test_delete_existing_article(self, db, mock_cursor):
        mock_cursor.rowcount = 1
        result = db.delete_news(1)
        assert result is True
        sql, params = capture_sql(mock_cursor)
        assert "DELETE FROM news_articles" in sql
        assert 1 in params

    def test_delete_nonexistent_article(self, db, mock_cursor):
        mock_cursor.rowcount = 0
        result = db.delete_news(999)
        assert result is False


    # ── save_article_image 已删除（news_images 表废弃） ──


class TestImageOriginRegistrationBranches:
    """save_news_data / update_article_full register image origins only
    when the row actually wrote content this batch."""

    def _run_save(self, db, mock_cursor, monkeypatch, item, execute_rows,
                  old_rss_rows=None, skip_existing=False):
        from storage.postgres import _HOTLIST_INSERT_SQL, _RSS_INSERT_SQL
        captured = []
        monkeypatch.setattr(db, "_insert_image_origins",
                            lambda cur, items: captured.extend(items) or len(items))
        if old_rss_rows is not None:
            mock_cursor.fetchall.return_value = old_rss_rows
        nd = _make_news_data({item.source_id: [item]})
        with patch("storage.postgres.psycopg2.extras.execute_values",
                   return_value=execute_rows) as ev:
            res = db.save_news_data(nd, skip_existing=skip_existing)
        return res, captured, ev

    def test_hotlist_insert_registers_remote_urls(self, db, mock_cursor, monkeypatch):
        item = _make_item("hotlist", content="![x](https://img/a.jpg)")
        res, captured, ev = self._run_save(
            db, mock_cursor, monkeypatch, item,
            [("https://example.com/news/1", "![x](https://img/a.jpg)")])
        assert res["processed"] == 1
        assert captured == [("https://img/a.jpg", "https://example.com/news/1")]
        sql = ev.call_args[0][1]
        assert "RETURNING url, content" in sql
        assert ev.call_args[1].get("fetch") is True

    def test_hotlist_backfill_registers_remote_urls(self, db, mock_cursor, monkeypatch):
        # WHERE 子句保证 RETURNING 行只来自旧正文为空/新插入的行
        item = _make_item("hotlist", content="![x](https://img/a.jpg)")
        res, captured, _ = self._run_save(
            db, mock_cursor, monkeypatch, item,
            [("https://example.com/news/1", "![x](https://img/a.jpg)")])
        assert captured == [("https://img/a.jpg", "https://example.com/news/1")]

    def test_rss_old_content_empty_backfill_registers(self, db, mock_cursor, monkeypatch):
        item = _make_item("rss", url="", guid="g1",
                          content="![x](https://img/a.jpg)")
        res, captured, ev = self._run_save(
            db, mock_cursor, monkeypatch, item,
            [("src1", "g1", "", "![x](https://img/a.jpg)")],
            old_rss_rows=[("src1", "g1", "")])
        assert captured == [("https://img/a.jpg", "")]
        assert "RETURNING source_id, guid, url, content" in ev.call_args[0][1]

    def test_rss_old_content_nonempty_same_does_not_register(
            self, db, mock_cursor, monkeypatch):
        item = _make_item("rss", url="", guid="g1",
                          content="![x](https://img/a.jpg)")
        res, captured, _ = self._run_save(
            db, mock_cursor, monkeypatch, item,
            [("src1", "g1", "", "![x](https://img/a.jpg)")],
            old_rss_rows=[("src1", "g1", "![x](https://img/a.jpg)")])
        assert captured == []

    def test_manual_overwrite_registers(self, db, mock_cursor, monkeypatch):
        item = _make_item("manual", content="![x](https://img/a.jpg)")
        res, captured, ev = self._run_save(
            db, mock_cursor, monkeypatch, item,
            [("https://example.com/news/1", "![x](https://img/a.jpg)")])
        assert captured == [("https://img/a.jpg", "https://example.com/news/1")]
        assert "RETURNING url, content" in ev.call_args[0][1]

    def test_skip_existing_does_not_register(self, db, mock_cursor, monkeypatch):
        item = _make_item("rss", url="", guid="g1",
                          content="![x](https://img/a.jpg)")
        res, captured, ev = self._run_save(
            db, mock_cursor, monkeypatch, item, [],
            old_rss_rows=[("src1", "g1", "")], skip_existing=True)
        assert captured == []
        assert "DO NOTHING" in ev.call_args[0][1]
        assert "RETURNING" not in ev.call_args[0][1]

    def test_update_article_full_registers_urls(self, db, mock_cursor, monkeypatch):
        mock_cursor.rowcount = 1
        mock_cursor.fetchone.return_value = ("https://e/2",)
        captured = []
        monkeypatch.setattr(db, "_insert_image_origins",
                            lambda cur, items: captured.extend(items) or len(items))
        assert db.update_article_full(
            article_id=1, content="![x](https://img/a.jpg)") is True
        assert captured == [("https://img/a.jpg", "https://e/2")]


def test_delete_empty_article_by_url_skips_when_article_absent_or_has_content(db, mock_cursor):
    mock_cursor.rowcount = 0
    assert db.delete_empty_article_by_url("https://e/a") is False
    assert mock_cursor.execute.call_count == 1
    sql, params = capture_sql(mock_cursor)
    assert "DELETE FROM news_articles WHERE url" in sql
    assert "TRIM(content) = ''" in sql and params == ("https://e/a",)


def test_delete_empty_article_by_url_deletes_article_then_derived(db, mock_cursor):
    mock_cursor.rowcount = 1
    assert db.delete_empty_article_by_url("https://e/a") is True
    sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
    assert len(sqls) == 5
    assert "DELETE FROM news_articles WHERE url" in sqls[0]
    assert "TRIM(content) = ''" in sqls[0]
    assert "DELETE FROM news_distilled WHERE url" in sqls[1]
    assert "DELETE FROM news_embeddings WHERE url" in sqls[2]
    assert "DELETE FROM failed_tasks WHERE context->>'url'" in sqls[3]
    assert "DELETE FROM image_origins WHERE referer" in sqls[4]


def test_delete_empty_article_by_url_concurrent_content_skips_derived(db, mock_cursor):
    # 主表受守卫 DELETE 命中 0（并发写正文/无空行）→ 不碰派生四表
    mock_cursor.rowcount = 0
    assert db.delete_empty_article_by_url("https://e/a") is False
    sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
    assert len(sqls) == 1
    assert "DELETE FROM news_articles WHERE url" in sqls[0]
    assert not any(
        t in sqls[0] for t in ("news_distilled", "news_embeddings",
                               "failed_tasks", "image_origins"))
