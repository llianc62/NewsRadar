"""parser-audit: pure aggregation + registry describe."""

from news.parser import registry
from cli.parser_audit import _clamp_days, _enabled_source_ids, audit_articles


def test_audit_articles_excludes_empty_and_counts_flags():
    rows = [
        {"source_id": "a", "content": "正文" * 100, "created_at": None},
        {"source_id": "a", "content": "", "created_at": None},
        {"source_id": "a", "content": None, "created_at": None},
        {"source_id": "b", "content": "本内容未经允许不得转载。授权事宜请联系 hezuo@huxiu.com。", "created_at": None},
    ]
    out = audit_articles(rows, lambda sid, url="": {"parser": "HtmlParser", "is_default": True}, {"a", "b"})
    a = next(r for r in out if r["source_id"] == "a")
    assert a["articles"] == 1 and a["empty_content"] == 2 and a["active"] is True and a["is_default"] is True
    b = next(r for r in out if r["source_id"] == "b")
    assert b["empty_content"] == 0 and b["footer_only_noise"] == 1


def test_registry_describe_default_and_dedicated():
    d = registry.describe("nonexistent-source", "")
    assert d == {"parser": "HtmlParser", "is_default": True}
    d = registry.describe("thepaper", "")
    assert d["parser"] == "ThepaperParser" and d["is_default"] is False
    assert registry.describe("yicai-news", "")["is_default"] is True   # 独立 HtmlParser 实例也按类型判默认


def test_enabled_source_ids_rule():
    config = {"crawler": {
        "newsnow": {"sources": [{"id": "nw-a"}, {"id": "nw-b"}]},
        "rss": {"sources": [{"id": "r-on"}, {"id": "r-off", "enabled": False},
                             {"id": "r-default"}]},
    }}
    assert _enabled_source_ids(config) == {"nw-a", "nw-b", "r-on", "r-default"}


def test_days_clamped_to_retention():
    assert _clamp_days(999, 7) == 7 and _clamp_days(0, 7) == 1
