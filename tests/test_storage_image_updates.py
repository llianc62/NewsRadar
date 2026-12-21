# coding=utf-8
"""Storage image update helpers: rewrite, apply, failure URLs, exists."""

import hashlib
from datetime import datetime

from storage.files import LocalStorage
from storage.postgres import PostgreSQL, rewrite_article_image_content


class FakeStorage:
    def __init__(self, keys):
        self.keys = set(keys)
        self.exists_calls = []

    def exists(self, key):
        self.exists_calls.append(key)
        return key in self.keys


# ── rewrite_article_image_content ─────────────────────────────────


def test_rewrite_anchors_and_legacy_exists(tmp_path):
    md = "![a](https://cdn/a.jpg) ![b](images/old.jpg) ![c](https://cdn/x/images/y.jpg)"
    mapping = {"https://cdn/a.jpg": "news/2026-12-21/images/a.jpg"}
    st = FakeStorage({"news/2026-12-21/images/old.jpg"})
    out, changed, unresolved = rewrite_article_image_content(md, mapping, st, ["2026-12-21"])
    assert changed and not unresolved
    assert "news/2026-12-21/images/a.jpg" in out
    assert "news/2026-12-21/images/old.jpg" in out
    assert "https://cdn/x/images/y.jpg" in out


def test_legacy_missing_is_unresolved_and_kept():
    md = "![b](images/missing.jpg)"
    out, changed, unresolved = rewrite_article_image_content(md, {}, FakeStorage(set()), ["2026-12-21"])
    assert out == md and not changed and unresolved


def test_rewrite_html_src_anchored_and_idempotent():
    md = '<img src="images/old.jpg"> <img src="/media/news/a.jpg"> <img src="//cdn/x/images/y.jpg">'
    st = FakeStorage({"news/2026-12-21/images/old.jpg"})
    out, changed, unresolved = rewrite_article_image_content(md, {}, st, ["2026-12-21"])
    assert changed and not unresolved
    assert '<img src="news/2026-12-21/images/old.jpg">' in out
    assert "/media/news/a.jpg" in out and "//cdn/x/images/y.jpg" in out
    # second pass is a no-op (dated path is not matched)
    out2, changed2, _ = rewrite_article_image_content(out, {}, st, ["2026-12-21"])
    assert out2 == out and not changed2


def test_rewrite_mapping_longest_url_first():
    md = "![a](https://cdn/a.jpg?x=1) ![b](https://cdn/a.jpg)"
    mapping = {
        "https://cdn/a.jpg": "news/2026-12-21/images/a.jpg",
        "https://cdn/a.jpg?x=1": "news/2026-12-21/images/a1.jpg",
    }
    out, changed, _ = rewrite_article_image_content(md, mapping, FakeStorage(set()), ["2026-12-21"])
    assert changed
    assert "news/2026-12-21/images/a1.jpg" in out
    assert "news/2026-12-21/images/a.jpg" in out
    assert "?x=1" not in out


def test_rewrite_candidate_dates_order():
    md = "![b](images/old.jpg)"
    st = FakeStorage({"news/2026-12-20/images/old.jpg", "news/2026-12-21/images/old.jpg"})
    out, changed, unresolved = rewrite_article_image_content(
        md, {}, st, ["2026-12-21", "2026-12-20"])
    assert changed and not unresolved
    assert out == "![b](news/2026-12-21/images/old.jpg)"
    assert st.exists_calls[0] == "news/2026-12-21/images/old.jpg"


# ── mark_failure_retried error persistence ─────────────────────────


def test_mark_failure_retried_binds_error_then_task_id():
    captured = {}

    class Cur:
        rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def execute(self, sql, params):
            captured.update(sql=sql, params=params)

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def cursor(self):
            return Cur()

    pg = PostgreSQL.__new__(PostgreSQL)
    pg.get_conn = lambda: Conn()
    pg.mark_failure_retried(7, "boom")
    assert captured["params"] == ("boom", 7)
    assert "jsonb_build_object('error', %s)" in captured["sql"]


# ── apply_image_updates ───────────────────────────────────────────


class _ScriptCursor:
    def __init__(self, select_row, history_rows):
        self.select_row = select_row
        self.history_rows = list(history_rows)
        self.calls = []
        self._last = ""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        self._last = sql

    def fetchone(self):
        if "FOR UPDATE" in self._last:
            return self.select_row
        return None

    def fetchall(self):
        if "failed_tasks" in self._last:
            return self.history_rows
        return []


class _FakeConn:
    def __init__(self, cur):
        self._cur = cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return self._cur

    def commit(self):
        pass

    def rollback(self):
        pass


def _make_pg(select_row, history_rows=()):
    cur = _ScriptCursor(select_row, history_rows)
    conn_calls = {"n": 0}

    def get_conn():
        conn_calls["n"] += 1
        return _FakeConn(cur)

    pg = PostgreSQL.__new__(PostgreSQL)
    pg.get_conn = get_conn
    return pg, cur, conn_calls


def _updates(cur):
    return [(sql, params) for sql, params in cur.calls
            if sql.strip().upper().startswith("UPDATE")]


def test_apply_image_updates_unresolved_does_not_bump_updated_at():
    updated_at = datetime(2026, 12, 21, 10, 0, 0)
    created_at = datetime(2026, 12, 20, 9, 0, 0)
    md = "![b](images/missing.jpg)"
    pg, cur, conn_calls = _make_pg((md, updated_at, created_at, "https://e/a"))
    result = pg.apply_image_updates(1, {}, FakeStorage(set()))
    assert result is False
    assert conn_calls["n"] == 1
    assert _updates(cur) == []
    assert all("updated_at = NOW()" not in sql for sql, _ in cur.calls)


def test_apply_image_updates_unresolved_with_change_skips_updated_at():
    updated_at = datetime(2026, 12, 21, 10, 0, 0)
    created_at = datetime(2026, 12, 20, 9, 0, 0)
    md = "![a](https://cdn/a.jpg) ![b](images/missing.jpg)"
    mapping = {"https://cdn/a.jpg": "news/2026-12-21/images/a.jpg"}
    pg, cur, conn_calls = _make_pg((md, updated_at, created_at, "https://e/a"))
    result = pg.apply_image_updates(1, mapping, FakeStorage(set()))
    assert result is True
    assert conn_calls["n"] == 1
    article_updates = [c for c in _updates(cur) if "UPDATE news_articles" in c[0]]
    assert len(article_updates) == 1
    assert "updated_at = NOW()" not in article_updates[0][0]
    expected = md.replace("https://cdn/a.jpg", "news/2026-12-21/images/a.jpg")
    assert article_updates[0][1] == (expected, 1)


def test_apply_image_updates_changed_refreshes_content_hash_same_tx():
    updated_at = datetime(2026, 12, 21, 10, 0, 0)
    created_at = datetime(2026, 12, 20, 9, 0, 0)
    md = "![a](https://cdn/a.jpg) ![b](images/old.jpg)"
    mapping = {"https://cdn/a.jpg": "news/2026-12-21/images/a.jpg"}
    st = FakeStorage({"news/2026-12-21/images/old.jpg"})
    pg, cur, conn_calls = _make_pg((md, updated_at, created_at, "https://e/a"))
    result = pg.apply_image_updates(9, mapping, st)
    assert result is True
    assert conn_calls["n"] == 1  # single transaction
    ups = _updates(cur)
    article_updates = [c for c in ups if "UPDATE news_articles" in c[0]]
    assert len(article_updates) == 1
    sql, params = article_updates[0]
    assert "updated_at = NOW()" in sql
    assert params[1] == 9
    new_content = params[0]
    assert "news/2026-12-21/images/a.jpg" in new_content
    assert "news/2026-12-21/images/old.jpg" in new_content
    expected_hash = hashlib.sha256(new_content[:4000].encode("utf-8")).hexdigest()
    distilled_updates = [c for c in ups if "UPDATE news_distilled" in c[0]]
    assert len(distilled_updates) == 1
    assert "content_hash" in distilled_updates[0][0]
    assert distilled_updates[0][1] == (expected_hash, "https://e/a")


def test_apply_image_updates_candidate_dates_include_history_target_dir():
    updated_at = datetime(2026, 12, 21, 10, 0, 0)
    created_at = datetime(2026, 12, 20, 9, 0, 0)
    md = "![b](images/hist.jpg)"
    st = FakeStorage({"news/2026-12-10/images/hist.jpg"})
    pg, cur, _ = _make_pg(
        (md, updated_at, created_at, "https://e/a"),
        history_rows=[("news/2026-12-10/images",)],
    )
    result = pg.apply_image_updates(3, {}, st)
    assert result is True
    # exists probes in documented order: updated_at, created_at, history
    assert st.exists_calls == [
        "news/2026-12-21/images/hist.jpg",
        "news/2026-12-20/images/hist.jpg",
        "news/2026-12-10/images/hist.jpg",
    ]
    hist_calls = [c for c in cur.calls if "failed_tasks" in c[0]]
    assert len(hist_calls) == 1
    sql, params = hist_calls[0]
    assert "image_download" in sql
    assert "target_dir" in sql
    # normalization itself is a change → updates content + updated_at
    article_updates = [c for c in _updates(cur) if "UPDATE news_articles" in c[0]]
    assert len(article_updates) == 1
    assert article_updates[0][1] == ("![b](news/2026-12-10/images/hist.jpg)", 3)
    assert "updated_at = NOW()" in article_updates[0][0]


def test_apply_image_updates_no_change_no_update():
    updated_at = datetime(2026, 12, 21, 10, 0, 0)
    created_at = datetime(2026, 12, 20, 9, 0, 0)
    md = "plain text with no images"
    pg, cur, _ = _make_pg((md, updated_at, created_at, "https://e/a"))
    result = pg.apply_image_updates(1, {"https://cdn/none.jpg": "news/2026-12-21/images/none.jpg"},
                                    FakeStorage(set()))
    assert result is False
    assert _updates(cur) == []
    assert not any("news_distilled" in sql for sql, _ in cur.calls)


def test_apply_image_updates_missing_article_returns_false():
    pg, cur, _ = _make_pg(None)
    assert pg.apply_image_updates(1, {}, FakeStorage(set())) is False
    assert _updates(cur) == []


# ── list_failure_urls / find_articles_by_image_urls ───────────────


class _CaptureCur:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows


def _pg_with_cursor(rows):
    cur = _CaptureCur(rows)

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return cur

    pg = PostgreSQL.__new__(PostgreSQL)
    pg.get_conn = lambda: Conn()
    return pg, cur


def test_list_failure_urls_returns_set():
    pg, cur = _pg_with_cursor([("https://e/a.jpg",), ("https://e/b.jpg",)])
    urls = pg.list_failure_urls("image_download")
    assert urls == {"https://e/a.jpg", "https://e/b.jpg"}
    assert isinstance(urls, set)
    sql, params = cur.calls[0]
    assert "failed_tasks" in sql
    assert "status = ANY" in sql
    assert params[0] == "image_download"
    assert list(params[1]) == ["pending", "failed"]


def test_find_articles_by_image_urls_single_batch_query():
    pg, cur = _pg_with_cursor([(1,), (2,)])
    ids = pg.find_articles_by_image_urls(["https://e/a.jpg", "https://e/b.jpg"])
    assert ids == [1, 2]
    assert len(cur.calls) == 1  # one batch query, not per-url
    sql, params = cur.calls[0]
    assert "unnest" in sql
    assert list(params[0]) == ["https://e/a.jpg", "https://e/b.jpg"]


def test_find_articles_by_image_urls_empty_input_no_query():
    pg, cur = _pg_with_cursor([])
    assert pg.find_articles_by_image_urls([]) == []
    assert cur.calls == []


# ── FileStorage.exists ────────────────────────────────────────────


def test_local_storage_exists(tmp_path):
    st = LocalStorage(str(tmp_path))
    assert st.exists("images/a.jpg") is False
    st.save(b"x", "images/a.jpg")
    assert st.exists("images/a.jpg") is True
    assert st.exists("images") is False  # directory is not a file
