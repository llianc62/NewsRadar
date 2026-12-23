"""Tests for HuxiuParser — meta keywords removal."""
import pytest
from news.parser.sites.huxiu import HuxiuParser


class TestHuxiuParserPreprocess:
    def test_removes_meta_keywords_tag(self):
        html = (
            '<html><head>'
            '<meta name="keywords" content="虎嗅网,科技,商业">'
            '</head><body><p>正文内容 here</p></body></html>'
        )
        parser = HuxiuParser()
        result = parser._preprocess(html, "")
        assert 'name="keywords"' not in result
        assert '虎嗅网' not in result
        assert '正文内容' in result

    def test_removes_keywords_with_single_quotes(self):
        html = (
            "<html><head>"
            "<meta name='keywords' content='huxiu,tech'>"
            "</head><body><p>正文</p></body></html>"
        )
        parser = HuxiuParser()
        result = parser._preprocess(html, "")
        assert "name='keywords'" not in result

    def test_html_without_keywords_unchanged(self):
        html = '<html><head><title>Test</title></head><body><p>正文</p></body></html>'
        parser = HuxiuParser()
        result = parser._preprocess(html, "")
        assert result == html


class TestHuxiuParserCanonical:
    """article__canonical 是虎嗅文末的"文章标题/文章链接/阅读原文"
    跳转卡片,不属于正文,应在 _preprocess 中移除。"""

    def test_removes_article_canonical_card(self):
        html = (
            '<html><body>'
            '<div class="article-wrap">'
            '<div class="article__content"><p>正文第一段。</p></div>'
            '<div class="article__canonical">'
            '<p>文章标题：测试文章</p>'
            '<p>文章链接：https://www.huxiu.com/article/1.html</p>'
            '<a href="https://www.huxiu.com/article/1.html">阅读原文：测试文章_虎嗅网</a>'
            '</div>'
            '</div>'
            '</body></html>'
        )
        parser = HuxiuParser()
        result = parser._preprocess(html, "")
        assert "article__canonical" not in result
        assert "阅读原文" not in result
        assert "正文第一段。" in result

    def test_canonical_with_extra_classes_removed(self):
        html = (
            '<div class="article__canonical extra-class">'
            '<p>文章标题：测试</p>'
            '</div>'
            '<p>正文</p>'
        )
        parser = HuxiuParser()
        result = parser._preprocess(html, "")
        assert "article__canonical" not in result
        assert "正文" in result

    def test_html_without_canonical_keeps_body(self):
        html = '<html><body><div class="article__content"><p>正文</p></div></body></html>'
        parser = HuxiuParser()
        result = parser._preprocess(html, "")
        assert "正文" in result


class TestHuxiuParserParse:
    def test_parse_empty_returns_none(self):
        parser = HuxiuParser()
        assert parser.parse("") is None

    def test_parse_trivial_html(self):
        html = "<html><head><title>虎嗅</title></head><body>" + "<p>test " * 30 + "</p></body></html>"
        parser = HuxiuParser()
        result = parser.parse(html)
        assert result is not None
        assert len(result["markdown"]) > 50

    def test_tags_empty_after_preprocess(self):
        """With meta keywords removed, parse result tags should be empty."""
        html = (
            '<html><head>'
            '<meta name="keywords" content="虎嗅网,科技,商业">'
            '</head><body>' + "<p>test content " * 30 + "</p></body></html>"
        )
        parser = HuxiuParser()
        result = parser.parse(html)
        assert result is not None
        assert result["tags"] == []


VIDEO_PAGE_HTML = (
    '<html><head><title>绝味鸭脖</title></head><body>'
    '<h1 class="article__title">绝味鸭脖标题</h1>'
    '<div class="article-video-tag">视频</div>'
    '<div class="article__top-video">'
    '<video controls src="https://video.huxiu.com/test.mp4" poster="https://img.huxiu.com/poster.jpg"></video>'
    '<div class="plyr__controls"><button>PausePlay</button><span>% buffered</span>'
    '<span>清晰度</span><span>Captions</span></div>'
    '</div>'
    '<div class="article__content">'
    '<p>内容为转载 热点救得了一时销量，但救不回一个时代。</p>'
    '<img src="data:image/png;base64,iVBORw0KGgo=">'
    '</div>'
    '<div class="article__canonical"><p>文章链接：https://www.huxiu.com/article/555960.html</p></div>'
    '<div class="author-card">大眼论 认证作者 赞赏</div>'
    '<div class="hot-news">虎嗅热文</div>'
    '<div>读过本文，Ta们还读了</div>'
    '<footer>ICP备123456号 正在改变与想要改变世界的人，都在虎嗅APP</footer>'
    '</body></html>'
)

SHORT_BODY_VIDEO_HTML = (
    '<html><head><title>短片</title></head><body>'
    '<h1 class="article__title">短片视频标题</h1>'
    '<div class="article__top-video"><video src="https://video.huxiu.com/short.mp4"></video></div>'
    '<div class="article__content">短正文一句。</div>'
    '</body></html>'
)

NO_TITLE_VIDEO_HTML = (
    '<html><body>'
    '<div class="article__top-video"><video src="https://video.huxiu.com/notitle.mp4"></video></div>'
    '<div class="article__content"><p>无标题正文。</p></div>'
    '</body></html>'
)

NORMAL_ARTICLE_HTML = (
    '<html><head><title>普通文章</title></head><body>'
    '<h1 class="article__title">普通文章标题</h1>'
    '<div class="article__content">'
    + ''.join(
        f'<p>普通文章正文第{i}段，这里是一段足够长的内容用于验证正常文章页不被视频页分支裁剪。</p>'
        for i in range(1, 6)
    )
    + '</div>'
    '<div class="article__top-video"><div class="placeholder">无视频</div></div>'
    '</body></html>'
)

PLAIN_ARTICLE_HTML = (
    '<html><head><title>纯文章</title></head><body>'
    '<h1 class="article__title">纯虎嗅文章标题</h1>'
    '<div class="article__content">'
    + ''.join(
        f'<p>纯文章正文第{i}段，没有视频容器也要完整保留。</p>'
        for i in range(1, 5)
    )
    + '</div>'
    '</body></html>'
)


class TestHuxiuParserVideoPage:
    NOISE_STRINGS = (
        "PausePlay", "% buffered", "清晰度", "Captions", "Exit fullscreen",
        "虎嗅热文", "读过本文", "ICP备", "正在改变", "data:image",
    )

    def test_full_video_page_extracts_clean_fragment(self):
        parser = HuxiuParser()
        result = parser.parse(VIDEO_PAGE_HTML, "https://www.huxiu.com/article/555960.html")
        assert result is not None
        md = result["markdown"]
        assert "# 绝味鸭脖标题" in md
        assert "[视频](https://video.huxiu.com/test.mp4)" in md
        assert "https://img.huxiu.com/poster.jpg" in md
        assert "热点救得了一时销量" in md
        for noise in self.NOISE_STRINGS:
            assert noise not in md
        assert result["quality"]["hard_fail"] is False

    def test_short_body_video_page_keeps_sentence(self):
        parser = HuxiuParser()
        fragment, _ = parser._extract(SHORT_BODY_VIDEO_HTML, "https://www.huxiu.com/article/545189.html")
        assert "<p>短正文一句。</p>" in fragment
        result = parser.parse(SHORT_BODY_VIDEO_HTML, "https://www.huxiu.com/article/545189.html")
        assert result is not None
        md = result["markdown"]
        assert "# 短片视频标题" in md
        assert "[视频](https://video.huxiu.com/short.mp4)" in md
        assert "短正文一句。" in md

    def test_video_page_without_title_still_extracts(self):
        parser = HuxiuParser()
        fragment, _ = parser._extract(NO_TITLE_VIDEO_HTML, "https://www.huxiu.com/article/1.html")
        assert fragment.startswith("<article>")
        assert "<h1>" not in fragment
        result = parser.parse(NO_TITLE_VIDEO_HTML, "https://www.huxiu.com/article/1.html")
        assert result is not None
        md = result["markdown"]
        assert "[视频](https://video.huxiu.com/notitle.mp4)" in md
        assert "无标题正文。" in md

    def test_normal_article_page_unchanged(self):
        parser = HuxiuParser()
        result = parser.parse(NORMAL_ARTICLE_HTML, "https://www.huxiu.com/article/2.html")
        assert result is not None
        md = result["markdown"]
        assert "普通文章标题" in result["title"] or "普通文章标题" in md
        for i in range(1, 6):
            assert f"普通文章正文第{i}段" in md

    def test_plain_article_without_top_video_unchanged(self):
        parser = HuxiuParser()
        result = parser.parse(PLAIN_ARTICLE_HTML, "https://www.huxiu.com/article/4.html")
        assert result is not None
        md = result["markdown"]
        assert "纯虎嗅文章标题" in result["title"] or "纯虎嗅文章标题" in md
        for i in range(1, 5):
            assert f"纯文章正文第{i}段" in md

    def test_missing_content_node_falls_back_to_full_html(self):
        html = (
            '<html><body>'
            '<div class="article__top-video"><video src="https://video.huxiu.com/x.mp4"></video></div>'
            '<div class="article__body"><p>其它正文</p></div>'
            '</body></html>'
        )
        parser = HuxiuParser()
        fragment, meta = parser._extract(html, "https://www.huxiu.com/article/3.html")
        assert fragment == html
        assert "tags" in meta
