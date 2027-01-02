# coding=utf-8
"""ifeng 实时更新 event timeline recovery (issue #38).

Server HTML is an empty React shell (crawl4ai flags it as script_heavy_shell);
entries are fetched from the timeline API and synthesized into <article>.
"""

import json
import logging
from pathlib import Path

import pytest

from news.crawler import Crawler
from news.ifeng_timeline import (
    fetch_timeline_html,
    render_timeline_html,
    timeline_event_id,
)
from news.parser.quality import visible_text_len
from news.parser.sites.ifeng import IfengParser

FIXTURE = Path(__file__).parent / "parser_sites" / "fixtures" / "ifeng_timeline_api.json"
API_DATA = json.loads(FIXTURE.read_text(encoding="utf-8"))
EVENT_ID = "8r727OWpK5W"
TIMELINE_URL = (
    "https://ishare.ifeng.com/loc/timeline/event/8r727OWpK5W"
    "?isFull=0&immersion=true&ifengsp=1"
)
PC_URL = "https://news.ifeng.com/loc/timeline/event/8zE00zrtypy"
# Representative server shell: metadata only, empty #root, no entries.
SHELL_HTML = (
    '<!doctype html><html><head><meta charset="utf-8"><title>时间线</title></head>'
    '<body><div id="root"></div><script>var allData = {"live":null,'
    '"hasLive":false,"docData":{"title":"实时更新丨伊朗总统称将进行毁灭性回应，'
    '美国警告勿报复","skey":"423e47","base62Id":"8r727OWpK5W"},'
    '"params":{"id":"8r727OWpK5W"}};</script>'
    '<script defer src="https://x2.ifengimg.com/fe/custom/timeline/mobile_event.js">'
    "</script></body></html>"
)
CFG = {"crawler": {"timeout": 5}}


class _FakeResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class _FakeGet:
    def __init__(self, data=None, exc=None):
        self.data = data
        self.exc = exc
        self.calls = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers,
                           "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        return _FakeResponse(self.data)


@pytest.mark.parametrize("url,expected", [
    (TIMELINE_URL, EVENT_ID),
    (PC_URL, "8zE00zrtypy"),
    ("https://timeline.ifeng.com/loc/timeline/event/abc123/", "abc123"),
    ("https://news.ifeng.com/c/8zKmJjcc3tC", ""),
    ("https://example.com/loc/timeline/event/8r727OWpK5W", ""),
    ("https://ishare.ifeng.com/loc/timeline/event/", ""),
])
def test_timeline_event_id(url, expected):
    assert timeline_event_id(url) == expected


def test_render_and_parse_timeline_entries():
    html = render_timeline_html(API_DATA)
    result = IfengParser().parse(html, url=TIMELINE_URL)
    assert result is not None
    assert result["title"] == API_DATA["timeline"]["displayTitle"]
    md = result["markdown"]
    for node in API_DATA["nodes"]:
        assert node["title"] in md
        desc = node["description"].replace("<br/>", " ")
        assert desc[:30].replace("【", "") in md
    assert "2027-01-02 15:55" in md
    assert "https://original.ifeng.com/c/8zMIo1ROier" in md
    assert (
        "https://x0.ifengimg.com/ucms/2027_01/"
        "C1D63FEF7992373E54A35D69EE40EC93C138F546_size124_w690_h1201.jpg"
    ) in md
    assert result["quality"]["drop"] is False
    assert result["quality"]["hard_fail"] is False
    assert visible_text_len(md) > 400
    assert "var allData" not in md
    assert "<br" not in md


def test_render_timeline_empty_nodes_returns_empty():
    assert render_timeline_html({"timeline": {"title": "x"}, "nodes": []}) == ""


def test_fetch_timeline_html_requests_api_by_event_id(monkeypatch):
    fake = _FakeGet(API_DATA)
    monkeypatch.setattr("news.ifeng_timeline.requests.get", fake)
    html = fetch_timeline_html(TIMELINE_URL)
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["url"].endswith(f"/timeline/front/api/timelines/{EVENT_ID}")
    assert call["params"]["page"] == 1
    assert call["params"]["size"] > 0
    assert call["headers"]["Referer"] == TIMELINE_URL
    assert API_DATA["nodes"][0]["title"] in html


def test_fetch_timeline_html_skips_non_timeline_url(monkeypatch):
    fake = _FakeGet(API_DATA)
    monkeypatch.setattr("news.ifeng_timeline.requests.get", fake)
    assert fetch_timeline_html("https://news.ifeng.com/c/8zKmJjcc3tC") == ""
    assert fake.calls == []


def test_fetch_timeline_html_returns_empty_on_api_error(monkeypatch):
    monkeypatch.setattr(
        "news.ifeng_timeline.requests.get",
        _FakeGet(exc=TimeoutError("timeline API down")),
    )
    assert fetch_timeline_html(TIMELINE_URL) == ""


def test_fetch_timeline_html_logs_failure_and_returns_empty(monkeypatch, caplog):
    monkeypatch.setattr(
        "news.ifeng_timeline.requests.get",
        _FakeGet(exc=TimeoutError("timeline API down")),
    )
    with caplog.at_level(logging.WARNING, logger="news.ifeng_timeline"):
        assert fetch_timeline_html(TIMELINE_URL) == ""
    messages = [r.getMessage() for r in caplog.records]
    assert any(EVENT_ID in m and "timeline API down" in m for m in messages)


def test_fetch_timeline_html_returns_empty_on_malformed_json(monkeypatch):
    class _BadJsonResponse:
        def raise_for_status(self):
            return None

        def json(self):
            raise ValueError("bad json")

    monkeypatch.setattr(
        "news.ifeng_timeline.requests.get",
        lambda *a, **k: _BadJsonResponse(),
    )
    assert fetch_timeline_html(TIMELINE_URL) == ""


def test_parse_with_quality_recovers_ifeng_timeline_shell(monkeypatch):
    """Shell parses empty; timeline API recovery yields entries instead."""
    fake = _FakeGet(API_DATA)
    monkeypatch.setattr("news.ifeng_timeline.requests.get", fake)
    crawler = Crawler(CFG)
    result, kind, error = crawler._parse_with_quality(
        "ifeng", SHELL_HTML, TIMELINE_URL)
    assert result is not None, (kind, error)
    assert kind == "" and error == ""
    md = result["markdown"]
    for node in API_DATA["nodes"]:
        assert node["title"] in md
    assert result["quality"]["drop"] is False
    assert len(fake.calls) == 1


def test_parse_with_quality_pc_timeline_url_also_recovers(monkeypatch):
    monkeypatch.setattr("news.ifeng_timeline.requests.get", _FakeGet(API_DATA))
    crawler = Crawler(CFG)
    result, kind, error = crawler._parse_with_quality("ifeng", SHELL_HTML, PC_URL)
    assert result is not None, (kind, error)
    assert API_DATA["nodes"][0]["title"] in result["markdown"]


def test_parse_with_quality_non_timeline_shell_keeps_failure(monkeypatch):
    fake = _FakeGet(API_DATA)
    monkeypatch.setattr("news.ifeng_timeline.requests.get", fake)
    crawler = Crawler(CFG)
    result, kind, error = crawler._parse_with_quality(
        "ifeng", SHELL_HTML, "https://news.ifeng.com/c/8zKmJjcc3tC")
    assert result is None
    assert kind == "parse_empty"
    assert error == "No content extracted"
    assert fake.calls == []


def test_parse_with_quality_timeline_api_failure_keeps_failure(monkeypatch):
    monkeypatch.setattr(
        "news.ifeng_timeline.requests.get",
        _FakeGet(exc=TimeoutError("timeline API down")),
    )
    crawler = Crawler(CFG)
    result, kind, error = crawler._parse_with_quality(
        "ifeng", SHELL_HTML, TIMELINE_URL)
    assert result is None
    assert kind == "parse_empty"
