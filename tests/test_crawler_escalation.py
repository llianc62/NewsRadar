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
    assert c._parse_with_quality("s", "<html>empty</html>", "u") == (
        None, "parse_empty", "No content extracted")
    result, kind, error = c._parse_with_quality("s", "<html>img</html>", "u")
    assert result is not None and kind == "" and error == ""
    c.stop()


def test_parse_with_quality_low_quality_returns_triple(monkeypatch):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>bad</html>": {"markdown": "x",
                             "quality": {"hard_fail": True, "kind": "parse_low_quality",
                                         "flags": ["template_noise", "footer_only_noise"]}},
    }))
    result, kind, error = c._parse_with_quality("s", "<html>bad</html>", "u")
    assert result is None and kind == "parse_low_quality"
    assert error == "Low quality content (flags: template_noise, footer_only_noise)"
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
    assert c._should_escalate("http", "parse_low_quality") is True
    assert c._should_escalate("browser", "parse_low_quality") is False
    c.stop()

# ── Main batch escalation ────────────────────────────────────────────


class _SyncDL:
    """submit 内同步 set_result，触发内联回调。"""
    def __init__(self, responses):
        self.responses = responses
        self.requests = []

    def submit(self, req):
        self.requests.append(req)
        fut = Future()
        fut.set_result(self.responses[(req.url, req.type)])
        return fut


def test_main_batch_sync_future_escalation_no_deadlock(monkeypatch):
    import threading
    import news.crawler as crawler_mod
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    batches = []

    class _RecordingBatch(crawler_mod._MainBatch):
        def __init__(self, *a, **kw):
            object.__setattr__(self, "pending_history", [0])
            super().__init__(*a, **kw)
            batches.append(self)

        def __setattr__(self, k, v):
            object.__setattr__(self, k, v)
            if k == "pending":
                hist = object.__getattribute__(self, "pending_history")
                if hist[-1] != v:
                    hist.append(v)

    monkeypatch.setattr(crawler_mod, "_MainBatch", _RecordingBatch)
    c = Crawler({"app": {"timezone": "Asia/Shanghai"},
                 "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>real</html>"),
    })

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>real</html>": _OK}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("res", c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)), daemon=True)
    t.start(); t.join(2)
    assert not t.is_alive(), "升级同步回调死锁"
    assert box["res"]["persisted"] == 1 and box["res"]["failed"] == 0
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is True
    assert batches and batches[0].pending_history == [0, 1, 2, 1, 0]
    assert min(batches[0].pending_history) >= 0
    pg.record_failure.assert_not_called()
    c.stop()


def test_main_batch_parse_empty_failure_records_once(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise1</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise2</html>"),
    })

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_called_once()
    assert pg.record_failure.call_args[0][1]["error_kind"] == "parse_empty"
    pg.mark_failure_retried.assert_not_called()
    assert pg.save_news_data.call_count == 1  # 仅最终失败元数据一次，升级前不 persist
    assert policy.is_browser_first("https://e.com/a") is False
    c.stop()


def _retry_task(task_id=9, url="https://e.com/a"):
    return {"id": task_id, "task_type": "content_fetch",
            "context": {"url": url, "source_id": "s", "title": "A"},
            "retry_times": 0, "max_retry": 3, "last_retry": None,
            "status": "pending", "created_at": "2026-12-22 00:00:00",
            "updated_at": "2026-12-22 00:00:00"}


def test_retry_batch_escalation_success_marks_completed(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    pg.cleanup_expired_failures.return_value = 0
    pg.get_pending_failures.return_value = [_retry_task()]
    pg.get_missing_content_articles.return_value = []
    pg.article_has_content.side_effect = [False, True]
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>real</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>real</html>": _OK}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.retry_failed_tasks()
    assert res["content_success"] == 1
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.mark_failure_completed.assert_called_once_with(9)
    pg.mark_failure_retried.assert_not_called()
    pg.record_failure.assert_not_called()
    c.stop()


def test_retry_batch_escalation_failure_marks_retried_with_kind(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    pg.cleanup_expired_failures.return_value = 0
    pg.get_pending_failures.return_value = [_retry_task()]
    pg.get_missing_content_articles.return_value = []
    pg.article_has_content.return_value = False
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.retry_failed_tasks()
    assert res["content_success"] == 0
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.mark_failure_retried.assert_called_once_with(
        9, error="No content extracted", error_kind="parse_empty")
    pg.mark_failure_completed.assert_not_called()
    pg.record_failure.assert_not_called()
    c.stop()


def test_main_batch_browser_start_failed_clears_learned_and_no_escalation(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    policy.mark_browser_first("https://e.com/a")
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 1}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "browser"): DownloadResponse(ok=False, error="browser lane start failed: x", error_kind="browser_start_failed"),
    })

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["failed"] == 1
    assert [r.type for r in dl.requests] == ["browser"]
    assert policy.is_browser_first("https://e.com/a") is False
    pg.record_failure.assert_called_once()
    c.stop()


def test_main_batch_browser_waf_challenge_marks_and_does_not_escalate(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    policy.mark_browser_first("https://e.com/a")
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 1}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "browser"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
    })

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["failed"] == 1
    assert [r.type for r in dl.requests] == ["browser"]
    assert policy.is_browser_first("https://e.com/a") is True
    assert pg.record_failure.call_args[0][1]["error_kind"] == "waf_challenge"
    c.stop()


_LOWQ = {"markdown": "x", "title": "T", "author": "", "published_at": "",
         "summary": "", "category": "", "tags": [],
         "quality": {"hard_fail": True, "kind": "parse_low_quality",
                     "flags": ["template_noise"]}}


def test_main_batch_low_quality_escalates_then_records_with_flags(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise1</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise2</html>"),
    })

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>noise1</html>": _LOWQ, "<html>noise2</html>": _LOWQ}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_called_once()
    ctx = pg.record_failure.call_args[0][1]
    assert ctx["error_kind"] == "parse_low_quality"
    assert ctx["error"] == "Low quality content (flags: template_noise)"
    assert ctx["quality_flags"] == ["template_noise"]
    assert policy.is_browser_first("https://e.com/a") is False   # 不学 host
    c.stop()


def test_enrich_low_quality_records_failure_with_flags(monkeypatch):
    import threading
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}, pg_db=pg, host_policy=policy)
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise2</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>noise</html>": _LOWQ, "<html>noise2</html>": _LOWQ}))
    raw = {"url": "https://e.com/a", "source_id": "s", "title": "t"}
    t = threading.Thread(target=lambda: c.enrich_content(raw), daemon=True)
    t.start(); t.join(2)
    assert not t.is_alive(), "enrich 同步回调升级死锁"
    assert "content" not in raw or raw.get("content") == ""
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is False
    pg.record_failure.assert_called_once()
    ctx = pg.record_failure.call_args[0][1]
    assert ctx["error_kind"] == "parse_low_quality"
    assert ctx["error"] == "Low quality content (flags: template_noise)"
    assert ctx["quality_flags"] == ["template_noise"]
    c.stop()


_SHELL = {"markdown": "x", "title": "T", "author": "", "published_at": "",
          "summary": "", "category": "", "tags": [],
          "quality": {"hard_fail": False, "kind": "", "flags": ["site_shell"],
                      "drop": True}}
_SHELL_MIXED = {"markdown": "x", "title": "T", "author": "", "published_at": "",
                "summary": "", "category": "", "tags": [],
                "quality": {"hard_fail": True, "kind": "parse_low_quality",
                            "flags": ["media_only_invalid", "site_shell"],
                            "drop": True}}


def test_parse_with_quality_drop_precedes_hard_fail(monkeypatch):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>m</html>": _SHELL_MIXED}))
    result, kind, error = c._parse_with_quality("s", "<html>m</html>", "u")
    assert result is None and kind == "site_shell"
    assert error == "Site shell (flags: media_only_invalid, site_shell)"
    c.stop()


def test_should_escalate_drop_kinds():
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    assert c._should_escalate("http", "site_shell") is True
    assert c._should_escalate("http", "http_blocked") is True
    assert c._should_escalate("http", "http_not_found") is False
    assert c._should_escalate("browser", "site_shell") is False
    assert c._should_escalate("browser", "http_blocked") is False
    c.stop()


def test_main_batch_site_shell_escalates_then_drops_without_persist(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>shell1</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>shell2</html>"),
    })

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>shell1</html>": _SHELL, "<html>shell2</html>": _SHELL}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 0
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_not_called()
    pg.save_news_data.assert_not_called()
    pg.mark_failure_retried.assert_not_called()
    pg.mark_failure_completed.assert_not_called()
    c.stop()


def test_main_batch_http_not_found_drops_without_browser(monkeypatch):
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SyncDL({("https://e.com/a", "http"): DownloadResponse(
        ok=False, error="HTTP 404", error_kind="http_not_found")})

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 0
    assert [r.type for r in dl.requests] == ["http"]
    pg.record_failure.assert_not_called()
    pg.save_news_data.assert_not_called()
    c.stop()


def test_main_batch_http_blocked_escalates_browser_then_drops(monkeypatch):
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    blocked = DownloadResponse(ok=False, error="HTTP 403", error_kind="http_blocked")
    dl = _SyncDL({("https://e.com/a", "http"): blocked, ("https://e.com/a", "browser"): blocked})

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 0
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_not_called()
    pg.save_news_data.assert_not_called()
    c.stop()


def test_retry_batch_drop_marks_completed_and_deletes_empty_row(monkeypatch):
    pg = _pg()
    pg.cleanup_expired_failures.return_value = 0
    pg.get_pending_failures.return_value = [_retry_task()]
    pg.get_missing_content_articles.return_value = []
    pg.article_has_content.return_value = False
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SyncDL({("https://e.com/a", "http"): DownloadResponse(
        ok=False, error="HTTP 404", error_kind="http_not_found")})
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.retry_failed_tasks()
    assert res["content_success"] == 0
    pg.mark_failure_completed.assert_called_once_with(9)
    pg.delete_empty_article_by_url.assert_called_once_with("https://e.com/a")
    pg.record_failure.assert_not_called()
    pg.mark_failure_retried.assert_not_called()
    c.stop()


def test_retry_batch_refetch_drop_keeps_article(monkeypatch):
    pg = _pg()
    pg.cleanup_expired_failures.return_value = 0
    task = _retry_task()
    task["context"]["refetch_article_id"] = 5
    pg.get_pending_failures.return_value = [task]
    pg.get_missing_content_articles.return_value = []
    pg.article_has_content.return_value = False
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SyncDL({("https://e.com/a", "http"): DownloadResponse(
        ok=False, error="HTTP 404", error_kind="http_not_found")})
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    c.retry_failed_tasks()
    pg.mark_failure_completed.assert_called_once_with(9)
    pg.delete_empty_article_by_url.assert_not_called()
    c.stop()


def test_enrich_content_site_shell_marks_drop(monkeypatch):
    import threading
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>shell1</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>shell2</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>shell1</html>": _SHELL, "<html>shell2</html>": _SHELL}))
    raw = {"url": "https://e.com/a", "source_id": "s", "title": "t"}
    t = threading.Thread(target=lambda: c.enrich_content(raw), daemon=True)
    t.start(); t.join(2)
    assert not t.is_alive(), "enrich 同步回调升级死锁"
    assert raw.get("_drop") is True
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_not_called()
    c.stop()


def test_fetch_parse_item_http_not_found_raises_without_browser(monkeypatch):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}},
                pg_db=_pg(), host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SeqDL({("https://e.com/a", "http"): DownloadResponse(
        ok=False, error="HTTP 404", error_kind="http_not_found")})
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    with pytest.raises(Exception, match="页面下载失败"):
        c._fetch_parse_item("https://e.com/a")
    assert [r.type for r in dl.requests] == ["http"]
    c.stop()
