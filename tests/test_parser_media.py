"""Tests for HtmlParser media tag normalization and markdown sanitization."""

from news.parser import HtmlParser


def test_resolve_lazy_images_extended_attrs_and_idempotent():
    h = '<img data-src="https://x/a.jpg"><img data-lazy-src="https://x/b.jpg"><img data-url="https://x/c.jpg">'
    once = HtmlParser._resolve_lazy_images(h)
    assert 'src="https://x/a.jpg"' in once and 'src="https://x/b.jpg"' in once and 'src="https://x/c.jpg"' in once
    assert HtmlParser._resolve_lazy_images(once) == once


def test_resolve_lazy_images_replaces_data_placeholder():
    h = '<img src="data:image/gif;base64,R0=" data-src="https://x/real.jpg">'
    assert 'src="https://x/real.jpg"' in HtmlParser._resolve_lazy_images(h)


def test_normalize_media_tags_video_and_iframe():
    out = HtmlParser._normalize_media_tags('<video src="https://x/v.mp4" poster="https://x/p.jpg"></video>')
    assert '<a href="https://x/v.mp4">视频</a><br><img src="https://x/p.jpg">' in out   # <br> 保证 markdownify 后两行
    out = HtmlParser._normalize_media_tags('<video controls><source src="https://x/v2.mp4" type="video/mp4"></video>')
    assert '<a href="https://x/v2.mp4">视频</a>' in out
    out = HtmlParser._normalize_media_tags('<iframe src="https://v.qq.com/iframe/player.html?vid=x"></iframe>')
    assert '<a href="https://v.qq.com/iframe/player.html?vid=x">视频</a>' in out
    out = HtmlParser._normalize_media_tags('<iframe src="https://www.youtube.com/embed/abc"></iframe>')
    assert '<a href="https://www.youtube.com/embed/abc">视频</a>' in out   # youtube 按 host+/embed 路径合判
    out = HtmlParser._normalize_media_tags('<iframe src="https://www.youtube.com/watch?v=x"></iframe>')
    assert "youtube.com" not in out                                        # 非 /embed 路径不转换
    out = HtmlParser._normalize_media_tags('<iframe src="https://ads.example.com/frame"></iframe>')
    assert "iframe" not in out and "ads.example.com" not in out


def test_sanitize_removes_invalid_media_keeps_alt():
    out = HtmlParser._sanitize_markdown_media("前文\n\n![封面](article.coverUrl)\n\n![]()\n\n<img src=\"/img/logo.png\" alt=\"站标\">\n\n后文")
    assert "article.coverUrl" not in out and "![]()" not in out and "/img/logo.png" not in out
    assert "封面" in out and "站标" in out and "前文" in out and "后文" in out


def test_sanitize_keeps_valid_and_fenced_code():
    md = "![](https://x/a.jpg)\n\n```html\n<img src=\"article.coverUrl\">\n![x](sku.cover)\n```\n\n![](//x/b.jpg)"
    out = HtmlParser._sanitize_markdown_media(md)
    assert "https://x/a.jpg" in out and "//x/b.jpg" in out
    assert '<img src="article.coverUrl">' in out and "sku.cover" in out   # fence 内原样保留


# ── 端到端 parse() 行为（Task 4）─────────────────────────────────


def test_parse_returns_quality_key_and_hard_fail_footer_only():
    # 与 Task 1 同源：真实观测的单行 65 字 footer-only（唯一非空行命中"不代表.*立场"）
    md_line = "本内容由作者授权发布，观点仅代表作者本人，不代表虎嗅立场。  如对本稿件有异议或投诉，请联系 tougao@huxiu.com。"
    html = "<html><head><title>t</title></head><body><article><p>" + md_line + "</p></article></body></html>"
    result = HtmlParser().parse(html, "https://www.huxiu.com/article/1.html")
    assert result is not None
    assert result["quality"]["hard_fail"] is True
    assert "footer_only_noise" in result["quality"]["flags"]


def test_parse_media_only_invalid_returns_result_not_none():
    html = "<html><body><article><img src=\"\" alt=\"\"></article></body></html>"
    result = HtmlParser().parse(html, "https://e/a")
    assert result is not None and result["quality"]["hard_fail"] is True
    assert "media_only_invalid" in result["quality"]["flags"]
    assert result["markdown"] == ""            # 净化后残余为空也返回，由 crawler 分类


def test_parse_pure_image_page_passes():
    html = "<html><head><title>一图读懂</title></head><body><article><img src=\"https://x/a.jpg\"></article></body></html>"
    result = HtmlParser().parse(html, "https://e/a")
    assert result is not None and "![](https://x/a.jpg)" in result["markdown"]
    assert result["quality"]["hard_fail"] is False


def test_parse_lazy_image_now_extracted():
    html = "<html><body><article><img data-src=\"https://x/real.jpg\"></article></body></html>"
    result = HtmlParser().parse(html, "https://e/a")
    assert result is not None and "https://x/real.jpg" in result["markdown"]


def test_parse_readability_dropped_media_reroutes_to_fragment(monkeypatch):
    # 强制改道：monkeypatch readability 返回无媒体纯文本；站点 _extract 只给 article 片段（不含 nav）
    nav = "<nav>" + "导航栏目链接 " * 30 + "</nav>"
    html = f"<html><head><title>t</title></head><body>{nav}<article><p>说明文字</p><img src=\"https://x/a.jpg\"></article></body></html>"

    class P(HtmlParser):
        def _extract(self, html, url):
            import re
            m = re.search(r"<article>.*?</article>", html, re.DOTALL)
            return (m.group(0), {}) if m else (html, {})

    p = P()
    monkeypatch.setattr(p, "_readability_extract", lambda h, u: "<p>说明文字</p>")
    result = p.parse(html, "https://e/a")
    assert "![](https://x/a.jpg)" in result["markdown"]      # 改道回片段保图
    assert "导航栏目链接" not in result["markdown"]            # 片段本就不含 nav


def test_parse_pure_video_page_passes():
    html = "<html><head><title>视频新闻</title></head><body><article><video src=\"https://cdn.x/v.mp4\"></video></article></body></html>"
    result = HtmlParser().parse(html, "https://e/a")
    assert result is not None
    assert "[视频](https://cdn.x/v.mp4)" in result["markdown"]
    assert result["quality"]["hard_fail"] is False            # 纯视频页不因文字少而失败


def test_parse_metadata_scalar_no_empty_override_and_tags_override_kept():
    class P(HtmlParser):
        def _extract(self, html, url):
            return html, {"author": "", "tags": []}
    # trafilatura 2.0.0 会把不含空格的 author（如"张三"）过滤为 None——fixture 用带空格的英文名
    html = "<html><head><meta name=\"author\" content=\"John Doe\"></head><body><p>" + "正文内容。" * 20 + "</p></body></html>"
    result = P().parse(html, "https://e/a")
    assert result["author"] == "John Doe" and result["tags"] == []

def test_parse_table_cell_image_kept_as_markdown():
    # 人民日报版式：正文图放在 <table><td> 里（图片行 + 图注行）
    body = "在西太平洋深海，科考船记录下海底生命景象。" * 8
    html = (
        "<html><head><title>深海生命</title></head><body><article>"
        "<table class=\"pci_c\"><tbody>"
        "<tr><td align=\"center\"><img "
        "src=\"http://paper.people.com.cn/rmrb/pc/pic/202612/28/a.jpg\" "
        "class=\"picture-illustrating\"></td></tr>"
        "<tr><td><p>图注：科考船采集水样。</p></td></tr>"
        "</tbody></table>"
        f"<p>{body}</p></article></body></html>"
    )
    result = HtmlParser().parse(
        html, "http://world.people.com.cn/n1/2026/1228/c1002-40858734.html")
    assert result is not None
    assert ("![](http://paper.people.com.cn/rmrb/pc/pic/202612/28/a.jpg)"
            in result["markdown"])
    assert "图注：科考船采集水样。" in result["markdown"]
