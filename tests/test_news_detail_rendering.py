# coding=utf-8
from html.parser import HTMLParser
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from web.app import create_app
from web.config import _markdown_filter


class _Attrs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def _types(html):
    p = _Attrs()
    p.feed(html)
    return p.tags


def test_standalone_image_becomes_figure_with_lazy_and_caption():
    html = str(_markdown_filter("![行情图](https://cdn/a.png)"))
    assert html.startswith('<figure class="article-figure">')
    assert "<figcaption>行情图</figcaption>" in html
    tags = _types(html)
    assert [t for t, _ in tags] == ["figure", "img", "figcaption"]
    img_attrs = tags[1][1]
    assert img_attrs["src"] == "https://cdn/a.png"
    assert img_attrs["alt"] == "行情图"
    assert img_attrs["loading"] == "lazy"


def test_standalone_image_empty_alt_has_no_figcaption():
    html = str(_markdown_filter("![](https://cdn/a.png)"))
    assert '<figure class="article-figure">' in html
    assert "<figcaption" not in html
    img_attrs = _types(html)[1][1]
    assert img_attrs["loading"] == "lazy"


def test_multiple_standalone_images_each_get_own_figure():
    html = str(_markdown_filter("![一](https://cdn/a.png)\n\n![二](https://cdn/b.png)"))
    assert html.count('<figure class="article-figure">') == 2
    assert "<figcaption>一</figcaption>" in html
    assert "<figcaption>二</figcaption>" in html
    assert html.count('loading="lazy"') == 2


def test_generic_alt_image_has_no_figcaption():
    for alt in ("image", "Image", "图片", " 图片 ", "image.png", "img", "error-img", "在这里插入图片描述"):
        html = _markdown_filter(f"![{alt}](https://example.com/a.jpg)")
        assert "article-figure" in html
        assert "<figcaption>" not in html
        assert f'alt="{alt}"' in html


def test_real_alt_image_keeps_figcaption():
    html = _markdown_filter("![K图 NVDA_0](https://example.com/a.jpg)")
    assert "<figcaption>K图 NVDA_0</figcaption>" in html


def test_html_img_with_generic_alt_has_no_figcaption():
    html = _markdown_filter('<p><img src="https://example.com/a.jpg" alt="image" /></p>')
    assert "article-figure" in html
    assert "<figcaption>" not in html


def test_inline_image_stays_in_paragraph_with_lazy():
    html = str(_markdown_filter("前文 ![小图](https://cdn/i.png) 后文"))
    assert "<figure" not in html
    assert "<figcaption" not in html
    assert html.startswith("<p>前文 ")
    assert " 后文</p>" in html
    tags = _types(html)
    imgs = [a for t, a in tags if t == "img"]
    assert len(imgs) == 1
    assert imgs[0]["loading"] == "lazy"
    assert imgs[0]["src"] == "https://cdn/i.png"


def test_special_characters_in_alt_are_escaped():
    html = str(_markdown_filter('![a & b "q"](https://cdn/a.png)'))
    # Raw double quote inside alt would break parsing / inject attributes.
    assert 'alt="a &amp; b &quot;q&quot;"' in html
    assert "<figcaption>a &amp; b &quot;q&quot;</figcaption>" in html
    p = _Attrs()
    p.feed(html)
    img_attrs = [a for t, a in p.tags if t == "img"][0]
    assert img_attrs["alt"] == 'a & b "q"'
    assert set(img_attrs) == {"src", "alt", "loading", "referrerpolicy"}
    assert img_attrs["referrerpolicy"] == "no-referrer"


def test_external_img_gets_referrerpolicy_no_referrer():
    html = str(_markdown_filter("![x](https://cdn.example.com/a.png)"))
    p = _Attrs()
    p.feed(html)
    img = [a for t, a in p.tags if t == "img"][0]
    assert img["referrerpolicy"] == "no-referrer"
    assert img["loading"] == "lazy"


def test_local_and_relative_img_not_given_referrerpolicy():
    html = str(_markdown_filter(
        "![a](/media/news/2026-12-25/images/a.jpg)\n\n"
        "![b](images/legacy.jpg)\n\n"
        "![c](//cdn.example.com/c.png)"))
    tags = {a["src"]: a for t, a in _types(html) if t == "img"}
    assert "referrerpolicy" not in tags["/media/news/2026-12-25/images/a.jpg"]
    assert "referrerpolicy" not in tags["images/legacy.jpg"]
    assert tags["//cdn.example.com/c.png"]["referrerpolicy"] == "no-referrer"


def test_existing_referrerpolicy_attr_not_duplicated():
    html = str(_markdown_filter(
        '<img src="https://cdn/a.png" referrerpolicy="origin">'))
    assert html.count("referrerpolicy=") == 1
    assert 'referrerpolicy="origin"' in html


def test_news_detail_page_marks_external_images_no_referrer():
    db = MagicMock()
    db.get_news_by_id.return_value = _make_article(
        "正文\n\n![配图](https://cdn/a.png)")
    db.get_image_local_keys.return_value = {}
    client = TestClient(create_app(db, {}, agent_config={}))
    resp = client.get("/news/1")
    assert resp.status_code == 200
    assert 'src="https://cdn/a.png"' in resp.text
    assert 'referrerpolicy="no-referrer"' in resp.text
    assert '<meta name="referrer"' not in resp.text


def test_existing_loading_attr_not_duplicated():
    html = str(_markdown_filter('<img src="https://cdn/a.png" alt="a" loading="eager">'))
    assert html.count("loading=") == 1
    assert 'loading="eager"' in html


def test_other_markdown_features_unaffected():
    html = str(_markdown_filter("~~old~~\n\n| a |\n|---|\n| b |\n\n- [x] done"))
    assert "<del>old</del>" in html
    assert "<table>" in html
    assert "<th>a</th>" in html
    assert 'type="checkbox"' in html


def _make_article(content):
    return {
        "id": 1, "title": "t", "url": "https://e/1", "source_name": "s",
        "content": content, "updated_at": None, "tags": [], "images": [],
    }


def test_news_detail_page_renders_figure_and_lightbox():
    db = MagicMock()
    db.get_news_by_id.return_value = _make_article("正文\n\n![配图](https://cdn/a.png)")
    db.get_image_local_keys.return_value = {}
    client = TestClient(create_app(db, {}, agent_config={}))
    resp = client.get("/news/1")
    assert resp.status_code == 200
    body = resp.text
    assert '<figure class="article-figure">' in body
    assert "<figcaption>配图</figcaption>" in body
    assert 'loading="lazy"' in body
    # Lightbox structure + script hooks
    assert 'id="lightbox"' in body
    assert 'role="dialog"' in body
    assert 'aria-modal="true"' in body
    assert 'id="lightbox-close"' in body
    assert "article-img-failed" in body
    assert "addEventListener('error'" in body
    assert "addEventListener('keydown'" in body


def test_video_link_with_adjacent_thumbnail_becomes_video_card():
    md = (
        "# 测试视频\n\n"
        "[视频](https://video19.ifeng.com/video09/2026/12/22/p1.mp4)\n\n"
        "![测试视频](https://x0.ifengimg.com/thumb.jpg)"
    )
    html = str(_markdown_filter(md))
    assert '<figure class="article-video">' in html
    assert (
        '<video controls preload="none" playsinline '
        'poster="https://x0.ifengimg.com/thumb.jpg" aria-label="测试视频">'
    ) in html
    assert (
        '<source src="https://video19.ifeng.com/video09/2026/12/22/p1.mp4" '
        'type="video/mp4">'
    ) in html
    assert (
        '<a class="article-video-source" '
        'href="https://video19.ifeng.com/video09/2026/12/22/p1.mp4" '
        'target="_blank" rel="noopener">在新窗口打开视频</a>'
    ) in html
    assert '<figure class="article-figure">' not in html


def test_video_link_without_thumbnail_still_becomes_card():
    html = str(_markdown_filter("[视频](https://cdn.example.com/clip.webm)"))
    assert '<figure class="article-video">' in html
    assert '<video controls preload="none" playsinline aria-label="视频">' in html
    assert "poster=" not in html
    assert (
        '<source src="https://cdn.example.com/clip.webm" type="video/webm">'
    ) in html


def test_video_link_allows_query_string_and_ogg():
    html = str(
        _markdown_filter("[视频](https://cdn.example.com/clip.ogg?token=abc)")
    )
    assert (
        '<source src="https://cdn.example.com/clip.ogg?token=abc" type="video/ogg">'
    ) in html


def test_non_video_and_non_standalone_links_remain_unchanged():
    md = (
        "[视频](https://example.com/page)\n\n"
        "[视频](https://cdn.example.com/playlist.m3u8)\n\n"
        "[视频教程](https://cdn.example.com/a.mp4)\n\n"
        "看这里 [视频](https://cdn.example.com/a.mp4) 说明"
    )
    html = str(_markdown_filter(md))
    assert "article-video" not in html
    assert html.count("<p>") == 4
    assert 'href="https://cdn.example.com/playlist.m3u8"' in html


def test_video_card_preserves_escaped_thumbnail_alt():
    md = '[视频](https://cdn.example.com/v.mp4)\n\n![a & b "q"](https://cdn.example.com/p.jpg)'
    html = str(_markdown_filter(md))
    p = _Attrs()
    p.feed(html)
    video_attrs = [a for t, a in p.tags if t == "video"][0]
    assert video_attrs["poster"] == "https://cdn.example.com/p.jpg"
    assert video_attrs["aria-label"] == 'a & b "q"'


def test_news_detail_page_renders_video_card_and_fallback_hooks():
    db = MagicMock()
    db.get_news_by_id.return_value = _make_article(
        "# 视频标题\n\n[视频](https://cdn.example.com/v.mp4)\n\n"
        "![视频标题](https://cdn.example.com/p.jpg)"
    )
    db.get_image_local_keys.return_value = {}
    client = TestClient(create_app(db, {}, agent_config={}))
    resp = client.get("/news/1")
    assert resp.status_code == 200
    body = resp.text
    assert '<figure class="article-video">' in body
    assert '<video controls preload="none" playsinline' in body
    assert "article-video-fallback" in body
    assert "handleVideoError" in body
def test_video_link_with_br_hard_break_and_thumbnail_becomes_card():
    md = (
        "[视频](https://video19.ifeng.com/video09/2026/12/22/p1.mp4)  \n"
        "![测试视频](https://x0.ifengimg.com/thumb.jpg)"
    )
    html = str(_markdown_filter(md))
    assert '<figure class="article-video">' in html
    assert (
        '<video controls preload="none" playsinline '
        'poster="https://x0.ifengimg.com/thumb.jpg" aria-label="测试视频">'
    ) in html
    assert (
        '<source src="https://video19.ifeng.com/video09/2026/12/22/p1.mp4" '
        'type="video/mp4">'
    ) in html
    assert '<figure class="article-figure">' not in html
    assert "<br" not in html
    assert ">视频</a>" not in html


def test_br_video_blocks_multiple_and_following_text_stays():
    md = (
        "[视频](https://cdn.example.com/a.mp4)  \n"
        "![](https://cdn.example.com/a.jpg)\n\n"
        "[视频](https://cdn.example.com/b.mp4)  \n"
        "![](https://cdn.example.com/b.jpg)\n\n"
        "正文结尾"
    )
    html = str(_markdown_filter(md))
    assert html.count('<figure class="article-video">') == 2
    assert 'poster="https://cdn.example.com/a.jpg"' in html
    assert 'poster="https://cdn.example.com/b.jpg"' in html
    assert "<p>正文结尾</p>" in html


def test_br_video_link_with_following_text_not_converted():
    md = "[视频](https://cdn.example.com/a.mp4)  \n这是说明文字"
    html = str(_markdown_filter(md))
    assert "article-video" not in html
    assert '<a href="https://cdn.example.com/a.mp4">视频</a>' in html
    assert "这是说明文字" in html


def test_br_non_video_link_with_thumbnail_not_converted():
    md = "[视频](https://example.com/page)  \n![](https://cdn.example.com/a.jpg)"
    html = str(_markdown_filter(md))
    assert "article-video" not in html
    assert '<a href="https://example.com/page">视频</a>' in html
    assert '<img src="https://cdn.example.com/a.jpg"' in html
