# coding=utf-8
"""image_origins queue consumption: reconcile, download, storage_key, scope."""

import re
import threading
import time
from concurrent.futures import Future

from news.crawler import Crawler, OutputStyle
from news.downloader import DownloadResponse
from news.image_urls import image_url_hash

CFG = {"app": {"timezone": "Asia/Shanghai"},
       "crawler": {"max_workers": 2, "timeout": 5, "max_retry": 1},
       "storage": {"local": {"data_path": "output"}}}


class RecordingStorage:
    def __init__(self, keys=None, fail_save=False, list_returns_none=False):
        self.saved = {}
        self.save_calls = []
        self.fail_save = fail_save
        self.keys = list(keys or [])
        self.list_returns_none = list_returns_none
        self.list_calls = []

    def save(self, data, path, content_type=""):
        self.save_calls.append((path, content_type))
        if self.fail_save:
            raise RuntimeError("storage down")
        self.saved[path] = data
        return path

    def exists(self, key):
        return key in self.saved or key in self.keys

    def list_all_keys(self, prefix=""):
        self.list_calls.append(prefix)
        if self.list_returns_none:
            return None
        return list(self.keys)


class NoListStorage:
    def __init__(self):
        self.saved = {}

    def save(self, data, path, content_type=""):
        self.saved[path] = data
        return path

    def exists(self, key):
        return key in self.saved


class FakeImagePg:
    """No article-rewrite or old-scan methods: any legacy call raises."""

    def __init__(self, pending=None, failure_contexts=None, due=None,
                 origin_rows=None, mapped=None, article_contents=None,
                 fail_storage_key_hashes=None, set_key_result=True):
        self.pending = list(pending or [])
        self.failure_contexts = list(failure_contexts or [])
        self.due = list(due or [])
        self.origin_rows = list(origin_rows or [])
        self.mapped = list(mapped or [])
        self.article_contents = list(article_contents or [])
        self.fail_storage_key_hashes = set(fail_storage_key_hashes or set())
        self.set_key_result = set_key_result
        self.pending_calls = []
        self.due_calls = []
        self.origin_queries = []
        self.article_calls = []
        self.recorded = []
        self.recorded_urls = []
        self.retried = []
        self.completed = []
        self.bulk_completed = []
        self.storage_key_updates = []
        self.cleared = []
        self.mapped_calls = 0

    def get_pending_failures(self, task_type=None, limit=None,
                             backoff_base_minutes=60):
        self.due_calls.append((task_type, limit, backoff_base_minutes))
        return list(self.due)

    def list_failure_contexts(self, task_type, statuses=("pending", "failed")):
        return list(self.failure_contexts)

    def get_pending_image_origins(self):
        self.pending_calls.append(True)
        return list(self.pending)

    def get_image_origins_by_hashes(self, hashes):
        self.origin_queries.append(list(hashes))
        wanted = set(hashes)
        return [r for r in self.origin_rows
                if r.get("original_url_hash") in wanted]

    def get_article_contents_by_urls(self, urls):
        self.article_calls.append(list(urls))
        wanted = set(urls)
        return [(u, c) for u, c in self.article_contents if u in wanted]

    def record_image_urls(self, items):
        self.recorded_urls.extend(items)
        return len(items)

    def set_image_origin_storage_key(self, url_hash, storage_key):
        if url_hash in self.fail_storage_key_hashes:
            raise RuntimeError("set storage key failed")
        if not self.set_key_result:
            return False
        self.storage_key_updates.append((url_hash, storage_key))
        return True

    def clear_missing_image_origins(self, hashes):
        self.cleared.append(list(hashes))
        return len(hashes)

    def list_mapped_image_origins(self):
        self.mapped_calls += 1
        return list(self.mapped)

    def mark_failure_completed(self, task_id):
        self.completed.append(task_id)

    def mark_failure_retried(self, task_id, error="", error_kind=""):
        self.retried.append((task_id, error, error_kind))

    def mark_failures_completed(self, task_ids):
        self.bulk_completed.append(list(task_ids))

    def record_failure(self, task_type, context, max_retry=3):
        self.recorded.append((task_type, context, max_retry))
        return len(self.recorded)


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
    return Crawler(base, pg_db=pg)


def _ok():
    return DownloadResponse(ok=True, content=b"img", content_type="image/jpeg")


def _row(url="https://cdn/x.jpg", referer="https://e/1", storage_key=None):
    return {
        "original_url_hash": image_url_hash(url),
        "original_url": url,
        "referer": referer,
        "storage_key": storage_key,
    }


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
    pg = FakeImagePg()
    c = _crawler(pg, crawler={"download_images": False})
    storage = RecordingStorage()
    fake = FakeImageDownloader()
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert pg.pending_calls == [] and pg.due_calls == []
    assert storage.list_calls == [] and fake.requests == []
    c.stop()


def test_update_images_stopped_before_start_is_noop(monkeypatch):
    ev = threading.Event()
    ev.set()
    pg = FakeImagePg(pending=[_row()])
    c = Crawler(CFG, pg_db=pg, stop_event=ev)
    storage = RecordingStorage()
    fake = FakeImageDownloader()
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert pg.pending_calls == [] and storage.list_calls == []
    assert fake.requests == []


def test_update_images_pending_row_download_success(monkeypatch):
    pg = FakeImagePg(pending=[{
        "original_url_hash": "h1", "original_url": "https://cdn/x.jpg?a=1",
        "referer": "https://e/a1"}],
        failure_contexts=[], due=[])
    c = _crawler(pg)
    storage = RecordingStorage()
    fake = FakeImageDownloader({"https://cdn/x.jpg?a=1": DownloadResponse(
        ok=True, content=b"b", content_type="image/png")})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert res == {"scanned": 1, "downloaded": 1, "failed": 0, "applied": 1}
    assert fake.requests[0].url == "https://cdn/x.jpg?a=1"
    assert fake.requests[0].referer == "https://e/a1"
    saved = next(iter(storage.saved))
    assert pg.storage_key_updates == [("h1", saved)]
    assert saved.startswith("news/") and "/images/x.jpg" in saved
    assert pg.recorded == [] and pg.retried == []
    assert pg.completed == [] and pg.bulk_completed == []
    c.stop()


def test_update_images_pending_row_without_referer_sends_empty_referer(monkeypatch):
    pg = FakeImagePg(pending=[{
        "original_url_hash": "h1", "original_url": "https://cdn/x.jpg",
        "referer": ""}])
    c = _crawler(pg)
    fake = FakeImageDownloader({"https://cdn/x.jpg": _ok()})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    c.update_images(image_storage=RecordingStorage())
    assert fake.requests[0].referer == ""
    c.stop()


def test_update_images_save_failure_records_failure(monkeypatch):
    url = "https://cdn/img.jpg"
    pg = FakeImagePg(pending=[{
        "original_url_hash": "h1", "original_url": url,
        "referer": "https://e/a"}])
    c = _crawler(pg)
    storage = RecordingStorage(fail_save=True)
    fake = FakeImageDownloader({url: DownloadResponse(
        ok=True, content=b"img", content_type="image/jpeg")})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    monkeypatch.setattr("news.crawler.time.sleep", lambda s: None)
    res = c.update_images(image_storage=storage)

    assert res == {"scanned": 1, "downloaded": 0, "failed": 1, "applied": 0}
    assert len(storage.save_calls) == 3
    assert pg.recorded and pg.recorded[0][0] == "image_download"
    ctx = pg.recorded[0][1]
    assert ctx["url"] == url and ctx["article_url"] == "https://e/a"
    assert ctx["error_kind"] == "image_save_failed" and ctx["error"]
    assert ctx["target_dir"].startswith("news/") and ctx["target_dir"].endswith("/images")
    assert pg.storage_key_updates == [] and pg.completed == []
    c.stop()


def test_update_images_download_failure_records_failure(monkeypatch):
    url = "https://cdn/fail.jpg"
    pg = FakeImagePg(pending=[{
        "original_url_hash": "h1", "original_url": url,
        "referer": "https://e/a"}])
    c = _crawler(pg)
    fake = FakeImageDownloader({url: DownloadResponse(
        ok=False, error="timeout", error_kind="timeout")})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=RecordingStorage())
    assert res == {"scanned": 1, "downloaded": 0, "failed": 1, "applied": 0}
    ctx = pg.recorded[0][1]
    assert ctx["url"] == url and ctx["error"] == "timeout"
    assert ctx["error_kind"] == "timeout"
    assert pg.storage_key_updates == []
    c.stop()


def test_update_images_success_marks_all_same_url_failures_completed(monkeypatch):
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    pg = FakeImagePg(
        pending=[{"original_url_hash": h, "original_url": url,
                  "referer": "https://e/1"}],
        failure_contexts=[
            {"id": 1, "context": {"url": "//cdn/x.jpg"}},
            {"id": 2, "context": {"url": url + "#frag"}},
        ],
        due=[
            {"id": 1, "context": {"url": "//cdn/x.jpg"}},
            {"id": 2, "context": {"url": url + "#frag"}},
        ],
        origin_rows=[_row(url, storage_key=None)],
    )
    c = _crawler(pg)
    fake = FakeImageDownloader({url: _ok()})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=RecordingStorage())
    assert len(fake.requests) == 1 and fake.requests[0].url == url
    assert pg.bulk_completed == [[1, 2]]
    assert pg.completed == [] and pg.recorded == [] and pg.retried == []
    assert res == {"scanned": 1, "downloaded": 1, "failed": 0, "applied": 1}
    c.stop()


def test_update_images_unnormalized_failure_blocks_pending_until_due(monkeypatch):
    # Legacy failed_tasks URL (// form) blocks the normalized pending row
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    blocked_pg = FakeImagePg(
        pending=[{"original_url_hash": h, "original_url": url,
                  "referer": "https://e/1"}],
        failure_contexts=[{"id": 5, "context": {"url": "//cdn/x.jpg"}}],
        due=[],
    )
    c = _crawler(blocked_pg)
    fake = FakeImageDownloader({url: _ok()})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=RecordingStorage())
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert fake.requests == [] and blocked_pg.completed == []
    c.stop()

    # Once due, it is unblocked and downloads once
    due_pg = FakeImagePg(
        pending=[{"original_url_hash": h, "original_url": url,
                  "referer": "https://e/1"}],
        failure_contexts=[{"id": 5, "context": {"url": "//cdn/x.jpg"}}],
        due=[{"id": 5, "context": {"url": "//cdn/x.jpg"}}],
        origin_rows=[_row(url, storage_key=None)],
    )
    c2 = _crawler(due_pg)
    fake2 = FakeImageDownloader({url: _ok()})
    monkeypatch.setattr(c2, "_get_image_downloader", lambda: fake2)
    res2 = c2.update_images(image_storage=RecordingStorage())
    assert len(fake2.requests) == 1
    assert res2["downloaded"] == 1 and res2["applied"] == 1
    assert due_pg.bulk_completed == [[5]]
    c2.stop()


def test_update_images_amp_encoded_failure_blocks_pending(monkeypatch):
    url = "https://cdn/x.jpg?a=1&b=2"
    h = image_url_hash(url)
    pg = FakeImagePg(
        pending=[{"original_url_hash": h, "original_url": url,
                  "referer": "https://e/1"}],
        failure_contexts=[{"id": 6, "context": {
            "url": "https://cdn/x.jpg?a=1&amp;b=2"}}],
        due=[],
    )
    c = _crawler(pg)
    fake = FakeImageDownloader({url: _ok()})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=RecordingStorage())
    assert res["scanned"] == 0 and fake.requests == []
    c.stop()


def test_update_images_due_task_row_already_mapped_marks_completed(monkeypatch):
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    key = "news/2026-12-22/images/x.jpg"
    pg = FakeImagePg(
        pending=[],
        failure_contexts=[{"id": 9, "context": {"url": url}}],
        due=[{"id": 9, "context": {"url": url}}],
        origin_rows=[_row(url, storage_key=key)],
        mapped=[(h, key)],
    )
    c = _crawler(pg)
    storage = RecordingStorage(keys=[key])
    fake = FakeImageDownloader({url: _ok()})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert pg.origin_queries == [[h]]
    assert pg.completed == [9] and fake.requests == []
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert pg.storage_key_updates == []
    c.stop()


def test_update_images_due_task_no_origin_row_is_ignored(monkeypatch):
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    pg = FakeImagePg(
        pending=[],
        failure_contexts=[{"id": 9, "context": {"url": url}}],
        due=[{"id": 9, "context": {"url": url}}],
        origin_rows=[],
    )
    c = _crawler(pg)
    fake = FakeImageDownloader({url: _ok()})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=RecordingStorage())
    assert pg.origin_queries == [[h]]
    assert fake.requests == [] and pg.completed == []
    assert pg.recorded == [] and res["scanned"] == 0
    c.stop()


def test_update_images_due_task_invalid_url_marks_completed(monkeypatch):
    pg = FakeImagePg(due=[{"id": 50, "context": {
        "url": "article.coverUrl", "target_dir": "news/2026-12-12/images",
        "article_url": "https://e/a"}}])
    c = _crawler(pg)
    fake = FakeImageDownloader({})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=RecordingStorage())
    assert res["failed"] == 0 and fake.requests == []
    assert pg.completed == [50] and pg.retried == []
    assert pg.origin_queries == []
    c.stop()


def test_update_images_set_storage_key_failure_not_applied(monkeypatch):
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    pg = FakeImagePg(
        pending=[{"original_url_hash": h, "original_url": url,
                  "referer": "https://e/1"}],
        fail_storage_key_hashes={h},
    )
    c = _crawler(pg)
    fake = FakeImageDownloader({url: _ok()})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=RecordingStorage())
    assert res == {"scanned": 1, "downloaded": 1, "failed": 0, "applied": 0}
    assert pg.storage_key_updates == []
    assert pg.bulk_completed == [] and pg.completed == []
    c.stop()


def test_update_images_reconcile_missing_then_redownload(monkeypatch):
    url = "https://cdn/old.jpg"
    h = image_url_hash(url)
    old_key = "news/2026-12-20/images/old.jpg"
    pg = FakeImagePg(
        pending=[{"original_url_hash": h, "original_url": url,
                  "referer": "https://e/1"}],
        mapped=[(h, old_key)],
    )
    storage = RecordingStorage(keys=["news/2026-12-20/images/other.jpg"])
    fake = FakeImageDownloader({url: _ok()})
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)

    assert storage.list_calls == ["news/"]
    assert pg.cleared == [[h]]
    assert len(fake.requests) == 1 and fake.requests[0].url == url
    saved = next(iter(storage.saved))
    assert pg.storage_key_updates == [(h, saved)]
    assert saved != old_key
    assert res == {"scanned": 1, "downloaded": 1, "failed": 0, "applied": 1}
    c.stop()


def test_update_images_reconcile_healthy_not_cleared_or_redownloaded(monkeypatch):
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    key = "news/2026-12-22/images/x.jpg"
    pg = FakeImagePg(pending=[], mapped=[(h, key)])
    storage = RecordingStorage(keys=[key])
    fake = FakeImageDownloader({url: _ok()})
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert pg.cleared == [] and fake.requests == []
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    c.stop()


def test_update_images_reconcile_list_failure_does_not_clear(monkeypatch):
    key = "news/2026-12-22/images/x.jpg"
    pg = FakeImagePg(pending=[], mapped=[("h1", key)])
    storage = RecordingStorage(list_returns_none=True)
    fake = FakeImageDownloader()
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert storage.list_calls == ["news/"]
    assert pg.cleared == [] and pg.storage_key_updates == []
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    c.stop()


def test_update_images_reconcile_skipped_without_list_all_keys(monkeypatch):
    key = "news/2026-12-22/images/x.jpg"
    pg = FakeImagePg(pending=[], mapped=[("h1", key)])
    storage = NoListStorage()
    fake = FakeImageDownloader()
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert pg.cleared == [] and pg.mapped_calls == 0
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    c.stop()


def test_update_images_full_round_force_is_ignored(monkeypatch, caplog):
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    mapped_key = "news/2026-12-22/images/mapped.jpg"
    pg = FakeImagePg(
        pending=[{"original_url_hash": h, "original_url": url,
                  "referer": "https://e/1"}],
        failure_contexts=[{"id": 5, "context": {"url": url}}],
        due=[],
        mapped=[("h_mapped", mapped_key)],
    )
    storage = RecordingStorage(keys=[mapped_key])
    fake = FakeImageDownloader({url: _ok()})
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(force=True, image_storage=storage)
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert fake.requests == [] and pg.completed == []
    assert any("force" in r.message for r in caplog.records)
    c.stop()


def test_update_images_scoped_grab_registers_and_skips_reconcile(monkeypatch):
    article = "https://e/a"
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    old_key = "news/2026-12-21/images/x.jpg"
    pg = FakeImagePg(
        article_contents=[(article, "![x](//cdn/x.jpg)")],
        origin_rows=[_row(url, referer=article, storage_key=old_key)],
    )
    storage = RecordingStorage(keys=[])
    fake = FakeImageDownloader({url: _ok()})
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(
        article_urls=[article + "?utm_source=x"], force=True,
        image_storage=storage)

    assert pg.article_calls == [[article]]
    assert pg.recorded_urls == [("//cdn/x.jpg", article)]
    assert storage.list_calls == [] and pg.mapped_calls == 0
    assert pg.due_calls == [] and pg.pending_calls == []
    assert len(fake.requests) == 1
    assert fake.requests[0].url == url and fake.requests[0].referer == article
    saved = next(iter(storage.saved))
    assert pg.storage_key_updates == [(h, saved)]
    assert res == {"scanned": 1, "downloaded": 1, "failed": 0, "applied": 1}
    c.stop()


def test_update_images_scoped_without_force_skips_mapped(monkeypatch):
    article = "https://e/a"
    url = "https://cdn/x.jpg"
    pg = FakeImagePg(
        article_contents=[(article, "![x](//cdn/x.jpg)")],
        origin_rows=[_row(url, referer=article,
                          storage_key="news/2026-12-21/images/x.jpg")],
    )
    storage = RecordingStorage()
    fake = FakeImageDownloader({url: _ok()})
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(article_urls=[article], image_storage=storage)
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert fake.requests == [] and storage.list_calls == []
    c.stop()


def test_update_images_scoped_no_remote_urls_sends_no_request(monkeypatch):
    article = "https://e/a"
    pg = FakeImagePg(article_contents=[(article, "plain text")])
    storage = RecordingStorage()
    fake = FakeImageDownloader({})
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(article_urls=[article], image_storage=storage)
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert pg.recorded_urls == [] and fake.requests == []
    assert storage.list_calls == []
    c.stop()


def test_update_images_scoped_article_not_found_sends_no_request(monkeypatch):
    pg = FakeImagePg(article_contents=[])
    storage = RecordingStorage()
    fake = FakeImageDownloader({})
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(
        article_urls=["https://e/missing"], image_storage=storage)
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert fake.requests == [] and storage.list_calls == []
    c.stop()


def test_update_images_stop_does_not_update_mapping(monkeypatch):
    url = "https://cdn/slow.jpg"
    h = image_url_hash(url)
    pg = FakeImagePg(pending=[{
        "original_url_hash": h, "original_url": url,
        "referer": "https://e/a"}])
    ev = threading.Event()
    c = Crawler(CFG, pg_db=pg, stop_event=ev)
    storage = RecordingStorage()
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
    fake.futures[url].set_result(
        DownloadResponse(ok=True, content=b"late", content_type="image/jpeg"))
    time.sleep(0.05)
    assert pg.storage_key_updates == [] and pg.completed == []
    assert pg.bulk_completed == [] and pg.retried == [] and pg.recorded == []
    assert storage.saved == {}
    c.stop()


def test_extract_image_urls_skips_fenced_code_and_invalid():
    md = "![](https://x/b.jpg)\n\n```html\n<img src=\"https://x/a.jpg\">\n```\n\n<img src=\"article.coverUrl\">"
    assert Crawler._extract_image_urls(md) == ["https://x/b.jpg"]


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

    pg = FakeImagePg()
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
    storage = RecordingStorage()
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

    pg = FakeImagePg()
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
    storage = RecordingStorage()
    persisted = []
    monkeypatch.setattr(c, "persist", lambda item, output_style:
                        persisted.append(item))

    c.fetch_with_local_images(
        "https://e/a", OutputStyle.MARKDOWN, image_storage=storage)

    assert persisted[0].content == "![x](https://cdn/fail.png)"
    assert pg.recorded == [] and pg.retried == []
    assert storage.saved == {}
    c.stop()


def test_update_images_full_cycle_leaves_article_content_timestamps_hash_unchanged(monkeypatch):
    url = "https://cdn/x.jpg"
    h = image_url_hash(url)
    article = {
        "content": f"![x]({url})",
        "updated_at": "2026-12-22T10:00:00+08:00",
        "content_hash": "a" * 64,
    }
    snapshot = dict(article)

    class ArticlePg(FakeImagePg):
        def _mutate(self, *a, **k):
            article.update(content="rewritten", updated_at="now", content_hash="b")

        apply_image_updates = update_article_content = update_article_full = _mutate

    pg = ArticlePg(pending=[{
        "original_url_hash": h, "original_url": url,
        "referer": "https://e/1"}])
    c = _crawler(pg)
    monkeypatch.setattr(c, "_get_image_downloader",
                        lambda: FakeImageDownloader({url: _ok()}))
    res = c.update_images(image_storage=RecordingStorage())
    assert res == {"scanned": 1, "downloaded": 1, "failed": 0, "applied": 1}
    assert article == snapshot
    c.stop()
