# coding=utf-8
"""Lazy image update pipeline: scan, single-flight, save, apply, stop."""

import re
import threading
import time
from concurrent.futures import Future
from unittest.mock import MagicMock

from news.crawler import Crawler, OutputStyle
from news.downloader import DownloadRequest, DownloadResponse

CFG = {"app": {"timezone": "Asia/Shanghai"},
       "crawler": {"max_workers": 2, "timeout": 5, "max_retry": 1},
       "storage": {"local": {"data_path": "output"}}}


class FakeStorage:
    def __init__(self, fail_save=False):
        self.saved = {}
        self.save_calls = []
        self.fail_save = fail_save

    def save(self, data, path, content_type=""):
        self.save_calls.append((path, content_type))
        if self.fail_save:
            raise RuntimeError("storage down")
        self.saved[path] = data
        return path

    def exists(self, key):
        return key in self.saved


class FakeCursor:
    def __init__(self, pg):
        self.pg = pg
        self._last = ""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.pg.executed.append((sql, params))
        self._last = sql

    def fetchall(self):
        if "updated_at >=" in self._last:
            return list(self.pg.scan_rows)
        return []

    def fetchone(self):
        return None


class FakeConn:
    def __init__(self, pg):
        self.pg = pg

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return FakeCursor(self.pg)


class FakePg:
    def __init__(self, scan_rows=None, due=None, failure_urls=None,
                 find_ids=None, apply_return=True, apply_error_on=None):
        self.scan_rows = list(scan_rows or [])
        self.due = list(due or [])
        self.failure_urls = set(failure_urls or set())
        self.find_ids = list(find_ids or [])
        self.apply_return = apply_return
        self.apply_error_on = set(apply_error_on or set())
        self.executed = []
        self.pending_calls = []
        self.find_calls = []
        self.recorded = []
        self.retried = []
        self.completed = []
        self.applications = []

    def get_conn(self):
        return FakeConn(self)

    def get_pending_failures(self, task_type=None, limit=None,
                             backoff_base_minutes=60):
        self.pending_calls.append((task_type, limit, backoff_base_minutes))
        return list(self.due)

    def list_failure_urls(self, task_type, statuses=("pending", "failed")):
        return set(self.failure_urls)

    def find_articles_by_image_urls(self, urls):
        self.find_calls.append(list(urls))
        return list(self.find_ids)

    def record_failure(self, task_type, context, max_retry=3):
        self.recorded.append((task_type, context, max_retry))
        return len(self.recorded)

    def mark_failure_retried(self, task_id, error="", error_kind=""):
        self.retried.append((task_id, error, error_kind))

    def mark_failure_completed(self, task_id):
        self.completed.append(task_id)

    def apply_image_updates(self, article_id, mapping, image_storage):
        self.applications.append((article_id, dict(mapping), image_storage))
        if article_id in self.apply_error_on:
            raise RuntimeError("apply failed")
        return self.apply_return


class FakeImageDownloader:
    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.requests = []
        self.futures = {}

    def submit(self, req):
        self.requests.append(req)
        fut = Future()
        self.futures[req.url] = fut
        if req.url in self.responses:
            res = self.responses[req.url]
            if isinstance(res, BaseException):
                raise res
            fut.set_result(res)
        return fut


def _crawler(pg, **cfg):
    base = {**CFG, **cfg}
    c = Crawler(base, pg_db=pg)
    return c


def test_web_resolve_anchored_single_pass_idempotent():
    from web.news import _resolve_image_paths

    md = ("![a](news/2026-12-21/images/a.jpg) ![b](images/old.jpg) "
          "![c](https://cdn/x/images/y.jpg) ![d](/media/news/a.jpg)")
    out = _resolve_image_paths(md, "2026-12-20 10:00:00")
    assert "/media/news/2026-12-21/images/a.jpg" in out
    assert "/media/news/2026-12-20/images/old.jpg" in out
    assert "https://cdn/x/images/y.jpg" in out
    assert "![d](/media/news/a.jpg)" in out
    assert _resolve_image_paths(out, "2026-12-20 10:00:00") == out


def test_web_resolve_html_src_and_datetime():
    from datetime import datetime
    from web.news import _resolve_image_paths

    md = ('<img src="news/2026-12-21/images/a.jpg">'
          '<img src="images/old.png">'
          '<img src="//cdn/x/images/y.jpg">')
    out = _resolve_image_paths(md, datetime(2026, 12, 20, 8, 0, 0))
    assert '/media/news/2026-12-21/images/a.jpg' in out
    assert '/media/news/2026-12-20/images/old.png' in out
    assert '//cdn/x/images/y.jpg' in out
    assert _resolve_image_paths(out, "2026-12-20") == out


def test_update_images_disabled_is_noop(monkeypatch):
    pg = FakePg()
    c = _crawler(pg, crawler={"download_images": False})
    fake = FakeImageDownloader()
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images()
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert pg.executed == [] and pg.pending_calls == []
    assert fake.requests == []
    c.stop()


def test_update_images_same_url_two_articles_single_download_and_save(monkeypatch):
    pg = FakePg(scan_rows=[
        (1, "https://e/a1", "![img](https://cdn/x.jpg)", None),
        (2, "https://e/a2", '<img src="https://cdn/x.jpg">', None),
    ])
    c = _crawler(pg)
    storage = FakeStorage()
    fake = FakeImageDownloader({
        "https://cdn/x.jpg": DownloadResponse(
            ok=True, content=b"img-bytes", content_type="image/png"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)

    assert len(fake.requests) == 1
    req = fake.requests[0]
    assert req.kind == "image" and req.url == "https://cdn/x.jpg"
    assert req.referer in ("https://e/a1", "https://e/a2")
    assert len(storage.save_calls) == 1
    saved_path = next(iter(storage.saved))
    assert re.match(r"^news/\d{4}-\d{2}-\d{2}/images/x\.jpg$", saved_path)
    assert storage.saved[saved_path] == b"img-bytes"
    assert sorted(a[0] for a in pg.applications) == [1, 2]
    for aid, mapping, st in pg.applications:
        assert mapping == {"https://cdn/x.jpg": saved_path}
        assert st is storage
    assert res == {"scanned": 1, "downloaded": 1, "failed": 0, "applied": 2}
    assert pg.recorded == [] and pg.retried == [] and pg.completed == []
    # scan SQL: updated_at window + wide ILIKE prefilter
    scan_sql, scan_params = pg.executed[0]
    assert "updated_at >=" in scan_sql
    assert params_has_days(scan_params, 7)
    assert scan_sql.count("ILIKE") == 3
    c.stop()


def params_has_days(params, days):
    return list(params) == [days]


def test_update_images_blocked_excludes_unclaimed_but_jobs_win(monkeypatch):
    due_url = "https://cdn/due.jpg"
    blocked_url = "https://cdn/blocked.jpg"
    pg = FakePg(
        scan_rows=[(1, "https://e/a",
                    f"![a]({blocked_url}) ![b]({due_url})", None)],
        due=[{"id": 22, "context": {
            "url": due_url, "target_dir": "news/2026-12-10/images",
            "article_url": "https://e/a"}}],
        failure_urls={blocked_url, due_url},
    )
    c = _crawler(pg)
    storage = FakeStorage()
    fake = FakeImageDownloader({
        due_url: DownloadResponse(ok=True, content=b"d",
                                  content_type="image/jpeg"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)

    assert [r.url for r in fake.requests] == [due_url]
    assert pg.pending_calls[0][0] == "image_download"
    assert res["scanned"] == 2 and res["downloaded"] == 1
    assert res["failed"] == 0 and res["applied"] == 1
    saved_path = next(iter(storage.saved))
    assert saved_path == "news/2026-12-10/images/due.jpg"
    assert pg.applications[0][1] == {due_url: saved_path}
    assert pg.completed == [22]
    assert pg.recorded == [] and pg.retried == []
    c.stop()


def test_update_images_due_task_success_uses_batch_ref_query(monkeypatch):
    url = "https://cdn/only-due.jpg"
    pg = FakePg(
        scan_rows=[],
        due=[{"id": 40, "context": {
            "url": url, "target_dir": "news/2026-12-11/images",
            "article_url": "https://e/old"}}],
        find_ids=[7],
    )
    c = _crawler(pg)
    storage = FakeStorage()
    fake = FakeImageDownloader({
        url: DownloadResponse(ok=True, content=b"img",
                              content_type="image/jpeg"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)

    assert pg.find_calls == [[url]]  # one batch query for due tasks
    assert pg.applications and pg.applications[0][0] == 7
    assert pg.applications[0][1] == {
        url: "news/2026-12-11/images/only-due.jpg"}
    assert pg.completed == [40]
    assert res["downloaded"] == 1 and res["applied"] == 1
    c.stop()


def test_update_images_due_task_failure_marks_retried_real_error(monkeypatch):
    url = "https://cdn/due-fail.jpg"
    pg = FakePg(
        scan_rows=[(1, "https://e/a", f"![x]({url})", None)],
        due=[{"id": 30, "context": {
            "url": url, "target_dir": "news/2026-12-12/images",
            "article_url": "https://e/a"}}],
    )
    c = _crawler(pg)
    storage = FakeStorage()
    fake = FakeImageDownloader({
        url: DownloadResponse(ok=False, error="HTTP 500", error_kind="http_5xx"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)

    assert res == {"scanned": 1, "downloaded": 0, "failed": 1, "applied": 0}
    assert pg.retried == [(30, "HTTP 500", "http_5xx")]
    assert pg.completed == [] and pg.recorded == []
    assert pg.applications == []
    c.stop()


def test_update_images_due_task_proxy_error_propagates_kind(monkeypatch):
    url = "https://cdn/proxy-fail.jpg"
    pg = FakePg(
        scan_rows=[],
        due=[{"id": 60, "context": {
            "url": url, "target_dir": "news/2026-12-12/images",
            "article_url": "https://e/a"}}],
    )
    c = _crawler(pg)
    fake = FakeImageDownloader({
        url: DownloadResponse(ok=False, error="proxy down",
                              error_kind="proxy_error"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=FakeStorage())
    assert res["failed"] == 1
    assert pg.retried == [(60, "proxy down", "proxy_error")]
    c.stop()


def test_update_images_apply_failure_keeps_due_task_pending(monkeypatch):
    url = "https://cdn/apply-fail.jpg"
    pg = FakePg(
        scan_rows=[(5, "https://e/a", f"![x]({url})", None)],
        due=[{"id": 31, "context": {
            "url": url, "target_dir": "news/2026-12-12/images",
            "article_url": "https://e/a"}}],
        find_ids=[5],
        apply_error_on={5},
    )
    c = _crawler(pg)
    storage = FakeStorage()
    fake = FakeImageDownloader({
        url: DownloadResponse(ok=True, content=b"img",
                              content_type="image/jpeg"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)

    assert res["downloaded"] == 1 and res["applied"] == 0
    assert pg.completed == [] and pg.retried == []
    assert pg.find_calls == [[url]]
    c.stop()


def test_update_images_invalid_placeholder_url_records_failure(monkeypatch):
    pg = FakePg(scan_rows=[
        (1, "https://e/a", '<img src="article.coverUrl">', None)])
    c = _crawler(pg)
    storage = FakeStorage()
    # Use the real image Downloader: invalid URL fails fast without threads
    res = c.update_images(image_storage=storage)

    assert res == {"scanned": 1, "downloaded": 0, "failed": 1, "applied": 0}
    assert pg.recorded and pg.recorded[0][0] == "image_download"
    ctx = pg.recorded[0][1]
    assert ctx["url"] == "article.coverUrl"
    assert re.match(r"^news/\d{4}-\d{2}-\d{2}/images$", ctx["target_dir"])
    assert ctx["article_url"] == "https://e/a"
    c.stop()


def test_update_images_due_task_invalid_url_marks_retried_with_error(monkeypatch):
    pg = FakePg(
        scan_rows=[],
        due=[{"id": 50, "context": {
            "url": "article.coverUrl", "target_dir": "news/2026-12-12/images",
            "article_url": "https://e/a"}}],
    )
    c = _crawler(pg)
    fake = FakeImageDownloader({
        "article.coverUrl": DownloadResponse(
            ok=False, error="invalid url: article.coverUrl",
            error_kind="invalid_url"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=FakeStorage())
    assert res["failed"] == 1 and res["applied"] == 0
    assert fake.requests[0].url == "article.coverUrl"
    assert pg.retried == [(50, "invalid url: article.coverUrl", "invalid_url")]
    c.stop()


def test_update_images_save_failure_records_failure(monkeypatch):
    url = "https://cdn/img.jpg"
    pg = FakePg(scan_rows=[(1, "https://e/a", f"![x]({url})", None)])
    c = _crawler(pg)
    storage = FakeStorage(fail_save=True)
    fake = FakeImageDownloader({
        url: DownloadResponse(ok=True, content=b"img",
                              content_type="image/jpeg"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    monkeypatch.setattr("news.crawler.time.sleep", lambda s: None)
    res = c.update_images(image_storage=storage)

    assert res == {"scanned": 1, "downloaded": 0, "failed": 1, "applied": 0}
    assert len(storage.save_calls) == 3  # 3 save attempts
    assert pg.recorded and pg.recorded[0][0] == "image_download"
    ctx = pg.recorded[0][1]
    assert ctx["url"] == url and ctx["article_url"] == "https://e/a"
    assert ctx["error_kind"] == "image_save_failed" and ctx["error"]
    assert pg.completed == [] and pg.applications == []
    c.stop()


def test_update_images_due_task_save_failure_marks_image_save_failed(monkeypatch):
    url = "https://cdn/due-save-fail.jpg"
    pg = FakePg(
        scan_rows=[],
        due=[{"id": 70, "context": {
            "url": url, "target_dir": "news/2026-12-12/images",
            "article_url": "https://e/a"}}],
    )
    c = _crawler(pg)
    storage = FakeStorage(fail_save=True)
    fake = FakeImageDownloader({
        url: DownloadResponse(ok=True, content=b"img",
                              content_type="image/jpeg"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    monkeypatch.setattr("news.crawler.time.sleep", lambda s: None)
    res = c.update_images(image_storage=storage)

    assert res["failed"] == 1
    assert pg.retried and pg.retried[0][0] == 70
    assert pg.retried[0][2] == "image_save_failed"
    assert pg.retried[0][1]
    assert pg.completed == []
    c.stop()


def test_update_images_stop_does_not_apply(monkeypatch):
    url = "https://cdn/slow.jpg"
    pg = FakePg(scan_rows=[(1, "https://e/a", f"![x]({url})", None)])
    ev = threading.Event()
    c = Crawler(CFG, pg_db=pg, stop_event=ev)
    storage = FakeStorage()
    fake = FakeImageDownloader()  # future stays pending
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    result_box = {}
    t = threading.Thread(
        target=lambda: result_box.setdefault(
            "res", c.update_images(image_storage=storage)))
    t.start()
    deadline = time.monotonic() + 2
    while not fake.requests and time.monotonic() < deadline:
        time.sleep(0.005)
    assert fake.requests
    ev.set()
    t.join(2)
    assert not t.is_alive()
    assert result_box["res"]["applied"] == 0
    # late callback after stop is discarded
    fake.futures[url].set_result(
        DownloadResponse(ok=True, content=b"late", content_type="image/jpeg"))
    time.sleep(0.05)
    assert pg.applications == [] and pg.completed == []
    assert pg.retried == [] and pg.recorded == []
    assert storage.saved == {}
    c.stop()


def test_update_images_article_urls_force_scans_only_those(monkeypatch):
    pg = FakePg(scan_rows=[
        (1, "https://e/a", "![x](https://cdn/x.jpg)", None)])
    c = _crawler(pg)
    storage = FakeStorage()
    fake = FakeImageDownloader({
        "https://cdn/x.jpg": DownloadResponse(
            ok=True, content=b"img", content_type="image/jpeg"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(
        article_urls=["https://e/a?utm_source=x"], force=True,
        image_storage=storage)

    assert res["downloaded"] == 1 and res["applied"] == 1
    scan_sql, scan_params = pg.executed[0]
    assert "url = ANY(%s)" in scan_sql
    assert scan_params[1] == ["https://e/a"]
    # force + explicit article_urls skips pending-claim/blocked queries
    assert pg.pending_calls == []
    c.stop()


def test_get_image_downloader_config_and_http_channel():
    c = Crawler({**CFG, "crawler": {"image_max_workers": 3}})
    try:
        dl = c._get_image_downloader()
        assert dl._kind == "image" and dl._max_workers == 3
        assert dl.resolve_channel(
            "https://www.huxiu.com/a.jpg", kind="image") == "http"
    finally:
        c.stop()


def test_fetch_with_local_images_replaces_with_relative_paths(monkeypatch):
    from concurrent.futures import Future
    from news.downloader import DownloadResponse

    pg = FakePg()
    c = _crawler(pg)

    class MainDL:
        def submit(self, req):
            fut = Future()
            fut.set_result(DownloadResponse(ok=True, html="<html>real</html>"))
            return fut

    class Parser:
        def parse(self, source_id, html, url=""):
            return {
                "markdown": "![x](https://cdn/a.png) ![y](images/already.jpg)",
                "title": "T", "author": "", "published_at": "",
                "summary": "", "category": "", "tags": [],
            }

    monkeypatch.setattr(c, "_get_main_downloader", lambda: MainDL())
    monkeypatch.setattr(c, "parser", Parser())
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    fake_img = FakeImageDownloader({
        "https://cdn/a.png": DownloadResponse(
            ok=True, content=b"img", content_type="image/png"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake_img)
    storage = FakeStorage()
    persisted = []
    monkeypatch.setattr(c, "persist", lambda item, output_style:
                        persisted.append((item, output_style)))

    c.fetch_with_local_images(
        "https://e/a", OutputStyle.MARKDOWN, image_storage=storage)

    assert persisted and persisted[0][1] == OutputStyle.MARKDOWN
    assert persisted[0][0].content == \
        "![x](images/a.png) ![y](images/already.jpg)"
    assert list(storage.saved) == [next(iter(storage.saved))]
    saved = next(iter(storage.saved))
    assert saved.startswith("news/") and saved.endswith("/images/a.png")
    assert pg.recorded == [] and pg.pending_calls == []
    c.stop()


def test_fetch_with_local_images_failure_writes_no_failure_record(monkeypatch):
    from concurrent.futures import Future
    from news.downloader import DownloadResponse

    pg = FakePg()
    c = _crawler(pg)

    class MainDL:
        def submit(self, req):
            fut = Future()
            fut.set_result(DownloadResponse(ok=True, html="<html>real</html>"))
            return fut

    class Parser:
        def parse(self, source_id, html, url=""):
            return {
                "markdown": "![x](https://cdn/fail.png)",
                "title": "T", "author": "", "published_at": "",
                "summary": "", "category": "", "tags": [],
            }

    monkeypatch.setattr(c, "_get_main_downloader", lambda: MainDL())
    monkeypatch.setattr(c, "parser", Parser())
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    fake_img = FakeImageDownloader({
        "https://cdn/fail.png": DownloadResponse(
            ok=False, error="HTTP 404"),
    })
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake_img)
    storage = FakeStorage()
    persisted = []
    monkeypatch.setattr(c, "persist", lambda item, output_style:
                        persisted.append(item))

    c.fetch_with_local_images(
        "https://e/a", OutputStyle.MARKDOWN, image_storage=storage)

    assert persisted[0].content == "![x](https://cdn/fail.png)"
    assert pg.recorded == [] and pg.retried == []
    assert storage.saved == {}
    c.stop()
