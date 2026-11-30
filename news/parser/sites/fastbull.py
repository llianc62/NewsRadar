"""FastbullParser — 法布财经 (fastbull.com) HTML → Markdown 解析."""

from __future__ import annotations

from news.parser.parser import HtmlParser


class FastbullParser(HtmlParser):
    """法布财经解析器 — _preprocess 中清洗 meta keywords 脏数据。

    法布财经的 ``<meta name="keywords">`` 包含完整句子而非关键词，
    trafilatura 会将其整句提取为 tag。_preprocess 中删除该 meta 标签，
    让下游 jieba 关键词提取接管。
    """

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        # 元数据改从原始 HTML 提取后，tags 仍取剔除 meta keywords 的来源，
        # 否则站点标识会污染 tags（_preprocess 的清理不再影响元数据）。
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        return html, {"tags": tags}

    def _preprocess(self, html: str, url: str) -> str:
        return self._strip_meta_keywords(html)
