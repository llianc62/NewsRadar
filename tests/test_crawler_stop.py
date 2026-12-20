# coding=utf-8
"""Crawler 协作式停止测试（daemon 关闭）。

设计文档：docs/superpowers/specs/2026-11-25-graceful-shutdown-stop-event-design.md
"""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest

from news.crawler import Crawler, OutputStyle
from news.images import ImageProcessor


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


# ── 检查点 ───────────────────────────────────────────────────────


def test_download_and_parse_returns_early_when_stopped():
    """event 已置位 → 立即返回 False，不发起任何 HTTP 请求。"""
    c = _make_crawler(stop_event=_stopped())
    c._session = MagicMock()

    assert c._download_and_parse({"url": "https://x.com/a", "source_id": "s"}) is False
    c._session.get.assert_not_called()


def test_plain_download_passes_stop_event_to_retry_helper(monkeypatch):
    """普通 HTTP 路径必须把 stop_event 传进重试器（关闭时才不会跑满重试预算）。"""
    c = _make_crawler(stop_event=threading.Event())
    c._session = MagicMock()
    seen = {}

    def fake_get(session, url, timeout=30, label="", headers=None, stop_event=None):
        seen["stop_event"] = stop_event
        return None, "http error"

    monkeypatch.setattr("news.crawler.http_get_with_retry", fake_get)

    c._download_and_parse({"url": "https://x.com/a", "source_id": "s"})

    assert seen["stop_event"] is c._stop_event


def test_crawl4ai_returns_when_stopped_before_browser_start():
    """关闭信号已置位 → 不启动浏览器，直接返回 stopped。"""
    c = _make_crawler(stop_event=_stopped())

    html, err = c._download_with_crawl4ai("https://www.huxiu.com/a", 30)

    assert (html, err) == (None, "stopped")
    assert c._crawl4ai_crawler is None


def test_crawl4ai_stops_between_attempts(monkeypatch):
    """一次重试失败后置位 → 不再开始下一次导航重试。"""
    ev = threading.Event()
    c = _make_crawler(stop_event=ev)
    monkeypatch.setattr(c, "_ensure_crawl4ai", lambda: None)
    c._crawl4ai_loop = object()
    c._crawl4ai_crawler = MagicMock()

    attempts = []

    def fake_run(coro, loop):
        attempts.append(1)
        fut = MagicMock()
        fut.result.side_effect = RuntimeError("browser dead")
        return fut

    monkeypatch.setattr("news.crawler.asyncio.run_coroutine_threadsafe", fake_run)
    monkeypatch.setattr(c, "_recycle_crawl4ai", ev.set)

    html, err = c._download_with_crawl4ai("https://www.huxiu.com/a", 30)

    assert (html, err) == (None, "stopped")
    assert len(attempts) == 1, "关闭后不得再开始新的 attempt"


def test_image_download_skipped_when_stopped():
    """收集完 task 后、进入下载前返回，不创建 ImageProcessor。"""
    c = _make_crawler(stop_event=_stopped())
    items = [{"url": "https://x.com/a", "content": "![i](https://img/a.jpg)"}]

    c._run_batch_image_download(items, image_storage=MagicMock())

    assert c._image_processor is None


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
    """逐任务粒度：第一条处理完置位 → 第二条不再尝试。"""
    ev = threading.Event()
    c = _make_crawler(stop_event=ev)

    pg = MagicMock()
    pg.get_pending_failures.return_value = [
        {"id": 1, "context": {"url": "u1"}},
        {"id": 2, "context": {"url": "u2"}},
    ]
    monkeypatch.setattr(c, "_get_pg_db", lambda: pg)

    calls = []

    def fake_retry(_pg, task):
        calls.append(task["id"])
        ev.set()
        return None

    monkeypatch.setattr(c, "_retry_one_content_fetch", fake_retry)

    c._retry_content_fetch_failures()

    assert calls == [1]


def test_stop_does_not_hang_batch_parse(monkeypatch):
    """回归：crawler.stop() 后 _run_batch_parse 必须返回，不能永久阻塞。

    旧实现用 shutdown(cancel_futures=True) 直接取消排队 future；
    Future.cancel() 不通知 as_completed 的 waiter，as_completed 永远等不到 → 挂死。
    （实测 daemon Ctrl+C 后进程永不退出的根因）
    """
    c = _make_crawler(stop_event=threading.Event())
    c._executor = ThreadPoolExecutor(max_workers=2)

    def slow(_item):
        time.sleep(0.005)
        return False

    monkeypatch.setattr(c, "_download_and_parse", slow)
    items = [{"url": f"https://x.com/{i}"} for i in range(200)]

    timer = threading.Timer(0.05, c.stop)
    timer.start()
    try:
        t = threading.Thread(target=c._run_batch_parse, args=(items,), daemon=True)
        t.start()
        t.join(10)
        assert not t.is_alive(), "_run_batch_parse 在 stop() 后仍阻塞"
    finally:
        timer.cancel()


def test_image_stop_does_not_hang_download():
    """回归：ImageProcessor.stop() 后 download() 必须返回（同一类 cancel 挂死）。"""
    ip = ImageProcessor(max_workers=4)
    ip._download_and_save = lambda *a, **k: time.sleep(0.005) or None
    tasks = {f"https://x.com/{i}.jpg": {"target_dir": "d"} for i in range(200)}

    t = threading.Thread(
        target=lambda: ip.download(tasks, storage=MagicMock()), daemon=True
    )
    t.start()
    time.sleep(0.05)
    ip.stop()
    t.join(10)
    assert not t.is_alive(), "download() 在 stop() 后仍阻塞"


def test_batch_parse_does_not_wait_for_inflight_downloads(monkeypatch):
    """关闭时不再等在途下载：尽快返回，让已解析条目走完 persist。

    否则 drain 5s 到期关库时，job 还卡在 as_completed（在途请求最长 30s/60s），
    整批 persist 都不会执行。
    """
    ev = threading.Event()
    release = threading.Event()
    c = _make_crawler(stop_event=ev)
    ex = ThreadPoolExecutor(max_workers=1)

    def slow(_item):
        release.wait(10)          # 模拟在途请求，关闭后也不返回
        return False

    monkeypatch.setattr(c, "_download_and_parse", slow)
    monkeypatch.setattr(c, "_get_executor", lambda: ex)
    items = [{"url": f"https://x.com/{i}"} for i in range(4)]

    threading.Timer(0.3, ev.set).start()
    t = threading.Thread(target=c._run_batch_parse, args=(items,), daemon=True)
    t.start()
    t.join(3)

    try:
        assert not t.is_alive(), "_run_batch_parse 不应等待在途下载"
    finally:
        release.set()             # 放行 in-flight，避免遗留线程
        ex.shutdown(wait=False)


def test_fetch_all_persists_all_items_after_stop(monkeypatch):
    """富化被截断，但本轮条目不丢：persist 仍收到全部条目（正文为空）。"""
    c = _make_crawler(stop_event=_stopped())

    items = [
        {"url": f"https://x.com/{i}", "source_id": "s", "source_type": "rss"}
        for i in range(3)
    ]

    class _Fetcher:
        def __init__(self, *a, **kw):
            pass

        def fetch(self):
            return [dict(it) for it in items]

    monkeypatch.setattr("news.crawler.NewsnowFetcher", _Fetcher)
    monkeypatch.setattr("news.crawler.RssFetcher", _Fetcher)
    monkeypatch.setattr(c, "_filter_existing_content_urls", lambda its: its)
    monkeypatch.setattr(c, "_analyze_items", lambda *a: None)
    c.persist = MagicMock()

    c.fetch_all(OutputStyle.POSTGRESQL, with_content=True, with_image=True)

    c.persist.assert_called_once()
    persisted = c.persist.call_args.args
    assert len(persisted) == len(items)
    assert all(not it.get("content") for it in persisted)


# ── Crawler.stop() ───────────────────────────────────────────────


def test_stop_shuts_pool_without_waiting_and_stops_images():
    c = _make_crawler(stop_event=threading.Event())
    executor = c._executor = MagicMock()
    image_processor = c._image_processor = MagicMock()

    c.stop()

    # 不得 cancel_futures：直接取消 future 不会唤醒 as_completed（会永久挂死）
    executor.shutdown.assert_called_once_with(wait=False)
    image_processor.stop.assert_called_once()


def test_stop_closes_all_owned_resources_but_not_injected_pg_db():
    c = _make_crawler(stop_event=threading.Event())
    shared_pg = MagicMock()
    c._pg_db = shared_pg
    executor = c._executor = MagicMock()
    image_processor = c._image_processor = MagicMock()
    session = c._session = MagicMock()
    sqlite = c._sqlite = MagicMock()
    embedding_client = c._embedding_client = MagicMock()

    c.stop()

    executor.shutdown.assert_called_once_with(wait=False)
    image_processor.stop.assert_called_once()
    session.close.assert_called_once()
    sqlite.cleanup.assert_called_once()
    embedding_client.close.assert_called_once()
    shared_pg.close.assert_not_called()
    assert c._pg_db is shared_pg
    assert c._executor is None
    assert c._image_processor is None
    assert c._session is None
    assert c._sqlite is None
    assert c._embedding_client is None


def test_stop_closes_crawl4ai_under_lock(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    observed = {}

    def fake_close():
        observed["locked"] = c._crawl4ai_lock.locked()

    monkeypatch.setattr(c, "_close_crawl4ai", fake_close)

    c.stop()

    assert observed == {"locked": True}


def test_stop_is_idempotent():
    c = _make_crawler(stop_event=threading.Event())
    executor = c._executor = MagicMock()
    session = c._session = MagicMock()

    c.stop()
    c.stop()

    executor.shutdown.assert_called_once()
    session.close.assert_called_once()


def test_stop_concurrent_calls_clean_only_once():
    c = _make_crawler(stop_event=threading.Event())
    entered = threading.Event()
    release = threading.Event()

    def slow_shutdown(wait=False):
        entered.set()
        release.wait(1.0)

    executor = c._executor = MagicMock()
    executor.shutdown.side_effect = slow_shutdown
    session = c._session = MagicMock()

    t1 = threading.Thread(target=c.stop)
    t1.start()
    assert entered.wait(2), "第一个 stop() 未进入清理"
    c.stop()  # 第二个调用应立刻返回，不进入清理
    assert session.close.call_count == 0
    release.set()
    t1.join(5)
    assert not t1.is_alive()
    assert executor.shutdown.call_count == 1
    assert session.close.call_count == 1


def test_stop_isolates_step_errors(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    executor = c._executor = MagicMock()
    executor.shutdown.side_effect = RuntimeError("boom")
    image_processor = c._image_processor = MagicMock()
    session = c._session = MagicMock()

    def dead_browser():
        raise RuntimeError("dead browser")

    monkeypatch.setattr(c, "_close_crawl4ai", dead_browser)

    c.stop()  # 不得抛出

    image_processor.stop.assert_called_once()
    session.close.assert_called_once()
    assert c._executor is None
    assert c._image_processor is None
    assert c._session is None


def test_lazy_getters_refuse_creation_after_stop():
    c = _make_crawler(stop_event=threading.Event())
    c.stop()

    with pytest.raises(RuntimeError, match="Crawler stopped"):
        c.session()
    with pytest.raises(RuntimeError, match="Crawler stopped"):
        c._get_executor()
    with pytest.raises(RuntimeError, match="Crawler stopped"):
        c._get_image_processor()


def test_stopping_true_after_stop_even_without_stop_event():
    c = _make_crawler(stop_event=None)
    assert c._stopping() is False
    c.stop()
    assert c._stopping() is True


def test_getter_racing_stop_shuts_down_created_pool(monkeypatch):
    """getter 与 stop 受控交错：stop 之后刚创建的池也必须被回收，不泄漏。"""
    c = _make_crawler(stop_event=threading.Event())
    constructed = threading.Event()
    shutdowns = []

    class _FakeExecutor:
        def __init__(self, max_workers=None):
            constructed.set()
            time.sleep(0.2)

        def shutdown(self, wait=False):
            shutdowns.append(wait)

    monkeypatch.setattr("news.crawler.ThreadPoolExecutor", _FakeExecutor)

    got = {}
    t = threading.Thread(target=lambda: got.setdefault("ex", c._get_executor()))
    t.start()
    assert constructed.wait(2), "getter 未开始构造"
    c.stop()
    t.join(5)

    assert not t.is_alive()
    assert shutdowns == [False]
    assert c._executor is None


def test_ensure_crawl4ai_does_not_create_after_stop(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    c.stop()

    def _boom():
        raise AssertionError("stop 后不得创建 crawl4ai 事件循环")

    monkeypatch.setattr("news.crawler.asyncio.new_event_loop", _boom)

    c._ensure_crawl4ai()

    assert c._crawl4ai_crawler is None
    assert c._crawl4ai_loop is None
    assert c._crawl4ai_loop_thread is None


def test_recycle_closes_old_browser_but_does_not_rebuild_after_stop(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    c._crawl4ai_crawler = MagicMock()
    c._stopped = True
    closed = MagicMock()
    ensured = MagicMock()
    monkeypatch.setattr(c, "_close_crawl4ai", closed)
    monkeypatch.setattr(c, "_ensure_crawl4ai", ensured)

    c._recycle_crawl4ai()

    closed.assert_called_once()
    ensured.assert_not_called()


def test_download_crawl4ai_returns_stopped_when_stopped_during_ensure(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    c.max_retry = 1

    def fake_ensure():
        c._crawl4ai_crawler = None

    monkeypatch.setattr(c, "_ensure_crawl4ai", fake_ensure)

    assert c._download_with_crawl4ai("https://www.huxiu.com/a.html", 30) == (None, "stopped")


def test_stop_during_inflight_arun_does_not_resurrect_browser(monkeypatch):
    """arun 在途时 stop → 重试路径回收旧浏览器后不重建，crawl4ai 资源最终为 None。"""
    c = _make_crawler(stop_event=threading.Event())
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    started = threading.Event()
    release = threading.Event()

    class _SlowCrawler:
        async def arun(self, url, config):
            started.set()
            release.wait(5)
            raise RuntimeError("browser closed")

        async def close(self):
            return None

    c._crawl4ai_loop = loop
    c._crawl4ai_loop_thread = loop_thread
    c._crawl4ai_crawler = _SlowCrawler()

    rebuild_calls = []

    def spy_ensure():
        if c._stopped:
            rebuild_calls.append(1)

    monkeypatch.setattr(c, "_ensure_crawl4ai", spy_ensure)

    result = {}

    def _run_download():
        result["value"] = c._download_with_crawl4ai(
            "https://www.huxiu.com/a.html", 30)

    download_thread = threading.Thread(target=_run_download, daemon=True)
    download_thread.start()
    assert started.wait(5), "arun 未启动"
    stop_thread = threading.Thread(target=c.stop, daemon=True)
    stop_thread.start()
    deadline = time.time() + 5
    while not c._stopped and time.time() < deadline:
        time.sleep(0.01)
    release.set()
    download_thread.join(10)
    stop_thread.join(10)

    assert not download_thread.is_alive()
    assert not stop_thread.is_alive()
    assert result["value"] == (None, "stopped")
    assert rebuild_calls == []
    assert c._crawl4ai_crawler is None
    assert c._crawl4ai_loop_thread is None
