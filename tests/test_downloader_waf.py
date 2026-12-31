# coding=utf-8
"""Downloader WAF browser lanes: start failure, serial/parallel, stop/close."""

import asyncio
import sys
import threading
import time
import types
from types import SimpleNamespace

import pytest

from news.downloader import Downloader, DownloadRequest, HostChannelPolicy


class FakeResult:
    def __init__(self, html="<html><body>ok</body></html>",
                 success=True, error_message=""):
        self.success = success
        self.html = html
        self.error_message = error_message


class FakeCrawler:
    starts = 0
    closes = 0
    fail_start = False
    close_error = None
    arun_delay = 0.0
    events = None
    results = None

    def __init__(self, **kw):
        pass

    async def start(self):
        FakeCrawler.starts += 1
        if FakeCrawler.fail_start:
            raise RuntimeError("no browser")

    async def arun(self, **kw):
        url = kw.get("url", "")
        host = url.split("//", 1)[-1].split("/", 1)[0]
        entry = [host, time.monotonic(), None]
        if FakeCrawler.events is not None:
            FakeCrawler.events.append(entry)
        await asyncio.sleep(FakeCrawler.arun_delay)
        entry[2] = time.monotonic()
        if FakeCrawler.results:
            return FakeCrawler.results.pop(0)
        return FakeResult()

    async def close(self):
        FakeCrawler.closes += 1
        if FakeCrawler.close_error is not None:
            raise FakeCrawler.close_error


@pytest.fixture(autouse=True)
def _reset_fake():
    FakeCrawler.starts = 0
    FakeCrawler.closes = 0
    FakeCrawler.fail_start = False
    FakeCrawler.close_error = None
    FakeCrawler.arun_delay = 0.0
    FakeCrawler.events = None
    FakeCrawler.results = None
    yield


def _install_fake_crawl4ai(monkeypatch):
    mod = types.ModuleType("crawl4ai")
    mod.AsyncWebCrawler = FakeCrawler
    mod.BrowserConfig = lambda **k: None
    mod.CrawlerRunConfig = lambda **k: None
    monkeypatch.setitem(sys.modules, "crawl4ai", mod)


def test_lane_start_failure_returns_real_error_not_stopped(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    FakeCrawler.fail_start = True
    d = Downloader({"crawler": {"waf_request_interval": 0, "max_retry": 1}},
                   max_workers=1, waf_domains={"huxiu.com"})
    try:
        r = d.submit(DownloadRequest(url="https://www.huxiu.com/a.html", kind="html")).result(timeout=2)
        assert not r.ok and r.error.startswith("browser lane start failed:")
        assert r.error != "stopped" and "no browser" in r.error
        assert r.error_kind == "browser_start_failed"
        # subsequent submits return the same real error, no restart
        r2 = d.submit(DownloadRequest(url="https://www.huxiu.com/b.html", kind="html")).result(timeout=1)
        assert not r2.ok and r2.error == r.error
        assert FakeCrawler.starts == 1
    finally:
        d.close()


def test_channel_seam_bare_domains_and_image_never_browser():
    d = Downloader({}, max_workers=1, waf_domains={"huxiu.com"})
    try:
        assert d.resolve_channel("https://www.huxiu.com/a.html") == "browser"
        assert d.resolve_channel("https://www.huxiu.com/a.jpg", kind="html") == "browser"
        assert d.resolve_channel("https://www.huxiu.com/a.jpg", kind="image") == "http"
        assert d.resolve_channel("https://example.com/a", kind="html") == "http"
    finally:
        d.close()


def test_host_channel_policy_exact_seed_and_learning():
    p = HostChannelPolicy(seed_domains={"huxiu.com"})
    assert p.is_browser_first("https://www.huxiu.com/a") is True
    assert p.is_browser_first("https://huxiu.com/a") is True
    assert p.is_browser_first("https://m.huxiu.com/a") is False
    assert p.is_browser_first("https://huxiu.com.evil.com/a") is False
    p.mark_browser_first("https://m.huxiu.com/a")
    assert p.is_browser_first("https://m.huxiu.com/b") is True
    assert p.lane_key("https://www.m.huxiu.com/a") == "m.huxiu.com"
    p.clear_browser_first("https://m.huxiu.com/a")
    assert p.is_browser_first("https://m.huxiu.com/b") is False
    p.clear_browser_first("https://www.huxiu.com/a")
    assert p.is_browser_first("https://huxiu.com/a") is True


def test_host_channel_policy_concurrent_read_write():
    p = HostChannelPolicy(seed_domains={"huxiu.com"})
    errors = []
    def worker(i):
        try:
            for n in range(100):
                p.mark_browser_first(f"https://t{i}.example/{n}")
                p.is_browser_first(f"https://t{(i + 1) % 8}.example/{n}")
                p.clear_browser_first(f"https://t{i}.example/{n}")
        except Exception as e:
            errors.append(e)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads: t.start()
    for t in threads: t.join(5)
    assert not errors and p.is_browser_first("https://www.huxiu.com/a") is True


def test_resolve_channel_requested_type_and_invalid():
    p = HostChannelPolicy(seed_domains={"huxiu.com"})
    d = Downloader({}, max_workers=1, host_policy=p)
    try:
        assert d.resolve_channel("https://www.huxiu.com/a", requested="http") == "http"
        assert d.resolve_channel("https://e.com/a", requested="browser") == "browser"
        assert d.resolve_channel("https://e.com/a", requested="auto") == "http"
        assert d.resolve_channel("https://www.huxiu.com/a.jpg", kind="image", requested="browser") == "http"
        with pytest.raises(ValueError):
            d.resolve_channel("https://e.com/a", requested="bogus")
    finally:
        d.close()


def test_explicit_browser_type_routes_unknown_host(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    FakeCrawler.results = [FakeResult()]
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(
            url="https://new-waf.example/a", kind="html",
            type="browser")).result(timeout=2)
        assert r.ok
        assert FakeCrawler.starts >= 1
    finally:
        d.close()


def test_stop_closes_lanes_and_never_recreates(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    d = Downloader({"crawler": {"waf_request_interval": 0}},
                   max_workers=2, waf_domains={"huxiu.com"})
    try:
        r = d.submit(DownloadRequest(url="https://www.huxiu.com/a.html", kind="html")).result(timeout=2)
        assert r.ok and "ok" in r.html
        starts_before = FakeCrawler.starts
        assert starts_before >= 1
        d.stop()
        assert FakeCrawler.closes >= 1
        r2 = d.submit(DownloadRequest(url="https://www.huxiu.com/b.html", kind="html")).result(timeout=1)
        assert not r2.ok and r2.error == "stopped"
        assert r2.error_kind == "stopped"
        assert FakeCrawler.starts == starts_before
    finally:
        d.close()


def _max_active(events, host=None):
    evs = [e for e in events if host is None or e[0] == host]
    points = []
    for _, start, end in evs:
        points.append((start, 1))
        points.append((end if end is not None else time.monotonic(), -1))
    points.sort(key=lambda p: (p[0], p[1]))
    cur = peak = 0
    for _, delta in points:
        cur += delta
        peak = max(peak, cur)
    return peak


def _min_start_gap(events, host=None):
    starts = sorted(e[1] for e in events if host is None or e[0] == host)
    return min((b - a for a, b in zip(starts, starts[1:])), default=0.0)


def test_same_domain_serial_and_different_domains_parallel(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    FakeCrawler.arun_delay = 0.05
    events = []
    FakeCrawler.events = events
    monkeypatch.setattr("news.downloader.random.uniform", lambda a, b: 0.0)
    d = Downloader({"crawler": {"waf_request_interval": 0.04, "max_retry": 1}},
                   max_workers=2, waf_domains={"huxiu.com", "xueqiu.com"})
    try:
        futs = [
            d.submit(DownloadRequest(url="https://www.huxiu.com/1", kind="html")),
            d.submit(DownloadRequest(url="https://www.huxiu.com/2", kind="html")),
            d.submit(DownloadRequest(url="https://www.xueqiu.com/1", kind="html")),
            d.submit(DownloadRequest(url="https://www.xueqiu.com/2", kind="html")),
        ]
        for f in futs:
            assert f.result(timeout=3).ok
        assert _max_active(events, host="www.huxiu.com") == 1
        assert _max_active(events, host="www.xueqiu.com") == 1
        assert _max_active(events) == 2
        assert _min_start_gap(events, host="www.huxiu.com") >= 0.04
    finally:
        d.close()


def test_lane_force_stop_driver_fallback(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    FakeCrawler.close_error = TimeoutError("close timed out")
    calls = []
    monkeypatch.setattr(Downloader, "_force_stop_crawl4ai_driver",
                        lambda self, *a: calls.append("force"))
    d = Downloader({"crawler": {"waf_request_interval": 0}},
                   max_workers=1, waf_domains={"huxiu.com"})
    try:
        r = d.submit(DownloadRequest(url="https://www.huxiu.com/a.html", kind="html")).result(timeout=2)
        assert r.ok
    finally:
        d.close()
    assert calls == ["force"]


def test_stop_wakes_lane_during_start(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    started = threading.Event()

    class SlowStartCrawler(FakeCrawler):
        async def start(self):
            FakeCrawler.starts += 1
            started.set()
            while True:
                await asyncio.sleep(0.01)

    sys.modules["crawl4ai"].AsyncWebCrawler = SlowStartCrawler
    d = Downloader({"crawler": {"waf_request_interval": 0, "max_retry": 1}},
                   max_workers=1, waf_domains={"huxiu.com"})
    try:
        fut = d.submit(DownloadRequest(url="https://www.huxiu.com/a.html", kind="html"))
        assert started.wait(1)
        t0 = time.monotonic()
        d.stop()
        assert time.monotonic() - t0 < 3
        r = fut.result(timeout=1)
        assert not r.ok and r.error == "stopped"
    finally:
        d.close()


def test_waf_challenge_recycles_browser(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    FakeCrawler.results = [
        FakeResult(html="<html><head><title>滑动验证</title></head></html>"),
        FakeResult(html="<html><body>real article</body></html>"),
    ]
    d = Downloader({"crawler": {"waf_request_interval": 0, "max_retry": 2}},
                   max_workers=1, waf_domains={"huxiu.com"})
    try:
        r = d.submit(DownloadRequest(url="https://www.huxiu.com/a.html", kind="html")).result(timeout=3)
        assert r.ok and "real article" in r.html
        assert FakeCrawler.starts == 2  # initial browser + recycled browser
        assert FakeCrawler.closes >= 1
    finally:
        d.close()


def test_waf_lane_rotates_browser_context_per_page(monkeypatch):
    """WAF 会话复用会触发挑战：每页换新上下文后连续请求均成功。"""
    starts = []

    class ContextAwareCrawler:
        def __init__(self, config=None):
            self.config = config
            self.ctx_pages = 0

        async def start(self):
            starts.append(1)

        async def arun(self, **kw):
            limit = getattr(self.config, "max_pages_before_recycle", 0) or 0
            if limit and self.ctx_pages >= limit:
                self.ctx_pages = 0
            self.ctx_pages += 1
            if self.ctx_pages > 1:
                return FakeResult(
                    html='<meta name="aliyun_waf_aa">'
                         '<title>滑动验证</title>'
                         '<p>Access Verification slide to complete</p>')
            return FakeResult(html="<html><body>正文</body></html>")

        async def close(self):
            pass

    mod = types.ModuleType("crawl4ai")
    mod.AsyncWebCrawler = ContextAwareCrawler
    mod.BrowserConfig = lambda **k: SimpleNamespace(**k)
    mod.CrawlerRunConfig = lambda **k: None
    monkeypatch.setitem(sys.modules, "crawl4ai", mod)

    d = Downloader(
        {"crawler": {"waf_request_interval": 0, "max_retry": 1}},
        max_workers=1, waf_domains={"huxiu.com"})
    try:
        for i in (1, 2):
            r = d.submit(DownloadRequest(
                url=f"https://www.huxiu.com/article/{i}.html",
                kind="html")).result(timeout=3)
            assert r.ok, r.error
            assert "正文" in r.html
        assert len(starts) == 1  # 同一浏览器进程内轮换上下文，无需回收
    finally:
        d.close()


def test_waf_challenge_exhausted_returns_waf_kind(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    FakeCrawler.results = [
        FakeResult(html="<html><head><title>滑动验证</title></head></html>"),
        FakeResult(html="<html><head><title>滑动验证</title></head></html>"),
    ]
    d = Downloader({"crawler": {"waf_request_interval": 0, "max_retry": 2}},
                   max_workers=1, waf_domains={"huxiu.com"})
    try:
        r = d.submit(DownloadRequest(url="https://www.huxiu.com/a.html", kind="html")).result(timeout=3)
        assert not r.ok and r.error == "WAF challenge detected"
        assert r.error_kind == "waf_challenge"
    finally:
        d.close()


def test_browser_arun_exception_returns_browser_error(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)

    class RaisingCrawler(FakeCrawler):
        async def arun(self, **kw):
            raise RuntimeError("navigation failed")

    sys.modules["crawl4ai"].AsyncWebCrawler = RaisingCrawler
    d = Downloader({"crawler": {"waf_request_interval": 0, "max_retry": 1}},
                   max_workers=1, waf_domains={"huxiu.com"})
    try:
        r = d.submit(DownloadRequest(url="https://www.huxiu.com/a.html", kind="html")).result(timeout=3)
        assert not r.ok and r.error_kind == "browser_error"
    finally:
        d.close()
        sys.modules.pop("crawl4ai", None)


def test_browser_success_false_returns_browser_error(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    FakeCrawler.results = [FakeResult(success=False, error_message="net::ERR_TIMED_OUT")]
    d = Downloader({"crawler": {"waf_request_interval": 0, "max_retry": 1}},
                   max_workers=1, waf_domains={"huxiu.com"})
    try:
        r = d.submit(DownloadRequest(url="https://www.huxiu.com/a.html", kind="html")).result(timeout=3)
        assert not r.ok and r.error_kind == "browser_error"
        assert "ERR_TIMED_OUT" in r.error
    finally:
        d.close()
