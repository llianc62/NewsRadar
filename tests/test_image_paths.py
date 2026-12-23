from datetime import datetime
from news.image_paths import (
    build_image_object_dates,
    choose_legacy_image_date,
    rewrite_legacy_image_paths,
)


def test_build_image_object_dates_filters_and_groups():
    keys = [
        "news/2026-12-10/images/a.jpg",
        "news/2026-12-11/images/a.jpg",
        "news/2026-12-11/images/b.png",
        "news/other/images/c.jpg",
        "videos/2026-12-10/images/d.jpg",
        "news/2026-12-10/images/sub/e.png",
    ]
    assert build_image_object_dates(keys) == {
        "a.jpg": {"2026-12-10", "2026-12-11"},
        "b.png": {"2026-12-11"},
        "sub/e.png": {"2026-12-10"},
    }


def test_choose_legacy_image_date_priority():
    created = datetime(2026, 12, 10, 12, 0)
    updated = datetime(2026, 12, 11, 12, 0)
    assert choose_legacy_image_date(
        {"2026-12-09", "2026-12-10", "2026-12-11"}, created, updated
    ) == "2026-12-11"
    assert choose_legacy_image_date(
        {"2026-12-09", "2026-12-10"}, created, updated
    ) == "2026-12-10"
    assert choose_legacy_image_date(
        {"2026-12-09"}, created, updated
    ) == "2026-12-09"
    assert choose_legacy_image_date(
        {"2026-12-11"}, created, updated
    ) == "2026-12-11"
    assert choose_legacy_image_date(
        {"2026-12-11"}, created, datetime(2026, 12, 13, 12, 0)
    ) == "2026-12-11"
    assert choose_legacy_image_date({"2026-01-01"}, created, updated) is None
    assert choose_legacy_image_date(set(), created, updated) is None


def test_rewrite_legacy_image_paths_anchors_preserves_and_counts():
    created = datetime(2026, 12, 10)
    updated = datetime(2026, 12, 12)
    dates = {
        "a.jpg": {"2026-12-10"},
        "b.png": {"2026-12-12"},
        "c.jpg": {"2026-12-09"},
    }
    content = (
        '![a](images/a.jpg "title")\n'
        '<img alt="b" src="images/b.png">\n'
        "![c](images/c.jpg)\n"
        "![missing](images/missing.jpg)\n"
        "text images/a.jpg prose\n"
        "![remote](https://cdn/x/images/a.jpg)\n"
        "![dated](news/2026-12-10/images/a.jpg)\n"
        "![dup](images/a.jpg) ![dup2](images/a.jpg)"
    )
    new, rewritten, unresolved = rewrite_legacy_image_paths(
        content, dates, created, updated
    )
    assert '![a](news/2026-12-10/images/a.jpg "title")' in new
    assert '![c](news/2026-12-09/images/c.jpg)' in new
    assert '<img alt="b" src="news/2026-12-12/images/b.png">' in new
    assert "![missing](images/missing.jpg)" in new
    assert "text images/a.jpg prose" in new
    assert "![remote](https://cdn/x/images/a.jpg)" in new
    assert "![dated](news/2026-12-10/images/a.jpg)" in new
    assert "![dup](news/2026-12-10/images/a.jpg) ![dup2](news/2026-12-10/images/a.jpg)" in new
    assert rewritten == 5 and unresolved == 1
    assert rewrite_legacy_image_paths("plain", dates, created, updated) == ("plain", 0, 0)


def test_rewrite_legacy_image_paths_single_quote_html():
    dates = {"b.png": {"2026-12-12"}}
    created = datetime(2026, 12, 12)
    out = rewrite_legacy_image_paths(
        "<img src='images/b.png'>", dates, created, created
    )
    assert out == ("<img src='news/2026-12-12/images/b.png'>", 1, 0)
