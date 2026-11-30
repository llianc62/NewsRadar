"""StcnParser — 证券时报 (stcn.com) HTML → Markdown 解析."""

from __future__ import annotations

from news.parser.parser import HtmlParser


class StcnParser(HtmlParser):
    """证券时报解析器。

    每篇文章的 ``<meta name="keywords">`` 包含 30-45 个泛化标签
    （"人工智能,半导体,机器人,新能源,数字经济..."），每篇几乎相同。
    删除该 meta 让 Jieba 从正文提取。
    """

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        # 元数据改从原始 HTML 提取后，tags 仍取剔除 meta keywords 的来源，
        # 否则泛化标签会污染 tags（_preprocess 的清理不再影响元数据）。
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        return html, {"tags": tags}

    def _preprocess(self, html: str, url: str) -> str:
        return self._strip_meta_keywords(html)
