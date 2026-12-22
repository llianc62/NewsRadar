# coding=utf-8
from news.image_urls import (
    normalize_image_url, image_url_hash,
    extract_remote_image_urls, replace_remote_image_urls,
)


def test_normalize_keeps_query_and_drops_fragment():
    raw = "  //cdn.x/a.png?imageView2/2/w/1000&q=85#frag "
    assert normalize_image_url(raw) == "https://cdn.x/a.png?imageView2/2/w/1000&q=85"


def test_normalize_unescapes_html_entity():
    assert normalize_image_url("https://x/a.png?a=1&amp;b=2") == "https://x/a.png?a=1&b=2"


def test_hash_distinguishes_scheme_and_matches_protocol_relative():
    a = image_url_hash(normalize_image_url("http://x/a.jpg"))
    b = image_url_hash(normalize_image_url("https://x/a.jpg"))
    c = image_url_hash(normalize_image_url("//x/a.jpg"))
    assert len(c) == 64 and a != b and b == c


def test_extract_remote_image_urls_skips_fences_and_data_src():
    md = ('![](https://x/b.jpg)\n```html\n<img src="https://x/a.jpg">\n```\n'
          '<img data-src="https://x/d.jpg" src="//x/c.png">')
    assert extract_remote_image_urls(md) == ["https://x/b.jpg", "//x/c.png"]


def test_replace_remote_image_urls_anchored_and_fence_safe():
    md = ('<img data-src="https://x/a.jpg" src="https://x/a.jpg">\n'
          '![t](https://x/a.jpg "title")\n[link](https://x/a.jpg)\n'
          '```\n![f](https://x/a.jpg)\n```')
    out = replace_remote_image_urls(
        md, {"https://x/a.jpg": "/media/news/2026-12-22/images/a.jpg"})
    assert '<img data-src="https://x/a.jpg" src="/media/news/2026-12-22/images/a.jpg">' in out
    assert '![t](/media/news/2026-12-22/images/a.jpg "title")' in out
    assert '[link](https://x/a.jpg)' in out
    assert '```\n![f](https://x/a.jpg)\n```' in out
