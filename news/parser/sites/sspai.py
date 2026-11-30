"""SspaiParser — 少数派 (sspai.com) HTML → Markdown 解析."""

from __future__ import annotations

from news.parser.parser import HtmlParser


class SspaiParser(HtmlParser):
    """少数派解析器 — _preprocess 中清洗 meta keywords 脏数据。

    少数派的 ``<meta name="keywords">`` 存在 SSR 渲染 bug，
    JSON 对象被 HTML 编码后直接塞进 content 属性，
    trafilatura 解析时会产出 ``"keyword":`` 等 JSON 碎片作为 tag。
    _preprocess 中删除该 meta 标签，让下游 jieba 关键词提取接管。
    """

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        # 元数据改从原始 HTML 提取后，tags 仍取剔除 meta keywords 的来源，
        # 否则站点标识会污染 tags（_preprocess 的清理不再影响元数据）。
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        return html, {"tags": tags}

    def _preprocess(self, html: str, url: str) -> str:
        return self._strip_meta_keywords(html)
