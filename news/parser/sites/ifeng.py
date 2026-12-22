"""IfengParser — 凤凰网 (ifeng.com) HTML → Markdown 解析."""

from __future__ import annotations

import html as html_lib
import json
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from lxml import html as lxml_html

from news.parser.parser import HtmlParser, split_keyword_tags


class IfengParser(HtmlParser):
    """凤凰网解析器 — DOM 预处理后走 readability 降级链。

    凤凰网文章页在正文前后插入了大量 UI 噪声：
    - #lowBrowerBoxFixed（浏览器升级提示）
    - .index_info_*（头像、来源名、日期、分享按钮）
    - .index_devide_*（分隔线）
    - .index_copyRight_*（版权信息/页脚）

    正文图片使用 ``data-lazyload`` 懒加载，
    ``src`` 为 1×1 base64 占位符，必须在 readability 之前替换。
    """

    _LAZY_IMAGE_ATTRS = ("data-lazyload", "data-src", "data-original")

    # XPath 噪声移除列表 — (xpath, 说明)
    _NOISE_XPATHS = (
        ("//*[@id='lowBrowerBoxFixed']", "browser upgrade prompt"),
        ("//div[contains(@class, 'index_info_')]", "meta info bar"),
        ("//div[contains(@class, 'index_devide_')]", "divider"),
        ("//div[contains(@class, 'index_copyRight_')]", "copyright footer"),
    )

    # ── _extract ────────────────────────────────────────────────────

    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        # 元数据改从原始 HTML 提取后，tags 仍取剔除 meta keywords 的来源，
        # 否则站点标识会污染 tags（_preprocess 的清理不再影响元数据）。
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        try:
            tree = lxml_html.fromstring(html)
        except Exception:
            return html, {"tags": tags}

        host = (urlparse(url).hostname or "").lower()
        if host == "v.ifeng.com" or host.endswith(".v.ifeng.com"):
            video = self._video_object(tree)
            if video is not None:
                keywords = video.get("keywords")
                kw_tags = (
                    split_keyword_tags(keywords)
                    if isinstance(keywords, list)
                    else []
                )
                return self._video_fragment(video), {"tags": kw_tags}

        articles = tree.xpath("//article")
        if articles and articles[0].text_content().strip():
            return (
                lxml_html.tostring(articles[0], encoding="unicode"),
                {"tags": tags},
            )
        return html, {"tags": tags}

    @staticmethod
    def _video_object(tree: lxml_html.HtmlElement) -> Optional[dict]:
        """返回第一个带 http(s) contentUrl 的 JSON-LD VideoObject 节点。"""
        for script in tree.xpath("//script"):
            if "ld+json" not in (script.get("type") or "").lower():
                continue
            try:
                data = json.loads(script.text_content() or "")
            except Exception:
                continue
            nodes = data.get("@graph", [data]) if isinstance(data, dict) else data
            if isinstance(nodes, dict):
                nodes = [nodes]
            if not isinstance(nodes, list):
                continue
            for node in nodes:
                if not isinstance(node, dict) or node.get("@type") != "VideoObject":
                    continue
                content_url = node.get("contentUrl")
                if isinstance(content_url, str) and content_url.strip().lower().startswith(("http://", "https://")):
                    return node
        return None

    @staticmethod
    def _video_fragment(video: dict) -> str:
        """从 VideoObject 生成干净的 HTML 片段。"""
        name = (video.get("name") or "").strip()
        desc = (video.get("description") or "").strip()
        url = video["contentUrl"].strip()
        thumb = video.get("thumbnailUrl")
        thumb = thumb.strip() if isinstance(thumb, str) else ""
        parts = [f"<h1>{html_lib.escape(name)}</h1>"]
        if desc and desc != name:
            parts.append(f"<p>{html_lib.escape(desc)}</p>")
        parts.append(f'<p><a href="{html_lib.escape(url)}">视频</a></p>')
        if thumb:
            parts.append(f'<p><img src="{html_lib.escape(thumb)}" alt="{html_lib.escape(name)}"></p>')
        return "<article>" + "".join(parts) + "</article>"

    # ── _preprocess ─────────────────────────────────────────────────

    def _preprocess(self, html: str, url: str) -> str:
        """Remove ifeng-specific template noise and fix lazy images.

        先删除 ``<meta name="keywords">``（40+ 个泛化标签每篇几乎相同），
        再走 lxml DOM 清理流程。
        """
        # 移除站点全局 meta keywords 标签，让 Jieba 从正文提取
        html = self._strip_meta_keywords(html)
        try:
            tree = lxml_html.fromstring(html)
        except Exception:
            return html

        removed = self._fix_lazy_images(tree)
        for xpath, _desc in self._NOISE_XPATHS:
            removed += self._remove_elements(tree, xpath)

        return (
            lxml_html.tostring(tree, encoding="unicode")
            if removed > 0
            else html
        )

    # ── helpers ─────────────────────────────────────────────────────

    @staticmethod
    def _remove_elements(tree: lxml_html.HtmlElement, xpath: str) -> int:
        """删除匹配 *xpath* 的所有元素，返回删除数量。"""
        count = 0
        for el in tree.xpath(xpath):
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)
                count += 1
        return count

    @classmethod
    def _fix_lazy_images(cls, tree: lxml_html.HtmlElement) -> int:
        """将懒加载属性转为 ``src``，返回修改的 ``<img>`` 数量。"""
        count = 0
        for img in tree.xpath("//img"):
            for attr in cls._LAZY_IMAGE_ATTRS:
                real_src = img.get(attr, "")
                if real_src and not real_src.startswith("data:"):
                    img.set("src", real_src)
                    count += 1
                    break
        return count
