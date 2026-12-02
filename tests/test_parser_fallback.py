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
        result = parser._fallback(html, "http://example.com")
        assert result is not None
        assert "正文段落内容" in result["markdown"]
        assert "console.log" not in result["markdown"]
        assert "Home" not in result["markdown"]

    def test_extracts_meta_fields(self):
        parser = HtmlParser()
        html = """<html><head>
<title>Test</title>
<meta name="author" content="张三">
<meta name="description" content="这是一篇测试文章">
<meta property="article:published_time" content="2026-01-01T10:00:00+08:00">
</head><body><p>""" + "正文段落内容。" * 20 + """</p></body></html>"""
        result = parser._fallback(html)
        assert result is not None
        assert result["author"] == "张三"
        assert "测试文章" in result["summary"]

    def test_filters_short_paragraphs(self):
        parser = HtmlParser()
        # 多个短段落 + 1 个长段落
        body = "<p>短。</p>\n<p>也很短。</p>\n<p>" + "长段落内容。" * 20 + "</p>"
        html = make_html(body)
        result = parser._fallback(html)
        assert result is not None
        assert "长段落内容" in result["markdown"]

    def test_returns_none_for_short_content(self):
        parser = HtmlParser()
        html = make_html("<p>短内容。</p>")
        result = parser._fallback(html)
        assert result is None

    def test_extracts_title(self):
        parser = HtmlParser()
        html = """<html><head>
<title>文章标题 - 网站名</title>
<meta property="og:title" content="OG 文章标题">
</head><body><p>""" + "正文段落内容。" * 20 + """</p></body></html>"""
        result = parser._fallback(html)
        assert result is not None
        # _fallback uses _extract_title_from_html which prefers og:title over <title>
        assert "文章标题" in result["title"]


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
