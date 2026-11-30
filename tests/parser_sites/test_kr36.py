"""Tests for Kr36Parser."""
from news.parser.sites.kr36 import Kr36Parser


class TestKr36Parser:
    def test_parse_empty_returns_none(self):
        parser = Kr36Parser()
        assert parser.parse("") is None

    def test_parse_trivial_html(self):
        html = "<html><head><title>36氪</title></head><body>" + "<p>test " * 30 + "</p></body></html>"
        parser = Kr36Parser()
        result = parser.parse(html)
        assert result is not None
        assert len(result["markdown"]) > 50

    def test_tags_empty_after_preprocess(self):
        """With meta keywords removed, parse result tags should be empty."""
        html = (
            '<html><head>'
            '<meta name="keywords" content="资讯,股票,创业,投资,资本市场">'
            '</head><body>' + "<p>test content " * 30 + "</p></body></html>"
        )
        parser = Kr36Parser()
        result = parser.parse(html)
        assert result is not None
        assert result["tags"] == []
