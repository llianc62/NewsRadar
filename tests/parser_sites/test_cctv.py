"""Tests for CctvParser."""

from pathlib import Path

from news.parser import registry
from news.parser.sites.cctv import CctvParser

FIXTURES = Path(__file__).parent


class TestCctvParser:
    def test_parse_empty_returns_none(self):
        parser = CctvParser()
        assert parser.parse("") is None

    def test_parse_no_contentdate_returns_none(self):
        html = "<html><head><title>Test</title></head><body><p>Test</p></body></html>"
        parser = CctvParser()
        result = parser.parse(html)
        assert result is None

    def test_accepts_short_contentdate_news(self):
        """短讯（<50 字、无图）正文来自 contentdate 时应被接受（issue #31）。"""
        body = "新华社德黑兰12月30日电　据伊朗媒体30日报道，本月20日死于汽车爆炸的伊朗科学家系遭以色列暗杀。"
        html = (
            "<html><head><title>短讯标题_新闻频道_央视网(cctv.com)</title></head><body>"
            "<div id='content_area'></div>"
            f"<script>var contentdate = '<p>　　{body}</p>'</script>"
            "</body></html>"
        )
        result = CctvParser().parse(html)
        assert result is not None
        assert body in result["markdown"]
        assert result["title"] == "短讯标题"
        assert result["quality"]["hard_fail"] is False

    def test_rejects_too_short_contentdate_garbage(self):
        """contentdate 只有几个字（无图）仍判空。"""
        html = (
            "<html><head><title>t</title></head><body>"
            "<script>var contentdate = '<p>短</p>'</script></body></html>"
        )
        assert CctvParser().parse(html) is None

    def test_no_contentdate_short_page_fallback_keeps_50_threshold(self):
        """无 contentdate 走整页兜底时，20–49 字文本仍判空（不放宽整页路径）。"""
        body = "这是一段二十到四十九字的整页普通文本用于确保整页兜底阈值仍是五十。"
        assert 20 <= len(body) < 50
        html = (
            "<html><head><title>无正文变量</title></head><body>"
            f"<article><p>{body}</p></article></body></html>"
        )
        assert CctvParser().parse(html) is None

    def test_extract_contentdate_from_script(self):
        """Content in var contentdate = '...' should be extracted."""
        content_parts = "".join(
            f"<p>第{i}段测试内容，用于验证央视网文章正文提取功能是否正常工作。</p>"
            for i in range(1, 6)
        )
        html = (
            "<html><head><title>测试标题</title></head><body>"
            "<div id='content_area'></div>"
            f"<script>var contentdate = '{content_parts}'</script>"
            "</body></html>"
        )
        parser = CctvParser()
        result = parser.parse(html)
        assert result is not None
        assert len(result["markdown"]) > 50
        assert "央视网文章正文提取" in result["markdown"]
        assert result["title"] == "测试标题"


class TestCctvParserFixture:
    """Tests with real cctv.com HTML fixture."""

    def test_short_news_real_fixture_20261230(self):
        """issue #31 复现页：registry.parse 必须返回非空正文。"""
        html = (FIXTURES / "cctv_short.html").read_text(encoding="utf-8")
        result = registry.parse(
            "cctv-world",
            html,
            "https://news.cctv.com/2026/12/30/ARTIVzlYYdJEC3GrH80hW4zE261230.shtml",
        )
        assert result is not None
        assert "伊朗科学家系遭以色列暗杀" in result["markdown"]

    def test_extracts_content_from_real_fixture(self):
        html = (FIXTURES / "cctv.html").read_text(encoding="utf-8")
        parser = CctvParser()
        result = parser.parse(
            html,
            url="https://news.cctv.com/2026/06/25/ARTIFiTBDMPpFiGg80NaU8s0260625.shtml",
        )
        assert result is not None
        assert len(result["markdown"]) > 200
        assert result["title"]
        assert "联合国" in result["title"]

    def test_title_strips_site_suffix(self):
        html = (FIXTURES / "cctv.html").read_text(encoding="utf-8")
        parser = CctvParser()
        result = parser.parse(
            html,
            url="https://news.cctv.com/2026/06/25/ARTIFiTBDMPpFiGg80NaU8s0260625.shtml",
        )
        assert result is not None
        title = result["title"]
        # Should strip CCTV site suffix
        assert "央视网" not in title
        assert "cctv.com" not in title.lower()
        assert "新闻频道" not in title

    def test_extracts_author(self):
        html = (FIXTURES / "cctv.html").read_text(encoding="utf-8")
        parser = CctvParser()
        result = parser.parse(
            html,
            url="https://news.cctv.com/2026/06/25/ARTIFiTBDMPpFiGg80NaU8s0260625.shtml",
        )
        assert result is not None
        # Author should be extracted from meta
        assert result.get("author") is not None
