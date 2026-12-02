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

    def test_image_dominant_article_keeps_image_in_node(self):
        """微信长图转载稿：正文就是一张图 + 两行署名。

        readability 对这种 node 返回空壳；解析必须留在 node 内转
        Markdown（保留 <img>），不能越出到整页兜底吞掉导航噪音。
        """
        img = "//i2.chinanews.com.cn/simg/cmshd/2026/12/02/abc.png"
        html = (
            "<html><head><title>长图稿-中新网</title></head><body>"
            "<nav><a>即时</a><a>时政</a><a>财经</a>"
            + "导航噪音文本" * 60 + "</nav>"
            "<div class='left_zw'>"
            f"<div style='text-align:center'><img alt='' src='{img}'/></div>"
            "<p>作者：谭晋豫 袁牟知博</p>"
            "<p>制图：中国新闻社四川分社</p>"
            "</div>"
            "</body></html>"
        )
        result = ChinanewsParser().parse(html)
        assert result is not None
        assert img in result["markdown"]
        assert "导航噪音文本" not in result["markdown"]
        assert "制图：中国新闻社四川分社" in result["markdown"]
