"""Tests for ChinanewsParser."""

from news.parser.sites.chinanews import ChinanewsParser


class TestChinanewsParser:
    def test_parse_empty_returns_none(self):
        assert ChinanewsParser().parse("") is None

    def test_extracts_body_from_left_zw(self):
        body = "".join(
            f"<p>第{i}段正文，用于验证中新网文章正文提取是否正常工作。</p>"
            for i in range(1, 6)
        )
        html = (
            "<html><head><title>测试标题-中新网</title></head><body>"
            f"<div class='left_zw'>{body}</div>"
            "<div class='footer'>本网站所刊载信息，不代表中新社和中新网观点。</div>"
            "</body></html>"
        )
        result = ChinanewsParser().parse(html)
        assert result is not None
        assert "中新网文章正文提取" in result["markdown"]
        assert "不代表中新社" not in result["markdown"]
        assert result["title"] == "测试标题"

    def test_falls_back_without_left_zw(self):
        html = (
            "<html><head><title>兜底标题</title></head><body>"
            f"<p>{'兜底正文内容。' * 30}</p></body></html>"
        )
        result = ChinanewsParser().parse(html)
        assert result is not None
        assert "兜底正文内容" in result["markdown"]
