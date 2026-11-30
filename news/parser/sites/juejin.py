"""JuejinParser — 稀土掘金 (juejin.cn) HTML → Markdown 解析."""

from __future__ import annotations

from news.parser.parser import HtmlParser


class JuejinParser(HtmlParser):
    """稀土掘金解析器 — _preprocess 中移除 meta keywords 脏数据。

    掘金每篇文章的 ``<meta name="keywords">`` 都包含 13 个站点全局标签
    （"前端开发社区,JavaScript,CSS,HTML5,..."），每篇完全相同。
    删除该 meta 让 Jieba 从正文提取。
    """

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        # 元数据改从原始 HTML 提取后，tags 仍取剔除 meta keywords 的来源，
        # 否则站点全局标签会污染 tags（_preprocess 的清理不再影响元数据）。
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        return html, {"tags": tags}

    def _preprocess(self, html: str, url: str) -> str:
        return self._strip_meta_keywords(html)
