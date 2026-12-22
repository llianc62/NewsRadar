# coding=utf-8
"""Crawler cooperative stop tests (daemon shutdown + Downloader lifecycle)."""
import threading
import time
from concurrent.futures import Future
from unittest.mock import MagicMock

import pytest

from news.crawler import Crawler, OutputStyle
from news.downloader import DownloadRequest, DownloadResponse
from news.models import NewsItem


def _make_crawler(stop_event=None):
    config = {
        "crawler": {
            "max_workers": 2, "timeout": 30, "max_retry": 3,
            "newsnow": {"enabled": True, "sources": []},
            "rss": {"enabled": True, "sources": []},
        },
        "storage": {"cloud": {}},
        "app": {"timezone": "UTC"},
    }
    return Crawler(config, stop_event=stop_event)


def _stopped():
    ev = threading.Event()
    ev.set()
    return ev


class _PendingDownloader:
    def __init__(self):
        self.requests = []
        self.futures = {}

    def submit(self, req):
        self.requests.append(req)
        fut = Future()
        self.futures[req.url] = fut
        return fut


# ── 检查点 ───────────────────────────────────────────────────────


def test_sync_stops_between_dbs(monkeypatch):
    """第一个 .db 处理完置位 → 第二个不再下载。"""
    ev = threading.Event()
    c = _make_crawler(stop_event=ev)

    storage = MagicMock()
    storage.list_objects.return_value = ["db/2026-01-01.db", "db/2026-01-02.db"]
    storage.download_to_temp.return_value = "/nonexistent/tmp.db"
    monkeypatch.setattr("storage.s3.S3Client.init_by_config", lambda cfg: storage)

    pg = MagicMock()
    pg.get_latest_cloud_sync_date.return_value = None
    monkeypatch.setattr(c, "_get_pg_db", lambda: pg)

    def read_db(_path):
        ev.set()          # 第一个文件处理完即收到关闭信号
        return []

    monkeypatch.setattr(c, "_read_sqlite_db", read_db)

    c.sync_from_cloud()

    assert storage.download_to_temp.call_count == 1


def test_content_retry_stops_between_tasks(monkeypatch):
    """逐任务粒度：第一条处理完置位 → 第二条不再收集。"""
    ev = threading.Event()
    c = _make_crawler(stop_event=ev)

    pg = MagicMock()
    pg.get_pending_failures.return_value = [
        {"id": 1, "context": {"url": "https://e/1"}},
        {"id": 2, "context": {"url": "https://e/2"}},
    ]

    def has_content(url):
        ev.set()
        return False

    pg.article_has_content.side_effect = has_content
    monkeypatch.setattr(c, "_get_pg_db", lambda: pg)

    candidates = c._retry_content_fetch_failures()

    assert [task_id for _, task_id in candidates] == [1]


def test_fetch_all_stop_before_submit_no_html_submitted(monkeypatch):
    """stop 已置位 → 不提交任何 HTML,不 persist,返回零计数。"""
    c = _make_crawler(stop_event=_stopped())
    calls = []

    class _FakeD:
        def submit(self, req):
            calls.append(req)

    class _SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", url="https://e/a")]

    persist = MagicMock()
    monkeypatch.setattr(c, "_get_source_runner", lambda: _SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: _FakeD())
    monkeypatch.setattr(c, "persist", persist)

    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert calls == [] and res["persisted"] == 0 and res["failed"] == 0
    persist.assert_not_called()


def test_fetch_all_stop_during_inflight_returns_without_persist(monkeypatch):
    """下载在途时 stop → fetch_all 及时返回;迟到回调丢弃不 persist。"""
    ev = threading.Event()
    c = _make_crawler(stop_event=ev)
    fake = _PendingDownloader()
    persist = MagicMock(return_value={"processed": 1, "skipped": 0})

    class _SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", url="https://e/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: _SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: fake)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    monkeypatch.setattr(c, "persist", persist)
    result_box = {}
    t = threading.Thread(
        target=lambda: result_box.setdefault(
            "res", c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)))
    t.start()
    deadline = time.monotonic() + 2
    while not fake.requests and time.monotonic() < deadline:
        time.sleep(0.005)
    assert fake.requests
    ev.set()
    t.join(2)
    assert not t.is_alive()
    assert result_box["res"]["persisted"] == 0
    fake.futures["https://e/a"].set_result(
        DownloadResponse(ok=True, html="<html>late</html>"))
    time.sleep(0.05)
    persist.assert_not_called()


def test_enrich_content_stop_does_not_hang(monkeypatch):
    """enrich_content 在途 stop 后立即返回,迟到回调不写回。"""
    ev = threading.Event()
    c = _make_crawler(stop_event=ev)
    fake = _PendingDownloader()
    monkeypatch.setattr(c, "_get_main_downloader", lambda: fake)
    item = NewsItem(title="t", source_id="s", url="https://e/a")
    t = threading.Thread(target=lambda: c.enrich_content(item), daemon=True)
    t.start()
    deadline = time.monotonic() + 2
    while not fake.requests and time.monotonic() < deadline:
        time.sleep(0.005)
    assert fake.requests
    ev.set()
    t.join(2)
    assert not t.is_alive()
    fake.futures["https://e/a"].set_result(
        DownloadResponse(ok=True, html="<html>late</html>"))
    time.sleep(0.05)
    assert item.content == ""


def test_update_images_stopped_before_start_is_noop(monkeypatch):
    """stop 已置位 → update_images 不扫 DB、不发请求。"""
    c = _make_crawler(stop_event=_stopped())
    pg = MagicMock()
    c._pg_db = pg
    fake = _PendingDownloader()
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)

    res = c.update_images()
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert fake.requests == []
    pg.get_pending_failures.assert_not_called()
    pg.get_pending_image_origins.assert_not_called()
    pg.get_conn.assert_not_called()


# ── Crawler.stop() / close() ────────────────────────────────────


def test_stop_shuts_downloader_pools():
    c = _make_crawler(stop_event=threading.Event())
    main_dl = MagicMock()
    image_dl = MagicMock()
    c._main_downloader = main_dl
    c._image_downloader = image_dl

    c.stop()

    main_dl.stop.assert_called_once()
    image_dl.stop.assert_called_once()
    assert c._main_downloader is None and c._image_downloader is None


def test_stop_closes_all_owned_resources_but_not_injected_pg_db():
    c = _make_crawler(stop_event=threading.Event())
    shared_pg = MagicMock()
    c._pg_db = shared_pg
    main_dl = c._main_downloader = MagicMock()
    image_dl = c._image_downloader = MagicMock()
    sqlite = c._sqlite = MagicMock()
    embedding_client = c._embedding_client = MagicMock()

    c.stop()

    main_dl.stop.assert_called_once()
    image_dl.stop.assert_called_once()
    sqlite.cleanup.assert_called_once()
    embedding_client.close.assert_called_once()
    shared_pg.close.assert_not_called()
    assert c._pg_db is shared_pg
    assert c._main_downloader is None
    assert c._image_downloader is None
    assert c._sqlite is None
    assert c._embedding_client is None


def test_close_closes_owned_resources():
    c = _make_crawler(stop_event=threading.Event())
    pg = c._pg_db = MagicMock()
    main_dl = c._main_downloader = MagicMock()
    image_dl = c._image_downloader = MagicMock()
    sqlite = c._sqlite = MagicMock()
    embedding_client = c._embedding_client = MagicMock()

    c.close()

    pg.close.assert_called_once()
    main_dl.close.assert_called_once()
    image_dl.close.assert_called_once()
    sqlite.cleanup.assert_called_once()
    embedding_client.close.assert_called_once()
    assert c._pg_db is None and c._main_downloader is None
    assert c._image_downloader is None and c._sqlite is None
    assert c._embedding_client is None


def test_stop_is_idempotent():
    c = _make_crawler(stop_event=threading.Event())
    main_dl = c._main_downloader = MagicMock()
    sqlite = c._sqlite = MagicMock()

    c.stop()
    c.stop()

    main_dl.stop.assert_called_once()
    sqlite.cleanup.assert_called_once()


def test_stop_concurrent_calls_clean_only_once():
    c = _make_crawler(stop_event=threading.Event())
    entered = threading.Event()
    release = threading.Event()
    main_dl = c._main_downloader = MagicMock()

    def slow_stop():
        entered.set()
        release.wait(1.0)

    main_dl.stop.side_effect = slow_stop
    sqlite = c._sqlite = MagicMock()

    t1 = threading.Thread(target=c.stop)
    t1.start()
    assert entered.wait(2), "第一个 stop() 未进入清理"
    c.stop()  # 第二个调用应立刻返回，不进入清理
    assert sqlite.cleanup.call_count == 0
    release.set()
    t1.join(5)
    assert not t1.is_alive()
    assert main_dl.stop.call_count == 1
    assert sqlite.cleanup.call_count == 1


def test_stop_isolates_step_errors():
    c = _make_crawler(stop_event=threading.Event())
    main_dl = c._main_downloader = MagicMock()
    main_dl.stop.side_effect = RuntimeError("boom")
    image_dl = c._image_downloader = MagicMock()
    image_dl.stop.side_effect = RuntimeError("boom2")
    sqlite = c._sqlite = MagicMock()
    sqlite.cleanup.side_effect = RuntimeError("sqlite boom")
    embedding_client = c._embedding_client = MagicMock()
    embedding_client.close.side_effect = RuntimeError("embed boom")

    c.stop()  # 不得抛出

    main_dl.stop.assert_called_once()
    image_dl.stop.assert_called_once()
    sqlite.cleanup.assert_called_once()
    embedding_client.close.assert_called_once()
    assert c._main_downloader is None and c._image_downloader is None
    assert c._sqlite is None and c._embedding_client is None


def test_lazy_getters_refuse_creation_after_stop():
    c = _make_crawler(stop_event=threading.Event())
    c.stop()

    with pytest.raises(RuntimeError, match="Crawler stopped"):
        c._get_main_downloader()
    with pytest.raises(RuntimeError, match="Crawler stopped"):
        c._get_image_downloader()
    with pytest.raises(RuntimeError, match="daemon is shutting down"):
        c.fetch("https://e/a", OutputStyle.POSTGRESQL)
    assert c._main_downloader is None and c._image_downloader is None


def test_stopping_true_after_stop_even_without_stop_event():
    c = _make_crawler(stop_event=None)
    assert c._stopping() is False
    c.stop()
    assert c._stopping() is True


def test_getter_racing_stop_shuts_down_created_downloader(monkeypatch):
    """getter 与 stop 受控交错：stop 之后刚创建的 Downloader 也被停掉。"""
    c = _make_crawler(stop_event=threading.Event())
    entered = threading.Event()
    stops = []

    class _FakeDownloader:
        def __init__(self, *a, **kw):
            entered.set()
            time.sleep(0.1)

        def stop(self):
            stops.append("stop")

    monkeypatch.setattr("news.crawler.Downloader", _FakeDownloader)

    got = {}
    t = threading.Thread(target=lambda: got.setdefault(
        "dl", c._get_main_downloader()))
    t.start()
    assert entered.wait(2), "getter 未开始构造"
    c.stop()
    t.join(5)

    assert not t.is_alive()
    assert stops == ["stop"]
    assert c._main_downloader is None


def test_crawler_stop_does_not_set_shared_stop_event():
    shared = threading.Event()
    c = _make_crawler(stop_event=shared)
    main_dl = c._get_main_downloader()
    image_dl = c._get_image_downloader()

    c.stop()

    assert shared.is_set() is False
    assert c._main_downloader is None and c._image_downloader is None
    for dl in (main_dl, image_dl):
        r = dl.submit(DownloadRequest(
            url="https://e/a", kind="html")).result(timeout=1)
        assert not r.ok and r.error == "stopped"


def test_shared_stop_event_survives_multiple_daemon_rounds():
    shared = threading.Event()
    for _ in range(2):
        c = _make_crawler(stop_event=shared)
        c._get_main_downloader()
        c.stop()
        assert shared.is_set() is False
    # a later round sharing the same event still gets a live Downloader
    c = _make_crawler(stop_event=shared)
    dl = c._get_main_downloader()
    r = dl.submit(DownloadRequest(
        url="not-a-url", kind="html")).result(timeout=1)
    assert not r.ok and r.error.startswith("invalid url")
    c.stop()
    assert shared.is_set() is False
