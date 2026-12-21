# coding=utf-8
"""Main content pipeline: parallel source merge, immediate persist, CI path."""

import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from news.crawler import Crawler, OutputStyle
from news.downloader import DownloadRequest, DownloadResponse
from news.models import NewsItem

CFG = {"app": {"timezone": "Asia/Shanghai"},
       "crawler": {"max_workers": 2, "timeout": 5, "max_retry": 1},
       "storage": {"local": {"data_path": "output"}}}


def _mock_pg(processed=1, skipped=0, has_content=True):
    pg = MagicMock()
    pg.save_news_data.return_value = {"processed": processed, "skipped": skipped}
    pg.article_has_content.return_value = has_content
    pg.record_failure.return_value = 1
    pg.get_missing_content_articles.return_value = []
    pg.get_pending_failures.return_value = []
    pg.get_urls_with_content.return_value = set()
    pg.cleanup_expired_failures.return_value = 0
    return pg


class FakeDownloader:
    def __init__(self, results=None):
        self.requests = []
        self.futures = {}
        self.results = results or {}

    def submit(self, req):
        self.requests.append(req)
        fut = Future()
        self.futures[req.url] = fut
        if req.url in self.results:
            res = self.results[req.url]
            if isinstance(res, BaseException):
                raise res
            fut.set_result(res)
        return fut


class FakeParser:
    def __init__(self, result=None):
        self.result = result if result is not None else {
            "markdown": "**md**", "title": "Parsed Title", "author": "Auth",
            "published_at": "2026-12-01 10:00:00", "summary": "Sum",
            "category": "Cat", "tags": ["t1"],
        }
        self.calls = []

    def parse(self, source_id, html, url=""):
        self.calls.append((source_id, html, url))
        return self.result


class SpyAnalyzer:
    def __init__(self):
        self.sentiment_calls = []
        self.keyword_calls = []
        self.heat_calls = []

    def analyze_sentiment(self, items):
        self.sentiment_calls.append(list(items))

    def analyze_keywords(self, items):
        self.keyword_calls.append(list(items))

    def analyze_heat(self, items):
        self.heat_calls.append(list(items))
        for it in items:
            if isinstance(it, dict):
                it["heat_score"] = 7
            else:
                it.heat_score = 7


class FakeSR:
    def __init__(self, items):
        self._items = items

    def fetch_all(self):
        return list(self._items)


def _setup(crawler, monkeypatch, items, downloader=None, parser=None,
           analyzer=None, pg=None):
    monkeypatch.setattr(crawler, "_get_source_runner", lambda: FakeSR(items))
    if downloader is not None:
        monkeypatch.setattr(crawler, "_get_main_downloader", lambda: downloader)
    if parser is not None:
        monkeypatch.setattr(crawler, "parser", parser)
    if analyzer is not None:
        monkeypatch.setattr(crawler, "_get_analyzer", lambda: analyzer)
    else:
        monkeypatch.setattr(crawler, "_get_analyzer", lambda: None)
    pg = pg or getattr(crawler, "_pg_db", None)


def test_fast_article_persisted_before_slow(monkeypatch):
    pg = _mock_pg()
    crawler = Crawler(CFG, pg_db=pg)
    parser = FakeParser()
    fake = FakeDownloader()
    _setup(crawler, monkeypatch, [
        NewsItem(title="A", source_id="a", source_type="rss", url="https://e/a"),
        NewsItem(title="B", source_id="b", source_type="rss", url="https://e/b"),
    ], downloader=fake, parser=parser)

    persisted = []
    a_done = threading.Event()

    def fake_persist(item, output_style):
        persisted.append(item.url)
        if item.url == "https://e/a":
            a_done.set()
        return {"processed": 1, "skipped": 0}

    monkeypatch.setattr(crawler, "persist", fake_persist)
    result_box = {}
    t = threading.Thread(
        target=lambda: result_box.setdefault(
            "res", crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)))
    t.start()
    deadline = time.monotonic() + 2
    while len(fake.requests) < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(fake.requests) == 2
    assert fake.requests[0].kind == "html" and fake.requests[0].priority > 0

    fake.futures["https://e/a"].set_result(
        DownloadResponse(ok=True, html="<html>A</html>"))
    assert a_done.wait(2)
    assert persisted == ["https://e/a"]
    assert t.is_alive()

    fake.futures["https://e/b"].set_result(
        DownloadResponse(ok=True, html="<html>B</html>"))
    t.join(2)
    assert not t.is_alive()
    assert persisted == ["https://e/a", "https://e/b"]
    res = result_box["res"]
    assert res == {"total": 2, "hotlist": 0, "rss": 2,
                   "persisted": 2, "failed": 0}
    crawler.stop()


def test_stop_before_submit_no_html_submitted(monkeypatch):
    ev = threading.Event()
    ev.set()
    crawler = Crawler(CFG, stop_event=ev)
    called = []

    class FakeD:
        def submit(self, req):
            called.append(req)

    monkeypatch.setattr(crawler, "_get_source_runner", lambda: FakeSR(
        [NewsItem(title="A", source_id="a", url="https://e/a")]))
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: FakeD())
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert called == [] and res["persisted"] == 0 and res["failed"] == 0


def test_stop_during_source_fetch_submits_nothing(monkeypatch):
    ev = threading.Event()
    crawler = Crawler(CFG, stop_event=ev)
    called = []

    class StoppingSR:
        def fetch_all(self):
            ev.set()
            return [NewsItem(title="A", source_id="a", url="https://e/a")]

    class FakeD:
        def submit(self, req):
            called.append(req)

    monkeypatch.setattr(crawler, "_get_source_runner", lambda: StoppingSR())
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: FakeD())
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert called == [] and res["persisted"] == 0 and res["failed"] == 0


def test_hotlist_skip_not_settled(monkeypatch):
    pg = _mock_pg(processed=0, skipped=1, has_content=False)
    crawler = Crawler(CFG, pg_db=pg)
    fake = FakeDownloader({"https://e/a": DownloadResponse(ok=True, html="<html>x</html>")})
    _setup(crawler, monkeypatch,
           [NewsItem(title="A", source_id="a", source_type="hotlist", url="https://e/a")],
           downloader=fake, parser=FakeParser())
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    assert pg.save_news_data.call_count == 1
    pg.record_failure.assert_called_once()
    ctx = pg.record_failure.call_args[0][1]
    assert ctx["error_kind"] == "persist_failed"
    assert ctx["error"] == "persist did not write content"
    pg.mark_failure_completed.assert_not_called()
    crawler.stop()


def test_html_failure_records_failure_and_persists_empty_metadata(monkeypatch):
    pg = _mock_pg()
    crawler = Crawler(CFG, pg_db=pg)
    spy = SpyAnalyzer()
    fake = FakeDownloader({"https://e/a": DownloadResponse(
        ok=False, error="HTTP 500", error_kind="http_5xx")})
    _setup(crawler, monkeypatch,
           [NewsItem(title="A", source_id="a", source_type="rss", url="https://e/a")],
           downloader=fake, parser=FakeParser(), analyzer=spy)
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    pg.record_failure.assert_called_once()
    task_type, ctx = pg.record_failure.call_args[0][:2]
    assert task_type == "content_fetch"
    assert ctx["error"] == "HTTP 500" and ctx["url"] == "https://e/a"
    assert ctx["error_kind"] == "http_5xx"
    assert spy.sentiment_calls == [] and len(spy.heat_calls) == 1
    assert pg.save_news_data.call_count == 1
    data = pg.save_news_data.call_args[0][0]
    saved = data.items["a"][0]
    assert saved.content == "" and saved.heat_score == 7
    crawler.stop()


def test_parse_none_records_failure_and_persists_empty_metadata(monkeypatch):
    pg = _mock_pg()
    crawler = Crawler(CFG, pg_db=pg)
    fake = FakeDownloader({"https://e/a": DownloadResponse(ok=True, html="<html>x</html>")})
    parser = FakeParser(result=None)
    parser.result = None
    _setup(crawler, monkeypatch,
           [NewsItem(title="A", source_id="a", source_type="rss", url="https://e/a")],
           downloader=fake, parser=parser)
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    pg.record_failure.assert_called_once()
    task_type, ctx = pg.record_failure.call_args[0][:2]
    assert task_type == "content_fetch" and ctx["error"] == "No content extracted"
    assert pg.save_news_data.call_count == 1
    assert pg.save_news_data.call_args[0][0].items["a"][0].content == ""
    crawler.stop()


def test_persist_exception_marks_failed_without_crash(monkeypatch):
    pg = _mock_pg()
    crawler = Crawler(CFG, pg_db=pg)
    fake = FakeDownloader({"https://e/a": DownloadResponse(ok=True, html="<html>x</html>")})
    _setup(crawler, monkeypatch,
           [NewsItem(title="A", source_id="a", source_type="rss", url="https://e/a")],
           downloader=fake, parser=FakeParser())
    monkeypatch.setattr(crawler, "persist", MagicMock(side_effect=RuntimeError("db down")))
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    pg.record_failure.assert_called_once()
    ctx = pg.record_failure.call_args[0][1]
    assert ctx["error_kind"] == "persist_failed"
    assert ctx["error"] == "db down"
    pg.mark_failure_completed.assert_not_called()
    crawler.stop()


def test_submit_raise_settles_article_and_records_failure(monkeypatch):
    pg = _mock_pg()
    crawler = Crawler(CFG, pg_db=pg)
    fake = FakeDownloader({"https://e/a": RuntimeError("downloader dead")})
    _setup(crawler, monkeypatch,
           [NewsItem(title="A", source_id="a", source_type="rss", url="https://e/a")],
           downloader=fake, parser=FakeParser())
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    task_type, ctx = pg.record_failure.call_args[0][:2]
    assert task_type == "content_fetch" and ctx["error"] == "downloader dead"
    crawler.stop()


def test_stop_during_wait_cancels_and_late_callback_discarded(monkeypatch):
    ev = threading.Event()
    pg = _mock_pg()
    crawler = Crawler(CFG, pg_db=pg, stop_event=ev)
    fake = FakeDownloader()  # future stays pending
    _setup(crawler, monkeypatch,
           [NewsItem(title="A", source_id="a", source_type="rss", url="https://e/a")],
           downloader=fake, parser=FakeParser())
    persist_mock = MagicMock(return_value={"processed": 1, "skipped": 0})
    monkeypatch.setattr(crawler, "persist", persist_mock)
    result_box = {}
    t = threading.Thread(
        target=lambda: result_box.setdefault(
            "res", crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)))
    t.start()
    deadline = time.monotonic() + 2
    while not fake.requests and time.monotonic() < deadline:
        time.sleep(0.005)
    assert fake.requests
    ev.set()
    t.join(2)
    assert not t.is_alive()
    res = result_box["res"]
    assert res["persisted"] == 0 and res["failed"] == 0

    fake.futures["https://e/a"].set_result(
        DownloadResponse(ok=True, html="<html>late</html>"))
    time.sleep(0.05)
    assert persist_mock.call_count == 0
    assert pg.record_failure.call_count == 0
    assert pg.save_news_data.call_count == 0
    crawler.stop()


def test_pg_derived_layer_after_each_persist(monkeypatch):
    pg = _mock_pg()
    crawler = Crawler(CFG, pg_db=pg)
    fake = FakeDownloader({
        "https://e/a": DownloadResponse(ok=True, html="<html>A</html>"),
        "https://e/b": DownloadResponse(ok=True, html="<html>B</html>"),
    })
    _setup(crawler, monkeypatch, [
        NewsItem(title="A", source_id="a", source_type="rss", url="https://e/a"),
        NewsItem(title="B", source_id="b", source_type="rss", url="https://e/b"),
    ], downloader=fake, parser=FakeParser())
    order = []
    monkeypatch.setattr(crawler, "persist", lambda item, output_style:
                        order.append(("persist", item.url)) or
                        {"processed": 1, "skipped": 0})
    monkeypatch.setattr(crawler, "_persist_distilled",
                        lambda items: order.append(("distilled", items[0].url)))
    monkeypatch.setattr(crawler, "_persist_embeddings",
                        lambda items: order.append(("embeddings", items[0].url)))
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 2
    for url in ("https://e/a", "https://e/b"):
        i = order.index(("persist", url))
        assert order[i + 1] == ("distilled", url)
        assert order[i + 2] == ("embeddings", url)
    crawler.stop()


def test_ci_without_content_analyzes_and_batch_persists(monkeypatch):
    crawler = Crawler(CFG)
    items = [
        NewsItem(title="A", source_id="hot", source_type="hotlist", url="https://e/a"),
        NewsItem(title="B", source_id="rss", source_type="rss", url="https://e/b"),
    ]
    monkeypatch.setattr(crawler, "_get_source_runner", lambda: FakeSR(items))
    monkeypatch.setattr(crawler, "_get_pg_db",
                        MagicMock(side_effect=RuntimeError("no pg")))
    spy = SpyAnalyzer()
    monkeypatch.setattr(crawler, "_get_analyzer", lambda: spy)
    monkeypatch.setattr(crawler, "_get_main_downloader",
                        MagicMock(side_effect=AssertionError("no downloader")))
    persist_calls = []
    monkeypatch.setattr(crawler, "persist",
                        lambda *its, output_style: persist_calls.append(
                            (list(its), output_style)))
    res = crawler.fetch_all(OutputStyle.SQLITE, with_content=False)
    assert res == {"total": 2, "hotlist": 1, "rss": 1,
                   "persisted": 2, "failed": 0}
    assert len(persist_calls) == 1
    assert len(persist_calls[0][0]) == 2
    assert persist_calls[0][1] == OutputStyle.SQLITE
    assert len(spy.heat_calls) == 1 and len(spy.heat_calls[0]) == 2
    crawler.stop()


def test_crawler_init_lazy_no_downloader_or_threads():
    c = Crawler(CFG)
    assert c._main_downloader is None and c._image_downloader is None
    assert c._source_runner is None and c._analyzer_worker_thread is None
    assert not any(t.name.startswith(("downloader-", "waf-lane", "crawler-analyzer"))
                   for t in threading.enumerate())
    c.stop()


def test_import_crawler_does_not_import_crawl4ai():
    root = Path(__file__).parent.parent
    out = subprocess.check_output(
        [sys.executable, "-c",
         "import news.crawler, sys; print('crawl4ai' in sys.modules)"],
        cwd=str(root),
    )
    assert out.strip() == b"False"


# ── enrich_content ───────────────────────────────────────────────


def test_enrich_content_enriches_newsitem_without_analyze_or_persist(monkeypatch):
    crawler = Crawler(CFG, pg_db=_mock_pg())
    fake = FakeDownloader({
        "https://e/a": DownloadResponse(ok=True, html="<html>ok</html>")})
    parser = FakeParser()
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: fake)
    monkeypatch.setattr(crawler, "parser", parser)
    monkeypatch.setattr(crawler, "_analyze_items",
                        MagicMock(side_effect=AssertionError("no analyze")))
    monkeypatch.setattr(crawler, "persist",
                        MagicMock(side_effect=AssertionError("no persist")))
    item = NewsItem(title="t", source_id="s", url="https://e/a")
    crawler.enrich_content(item)
    assert item.content == "**md**" and item.title == "Parsed Title"
    assert item.author == "Auth" and item.published_at == "2026-12-01 10:00:00"
    assert item.summary == "Sum" and item.category == "Cat"
    assert item.tags == ["t1"]
    assert parser.calls == [("s", "<html>ok</html>", "https://e/a")]
    crawler.stop()


def test_enrich_content_dict_writes_back_fields(monkeypatch):
    crawler = Crawler(CFG, pg_db=_mock_pg())
    fake = FakeDownloader({
        "https://e/a": DownloadResponse(ok=True, html="<html>ok</html>")})
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: fake)
    monkeypatch.setattr(crawler, "parser", FakeParser())
    raw = {"url": "https://e/a", "source_id": "s", "source_name": "S",
           "title": "t"}
    crawler.enrich_content(raw)
    assert raw["content"] == "**md**" and raw["title"] == "Parsed Title"
    assert raw["author"] == "Auth"
    assert raw["published_at"] == "2026-12-01 10:00:00"
    assert raw["summary"] == "Sum" and raw["category"] == "Cat"
    assert raw["tags"] == ["t1"]
    crawler.stop()


def test_enrich_content_skips_existing_content_and_no_url_and_stops(monkeypatch):
    crawler = Crawler(CFG, pg_db=_mock_pg())
    fake = FakeDownloader()
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: fake)
    crawler.enrich_content(
        NewsItem(title="has", source_id="s", url="https://e/a", content="old"),
        NewsItem(title="nourl", source_id="s", url=""),
        {"title": "already", "url": "https://e/b", "content": "old"},
    )
    assert fake.requests == []
    crawler.stop()

    ev = threading.Event()
    ev.set()
    c2 = Crawler(CFG, stop_event=ev)
    fake2 = FakeDownloader()
    monkeypatch.setattr(c2, "_get_main_downloader", lambda: fake2)
    c2.enrich_content(NewsItem(title="x", source_id="s", url="https://e/c"))
    assert fake2.requests == []


def test_enrich_content_records_failure_on_parse_none(monkeypatch):
    pg = _mock_pg()
    crawler = Crawler(CFG, pg_db=pg)
    fake = FakeDownloader({
        "https://e/a": DownloadResponse(ok=True, html="<html>noise</html>")})
    parser = FakeParser()
    parser.result = None
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: fake)
    monkeypatch.setattr(crawler, "parser", parser)
    raw = {"url": "https://e/a", "source_id": "s", "title": "t"}
    crawler.enrich_content(raw)
    assert raw.get("content", "") == ""
    pg.record_failure.assert_called_once()
    assert pg.record_failure.call_args[0][1]["error"] == "No content extracted"
    assert pg.record_failure.call_args[0][1]["error_kind"] == "parse_empty"
    crawler.stop()


# ── Crawler.fetch ────────────────────────────────────────────────


def test_fetch_cleans_url_and_persists_with_derived_layer(monkeypatch):
    pg = _mock_pg()
    crawler = Crawler(CFG, pg_db=pg)
    fake = FakeDownloader({
        "https://e/a?id=1": DownloadResponse(ok=True, html="<html>ok</html>")})
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: fake)
    parser = FakeParser()
    monkeypatch.setattr(crawler, "parser", parser)
    monkeypatch.setattr(crawler, "_get_analyzer", lambda: SpyAnalyzer())
    order = []
    monkeypatch.setattr(crawler, "persist", lambda item, output_style:
                        order.append(("persist", item.url, item.content)) or
                        {"processed": 1, "skipped": 0})
    monkeypatch.setattr(crawler, "_persist_distilled",
                        lambda items: order.append(("distilled", items[0].url)))
    monkeypatch.setattr(crawler, "_persist_embeddings",
                        lambda items: order.append(("embeddings", items[0].url)))
    crawler.fetch("https://e/a?utm_source=x&id=1", OutputStyle.POSTGRESQL)
    assert fake.requests[0].url == "https://e/a?id=1"
    assert fake.requests[0].kind == "html"
    assert parser.calls[0][2] == "https://e/a?id=1"
    assert order == [
        ("persist", "https://e/a?id=1", "**md**"),
        ("distilled", "https://e/a?id=1"),
        ("embeddings", "https://e/a?id=1"),
    ]
    crawler.stop()


def test_fetch_raises_on_download_or_parse_failure(monkeypatch):
    crawler = Crawler(CFG, pg_db=_mock_pg())
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: FakeDownloader({
        "https://e/a": DownloadResponse(ok=False, error="HTTP 500")}))
    with pytest.raises(Exception, match="页面下载失败"):
        crawler.fetch("https://e/a", OutputStyle.POSTGRESQL)

    crawler2 = Crawler(CFG, pg_db=_mock_pg())
    monkeypatch.setattr(crawler2, "_get_main_downloader", lambda: FakeDownloader({
        "https://e/a": DownloadResponse(ok=True, html="<html>x</html>")}))
    parser = FakeParser()
    parser.result = None
    monkeypatch.setattr(crawler2, "parser", parser)
    with pytest.raises(Exception, match="无法提取页面正文内容"):
        crawler2.fetch("https://e/a", OutputStyle.POSTGRESQL)


def test_fetch_without_content_persists_metadata_only(monkeypatch):
    crawler = Crawler(CFG)
    fake = FakeDownloader({
        "https://e/a": DownloadResponse(ok=True, html="<html>x</html>")})
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: fake)
    monkeypatch.setattr(crawler, "parser", FakeParser())
    spy = SpyAnalyzer()
    monkeypatch.setattr(crawler, "_get_analyzer", lambda: spy)
    saved = []
    monkeypatch.setattr(crawler, "persist",
                        lambda item, output_style: saved.append(item))
    crawler.fetch("https://e/a", OutputStyle.POSTGRESQL, with_content=False)
    assert len(saved) == 1 and saved[0].content == ""
    assert saved[0].title == "Parsed Title"
    assert spy.heat_calls and spy.sentiment_calls == []
    crawler.stop()


def test_persist_settled_ignores_processed_shortcut_and_reads_back(monkeypatch):
    """processed>0 must not short-circuit; DB readback false -> not settled."""
    pg = _mock_pg(processed=1, skipped=0, has_content=False)
    crawler = Crawler(CFG, pg_db=pg)
    fake = FakeDownloader({
        "https://e/a": DownloadResponse(ok=True, html="<html>x</html>")})
    _setup(crawler, monkeypatch,
           [NewsItem(title="A", source_id="a", source_type="rss",
                     url="https://e/a")],
           downloader=fake, parser=FakeParser())
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    pg.article_has_content.assert_called_once_with("https://e/a")
    crawler.stop()


def test_persist_settled_cleans_url_for_readback(monkeypatch):
    pg = _mock_pg(has_content=True)
    crawler = Crawler(CFG, pg_db=pg)
    settled = crawler._persist_settled(
        NewsItem(title="A", source_id="a", url="https://e/a?utm_source=x"),
        {"processed": 0, "skipped": 0}, OutputStyle.POSTGRESQL)
    assert settled is True
    pg.article_has_content.assert_called_once_with("https://e/a")
    crawler.stop()


def test_persist_settled_db_error_returns_false(monkeypatch):
    pg = _mock_pg()
    pg.article_has_content.side_effect = RuntimeError("db down")
    crawler = Crawler(CFG, pg_db=pg)
    assert crawler._persist_settled(
        NewsItem(title="A", source_id="a", url="https://e/a"),
        {"processed": 1, "skipped": 0}, OutputStyle.POSTGRESQL) is False
    crawler.stop()


def test_persist_settled_no_url_guid_readback(monkeypatch):
    pg = _mock_pg(processed=1)
    crawler = Crawler(CFG, pg_db=pg)
    item = NewsItem(title="Inline", source_id="rss-a", source_type="rss",
                    guid="g1", content="md")
    pg.article_has_content_by_guid.return_value = False
    assert crawler._persist_settled(
        item, {"processed": 1, "skipped": 0},
        OutputStyle.POSTGRESQL) is False
    pg.article_has_content_by_guid.assert_called_once_with("rss-a", "g1")
    pg.article_has_content_by_guid.return_value = True
    assert crawler._persist_settled(
        item, {"processed": 0, "skipped": 1},
        OutputStyle.POSTGRESQL) is True
    crawler.stop()


def test_inline_rss_item_persisted_via_guid_readback(monkeypatch):
    pg = _mock_pg(processed=1)
    pg.article_has_content_by_guid.return_value = True
    crawler = Crawler(CFG, pg_db=pg)
    item = NewsItem(title="Inline", source_id="rss-a", source_type="rss",
                    guid="g1", content="**inline md**")
    _setup(crawler, monkeypatch, [item])
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["total"] == 1 and res["persisted"] == 1 and res["failed"] == 0
    pg.article_has_content_by_guid.assert_called_once_with("rss-a", "g1")
    assert pg.article_has_content.call_count == 0
    crawler.stop()
