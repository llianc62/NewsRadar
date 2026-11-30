"""XueqiuParser — 雪球 (xueqiu.com) HTML → Markdown 解析."""

from __future__ import annotations

from news.parser.parser import HtmlParser


class XueqiuParser(HtmlParser):
    """雪球解析器。

    ``<meta name="keywords">`` 内容被污染为文章摘要文本片段，
    非结构化关键词。删除该 meta 让 Jieba 从正文提取。
    """

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        # 元数据改从原始 HTML 提取后，tags 仍取剔除 meta keywords 的来源，
        # 否则摘要片段会污染 tags（_preprocess 的清理不再影响元数据）。
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        return html, {"tags": tags}

    def _preprocess(self, html: str, url: str) -> str:
        return self._strip_meta_keywords(html)
