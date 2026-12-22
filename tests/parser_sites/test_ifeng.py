"""Tests for IfengParser — DOM noise removal + readability fallback."""
import pytest
from pathlib import Path
from news.parser.sites.ifeng import IfengParser


FIXTURES = Path(__file__).parent / "fixtures"


class TestIfengParserPreprocess:
    """Test the _preprocess method directly."""

    def test_removes_low_brower_box(self):
        html = '<div id="lowBrowerBoxFixed"><p>upgrade browser</p></div><div id="content"><p>正文</p></div>'
        parser = IfengParser()
        result = parser._preprocess(html, "")
        assert 'lowBrowerBoxFixed' not in result
        assert '正文' in result

    def test_removes_index_info_divs(self):
        html = '<div class="index_info_article"><p>meta info</p></div><div id="content"><p>正文</p></div>'
        parser = IfengParser()
        result = parser._preprocess(html, "")
        assert 'index_info_' not in result
        assert '正文' in result

    def test_removes_index_devide_divs(self):
        html = '<div class="index_devide_line"><p>---</p></div><div id="content"><p>正文</p></div>'
        parser = IfengParser()
        result = parser._preprocess(html, "")
        assert 'index_devide_' not in result
        assert '正文' in result

    def test_removes_index_copyright_divs(self):
        html = '<div class="index_copyRight_text"><p>copyright</p></div><div id="content"><p>正文</p></div>'
        parser = IfengParser()
        result = parser._preprocess(html, "")
        assert 'index_copyRight_' not in result
        assert '正文' in result

    def test_removes_all_noise_together(self):
        html = (
            '<html><body>'
            '<div id="lowBrowerBoxFixed">upgrade</div>'
            '<div class="index_info_meta">avatar source date</div>'
            '<div class="index_devide_bar">---</div>'
            '<div class="index_copyRight_footer">copyright 2026</div>'
            '<div id="article"><p>正文内容 here</p></div>'
            '</body></html>'
        )
        parser = IfengParser()
        result = parser._preprocess(html, "")
        assert 'lowBrowerBoxFixed' not in result
        assert 'index_info_' not in result
        assert 'index_devide_' not in result
        assert 'index_copyRight_' not in result
        assert '正文内容' in result

    def test_removes_meta_keywords(self):
        """_preprocess should strip <meta name="keywords"> for Jieba fallback."""
        html = (
            '<html><head>'
            '<meta name="keywords" content="凤凰网,财经,股票,投资,金融,科技">'
            '</head><body><div id="article"><p>正文内容 here</p></div></body></html>'
        )
        parser = IfengParser()
        result = parser._preprocess(html, "")
        assert 'name="keywords"' not in result

    def test_returns_html_unchanged_when_no_ifeng_noise(self):
        html = '<html><body><div><p>普通内容</p></div></body></html>'
        parser = IfengParser()
        result = parser._preprocess(html, "")
        assert result is html  # same object — no copy

    def test_returns_html_unchanged_on_malformed_input(self):
        parser = IfengParser()
        result = parser._preprocess("not valid html at all <<<>>>", "")
        assert result == "not valid html at all <<<>>>"


class TestIfengParserFixtures:
    """Test IfengParser against a real ifeng.com article fixture."""

    def test_extracts_content_from_real_fixture(self):
        html = (FIXTURES / "ifeng.html").read_text(encoding="utf-8")
        parser = IfengParser()
        result = parser.parse(html, url="https://finance.ifeng.com/")
        assert result is not None
        assert len(result["markdown"]) > 150
        assert result["title"]
        # Noise elements should be removed by _preprocess
        assert 'lowBrowerBoxFixed' not in result["markdown"]

    def test_returns_none_for_unrelated_html(self):
        parser = IfengParser()
        result = parser.parse("<html><body><p>no article here</p></body></html>")
        assert result is None

    def test_tags_empty_after_preprocess(self):
        """With meta keywords removed, parse result tags should be empty."""
        html = (
            '<html><head>'
            '<meta name="keywords" content="凤凰网,财经,股票,投资,金融,科技">'
            '</head><body>' + "<p>test content " * 30 + "</p></body></html>"
        )
        parser = IfengParser()
        result = parser.parse(html)
        assert result is not None
        assert result["tags"] == []


VIDEO_PAGE_HTML = """<!doctype html><html><head>
<title>测试视频_凤凰网视频_凤凰网</title>
<meta name="description" content="测试视频">
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"VideoObject","name":"测试视频","description":"测试视频","contentUrl":"https://video19.ifeng.com/video09/2026/12/22/p1.mp4","thumbnailUrl":"https://x0.ifengimg.com/thumb.jpg","duration":"PT27S","keywords":["法军","视频测试"],"uploadDate":"2026-12-22T20:36:39+08:00"}]}</script>
<script>var bj_config = {x: 1};</script>
</head><body><nav><a href="//www.ifeng.com/">首页</a></nav>
<main><article><h1>测试视频</h1><img src="https://x0.ifengimg.com/thumb.jpg" alt="测试视频"><p>00:27</p></article></main>
<footer>凤凰新媒体介绍</footer></body></html>"""


class TestIfengParserVideoPage:
    """v.ifeng.com video pages extract JSON-LD VideoObject into clean markdown."""

    def test_video_page_builds_clean_markdown(self):
        result = IfengParser().parse(
            VIDEO_PAGE_HTML, url="https://v.ifeng.com/c/8z3eKbkyG6Q"
        )
        assert result is not None
        md = result["markdown"]
        assert "# 测试视频" in md
        assert "[视频](https://video19.ifeng.com/video09/2026/12/22/p1.mp4)" in md
        assert "![测试视频](https://x0.ifengimg.com/thumb.jpg)" in md
        assert "bj_config" not in md
        assert "@context" not in md
        assert "首页" not in md
        assert "凤凰新媒体介绍" not in md
        assert result["tags"] == ["法军", "视频测试"]
        assert result["quality"]["hard_fail"] is False

    def test_video_description_included_when_different_from_name(self):
        html = VIDEO_PAGE_HTML.replace(
            '"description":"测试视频"', '"description":"一段视频简介"'
        )
        result = IfengParser().parse(html, url="https://v.ifeng.com/c/8z3eKbkyG6Q")
        assert result is not None
        assert "一段视频简介" in result["markdown"]

    def test_video_without_content_url_falls_back(self):
        html = VIDEO_PAGE_HTML.replace(
            '"contentUrl":"https://video19.ifeng.com/video09/2026/12/22/p1.mp4",', ""
        )
        result = IfengParser().parse(html, url="https://v.ifeng.com/c/8z3eKbkyG6Q")
        assert result is not None
        assert "测试视频" in result["markdown"]
        assert "bj_config" not in result["markdown"]

    def test_video_keywords_missing_or_not_list_gives_empty_tags(self):
        html = VIDEO_PAGE_HTML.replace('"keywords":["法军","视频测试"],', "")
        result = IfengParser().parse(html, url="https://v.ifeng.com/c/8z3eKbkyG6Q")
        assert result is not None
        assert "[视频](https://video19.ifeng.com/video09/2026/12/22/p1.mp4)" in result["markdown"]
        assert result["tags"] == []

    def test_video_object_ignored_on_non_vifeng_host(self):
        result = IfengParser().parse(
            VIDEO_PAGE_HTML, url="https://news.ifeng.com/c/8yeurMwjtdd"
        )
        assert result is not None
        assert "# 测试视频" in result["markdown"]
        assert "video19.ifeng.com" not in result["markdown"]


NEW_ARTICLE_HTML = """<html><head><title>新版文章_凤凰网</title>
<meta name="description" content="摘要"></head>
<body><div id="root"><div data-reactroot="">
<header><nav>
<a href="//www.ifeng.com/">首页</a>
<a href="//news.ifeng.com/">资讯</a>
<a href="//v.ifeng.com/">视频</a>
<a href="//finance.ifeng.com/">财经</a>
<a href="//auto.ifeng.com/">汽车</a>
<a href="//house.ifeng.com/">房产</a>
<a href="//tech.ifeng.com/">科技</a>
<a href="//ent.ifeng.com/">娱乐</a>
<a href="//sports.ifeng.com/">体育</a>
<a href="//fashion.ifeng.com/">时尚</a>
<a href="//travel.ifeng.com/">旅游</a>
<a href="//health.ifeng.com/">健康</a>
<a href="//edu.ifeng.com/">教育</a>
<a href="//culture.ifeng.com/">文化</a>
<a href="//history.ifeng.com/">历史</a>
<a href="//military.ifeng.com/">军事</a>
<a href="//games.ifeng.com/">游戏</a>
<a href="//books.ifeng.com/">读书</a>
<a href="//blogs.ifeng.com/">博客</a>
<a href="//weibo.ifeng.com/">微博</a>
</nav></header>
<main><div><div><article><header><h1 class="index_topic_x">新版文章标题</h1></header>
<section class="index_main_content_x"><div><div class="index_text_x">
<p>第一段正文，内容足够长，用于验证只提取 article 容器。新华社记者6日就中国公民梁杰财日前在纽约遇袭身亡案件向中国驻纽约总领事馆问询。驻纽约总领事馆表示，高度重视维护领区中国公民安全与合法权益，密切关注中国公民梁杰财遇袭身亡案。</p>
<p><a href="https://news.ifeng.com/c/a"><strong>一名华人厨师之死，暴露美国治安顽疾</strong></a></p>
<p><a href="https://news.ifeng.com/c/b"><strong>纽约市长与特朗普通话，请求为遇害华人厨师家属发放签证</strong></a></p>
</div></div></section></article></div></div></main>
<footer><p>凤凰新媒体介绍 版权所有</p></footer></div></div></body></html>"""


class TestIfengParserArticleContainer:
    """New-style ifeng pages extract only the <article> node."""

    def test_extracts_article_without_nav_or_footer(self):
        result = IfengParser().parse(
            NEW_ARTICLE_HTML, url="https://news.ifeng.com/c/8yeurMwjtdd"
        )
        assert result is not None
        md = result["markdown"]
        assert "新版文章标题" in md
        assert "第一段正文" in md
        assert "首页" not in md
        assert "凤凰新媒体介绍" not in md

    def test_empty_article_falls_back_to_full_page(self):
        html = (
            "<html><head><title>空容器</title></head><body>"
            "<nav>导航栏</nav><article>   </article>"
            "<div id='body'><p>" + "正文段落内容。" * 20 + "</p></div>"
            "</body></html>"
        )
        result = IfengParser().parse(html, url="https://news.ifeng.com/c/x")
        assert result is not None
        assert "正文段落内容" in result["markdown"]
