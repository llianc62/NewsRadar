"""Tests for HtmlParser._fallback — HTML tag stripping path."""

from tests.helpers import make_html
from news.parser import HtmlParser


class TestFallback:
    """_fallback strips HTML tags when the primary extractor is unavailable."""

    def test_strips_non_content_tags(self):
        parser = HtmlParser()
        html = """<html><head><title>Test</title></head><body>
<script>console.log('x')</script>
<style>.a{color:red}</style>
<nav><a href="/">Home</a></nav>
<header>Header content</header>
<footer>Footer content</footer>
<aside>Sidebar</aside>
<p>""" + "正文段落内容。" * 20 + """</p>
</body></html>"""
        markdown, meta = parser._fallback(html, "http://example.com")
        assert "正文段落内容" in markdown
        assert "console.log" not in markdown
        assert "Home" not in markdown

    def test_extracts_meta_fields(self):
        parser = HtmlParser()
        html = """<html><head>
<title>Test</title>
<meta name="author" content="张三">
<meta name="description" content="这是一篇测试文章">
<meta property="article:published_time" content="2026-01-01T10:00:00+08:00">
</head><body><p>""" + "正文段落内容。" * 20 + """</p></body></html>"""
        markdown, meta = parser._fallback(html)
        assert meta["author"] == "张三"
        assert "测试文章" in meta["summary"]

    def test_fallback_keeps_short_paragraphs(self):
        body = "<p>短。</p>\n<p>也很短。</p>\n<p>" + "长段落内容。" * 20 + "</p>"
        markdown, meta = HtmlParser()._fallback(body, "https://e/a")
        assert "长段落内容" in markdown and "短。" in markdown and "也很短。" in markdown and "\n" in markdown

    def test_fallback_short_content_returns_short_text(self):
        markdown, meta = HtmlParser()._fallback("<p>短。</p>", "https://e/a")
        assert markdown.strip() == "短。"   # fallback 不按长度丢弃；是否可用由上游内容门判

    def test_fallback_truly_empty_fragment_returns_empty(self):
        markdown, meta = HtmlParser()._fallback("<p></p>", "https://e/a")
        assert markdown == ""            # 无任何文本/媒体时返回空串，由上游判 parse_empty

    def test_fallback_preserves_valid_image(self):
        fragment = "<p>" + "图注说明。" + "</p><p><img src=\"https://x/a.jpg\" alt=\"长图\"></p>"
        markdown, meta = HtmlParser()._fallback(fragment, "https://e/a")
        assert "![长图](https://x/a.jpg)" in markdown and "图注说明" in markdown   # alt 保留在转换结果里

    def test_fallback_fragment_media_only_not_lost(self):
        markdown, meta = HtmlParser()._fallback('<p><img src="https://x/a.jpg"></p>', "https://e/a")
        assert "![](https://x/a.jpg)" in markdown

    def test_fallback_keeps_invalid_img_for_quality_gate(self):
        # 所有带 src 属性的 <img>（含空/占位/data:）都转 ![alt](src)，非法与否交评估后的 sanitize 剔
        markdown, meta = HtmlParser()._fallback('<p><img src="" alt="x"><img src="article.coverUrl"></p>', "https://e/a")
        assert "![x]()" in markdown and "![](article.coverUrl)" in markdown

    def test_fallback_keeps_video_link(self):
        fragment = '<p><video src="https://x/v.mp4"></video></p>'
        markdown, meta = HtmlParser()._fallback(fragment, "https://e/a")
        assert "[视频](https://x/v.mp4)" in markdown

    def test_extracts_title(self):
        parser = HtmlParser()
        html = """<html><head>
<title>文章标题 - 网站名</title>
<meta property="og:title" content="OG 文章标题">
</head><body><p>""" + "正文段落内容。" * 20 + """</p></body></html>"""
        markdown, meta = parser._fallback(html)
        # _fallback uses _extract_title_from_html which prefers og:title over <title>
        assert "文章标题" in meta["title"]


class TestReadabilityFailureStaysInNode:
    """readability 对图片主导的 node 失败时，解析留在 node 内，不越出整页。"""

    def test_node_markdown_used_when_readability_fails(self):
        class NodeParser(HtmlParser):
            def _extract(self, html, url):
                import re
                m = re.search(r"<div id='node'>.*?</div>", html, re.DOTALL)
                return (m.group(0), {}) if m else (html, {})

        parser = NodeParser()
        html = (
            "<html><head><title>测试</title></head><body>"
            "<nav>" + "整页导航噪音" * 80 + "</nav>"
            "<div id='node'><img alt='' src='//i2.example.com/a.png'/>"
            "<p>作者：张三</p></div>"
            "</body></html>"
        )
        result = parser.parse(html)
        assert result is not None
        assert "//i2.example.com/a.png" in result["markdown"]
        assert "整页导航噪音" not in result["markdown"]

    def test_short_text_only_markdown_rejected(self):
        parser = HtmlParser()
        # 纯图片引用是内容；纯短文本不是；长文本是
        assert parser._markdown_has_content("![](//x.com/a.png)")
        assert parser._markdown_has_content("![图](//x.com/a.png)")
        assert not parser._markdown_has_content("只有一句话的短文本。")
        assert parser._markdown_has_content("这句文本足够长" * 20)

    def test_default_parser_keeps_fifty_char_threshold(self):
        # 短讯放宽仅限显式抽取正文的站点（CctvParser），默认解析器仍拒绝 20–49 字短文本
        parser = HtmlParser()
        assert not parser._markdown_has_content("这是一段不足五十字的短文本，用来确保全局阈值没有被放宽到短讯档。")
        html = "<html><body><p>这是一段不足五十字的短文本，用来确保全局阈值没有被放宽到短讯档。</p></body></html>"
        assert parser.parse(html) is None
