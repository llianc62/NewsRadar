"""WAF browser lane tests — challenge detection, routing, retries, recycle.

Migrated from the old Crawler crawl4ai internals to the unified
``news.downloader`` WAF per-domain lanes.  Real browser runs are mocked;
real crawl4ai capability is covered by manual/integration runs.
"""
import asyncio
import sys
import threading
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from news.crawler import Crawler, OutputStyle
from news.downloader import (
    DownloadRequest, DownloadResponse, Downloader, _WafLane,
)
from news.models import NewsItem


class _FakeRunResult:
    def __init__(self, html: str, success: bool = True, error_message: str = ""):
        self.success = success
        self.html = html
        self.error_message = error_message


class _FakeCrawler:
    starts = 0
    closes = 0
    results = []
    fail_start = False
    close_error = None

    def __init__(self, **kw):
        pass

    async def start(self):
        _FakeCrawler.starts += 1
        if _FakeCrawler.fail_start:
            raise RuntimeError("no browser")

    async def arun(self, **kw):
        if not _FakeCrawler.results:
            return _FakeRunResult("<html><body>ok</body></html>")
        res = _FakeCrawler.results.pop(0)
        if isinstance(res, BaseException):
            raise res
        return res

    async def close(self):
        _FakeCrawler.closes += 1
        if _FakeCrawler.close_error is not None:
            raise _FakeCrawler.close_error


@pytest.fixture(autouse=True)
def _reset_fake():
    _FakeCrawler.starts = 0
    _FakeCrawler.closes = 0
    _FakeCrawler.results = []
    _FakeCrawler.fail_start = False
    _FakeCrawler.close_error = None
    yield


def _install_fake_crawl4ai(monkeypatch):
    mod = types.ModuleType("crawl4ai")
    mod.AsyncWebCrawler = _FakeCrawler
    mod.BrowserConfig = lambda **k: None
    mod.CrawlerRunConfig = lambda **k: None
    monkeypatch.setitem(sys.modules, "crawl4ai", mod)


# ── WAF challenge detection ───────────────────────────────────────────


def test_waf_challenge_detects_aliyun():
    html = '<meta name="aliyun_waf_aa" content="x"><title>滑动验证页面</title>'
    assert _WafLane._looks_like_waf_challenge(html) is True


def test_waf_challenge_detects_access_verification():
    html = "# Access Verification\nslide to complete the verification process"
    assert _WafLane._looks_like_waf_challenge(html) is True


def test_waf_challenge_detects_volcengine():
    html = ('<script type="application/json" '
            'id="__waf_verification_challenge">{"v":1}</script>')
    assert _WafLane._looks_like_waf_challenge(html) is True


def test_waf_challenge_detects_volcengine_text():
    html = '<p class="title">正在进行安全检测...</p>'
    assert _WafLane._looks_like_waf_challenge(html) is True


def test_waf_challenge_negative_36kr_mentions_volcengine():
    html = "<html><body><h1>火山引擎发布新模型</h1><p>36氪获悉...</p></body></html>"
    assert _WafLane._looks_like_waf_challenge(html) is False


def test_waf_challenge_negative_normal_content():
    html = "<html><body><h1>当AI模型被按下暂停键</h1><p>Anthropic...</p></body></html>"
    assert _WafLane._looks_like_waf_challenge(html) is False


def test_waf_challenge_negative_empty():
    assert _WafLane._looks_like_waf_challenge("") is False


# ── Routing ───────────────────────────────────────────────────────────


def test_waf_domains_route_html_to_browser_and_image_to_http():
    d = Downloader({"crawler": {"timeout": 30}}, max_workers=1)
    try:
        for url in (
            "https://www.huxiu.com/article/1.html",
            "https://xueqiu.com/123/456",
            "https://www.juejin.cn/post/1",
            "https://36kr.com/p/123",
        ):
            assert d.resolve_channel(url, kind="html") == "browser"
            assert d.resolve_channel(url, kind="image") == "http"
        assert d.resolve_channel(
            "https://example.com/news/1", kind="html") == "http"
    finally:
        d.close()


def test_non_waf_url_uses_http_channel(monkeypatch):
    """非 WAF 域名走 HTTP 通道，不触碰浏览器通道。"""
    _install_fake_crawl4ai(monkeypatch)

    class Resp:
        headers = {"Content-Type": "text/html; charset=utf-8"}
        text = "<html>normal</html>"

        def raise_for_status(self):
            pass

    monkeypatch.setattr("news.downloader.requests.Session.get",
                        lambda self, url, **kw: Resp())
    d = Downloader({"crawler": {"timeout": 5}}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(
            url="https://example.com/news/1", kind="html")).result(timeout=2)
        assert r.ok and "normal" in r.html
        assert _FakeCrawler.starts == 0
    finally:
        d.close()


# ── WAF retry / recycle / challenge handling ─────────────────────────


def _lane_downloader():
    return Downloader(
        {"crawler": {"timeout": 5, "max_retry": 3,
                     "waf_request_interval": 0}},
        max_workers=1, waf_domains={"huxiu.com"})


def test_waf_challenge_recycles_browser_then_retries(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [
        _FakeRunResult('<meta name="aliyun_waf_aa">slide to complete'),
        _FakeRunResult("<html><body>正文</body></html>"),
    ]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html",
            kind="html")).result(timeout=2)
        assert r.ok and "正文" in r.html
        assert _FakeCrawler.starts == 2  # initial browser + recycled
        assert _FakeCrawler.closes >= 1
    finally:
        d.close()


def test_nav_timeout_recycles_browser_then_retries(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [
        _FakeRunResult(
            "", success=False,
            error_message="Failed on navigating ACS-GOTO: Timeout 30000ms exceeded"),
        _FakeRunResult("<html><body>正文</body></html>"),
    ]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html",
            kind="html")).result(timeout=2)
        assert r.ok and "正文" in r.html
        assert _FakeCrawler.starts == 2
        assert _FakeCrawler.closes >= 1
    finally:
        d.close()


def test_nav_timeout_all_fail_returns_none_error(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [
        _FakeRunResult("", success=False, error_message="Timeout 30000ms"),
        _FakeRunResult("", success=False, error_message="Timeout 30000ms"),
        _FakeRunResult("", success=False, error_message="Timeout 30000ms"),
    ]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html",
            kind="html")).result(timeout=2)
        assert not r.ok and "Timeout" in r.error
        assert _FakeCrawler.starts == 3  # max_retry=3
        assert _FakeCrawler.closes >= 2  # recycled between attempts, not after last
    finally:
        d.close()


def test_waf_challenge_all_fail_returns_challenge_error(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [
        _FakeRunResult("aliyun_waf_aa"),
        _FakeRunResult("aliyun_waf_aa"),
        _FakeRunResult("aliyun_waf_aa"),
    ]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html",
            kind="html")).result(timeout=2)
        assert not r.ok and r.error == "WAF challenge detected"
        assert _FakeCrawler.starts == 3
        assert _FakeCrawler.closes >= 2
    finally:
        d.close()


def test_arun_exception_recycles_browser_then_recovers(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [
        RuntimeError("browser has been closed"),
        _FakeRunResult("<html><body>正文</body></html>"),
    ]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html",
            kind="html")).result(timeout=2)
        assert r.ok and "正文" in r.html
        assert _FakeCrawler.starts == 2
        assert _FakeCrawler.closes >= 1
    finally:
        d.close()


def test_lane_throttles_before_request(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    calls = []
    orig = _WafLane._throttle

    def spy(self):
        calls.append(1)
        orig(self)

    monkeypatch.setattr(_WafLane, "_throttle", spy)
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html",
            kind="html")).result(timeout=2)
        assert r.ok
        assert calls == [1]
    finally:
        d.close()


# ── driver force-stop fallback ────────────────────────────────────────


def _running_loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    def stop():
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)

    return loop, stop


def test_force_stop_driver_stops_when_present():
    calls = []

    class _PW:
        async def stop(self):
            calls.append("stop")

    class _CS:
        browser_manager = SimpleNamespace(playwright=_PW())

    fake_crawler = SimpleNamespace(crawler_strategy=_CS())
    loop, stop = _running_loop()
    try:
        Downloader({}, max_workers=1)._force_stop_crawl4ai_driver(
            fake_crawler, loop)
        assert calls == ["stop"]
    finally:
        stop()


def test_force_stop_driver_noop_when_chain_missing():
    loop, stop = _running_loop()
    try:
        d = Downloader({}, max_workers=1)
        d._force_stop_crawl4ai_driver(None, loop)
        d._force_stop_crawl4ai_driver(object(), loop)
    finally:
        stop()


def test_close_timeout_force_stops_driver(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.close_error = TimeoutError("close hung")
    force_stop = MagicMock()
    monkeypatch.setattr(Downloader, "_force_stop_crawl4ai_driver", force_stop)
    d = _lane_downloader()
    r = d.submit(DownloadRequest(
        url="https://www.huxiu.com/article/1.html",
        kind="html")).result(timeout=2)
    assert r.ok
    d.close()
    assert force_stop.call_count >= 1


def test_crawler_waf_lane_failure_records_real_error_in_pipeline(monkeypatch):
    """Crawler main pipeline surfaces real browser-lane start error, not stopped."""
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.fail_start = True
    pg = MagicMock()
    pg.get_urls_with_content.return_value = set()
    pg.record_failure.return_value = 1
    pg.save_news_data.return_value = {"processed": 1, "skipped": 0}
    cfg = {
        "app": {"timezone": "Asia/Shanghai"},
        "crawler": {"max_workers": 1, "timeout": 5, "max_retry": 1,
                    "waf_request_interval": 0},
        "storage": {"local": {"data_path": "output"}},
    }
    crawler = Crawler(cfg, pg_db=pg)
    items = [NewsItem(title="WAF", source_id="huxiu", source_type="rss",
                      url="https://www.huxiu.com/article/1.html")]

    class _SR:
        def fetch_all(self):
            return list(items)

    monkeypatch.setattr(crawler, "_get_source_runner", lambda: _SR())
    monkeypatch.setattr(crawler, "_get_analyzer", lambda: None)
    try:
        res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
        assert res["failed"] == 1 and res["persisted"] == 0
        pg.record_failure.assert_called_once()
        task_type, ctx = pg.record_failure.call_args[0][:2]
        assert task_type == "content_fetch"
        assert ctx["error"].startswith("browser lane start failed:")
        assert "no browser" in ctx["error"] and ctx["error"] != "stopped"
    finally:
        crawler.stop()


def _status_result(html, status_code=None, redirected_status_code=None):
    r = _FakeRunResult(html)
    r.status_code = status_code
    r.redirected_status_code = redirected_status_code
    return r


def test_browser_lane_403_returns_http_blocked_without_retry(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [_status_result("<html>Forbidden</html>", status_code=403)]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "http_blocked"
        assert _FakeCrawler.starts == 1
    finally:
        d.close()


def test_browser_lane_404_returns_http_not_found(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [_status_result("<html>not found</html>", status_code=404)]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "http_not_found"
    finally:
        d.close()


def test_browser_lane_redirected_403_returns_http_blocked(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [_status_result(
        "<html>Forbidden</html>", status_code=200, redirected_status_code=403)]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "http_blocked"
    finally:
        d.close()


def test_browser_lane_waf_challenge_with_403_stays_waf_challenge(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [
        _status_result('<meta name="aliyun_waf_aa">slide to complete', status_code=403),
        _status_result("<html><body>正文</body></html>", status_code=200),
    ]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html", kind="html")).result(timeout=2)
        assert r.ok and "正文" in r.html
        assert _FakeCrawler.starts == 2
    finally:
        d.close()
