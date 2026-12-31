"""GelonghuiParser — 格隆汇 HTML → Markdown 解析。

格隆汇文章 HTML 存在以下问题导致 markdown 格式异常：

1. **加粗/斜体标签碎片化** — 每个词甚至每个字单独用 ``<b>``/``<i>`` 包裹，
   相邻标签之间无间距，markdownify 为每个标签独立输出 ``**...**``，
   产生 ``**6** **-** **13岁**`` 式碎片。

2. **标题编号与正文分离** — 章节编号 ``01`` 在 ``<h3>`` 中，
   标题文字在后续 ``<p>`` 中，且中间夹有空 ``<strong><br>`` 节点。

3. **嵌套 ``<b><i>`` 标签** — markdownify 对 ``<b><i>text</i></b>``
   的 ``***`` 处理有缺陷，相邻 ``<i>`` 标签加重问题。

预处理阶段合并相邻标签、清理空节点、合并标题、截断文末声明/推广噪声，
之后走通用 readability 管线即可获得格式正确的 Markdown。

TODO: 当前 `_extract` 中的 markdown 后处理（合并拆分标题行、修复 `***` 误加空格）
      后续再考虑如何整合到父类 `_format_markdown`。
"""

from __future__ import annotations

import html as _html
import re

from news.parser.parser import HtmlParser


# Regex for empty <strong><span><font><br>... blocks
_EMPTY_STRONG_BR = (
    r'<strong[^>]*>\s*<span[^>]*>\s*<font[^>]*>\s*<br\s*/?>\s*'
    r'</font>\s*</span>\s*</strong>'
)

_ARTICLE_RE = re.compile(
    r'(<article\b[^>]*\bclass=["\'][^"\']*\barticle-with-html\b[^"\']*["\'][^>]*>)'
    r'(.*?)(</article>)',
    re.DOTALL | re.IGNORECASE,
)
_P_RE = re.compile(r'<p\b[^>]*>.*?</p>', re.DOTALL | re.IGNORECASE)
_DECLARE_RE = re.compile(
    r'<div\b[^>]*\bclass=["\'][^"\']*\bdeclare\b[^"\']*["\'][^>]*>.*?</div>',
    re.DOTALL | re.IGNORECASE,
)


def _is_trailing_noise_paragraph(text: str) -> bool:
    """格隆汇文末站点声明/推广段落的稳定起始标记。"""
    text = " ".join(text.split())
    if text.startswith(("欢迎扫码关注", "免责声明：", "格隆汇声明：")):
        return True
    return text.startswith("注：") and any(
        kw in text for kw in ("不构成任何投资建议", "市场有风险", "投资需谨慎")
    )


class GelonghuiParser(HtmlParser):
    """格隆汇解析器 — 修复碎片化加粗/斜体标签后走通用 readability 管线。"""

    def _preprocess(self, html: str, url: str) -> str:
        """清理 HTML：合并相邻标签，移除空节点，合并分离的标题。"""
        # 1. 合并相邻的同类型标签（字符级碎片化的根源）
        html = re.sub(r'</b>\s*<b[^>]*>', '', html)
        html = re.sub(r'</strong>\s*<strong[^>]*>', '', html)
        html = re.sub(r'</i>\s*<i[^>]*>', '', html)

        # 2. 移除空 <p></p>
        html = re.sub(r'<p[^>]*>\s*</p>', '', html)

        # 3. 移除仅含 <strong><span><font><br>... 的空标题和空段落
        html = re.sub(
            r'<h3[^>]*>\s*' + _EMPTY_STRONG_BR + r'\s*</h3>',
            '', html, flags=re.DOTALL,
        )
        html = re.sub(
            r'<p[^>]*>\s*' + _EMPTY_STRONG_BR + r'\s*</p>',
            '', html, flags=re.DOTALL,
        )

        # 4. 解包 <h3> 内的 <strong>（避免 markdownify 输出 ###**01**）
        html = re.sub(
            r'(<h3[^>]*>)\s*<strong[^>]*>(.*?)</strong>\s*</h3>',
            r'\1\2</h3>', html, flags=re.DOTALL,
        )

        # 5. 合并分离的标题编号和文字：<h3>01</h3><p>标题文字</p> → <h3>01 标题文字</h3>
        def _merge_heading(m: re.Match) -> str:
            num = m.group(1).strip()
            text = m.group(2).strip()
            return f'<h3>{num} {text}</h3>'

        html = re.sub(
            r'<h3[^>]*>(.*?)</h3>\s*<p[^>]*>(.*?)</p>',
            _merge_heading, html, flags=re.DOTALL,
        )

        # 6. 截断文末站点声明/推广噪声（免责声明、扫码关注、格隆汇声明）
        html = self._strip_trailing_noise(html)

        return html

    @staticmethod
    def _strip_trailing_noise(html: str) -> str:
        """移除 ``.declare`` 区块，并从正文首个噪声段落起截断尾部。"""
        html = _DECLARE_RE.sub('', html)
        match = _ARTICLE_RE.search(html)
        if not match:
            return html

        inner = match.group(2)
        for p_match in _P_RE.finditer(inner):
            text = _html.unescape(re.sub(r'<[^>]+>', '', p_match.group(0)))
            if _is_trailing_noise_paragraph(text):
                return (
                    html[:match.start(2)]
                    + inner[:p_match.start()]
                    + html[match.end(2):]
                )
        return html
