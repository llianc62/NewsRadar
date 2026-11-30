"""HuxiuParser — 虎嗅 (huxiu.com) HTML → Markdown 解析."""

from __future__ import annotations

import re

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
        return html, {"tags": tags}

    def _preprocess(self, html: str, url: str) -> str:
        html = self._strip_meta_keywords(html)
        return re.sub(
            r'<div[^>]*class=["\'][^"\']*article__canonical[^"\']*["\'][^>]*>.*?</div>',
            '',
            html,
            flags=re.DOTALL | re.I,
        )
