"""ChinanewsParser — 中国新闻网 (chinanews.com.cn) HTML → Markdown 解析."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

from news.parser.parser import HtmlParser


class ChinanewsParser(HtmlParser):
    """中新网解析器 — 正文在 ``div.left_zw``.

    readability 对中新网页面会误抓页脚版权声明，故先截取正文容器再走流水线。
    """

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        title = self._extract_title_from_html(html)
        if title:
            title = re.sub(r"\s*[-_]\s*中新网.*$", "", title).strip()
        meta = {"title": title} if title else {}

        node = BeautifulSoup(html, "lxml").select_one("div.left_zw")
        return (str(node) if node else html), meta
