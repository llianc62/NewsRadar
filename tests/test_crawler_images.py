# coding=utf-8
"""Tests for Crawler._extract_image_urls — Markdown 图片 URL 提取."""

import pytest

from news.crawler import Crawler


@pytest.fixture
def crawler():
    """最小 config 构造 Crawler（不连 DB，不启动浏览器，lazy）。"""
    config = {
        "crawler": {
            "max_workers": 2, "timeout": 30, "max_retry": 3,
            "newsnow": {"sources": []}, "rss": {"sources": []},
        },
        "storage": {},
        "app": {"timezone": "UTC"},
    }
    return Crawler(config)


class TestExtractImageUrls:
    def test_absolute_http_urls(self, crawler):
        md = "![a](https://x.com/a.jpg) and [link](https://x.com/page)"
        assert crawler._extract_image_urls(md) == ["https://x.com/a.jpg"]

    def test_protocol_relative_urls(self, crawler):
        """chinanews/huanqiu 正文图是 //host/… 协议相对 URL，必须被提取。"""
        md = "![b](//i2.chinanews.com.cn/simg/cmshd/2026/12/02/abc.png)"
        assert crawler._extract_image_urls(md) == [
            "//i2.chinanews.com.cn/simg/cmshd/2026/12/02/abc.png",
        ]

    def test_protocol_relative_url_with_title(self, crawler):
        md = '![b](//y.com/b.png "标题")'
        assert crawler._extract_image_urls(md) == ["//y.com/b.png"]

    def test_relative_url_not_matched(self, crawler):
        md = "![c](images/c.jpg)"
        assert crawler._extract_image_urls(md) == []

    def test_img_tag_urls(self, crawler):
        md = '<img src="//y.com/b.png">'
        assert crawler._extract_image_urls(md) == ["//y.com/b.png"]

    def test_mixed(self, crawler):
        md = (
            "![a](https://x.com/a.jpg)\n![b](//y.com/b.png)\n"
            '<img src="//z.com/c.webp">'
        )
        assert crawler._extract_image_urls(md) == [
            "https://x.com/a.jpg", "//y.com/b.png", "//z.com/c.webp",
        ]
