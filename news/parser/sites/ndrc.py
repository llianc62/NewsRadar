"""NdrcParser — 发改委政府信息公开 (zfxxgk.ndrc.gov.cn) HTML → Markdown 解析.

政策文件页正文在 ``div.article``、附件表 ``table.enclosure`` 同处
``div.zwgkdetail`` 内；顶部 ``table.info-table`` 是元数据表。
通用 readability 只抓到元数据表，丢掉通知正文与附件表（issue #37），
因此截取 ``div.zwgkdetail``、剔除元数据表后绕过 readability 直接转 Markdown。
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from news.parser.parser import HtmlParser


class NdrcParser(HtmlParser):
    """发改委政府信息公开解析器 — 提取通知正文与附件表，排除元数据表。"""

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        soup = BeautifulSoup(html, "lxml")
        meta: dict = {}
        title_meta = soup.select_one('meta[name="ArticleTitle"]')
        if title_meta and title_meta.get("content"):
            meta["title"] = title_meta["content"].strip()

        scope = soup.select_one("div.zwgkdetail")
        if scope is None:
            return html, meta

        for table in scope.select("table.info-table"):
            table.decompose()
        for heading in scope.select("h1,h2,h3,h4,h5,h6"):
            if not heading.get_text(strip=True):
                heading.decompose()
        for anchor in scope.select("a[href]"):
            anchor["href"] = urljoin(url, anchor["href"])
        return str(scope), meta

    def _readability_extract(self, html: str, url: str = "") -> str | None:
        """跳过 readability，避免其丢弃附件表；未识别的整页仍走基类。"""
        if re.search(r"<html\b", html, re.IGNORECASE):
            return super()._readability_extract(html, url)
        return html if re.sub(r"<[^>]+>", "", html).strip() else None
