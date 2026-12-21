# coding=utf-8
"""Per-source Fetcher instances + SourceRunner parallel fetch/merge."""

import threading
import time
from unittest.mock import MagicMock

from news.models import NewsItem
from news.fetcher.fetcher import Fetcher
from news.fetcher.runner import HostRateLimiter, SourceRunner


class FakeFetcher(Fetcher):
    def __init__(self, sid, items, delay=0.0, fail=False):
        self.source_id, self.source_name, self.source_type = sid, sid, "rss"
        self.enabled = True
        self._items, self._delay, self._fail = items, delay, fail
        self.seen_limiter = None

    def fetch_items(self, limiter=None):
        self.seen_limiter = limiter
        time.sleep(self._delay)
        if self._fail:
            raise RuntimeError("boom")
        return list(self._items)


def test_source_runner_parallel_and_config_order():
    a = FakeFetcher("a", [NewsItem(title="A", source_id="a", url="https://e/a")], delay=0.05)
    b = FakeFetcher("b", [NewsItem(title="B", source_id="b", url="https://e/b")])
    runner = SourceRunner([a, b], source_workers=2)
    out = runner.fetch_all()
    assert [x.source_id for x in out] == ["a", "b"]
    assert a.seen_limiter is runner._limiter and b.seen_limiter is runner._limiter


def test_source_failure_isolated():
    good = FakeFetcher("a", [NewsItem(title="A", source_id="a", url="https://e/a")])
    bad = FakeFetcher("b", [], fail=True)
    out = SourceRunner([good, bad], source_workers=2).fetch_all()
    assert [x.source_id for x in out] == ["a"]


def test_shared_host_limiter_serializes_same_host_and_parallel_hosts():
    limiter = HostRateLimiter()
    starts = []

    def call(host):
        limiter.wait(host, 40, 0.0)
        starts.append((host, time.monotonic()))

    ts = [threading.Thread(target=call, args=("api.example.com",)) for _ in range(2)]
    t0 = time.monotonic()
    [t.start() for t in ts]
    [t.join() for t in ts]
    same = sorted(v for h, v in starts if h == "api.example.com")
    assert same[1] - same[0] >= 0.035
    assert time.monotonic() - t0 >= 0.035

    starts.clear()
    t0 = time.monotonic()
    ta = threading.Thread(target=call, args=("a.com",))
    tb = threading.Thread(target=call, args=("b.com",))
    ta.start()
    tb.start()
    ta.join()
    tb.join()
    assert time.monotonic() - t0 < 0.08  # different hosts don't wait on each other


def test_fetcher_validity_rule():
    assert not Fetcher._valid(NewsItem(title="bad", source_id="x"))
    assert not Fetcher._valid(NewsItem(title="bad-guid", source_id="x", guid="g1"))
    assert Fetcher._valid(NewsItem(title="ok", source_id="x", url="https://e/a"))
    assert Fetcher._valid(NewsItem(title="inline", source_id="x", guid="g1", content="# md"))


def test_source_runner_respects_stop_event_and_workers_clamped():
    ev = threading.Event()
    ev.set()
    called = []
    fake = FakeFetcher("a", [NewsItem(title="A", source_id="a", url="https://e/a")])
    fake.fetch_items = lambda limiter=None: called.append(1) or []
    runner = SourceRunner([fake], source_workers=0, stop_event=ev)
    assert runner._source_workers == 1
    assert runner.fetch_all() == []
    assert called == []


def test_source_runner_from_config_builds_enabled_sources_only():
    cfg = {
        "app": {"timezone": "Asia/Shanghai"},
        "crawler": {
            "source_workers": 3,
            "newsnow": {
                "enabled": True,
                "url": "https://newsnow.example/api",
                "interval": 2000,
                "sources": [
                    {"id": "hot-a", "name": "Hot A"},
                    {"id": "hot-off", "name": "Hot Off", "enabled": False},
                ],
            },
            "rss": {
                "enabled": True,
                "interval": 1000,
                "sources": [
                    {"id": "rss-a", "name": "RSS A",
                     "url": "https://feeds.example/a.xml"},
                    {"id": "rss-b", "name": "RSS B",
                     "url": "https://feeds.example/b.xml", "enabled": False},
                ],
            },
        },
    }
    runner = SourceRunner.from_config(cfg)
    assert runner._source_workers == 3
    ids = [f.source_id for f in runner._fetchers]
    assert ids == ["hot-a", "rss-a"]
    types = [f.source_type for f in runner._fetchers]
    assert types == ["hotlist", "rss"]
    assert runner._fetchers[0].enabled is True
    assert runner._fetchers[0].source_name == "Hot A"


def test_newsnow_fetcher_outputs_cleaned_newsitem(monkeypatch):
    from news.fetcher.newsnow import NewsFetcher, NewsnowFetcher

    payload = {
        "status": "success",
        "updatedTime": 1766376000000,
        "items": [
            {"title": "A", "url": "https://x.com/a?utm_source=test&id=1",
             "mobileUrl": "https://m.x.com/a"},
            {"title": "A", "url": "https://x.com/a2", "mobileUrl": ""},
            {"title": "", "url": "https://x.com/skip", "mobileUrl": ""},
            {"title": "B", "url": "", "mobileUrl": ""},
        ],
    }
    import json
    monkeypatch.setattr(
        NewsFetcher, "fetch_data",
        lambda self, id_info, **kw: (json.dumps(payload), "hot-a", "Hot A"),
    )
    seen = {}
    class Limiter:
        def wait(self, host, interval_ms, jitter_ratio=0.0):
            seen.update(host=host, interval_ms=interval_ms, jitter_ratio=jitter_ratio)

    cfg = {"crawler": {"newsnow": {
        "enabled": True, "url": "https://newsnow.example/api",
        "interval": 2000, "timeout": 20,
        "sources": [{"id": "hot-a", "name": "Hot A"}],
    }}}
    f = NewsnowFetcher(cfg, cfg["crawler"]["newsnow"]["sources"][0])
    assert f.source_id == "hot-a" and f.source_name == "Hot A"
    assert f.source_type == "hotlist" and f.enabled is True
    items = f.fetch_items(Limiter())
    assert all(isinstance(it, NewsItem) for it in items)
    assert [it.title for it in items] == ["A"]  # B dropped (no url, no guid/content)
    assert items[0].url == "https://x.com/a?id=1"
    assert items[0].ranks == [[1, 4], [2, 4]]
    assert items[0].rank == 1
    assert items[0].heat_score == 75
    from datetime import datetime
    assert items[0].published_at == datetime.fromtimestamp(1766376000000 / 1000).strftime("%Y-%m-%d")
    assert seen == {"host": "newsnow.example", "interval_ms": 2000,
                    "jitter_ratio": 0.15}
    # disabled section -> no fetch
    cfg["crawler"]["newsnow"]["enabled"] = False
    f2 = NewsnowFetcher(cfg, cfg["crawler"]["newsnow"]["sources"][0])
    assert f2.enabled is False and f2.fetch_items() == []


def test_rss_fetcher_outputs_cleaned_newsitem_and_inline_fallback(monkeypatch):
    from news.fetcher import rss as rss_mod
    from news.fetcher.rss import RssFetcher

    def fake_fetch_feed(self, feed):
        return [
            {"title": "With URL", "source_id": feed.id, "source_name": feed.name,
             "source_type": "rss", "url": "https://x.com/a?utm_source=feed&id=1",
             "mobile_url": "", "rank": 0, "guid": "g1",
             "published_at": "2026-12-01T00:00:00", "summary": "s",
             "author": "a", "content": "", "category": "", "tags": []},
            {"title": "Inline", "source_id": feed.id, "source_name": feed.name,
             "source_type": "rss", "url": "", "mobile_url": "", "rank": 0,
             "guid": "g2", "published_at": "", "summary": "",
             "author": "", "content": "# inline md", "category": "", "tags": []},
            {"title": "Invalid", "source_id": feed.id, "source_name": feed.name,
             "source_type": "rss", "url": "", "mobile_url": "", "rank": 0,
             "guid": "", "published_at": "", "summary": "",
             "author": "", "content": "", "category": "", "tags": []},
        ], None

    monkeypatch.setattr(RssFetcher, "fetch_feed", fake_fetch_feed)
    feed_cfg = {"id": "rss-a", "name": "RSS A", "url": "https://feeds.example/a.xml"}
    cfg = {"crawler": {"rss": {"enabled": True, "interval": 1000,
                               "sources": [feed_cfg]}}}
    seen = {}
    class Limiter:
        def wait(self, host, interval_ms, jitter_ratio=0.0):
            seen.update(host=host, interval_ms=interval_ms,
                        jitter_ratio=jitter_ratio)

    f = RssFetcher(cfg, feed_cfg)
    assert f.source_id == "rss-a" and f.source_type == "rss" and f.enabled
    items = f.fetch_items(Limiter())
    assert [it.title for it in items] == ["With URL", "Inline"]
    assert items[0].url == "https://x.com/a?id=1" and items[0].guid == "g1"
    assert items[1].url == "" and items[1].guid == "g2"
    assert items[1].content == "# inline md"
    assert seen == {"host": "feeds.example", "interval_ms": 1000,
                    "jitter_ratio": 0.2}


def test_rss_fetcher_inline_fallback_end_to_end(monkeypatch):
    """No-URL RSS item: <content:encoded> parsed by HtmlParser, guid kept."""
    from news.fetcher.rss import RSSFeedConfig, RssFetcher

    feed_cfg = {"id": "rss-inline", "name": "Inline Feed",
                "url": "https://feeds.example/inline.xml"}
    cfg = {"crawler": {"rss": {"enabled": True, "sources": [feed_cfg]}}}
    f = RssFetcher(cfg, feed_cfg)
    feed = RSSFeedConfig(id="rss-inline", name="Inline Feed",
                         url="https://feeds.example/inline.xml")
    from news.fetcher.rss import ParsedRSSItem
    parsed = [
        ParsedRSSItem(
            title="无链接稿", url="", published_at="2026-12-01T00:00:00",
            guid="guid-inline",
            content=(
                "<html><body><article><h1>无链接标题</h1><p>"
                + "这是用于验证无链接 RSS 条目内联正文解析与保留的长段落内容。"
                  "文章详细描述了事件经过、相关背景、各方回应以及后续影响。"
                  "文中还包含具体数据与时间节点，便于正文解析器提取有效文本。"
                  "最后总结了市场参与者需要持续关注的重点事项与风险提示。"
                + "</p></article></body></html>"
            )),
    ]
    monkeypatch.setattr(f._parser, "parse", lambda content, url="": parsed)
    monkeypatch.setattr(
        "news.fetcher.rss.http_get_with_retry",
        lambda *a, **k: (MagicMock(text="<rss/>"), None),
    )
    items = f.fetch_items()
    assert len(items) == 1
    assert items[0].url == ""
    assert items[0].guid == "guid-inline"
    assert items[0].content and "无链接" in items[0].content
