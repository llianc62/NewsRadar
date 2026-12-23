"""HuxiuParser — 虎嗅 (huxiu.com) HTML → Markdown 解析."""

from __future__ import annotations

import html as html_lib
import re

from lxml import html as lxml_html

from news.parser.parser import HtmlParser


class HuxiuParser(HtmlParser):
    """虎嗅解析器。

    两处站点噪声在 ``_preprocess`` 清理:

    1. ``<meta name="keywords">`` 包含"虎嗅网"等站点标识，
       非文章专属关键词。删除该 meta 让 Jieba 从正文提取。
    2. ``article__canonical`` 是文末的"文章标题/文章链接/阅读原文"
       跳转卡片（SEO fallback），不属于正文。它常伴随作者在正文
       末尾粘贴的 ``#`` 开头推广文案出现，是干扰 H1 截断判断的
       主要噪声源。
    """

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        # 元数据改从原始 HTML 提取后，tags 仍取剔除 meta keywords 的来源，
        # 否则站点标识会污染 tags（_preprocess 的清理不再影响元数据）。
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        if "article__top-video" not in html:
            return html, {"tags": tags}
        try:
            tree = lxml_html.fromstring(html)
        except Exception:
            return html, {"tags": tags}
        fragment = self._video_fragment(tree)
        if fragment is not None:
            return fragment, {"tags": tags}
        return html, {"tags": tags}

    def _video_fragment(self, tree: lxml_html.HtmlElement) -> str | None:
        """虎嗅视频页 → 「标题 + video 原样 HTML + article__content 内层」片段。"""
        content_el = tree.xpath(
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' article__content ')]"
        )
        video_top = tree.xpath(
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' article__top-video ')]"
        )
        if not content_el or not video_top:
            return None
        videos = video_top[0].xpath(".//video")
        if not videos:
            return None

        parts: list[str] = []
        titles = tree.xpath("//h1[contains(@class, 'article__title')]")
        if not titles:
            titles = [h for h in tree.xpath("//h1") if h.text_content().strip()]
        title = titles[0].text_content().strip() if titles else ""
        if title:
            parts.append(f"<h1>{html_lib.escape(title)}</h1>")
        parts.append(lxml_html.tostring(videos[0], encoding="unicode"))

        el = content_el[0]
        if (el.text or "").strip():
            parts.append(f"<p>{html_lib.escape(el.text.strip())}</p>")
        for child in el:
            parts.append(lxml_html.tostring(child, encoding="unicode"))
            if (child.tail or "").strip():
                parts.append(f"<p>{html_lib.escape(child.tail.strip())}</p>")
        return "<article>" + "".join(parts) + "</article>"

    def _preprocess(self, html: str, url: str) -> str:
        html = self._strip_meta_keywords(html)
        return re.sub(
            r'<div[^>]*class=["\'][^"\']*article__canonical[^"\']*["\'][^>]*>.*?</div>',
            '',
            html,
            flags=re.DOTALL | re.I,
        )
