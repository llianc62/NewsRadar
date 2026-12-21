# coding=utf-8
"""Crawler HTTP -> browser escalation: sync paths, main batch, retry batch."""

from concurrent.futures import Future
import time
from unittest.mock import MagicMock
import pytest
from news.crawler import Crawler, OutputStyle
from news.downloader import DownloadRequest, DownloadResponse, HostChannelPolicy
from news.models import NewsItem


def _pg(has_content=True):
    pg = MagicMock()
    pg.save_news_data.return_value = {"processed": 1, "skipped": 0}
    pg.article_has_content.return_value = has_content
    pg.record_failure.return_value = 1
    pg.get_urls_with_content.return_value = set()
    pg.get_pending_failures.return_value = []
    pg.get_missing_content_articles.return_value = []
    pg.cleanup_expired_failures.return_value = 0
    return pg


class _SeqDL:
    def __init__(self, responses_by_type):
        self.responses = responses_by_type
        self.requests = []
        self.futures = {}

    def submit(self, req):
        self.requests.append(req)
        fut = Future()
        self.futures[req.url] = fut
        res = self.responses[(req.url, req.type)] if (req.url, req.type) in self.responses else self.responses.get((req.url, None))
        if res is not None:
            fut.set_result(res)
        return fut


class _HtmlParser:
    def __init__(self, results_by_html):
        self.results_by_html = results_by_html

    def parse(self, source_id, html, url=""):
        return self.results_by_html.get(html)


_OK = {"markdown": "正文", "title": "T", "author": "", "published_at": "",
       "summary": "", "category": "", "tags": []}


def test_fetch_parse_item_waf_challenge_marks_host_and_escalates(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    cfg = {"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}
    c = Crawler(cfg, pg_db=_pg(), host_policy=policy)
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>real</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>real</html>": _OK}))
    item = c._fetch_parse_item("https://e.com/a")
    assert item.content == "正文"
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is True
    c.stop()


def test_fetch_parse_item_parse_empty_does_not_learn_and_raises_after_browser(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}, pg_db=_pg(), host_policy=policy)
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise2</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({}))
    with pytest.raises(Exception, match="无法提取页面正文内容"):
        c._fetch_parse_item("https://e.com/a")
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is False
    c.stop()


def test_fetch_parse_item_browser_start_failed_clears_learned_host(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    policy.mark_browser_first("https://e.com/a")
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}, pg_db=_pg(), host_policy=policy)
    dl = _SeqDL({("https://e.com/a", "browser"): DownloadResponse(ok=False, error="browser lane start failed: x", error_kind="browser_start_failed")})
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    with pytest.raises(RuntimeError, match="页面下载失败"):
        c._fetch_parse_item("https://e.com/a")
    assert [r.type for r in dl.requests] == ["browser"]  # 不降级 HTTP
    assert policy.is_browser_first("https://e.com/a") is False
    c.stop()


def test_enrich_content_parse_empty_escalates_without_learning(monkeypatch):
    import threading
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}, pg_db=pg, host_policy=policy)
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>ok</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>ok</html>": _OK}))
    raw = {"url": "https://e.com/a", "source_id": "s", "title": "t"}
    t = threading.Thread(target=lambda: c.enrich_content(raw), daemon=True)
    t.start(); t.join(2)
    assert not t.is_alive(), "enrich 同步回调升级死锁"
    assert raw["content"] == "正文"
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is False
    pg.record_failure.assert_not_called()
    c.stop()


def test_enrich_cancelled_does_not_resubmit_or_learn(monkeypatch):
    import threading
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    ev = threading.Event()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}},
                pg_db=pg, host_policy=policy, stop_event=ev)
    dl = _SeqDL({})  # 手工控制 future
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({}))
    raw = {"url": "https://e.com/a", "source_id": "s", "title": "t"}
    t = threading.Thread(target=lambda: c.enrich_content(raw), daemon=True)
    t.start()
    deadline = time.monotonic() + 2
    while not dl.requests and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(dl.requests) == 1 and dl.requests[0].type == "http"
    ev.set()
    dl.futures["https://e.com/a"].set_result(
        DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"))
    t.join(2)
    assert not t.is_alive()
    assert len(dl.requests) == 1
    assert policy.is_browser_first("https://e.com/a") is False
    pg.record_failure.assert_not_called()
    c.stop()


def test_parse_with_quality_empty_markdown_and_image_only(monkeypatch):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>empty</html>": {"markdown": "   "},
        "<html>img</html>": {"markdown": "![x](images/a.jpg)"},
    }))
    assert c._parse_with_quality("s", "<html>empty</html>", "u") == (None, "parse_empty")
    result, kind = c._parse_with_quality("s", "<html>img</html>", "u")
    assert result is not None and kind == ""
    c.stop()


@pytest.mark.parametrize("kind", [
    "ssl_eof", "proxy_error", "http_4xx", "timeout",
    "browser_start_failed", "browser_error", "unknown",
])
def test_should_escalate_negative_kinds(kind):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    assert c._should_escalate("http", kind) is False
    assert c._should_escalate("browser", "waf_challenge") is False
    assert c._should_escalate("http", "waf_challenge") is True
    assert c._should_escalate("http", "parse_empty") is True
    c.stop()
