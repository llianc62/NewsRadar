# coding=utf-8
from unittest.mock import patch
from storage.postgres import PostgreSQL


def test_insert_image_origins_dedupes_and_returns_inserted(db, mock_cursor, mock_conn):
    mock_cursor.fetchall.return_value = [("h1",), ("h2",)]
    pg = db
    with patch("storage.postgres.psycopg2.extras.execute_values",
               return_value=[("h1",), ("h2",)]) as ev:
        n = pg.record_image_urls([
            ("https://x/a.jpg?w=1", "https://e/1"),
            ("//x/b.png", "https://e/2"),
            ("https://x/a.jpg?w=1#frag", "https://e/3"),
        ])
    assert n == 2
    sql, rows = ev.call_args[0][1], ev.call_args[0][2]
    assert "ON CONFLICT (original_url_hash) DO NOTHING" in sql
    assert "RETURNING original_url_hash" in sql
    assert len(rows) == 2
    assert rows[0][1] == "https://x/a.jpg?w=1" and rows[0][2] == "https://e/1"
    assert rows[1][1] == "https://x/b.png"


def test_record_image_urls_skips_empty_and_invalid_without_touching_db(db):
    with patch("storage.postgres.psycopg2.extras.execute_values") as ev:
        assert db.record_image_urls([
            ("", "https://e/1"), ("images/local.jpg", "https://e/1"),
            ("data:image/png;base64,xx", "https://e/1"),
        ]) == 0
    ev.assert_not_called()


def test_get_image_local_keys_filters_null(db, mock_cursor):
    mock_cursor.fetchall.return_value = [("h1", "news/2026-12-22/images/a.jpg")]
    out = db.get_image_local_keys(["h1", "h2"])
    assert out == {"h1": "news/2026-12-22/images/a.jpg"}
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "storage_key IS NOT NULL" in sql and params == (["h1", "h2"],)


def test_get_image_local_keys_empty_skips_db(db, mock_cursor):
    assert db.get_image_local_keys([]) == {}
    mock_cursor.execute.assert_not_called()


def test_get_pending_and_by_hashes_and_failure_contexts(db, mock_cursor):
    mock_cursor.fetchall.return_value = [
        ("h1", "https://x/a.jpg", "https://e/1", None),
    ]
    rows = db.get_image_origins_by_hashes(["h1"])
    assert rows == [{"original_url_hash": "h1", "original_url": "https://x/a.jpg",
                     "referer": "https://e/1", "storage_key": None}]
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "original_url_hash = ANY(%s)" in sql and params == (["h1"],)

    mock_cursor.fetchall.return_value = [
        ("h1", "https://x/a.jpg", "https://e/1"),
    ]
    pending = db.get_pending_image_origins()
    assert pending == [{"original_url_hash": "h1",
                        "original_url": "https://x/a.jpg",
                        "referer": "https://e/1"}]
    sql = mock_cursor.execute.call_args[0][0]
    assert "storage_key IS NULL" in sql and "ORDER BY created_at" in sql

    mock_cursor.fetchall.return_value = [(7, {"url": "https://x/a.jpg"})]
    ctxs = db.list_failure_contexts("image_download")
    assert ctxs == [{"id": 7, "context": {"url": "https://x/a.jpg"}}]
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "status = ANY(%s)" in sql
    assert params == ("image_download", ["pending", "failed"])


def test_clear_missing_image_origins_updates_timestamp(db, mock_cursor):
    mock_cursor.rowcount = 2
    assert db.clear_missing_image_origins(["h1", "h2"]) == 2
    sql = mock_cursor.execute.call_args[0][0]
    assert "storage_key=NULL" in sql and "updated_at=NOW()" in sql
    assert db.clear_missing_image_origins([]) == 0


def test_mark_failures_completed_updates_pending_and_failed(db, mock_cursor):
    db.mark_failures_completed([1, 2])
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "status IN ('pending','failed')" in sql and params == ([1, 2],)


def test_mark_failures_completed_empty_is_noop(db, mock_cursor):
    db.mark_failures_completed([])
    mock_cursor.execute.assert_not_called()


def test_set_storage_key_warns_on_collision(db, mock_cursor, caplog):
    mock_cursor.rowcount = 1
    mock_cursor.fetchone.return_value = ("other_hash",)
    assert db.set_image_origin_storage_key("h1", "news/2026-12-22/images/x.jpg") is True
    assert any("storage_key" in r.message for r in caplog.records)


def test_list_mapped_image_origins_days_filter(db, mock_cursor):
    mock_cursor.fetchall.return_value = [("h1", "news/2026-12-22/images/a.jpg")]
    assert db.list_mapped_image_origins(30) == [("h1", "news/2026-12-22/images/a.jpg")]
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "updated_at >= NOW() - make_interval(days => %s)" in sql
    assert params == (30,)
    db.list_mapped_image_origins()
    sql2 = mock_cursor.execute.call_args[0][0]
    assert "updated_at" not in sql2


def test_list_mapped_and_article_queries(db, mock_cursor):
    mock_cursor.fetchall.return_value = [("h1", "news/2026-12-22/images/a.jpg")]
    assert db.list_mapped_image_origins() == [
        ("h1", "news/2026-12-22/images/a.jpg")]
    sql = mock_cursor.execute.call_args[0][0]
    assert "storage_key IS NOT NULL" in sql

    mock_cursor.fetchall.return_value = [("https://e/1", "![x](https://x/a.jpg)")]
    assert db.get_article_contents_by_urls(["https://e/1"]) == [
        ("https://e/1", "![x](https://x/a.jpg)")]
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "url = ANY(%s)" in sql and params == (["https://e/1"],)

    assert db.get_article_contents_by_urls([]) == []

    mock_cursor.fetchall.return_value = [("https://e/2", "body")]
    assert db.get_article_contents_for_image_seed(7) == [("https://e/2", "body")]
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "make_interval(days => %s)" in sql and params == (7,)
