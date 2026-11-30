"""Kr36Parser — 36氪 (36kr.com) HTML → Markdown 解析."""

from __future__ import annotations

from news.parser.parser import HtmlParser


class Kr36Parser(HtmlParser):
    """36氪解析器 — _preprocess 中移除 meta keywords 脏数据。

    36氪每篇文章的 ``<meta name="keywords">`` 都包含相同的 24 个站点全局
    SEO 标签（"资讯,股票,创业,投资,资本市场,..."），而非文章专属关键词。
    若保留则 trafilatura 会将其提取为 article tags，导致所有 36氪文章
    的 tags 完全相同，污染词云和关键词筛选。

    _preprocess 中删除该 meta 标签，让下游 jieba 关键词提取接管。
    """

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        # 元数据改从原始 HTML 提取后，tags 仍取剔除 meta keywords 的来源，
        # 否则站点标识会污染 tags（_preprocess 的清理不再影响元数据）。
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        return html, {"tags": tags}

    def _preprocess(self, html: str, url: str) -> str:
        return self._strip_meta_keywords(html)
