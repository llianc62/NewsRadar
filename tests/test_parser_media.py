"""Tests for HtmlParser media tag normalization and markdown sanitization."""

from news.parser import HtmlParser


def test_resolve_lazy_images_extended_attrs_and_idempotent():
    h = '<img data-src="https://x/a.jpg"><img data-lazy-src="https://x/b.jpg"><img data-url="https://x/c.jpg">'
    once = HtmlParser._resolve_lazy_images(h)
    assert 'src="https://x/a.jpg"' in once and 'src="https://x/b.jpg"' in once and 'src="https://x/c.jpg"' in once
    assert HtmlParser._resolve_lazy_images(once) == once


def test_resolve_lazy_images_replaces_data_placeholder():
    h = '<img src="data:image/gif;base64,R0=" data-src="https://x/real.jpg">'
    assert 'src="https://x/real.jpg"' in HtmlParser._resolve_lazy_images(h)


def test_normalize_media_tags_video_and_iframe():
    out = HtmlParser._normalize_media_tags('<video src="https://x/v.mp4" poster="https://x/p.jpg"></video>')
    assert '<a href="https://x/v.mp4">视频</a><br><img src="https://x/p.jpg">' in out   # <br> 保证 markdownify 后两行
    out = HtmlParser._normalize_media_tags('<video controls><source src="https://x/v2.mp4" type="video/mp4"></video>')
    assert '<a href="https://x/v2.mp4">视频</a>' in out
    out = HtmlParser._normalize_media_tags('<iframe src="https://v.qq.com/iframe/player.html?vid=x"></iframe>')
    assert '<a href="https://v.qq.com/iframe/player.html?vid=x">视频</a>' in out
    out = HtmlParser._normalize_media_tags('<iframe src="https://www.youtube.com/embed/abc"></iframe>')
    assert '<a href="https://www.youtube.com/embed/abc">视频</a>' in out   # youtube 按 host+/embed 路径合判
    out = HtmlParser._normalize_media_tags('<iframe src="https://www.youtube.com/watch?v=x"></iframe>')
    assert "youtube.com" not in out                                        # 非 /embed 路径不转换
    out = HtmlParser._normalize_media_tags('<iframe src="https://ads.example.com/frame"></iframe>')
    assert "iframe" not in out and "ads.example.com" not in out


def test_sanitize_removes_invalid_media_keeps_alt():
    out = HtmlParser._sanitize_markdown_media("前文\n\n![封面](article.coverUrl)\n\n![]()\n\n<img src=\"/img/logo.png\" alt=\"站标\">\n\n后文")
    assert "article.coverUrl" not in out and "![]()" not in out and "/img/logo.png" not in out
    assert "封面" in out and "站标" in out and "前文" in out and "后文" in out


def test_sanitize_keeps_valid_and_fenced_code():
    md = "![](https://x/a.jpg)\n\n```html\n<img src=\"article.coverUrl\">\n![x](sku.cover)\n```\n\n![](//x/b.jpg)"
    out = HtmlParser._sanitize_markdown_media(md)
    assert "https://x/a.jpg" in out and "//x/b.jpg" in out
    assert '<img src="article.coverUrl">' in out and "sku.cover" in out   # fence 内原样保留
