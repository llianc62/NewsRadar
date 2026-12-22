# coding=utf-8
import psycopg2
import pytest
from storage.postgres import PostgreSQL, ImageOriginRegistrationError


@pytest.mark.parametrize("partition,rows,old_state,expected", [
    ("hotlist", [("https://e/1", "![x](https://img/a.jpg)")], {},
     [("https://e/1", "![x](https://img/a.jpg)")]),
    ("rss", [("s", "g", "https://e/1", "new")], {},
     [("https://e/1", "new")]),
    ("rss", [("s", "g", "https://e/1", "new")], {("s", "g"): True},
     [("https://e/1", "new")]),
    ("rss", [("s", "g", "https://e/1", "same old")], {("s", "g"): False}, []),
    ("manual", [("https://e/1", "manual")], {}, [("https://e/1", "manual")]),
    ("fallback", [("https://e/1", "fb")], {}, [("https://e/1", "fb")]),
    ("rss", [], {}, []),
])
def test_origin_registration_contents_matrix(partition, rows, old_state, expected):
    assert PostgreSQL._origin_registration_contents(partition, rows, old_state) == expected


class _RecordingConn:
    def __init__(self, page_rows): self.page_rows = page_rows; self.exited = []
    def __enter__(self): return self
    def __exit__(self, et, ev, tb): self.exited.append(et); return False


def test_registration_failure_rolls_back_page_and_is_not_retried(monkeypatch):
    import storage.postgres as mod
    cur = object()
    calls = {"insert": 0}
    def fake_ev(cur, sql, batch, page_size=100, fetch=False):
        calls["insert"] += 1
        return [("https://e/1", "![x](https://img/a.jpg)")]
    def failing_register(cur, rows):
        raise ImageOriginRegistrationError("boom")
    monkeypatch.setattr(mod.psycopg2.extras, "execute_values", fake_ev)
    pg = PostgreSQL({"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p"})
    conn = _RecordingConn([])
    with pytest.raises(ImageOriginRegistrationError):
        pg._execute_batch_retry(cur, conn, "INSERT ... RETURNING url, content",
                                [("https://e/1",)], 100,
                                on_page_success=failing_register)
    assert calls["insert"] == 1
    assert conn.exited == [ImageOriginRegistrationError]


def test_register_rows_wraps_insert_error(monkeypatch):
    pg = PostgreSQL({"host": "h", "port": 5432, "database": "d",
                     "user": "u", "password": "p"})

    def boom(cur, items):
        raise psycopg2.Error("table missing")

    monkeypatch.setattr(pg, "_insert_image_origins", boom)
    with pytest.raises(ImageOriginRegistrationError):
        pg._register_rows(
            object(), "hotlist", [("https://e/1", "![x](https://img/a.jpg)")], {})


def test_register_rows_skips_insert_without_remote_urls(db, monkeypatch):
    called = []
    monkeypatch.setattr(db, "_insert_image_origins",
                        lambda cur, items: called.append(items) or 0)
    db._register_rows(object(), "hotlist", [("https://e/1", "plain text")], {})
    assert called == []


def test_query_rss_old_content_state(db, mock_cursor):
    mock_cursor.fetchall.return_value = [
        ("s", "g_empty", ""), ("s", "g_full", "old"), ("s", "g_null", None),
    ]
    rows = [("t", "s", "n", "rss", 4, 0, "u", "", 1, "g_empty", None, None,
             "", "", "", None, [], "local", "[]", None, None, None)]
    state = PostgreSQL._query_rss_old_content_state(mock_cursor, rows)
    assert state == {("s", "g_empty"): True, ("s", "g_full"): False,
                     ("s", "g_null"): True}
    sql, params = mock_cursor.execute.call_args[0][0], mock_cursor.execute.call_args[0][1]
    assert "source_id = ANY(%s) AND guid = ANY(%s)" in sql
    assert "source_type = 'rss' AND guid != ''" in sql
    assert params == (["s"], ["g_empty"])


def test_update_article_content_registers_urls(db, mock_cursor, monkeypatch):
    mock_cursor.rowcount = 1
    mock_cursor.fetchone.return_value = ("https://e/1",)
    captured = []
    monkeypatch.setattr(db, "_insert_image_origins",
                        lambda cur, items: captured.extend(items) or len(items))
    assert db.update_article_content(1, "![x](https://img/a.jpg)") is True
    assert captured == [("https://img/a.jpg", "https://e/1")]


def test_update_article_content_no_remote_urls_skips_insert(db, mock_cursor, monkeypatch):
    mock_cursor.rowcount = 1
    mock_cursor.fetchone.return_value = None
    called = []
    monkeypatch.setattr(db, "_insert_image_origins",
                        lambda cur, items: called.append(items) or 0)
    assert db.update_article_content(1, "plain text") is True
    assert called == []


def test_update_article_content_registration_error_propagates(db, mock_cursor, monkeypatch):
    mock_cursor.rowcount = 1
    mock_cursor.fetchone.return_value = ("https://e/1",)

    def boom(cur, items):
        raise psycopg2.Error("insert failed")

    monkeypatch.setattr(db, "_insert_image_origins", boom)
    with pytest.raises(ImageOriginRegistrationError):
        db.update_article_content(1, "![x](https://img/a.jpg)")
