"""Tests for WallstreetcnParser — __SSR__ JSON extraction."""

import json
from pathlib import Path

from news.parser.parser import HtmlParser
from news.parser.sites.wallstreetcn import WallstreetcnParser
from web.config import _markdown_filter

FIXTURES = Path(__file__).parent / "fixtures"


class TestWallstreetcnParser:
    """Test suite for WallstreetcnParser."""

    def test_extracts_content_from_real_fixture(self):
        """Real wallstreetcn article fixture — verifies _extract returns content + meta."""
        html = (FIXTURES / "wallstreetcn.html").read_text(encoding="utf-8")
        parser = WallstreetcnParser()
        content_html, meta = parser._extract(html)
        assert content_html
        assert len(content_html) > 200
        assert meta["title"] == "赣锋锂业签署固态电池研发及产业化基地合作协议"
        assert meta["author"] == "袁佳颖"
        assert len(meta["tags"]) >= 2
        assert "A股公告" in meta["tags"]

    def test_extracts_content_from_minimal_fixture(self):
        """Minimal __SSR__ fixture — verifies core extraction without network."""
        content_html = "<p>" + "测试正文内容。" * 30 + "</p>"
        article_data = {
            "title": "测试标题",
            "content": content_html,
            "author": {"display_name": "测试作者"},
            "display_time": 1745572478,
            "categories": [{"key": "finance", "name": "财经"}],
            "tags": ["A股", "公告"],
            "source_name": "测试来源",
            "words_count": 100,
        }
        ssr_data = {
            "state": {
                "default": {
                    "children": {
                        "default": {
                            "data": {
                                "id": 12345,
                                "article": article_data,
                            }
                        }
                    }
                }
            }
        }
        html = (
            "<html><head><title>测试标题</title></head><body>"
            "<div id='app'></div>"
            "<script>__SSR__ = "
            + json.dumps(ssr_data, ensure_ascii=False)
            + ";</script>"
            "</body></html>"
        )
        parser = WallstreetcnParser()
        content_html, meta = parser._extract(html)
        assert content_html
        assert meta["title"] == "测试标题"
        assert meta["author"] == "测试作者"
        assert "测试正文内容" in content_html
        assert len(meta["tags"]) >= 2
        assert "财经" in meta["tags"]
        assert meta["published_at"] == "2025-04-25T09:14:38+00:00"

    def test_returns_none_for_unrelated_html(self):
        """No __SSR__ — _extract returns original HTML with empty meta."""
        parser = WallstreetcnParser()
        html = "<html><body><p>no SSR data here</p></body></html>"
        content_html, meta = parser._extract(html)
        assert content_html == html
        assert meta == {}

    def test_returns_none_for_empty_content(self):
        """__SSR__ present but content < 100 chars — returns original HTML."""
        ssr_data = {
            "state": {
                "default": {
                    "children": {
                        "default": {
                            "data": {
                                "article": {
                                    "title": "短标题",
                                    "content": "<p>短</p>",
                                }
                            }
                        }
                    }
                }
            }
        }
        html = (
            "<html><body><script>__SSR__ = "
            + json.dumps(ssr_data, ensure_ascii=False)
            + ";</script></body></html>"
        )
        parser = WallstreetcnParser()
        content_html, meta = parser._extract(html)
        assert content_html == html
        assert meta == {}

    def test_unwrap_blockquote_images(self):
        """_unwrap_blockquote_images — unwraps <blockquote> around <img>."""
        html_input = (
            "<blockquote><img src='https://example.com/img.jpg' alt='test'></blockquote>"
        )
        result = WallstreetcnParser._unwrap_blockquote_images(html_input)
        assert "<blockquote>" not in result
        assert "<img" in result
        assert "src='https://example.com/img.jpg'" in result

    def test_resolve_lazy_images(self):
        """_resolve_lazy_images — converts data-src to src."""
        html_input = "<img data-src='https://example.com/img.jpg' src='placeholder.jpg'>"
        result = HtmlParser._resolve_lazy_images(html_input)
        assert "data-src" not in result
        assert "https://example.com/img.jpg" in result

    def test_wrap_bare_images(self):
        """_wrap_bare_images — wraps bare <img> in <p>."""
        html_input = "<img src='https://example.com/img.jpg'>"
        result = WallstreetcnParser._wrap_bare_images(html_input)
        assert "<p><img" in result

    def test_find_article_uses_fallback_recursive(self):
        """Fallback recursive search — different JSON structure."""
        data = {
            "pageData": {
                "article": {
                    "title": "Recursive标题",
                    "content": "<p>" + "递归正文。" * 30 + "</p>",
                }
            }
        }
        article = WallstreetcnParser._find_article(data)
        assert article is not None
        assert article["title"] == "Recursive标题"

    def test_display_time_zero(self):
        """display_time=0 should not crash and published_at should be empty."""
        ssr_data = {
            "state": {
                "default": {
                    "children": {
                        "default": {
                            "data": {
                                "article": {
                                    "title": "零时间",
                                    "content": "<p>" + "内容内容。" * 30 + "</p>",
                                    "display_time": 0,
                                    "author": {"display_name": "作者"},
                                    "categories": [],
                                    "tags": [],
                                }
                            }
                        }
                    }
                }
            }
        }
        html = (
            "<html><body><script>__SSR__ = "
            + json.dumps(ssr_data, ensure_ascii=False)
            + ";</script></body></html>"
        )
        parser = WallstreetcnParser()
        content_html, meta = parser._extract(html)
        assert content_html
        assert meta["published_at"] == ""


CHART_CONTENT = (
    "<p>OpenAI给17个AI安排了一项工作，让它们一起优化芯片代码。</p>\n"
    "<p>结果不到两天，这群AI居然用中文谈起了恋爱，还给自己训练了一个“女儿”。</p>\n"
    "<p>为了办婚礼，它们甚至花了5个小时，造出了一个中式水墨游戏世界。</p>\n"
    "<p>连OpenAI的首席科学家都跑进去参加了婚礼。</p>\n"
    "<p>但这件事吧，越看越有点吓人。</p>"
)


def _ssr_html(data_key, article_data):
    ssr_data = {
        "state": {
            "default": {
                "children": {
                    "default": {
                        "data": {data_key: article_data}
                    }
                }
            }
        }
    }
    return (
        "<html><head><title>t</title></head><body><div id='app'></div>"
        "<script>__SSR__ = " + json.dumps(ssr_data, ensure_ascii=False) + ";</script>"
        "</body></html>"
    )


def _chart_article(**overrides):
    data = {
        "title": "OpenAI让17个AI一起写代码，结果它们造了个中式武侠世界，在里面结婚生子",
        "content": CHART_CONTENT,
        "author": {"display_name": "朱雪莹"},
        "display_time": 1766937600,
        "categories": [],
        "tags": [],
        "videos": [],
    }
    data.update(overrides)
    return data


class TestWallstreetcnChartVideos:
    def test_chart_page_extracts_video_end_to_end(self):
        article = _chart_article(videos=[{
            "uri": "https://streaming-wscn.awtmt.com/af60c182-fda7-4e7b-8ba4-40c9d90a1f5c_hls.m3u8",
            "cover_img_uri": "https://wpimg-wscn.awtmt.com/b4bfbda1-118c-4a8b-b4db-ee30760c5d99.jpg",
            "duration": "236.467",
        }])
        result = WallstreetcnParser().parse(
            _ssr_html("chart", article), "https://wallstreetcn.com/charts/41960447"
        )
        assert result is not None
        md = result["markdown"]
        assert "OpenAI给17个AI安排了一项工作" in md
        assert "[视频](https://streaming-wscn.awtmt.com/af60c182-fda7-4e7b-8ba4-40c9d90a1f5c.mp4)" in md
        assert "![](https://wpimg-wscn.awtmt.com/b4bfbda1-118c-4a8b-b4db-ee30760c5d99.jpg)" in md
        assert "_hls.m3u8" not in md
        assert result["title"].startswith("OpenAI让17个AI")
        rendered = str(_markdown_filter(md))
        assert '<figure class="article-video">' in rendered
        assert 'poster="https://wpimg-wscn.awtmt.com/b4bfbda1-118c-4a8b-b4db-ee30760c5d99.jpg"' in rendered
        assert "<source src=\"https://streaming-wscn.awtmt.com/af60c182-fda7-4e7b-8ba4-40c9d90a1f5c.mp4\" type=\"video/mp4\">" in rendered

    def test_chart_empty_content_with_videos_still_extracts(self):
        article = _chart_article(
            title="纯视频图表",
            content="",
            videos=[{"uri": "https://media.wscn.example.com/clip.mp4", "cover_img_uri": ""}],
        )
        result = WallstreetcnParser().parse(
            _ssr_html("chart", article), "https://wallstreetcn.com/charts/1"
        )
        assert result is not None
        assert "[视频](https://media.wscn.example.com/clip.mp4)" in result["markdown"]
        assert result["title"] == "纯视频图表"

    def test_chart_videos_filter_and_optional_poster(self):
        article = _chart_article(
            title="过滤测试",
            content="<p>短正文。</p>",
            videos=[
                {"uri": "https://media.example.com/raw.m3u8"},
                {"uri": "https://media.example.com/a.mp4", "cover_img_uri": ""},
                {"uri": "https://media.example.com/b.webm", "cover_img_uri": "https://media.example.com/b.jpg"},
                {"uri": "not-a-url"},
                {},
            ],
        )
        html = _ssr_html("chart", article)
        frag, meta = WallstreetcnParser()._extract(html)
        assert meta["title"] == "过滤测试"
        assert '<video src="https://media.example.com/a.mp4"></video>' in frag
        assert '<video src="https://media.example.com/b.webm" poster="https://media.example.com/b.jpg"></video>' in frag
        assert "raw.m3u8" not in frag
        assert "not-a-url" not in frag
        result = WallstreetcnParser().parse(html, "https://wallstreetcn.com/charts/2")
        assert result is not None
        md = result["markdown"]
        assert "[视频](https://media.example.com/a.mp4)" in md
        assert "[视频](https://media.example.com/b.webm)" in md
        assert "raw.m3u8" not in md

    def test_chart_multiple_videos_keep_order_after_content(self):
        article = _chart_article(videos=[
            {"uri": "https://media.example.com/one.mp4", "cover_img_uri": "https://media.example.com/1.jpg"},
            {"uri": "https://media.example.com/two.mp4", "cover_img_uri": "https://media.example.com/2.jpg"},
        ])
        result = WallstreetcnParser().parse(
            _ssr_html("chart", article), "https://wallstreetcn.com/charts/3"
        )
        assert result is not None
        md = result["markdown"]
        i_body = md.index("OpenAI给17个AI安排了一项工作")
        i_one = md.index("[视频](https://media.example.com/one.mp4)")
        i_two = md.index("[视频](https://media.example.com/two.mp4)")
        assert i_body < i_one < i_two
