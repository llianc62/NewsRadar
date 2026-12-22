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
    assert set(img_attrs) == {"src", "alt", "loading"}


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
