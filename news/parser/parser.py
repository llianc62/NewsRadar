# coding=utf-8
"""HtmlParser 基类 — 通用 HTML → Markdown 解析能力。

子类只需覆写 _preprocess() 或 _extract() 实现站点特定逻辑。
"""

from __future__ import annotations

import re
import html as _html

from typing import Any, Dict, List, Optional, Tuple

import trafilatura
from readability import Document
from markdownify import markdownify

from news.parser.quality import (
    assess_parse_quality,
    count_valid_media,
    fragment_has_valid_media,
    is_valid_media_url,
    is_video_embed_url,
    visible_text_len,
)

_LAZY_IMG_ATTRS = (
    "data-src", "data-original", "data-srcset", "data-lazy-src", "data-url",
)
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_TAG_SRC_ATTR_RE = re.compile(
    r"""(?<![-\w])src\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE,
)
_VIDEO_BLOCK_RE = re.compile(
    r"<video\b([^>]*)>(.*?)</video>", re.IGNORECASE | re.DOTALL,
)
_VIDEO_SELF_CLOSE_RE = re.compile(r"<video\b([^>]*?)/>", re.IGNORECASE)
_IFRAME_BLOCK_RE = re.compile(
    r"<iframe\b([^>]*)>(.*?)</iframe>", re.IGNORECASE | re.DOTALL,
)
_IFRAME_SELF_CLOSE_RE = re.compile(r"<iframe\b([^>]*?)/>", re.IGNORECASE)
_IFRAME_OPEN_RE = re.compile(r"<iframe\b[^>]*>", re.IGNORECASE)
_IFRAME_CLOSE_RE = re.compile(r"</iframe>", re.IGNORECASE)
_SOURCE_TAG_RE = re.compile(r"<source\b[^>]*>", re.IGNORECASE)
_MD_IMAGE_SANITIZE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]*)\)")
_HTML_IMG_SANITIZE_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


def split_keyword_tags(tags: List[str]) -> List[str]:
    """Normalise keyword tags: split on common separators into individual
    tags and remove duplicates while preserving order.

    Handles ASCII and CJK separators: ``,``, ``;``, ``；``, ``，``, ``、``,
    ``|``, and whitespace.
    """
    _SEP_RE = re.compile(r'[,;；，、|\s]+')

    result: List[str] = []
    for tag in tags:
        parts = [t.strip() for t in _SEP_RE.split(tag) if t.strip()]
        for p in parts:
            if p not in result:
                result.append(p)
    return result


class HtmlParser:
    """HTML → Markdown 解析基类。

    模板方法：:meth:`parse` 定义流水线骨架，
    子类覆写 :meth:`_preprocess` 或 :meth:`_extract` 实现站点特定逻辑。

    Usage::

        parser = HtmlParser(config)
        result = parser.parse(html_text, url="https://example.com")
    """

    def __init__(self, config: dict | None = None):
        self._config = config or {}

    # ── Public API ─────────────────────────────────────────────────

    def parse(self, html: str, url: str = "") -> Optional[Dict[str, Any]]:
        """Extract Markdown + metadata from HTML.

        流水线: _extract → _preprocess → metadata → readability → markdownify → result

        Does **not** download or process images — callers use the image
        update pipeline / Downloader separately.

        Args:
            html: Raw HTML text.
            url: Source URL (passed to readability for metadata).

        Returns:
            Dict with keys ``markdown``, ``title``, ``author``,
            ``published_at``, ``summary``, ``category``, ``tags``,
            or None if extraction produced nothing useful.
        """
        # 1. _extract: 子类提取正文 HTML + 元数据
        content_html, extracted_meta = self._extract(html, url)

        if not content_html.strip():
            return None
        min_content_chars = self._min_content_chars(html)

        # 2. _preprocess: 子类清理 HTML
        content_html = self._preprocess(content_html, url)
        # 汇合点统一懒加载修复（幂等；所有子类必经）
        content_html = self._resolve_lazy_images(content_html)

        # 3. 元数据提取（用原始 HTML，trafilatura；片段可能只含 <article>，无 meta/JSON-LD）
        metadata = self._extract_metadata(html, url)
        # 子类提取的元数据优先级更高（标量仅非空覆盖）
        metadata = self._merge_metadata(metadata, extracted_meta)

        # 4. readability 提取正文。图片主导/纯图/纯视频 node 文本太少时
        # readability 必返回空壳或丢媒体 —— 此时对已提取的 node 直接转
        # Markdown（markdownify 保留 <img>），node 也无可用内容才走 _fallback。
        readable_html = self._readability_extract(content_html, url)
        fragment_had_media = self._fragment_has_valid_media(content_html)
        if readable_html:
            markdown = self._to_markdown(self._normalize_media_tags(readable_html))
            if (
                fragment_had_media
                and count_valid_media(markdown) == 0
                and visible_text_len(markdown) < 100
            ):
                markdown = self._to_markdown(self._normalize_media_tags(content_html))
        else:
            markdown = self._to_markdown(self._normalize_media_tags(content_html))
            if not self._markdown_has_content(markdown, min_content_chars):
                fb_md, fb_meta = self._fallback(content_html, url)
                metadata = self._merge_metadata(metadata, fb_meta)
                markdown = fb_md

        # 5. Markdown 格式化
        markdown = self._format_markdown(markdown)

        # 6. 质量评估（净化前）→ 输出净化
        quality = assess_parse_quality(markdown)
        markdown = self._sanitize_markdown_media(markdown)

        # 7. 标题兜底（hard_fail / 通过两条返回前共用）
        if not metadata.get("title"):
            metadata["title"] = self._extract_markdown_heading(markdown)
        if not metadata.get("title"):
            metadata["title"] = self._extract_title_from_html(html)

        # 8. 内容门 / 拼装结果：hard_fail 优先于内容门与空串判定
        if quality["hard_fail"]:
            return self._build_result(markdown=markdown, quality=quality, **metadata)
        if not self._markdown_has_content(markdown, min_content_chars):
            if count_valid_media(markdown) >= 1:
                return self._build_result(markdown=markdown, quality=quality, **metadata)
            return None
        return self._build_result(markdown=markdown, quality=quality, **metadata)

    @staticmethod
    def _merge_metadata(metadata: Dict[str, Any], extracted_meta: Dict[str, Any]) -> Dict[str, Any]:
        """标量键仅非空覆盖；tags 键存在即覆盖（含空列表）。"""
        merged = dict(metadata or {})
        for key in ("title", "author", "summary", "published_at", "category"):
            if extracted_meta.get(key):
                merged[key] = extracted_meta[key]
        if "tags" in extracted_meta:
            tags = extracted_meta["tags"]
            merged["tags"] = tags if tags is not None else []
        return merged

    @staticmethod
    def _fragment_has_valid_media(html: str) -> bool:
        return fragment_has_valid_media(html)

    # ── Hooks (子类可覆写) ─────────────────────────────────────────

    def _extract(self, html: str, url: str) -> tuple[str, dict]:
        """站点特定的正文提取 — 子类可覆写此方法。

        默认行为：原样返回原始 HTML，交给 _preprocess + readability 处理。

        Returns:
            (content_html, metadata_dict)
        """
        return html, {}

    def _preprocess(self, html: str, url: str) -> str:
        """预处理 HTML — 子类可覆写此方法进行 DOM 清理等操作。

        默认行为：不修改 HTML。
        """
        return html

    # ── Shared preprocessing helpers ───────────────────────────────

    @staticmethod
    def _strip_meta_keywords(html: str) -> str:
        """移除 ``<meta name="keywords">``（站点全局/脏关键词，会污染 tags）。"""
        return re.sub(
            r'<meta[^>]+name=["\']keywords["\'][^>]*/?>',
            '',
            html,
            flags=re.I,
        )

    @staticmethod
    def _tag_attr(tag: str, name: str) -> Optional[str]:
        """取标签属性值（None = 属性不存在）。"""
        m = re.search(
            rf"""(?<![-\w]){re.escape(name)}\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
            tag,
            re.IGNORECASE,
        )
        if not m:
            return None
        for g in m.groups():
            if g is not None:
                return g.strip()
        return ""

    @staticmethod
    def _resolve_lazy_images(html: str) -> str:
        """把懒加载属性（``data-src`` 等）转为 ``src``；幂等。"""
        for data_attr in _LAZY_IMG_ATTRS:
            html = re.sub(
                rf"<img([^>]*)\s+{data_attr}=[\"']([^\"']+)[\"']([^>]*)\s+src=[\"'][^\"']*[\"']",
                rf'<img\1 src="\2"\3',
                html,
            )
            html = re.sub(
                rf"<img([^>]*)\s+src=[\"'][^\"']*[\"']([^>]*)\s+{data_attr}=[\"']([^\"']+)[\"']",
                rf'<img\1 src="\3"\2',
                html,
            )

        # 无 src / src 为空的懒加载图：插入 src，并消费 data-* 属性保证幂等
        def _insert_src(m: re.Match) -> str:
            tag = m.group(0)
            if HtmlParser._tag_attr(tag, "src") is not None:
                return tag
            for data_attr in _LAZY_IMG_ATTRS:
                am = re.search(
                    rf"""\s+{re.escape(data_attr)}\s*=\s*(?:"([^"]+)"|'([^']+)')""",
                    tag,
                    re.IGNORECASE,
                )
                if not am:
                    continue
                value = am.group(1) or am.group(2)
                new_tag = tag[:am.start()] + tag[am.end():]
                return new_tag.replace("<img", f'<img src="{value}"', 1)
            return tag

        return _IMG_TAG_RE.sub(_insert_src, html)

    @staticmethod
    def _normalize_media_tags(html: str) -> str:
        """视频/白名单 iframe → ``<a href>视频</a>`` 形态，其余 iframe 移除。"""
        def _video_html(attrs: str, inner: str) -> str:
            open_tag = f"<video{attrs}>"
            src = HtmlParser._tag_attr(open_tag, "src") or ""
            if not src:
                sm = _SOURCE_TAG_RE.search(inner)
                if sm:
                    src = HtmlParser._tag_attr(sm.group(0), "src") or ""
            if not src:
                return ""
            out = f'<a href="{src}">视频</a>'
            poster = HtmlParser._tag_attr(open_tag, "poster")
            if poster:
                out += f'<br><img src="{poster}">'
            return out

        def _iframe_html(attrs: str) -> str:
            src = HtmlParser._tag_attr(f"<iframe{attrs}>", "src") or ""
            if src and is_video_embed_url(src):
                return f'<a href="{src}">视频</a>'
            return ""

        html = _VIDEO_BLOCK_RE.sub(
            lambda m: _video_html(m.group(1), m.group(2)), html,
        )
        html = _VIDEO_SELF_CLOSE_RE.sub(
            lambda m: _video_html(m.group(1), ""), html,
        )
        html = _IFRAME_BLOCK_RE.sub(
            lambda m: _iframe_html(m.group(1)), html,
        )
        html = _IFRAME_SELF_CLOSE_RE.sub(
            lambda m: _iframe_html(m.group(1)), html,
        )
        html = _IFRAME_OPEN_RE.sub(lambda m: _iframe_html(m.group(0)[7:]), html)
        html = _IFRAME_CLOSE_RE.sub("", html)
        return html

    @staticmethod
    def _sanitize_markdown_media(markdown: str) -> str:
        """剔除非法图片引用（fenced code block 内原样保留），alt 非空保留为文本。"""
        def _md_repl(m: re.Match) -> str:
            alt, target = m.group(1), m.group(2).strip()
            url = target.split()[0] if target else ""
            if is_valid_media_url(url):
                return m.group(0)
            return alt

        def _html_repl(m: re.Match) -> str:
            tag = m.group(0)
            src = HtmlParser._tag_attr(tag, "src")
            if src is not None and is_valid_media_url(src):
                return tag
            return HtmlParser._tag_attr(tag, "alt") or ""

        out_lines: List[str] = []
        in_fence = False
        for line in (markdown or "").splitlines():
            if line.strip().startswith("```"):
                in_fence = not in_fence
                out_lines.append(line)
                continue
            if not in_fence:
                line = _MD_IMAGE_SANITIZE_RE.sub(_md_repl, line)
                line = _HTML_IMG_SANITIZE_RE.sub(_html_repl, line)
            out_lines.append(line)
        return "\n".join(out_lines)

    # ── Pipeline steps ─────────────────────────────────────────────

    _MD_IMAGE_RE = re.compile(
        r"!\[[^\]]*\]\([^)\s]+\)|<img[^>]+src=", re.IGNORECASE,
    )

    # 纯文本内容下限；子类可按单次提取来源覆写 _min_content_chars
    _MIN_CONTENT_CHARS = 50

    def _min_content_chars(self, html: str) -> int:
        """本次解析的纯文本内容下限（子类可按提取来源覆写）。"""
        return self._MIN_CONTENT_CHARS

    @classmethod
    def _markdown_has_content(cls, markdown: str, min_chars: int | None = None) -> bool:
        """Markdown 是否有可用内容：文本达到阈值字符数，或含图片引用。

        默认阈值 _MIN_CONTENT_CHARS；parse() 传入按提取来源计算的 min_chars。
        长图稿的正文就是一两张图 + 两行署名，纯文本阈值会误杀。
        """
        threshold = cls._MIN_CONTENT_CHARS if min_chars is None else min_chars
        text = (markdown or "").strip()
        if len(text) >= threshold:
            return True
        return bool(cls._MD_IMAGE_RE.search(text))


    def _extract_metadata(self, html: str, url: str) -> Dict[str, Any]:
        """用 trafilatura 从原始页面 HTML 提取元数据。"""
        try:
            meta = trafilatura.extract_metadata(html, default_url=url)
        except Exception:
            meta = None

        if meta is None:
            return {}

        tags: List[str] = []
        if meta.categories and len(meta.categories) > 1:
            tags = list(meta.categories[1:])
        if meta.tags:
            tags = list(set(tags + meta.tags))
        tags = split_keyword_tags(tags)

        return {
            "title": (meta.title or "").strip(),
            "author": (meta.author or "").strip(),
            "published_at": (meta.date or "").strip(),
            "summary": (meta.description or "").strip(),
            "category": meta.categories[0] if meta.categories else "",
            "tags": tags,
        }

    def _readability_extract(self, html: str, url: str) -> Optional[str]:
        """用 readability-lxml 提取正文 HTML。"""
        # readability-lxml 兼容：<li><p>text</p></li> 会导致 readability
        # 丢弃 <blockquote> 内的 <ul>，提前展平为 <li>text</li>
        html = self._handle_blockquote_ulli(html)

        try:
            doc = Document(html, url=url)
            content_html = doc.summary()
        except Exception:
            return None

        if not content_html.strip():
            return None

        # readability may return an empty shell (<html><body></body></html>)
        # when no article content is detected — treat as failure so the
        # caller can fall back to alternative extraction.
        text_content = re.sub(r"<[^>]+>", "", content_html).strip()
        if not text_content:
            return None

        return content_html

    def _to_markdown(self, html: str) -> str:
        """HTML → Markdown 转换。"""
        return markdownify(
            html,
            heading_style="ATX",
            escape_asterisks=False,
            escape_underscores=False,
            keep_inline_images_in=["td", "th"],
        )

    def _format_markdown(self, markdown: str) -> str:
        """Markdown 后处理：合并浮动图标段落 + 格式化 + 截断 H1 前噪声。"""
        markdown = self._beautify_markdown_formatting(markdown)

        # Trim lines before H1 (page header noise).
        #
        # Guard: only trim when the pre-H1 portion is the minority of the
        # content.  Page-header noise is a few lines before the article
        # title; but the first H1 can also appear at the END of the
        # markdown (e.g. huxiu authors paste a "# 推广文案" line after
        # the body) - trimming there would destroy the whole article.
        lines = markdown.split("\n")
        in_fence = False
        h1_line_idx: int | None = None
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
            elif not in_fence and re.match(r"^#\s+.+$", line):
                h1_line_idx = i
                break
        if h1_line_idx is not None and h1_line_idx > 0:
            prefix_len = sum(len(l) for l in lines[:h1_line_idx])
            suffix_len = sum(len(l) for l in lines[h1_line_idx:])
            if prefix_len < suffix_len:
                markdown = "\n".join(lines[h1_line_idx:])

        return markdown.strip()


    # ── Fallback: HTML strip ───────────────────────────────────────

    def _fallback(self, html_text: str, url: str = "") -> Tuple[str, Dict[str, Any]]:
        """Strip HTML tags — used when readability fails. Preserves media.

        输入为预处理后的 content_html 片段；返回 ``(markdown, meta)``。
        不按长度丢行、不判定可用性（交上游质量门/内容门）。
        """
        meta = {
            "title": self._extract_title_from_html(html_text),
            "author": self._extract_meta(html_text, r'name=["\']author["\']'),
            "summary": (
                self._extract_meta(html_text, r'name=["\']description["\']')
                or self._extract_meta(html_text, r'property=["\']og:description["\']')
            ),
            "published_at": self._extract_meta(
                html_text, r'property=["\']article:published_time["\']'
            ),
        }

        text = re.sub(
            r'<(script|style|nav|header|footer|aside)[^>]*>.*?</\1>',
            '',
            html_text,
            flags=re.DOTALL | re.IGNORECASE,
        )

        text = self._normalize_media_tags(text)

        # <a href="...">视频</a> 在剥标签前转成 markdown 链接
        text = re.sub(
            r'<a\b[^>]*\bhref\s*=\s*(?:"([^"]+)"|\'([^\']+)\')[^>]*>\s*视频\s*</a>',
            lambda m: f"[视频]({m.group(1) or m.group(2)})",
            text,
            flags=re.IGNORECASE,
        )

        # 所有带 src 属性的 <img>（含空/占位/data:）转 ![alt](src)
        def _img_repl(m: re.Match) -> str:
            tag = m.group(0)
            src = HtmlParser._tag_attr(tag, "src")
            if src is None:
                return ""
            alt = HtmlParser._tag_attr(tag, "alt") or ""
            return f"![{alt}]({src})"

        text = _IMG_TAG_RE.sub(_img_repl, text)

        # 块级标签断行，剩余标签剥除，保留换行结构
        text = re.sub(
            r"</?(?:p|div|br|h[1-6]|li|ul|ol|tr|table|blockquote|section|article|pre)"
            r"(?:\s[^>]*)?/?>",
            "\n",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(r'<[^>]+>', ' ', text)
        text = _html.unescape(text)

        lines = [re.sub(r"\s+", " ", line).strip() for line in text.split("\n")]
        markdown = "\n".join(line for line in lines if line)
        return markdown, meta

    @staticmethod
    def _extract_markdown_heading(markdown: str) -> str:
        """Extract article title from the first H1 heading in markdown.

        Skips ``#`` lines inside fenced code blocks.
        """
        in_fence = False
        for line in markdown.strip().split("\n"):
            stripped = line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
            elif not in_fence:
                m = re.match(r"^#\s+(.+?)$", line)
                if m:
                    return m.group(1).strip()
        return ""

    # ── Metadata extraction utilities ──────────────────────────────

    @staticmethod
    def _extract_meta(html_text: str, attr_pattern: str) -> str:
        """Extract ``content`` attribute from a ``<meta>`` tag matching
        *attr_pattern*."""
        pattern = re.compile(
            r'<meta[^>]*' + attr_pattern + r'[^>]*content=["\']([^"\']+)["\']',
            re.IGNORECASE,
        )
        match = pattern.search(html_text)
        return match.group(1).strip() if match else ""

    @staticmethod
    def _extract_title_from_html(html_text: str) -> str:
        """Extract title from ``og:title`` meta or ``<title>`` tag.

        Prefers ``og:title`` (usually cleaner, without site-name suffix).
        """
        match = re.search(
            r'<meta[^>]*property=["\']og:title["\'][^>]*'
            r'content=["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        if match:
            return _html.unescape(match.group(1).strip())

        match = re.search(
            r"<title[^>]*>(.*?)</title>",
            html_text,
            re.DOTALL | re.IGNORECASE,
        )
        if match:
            return _html.unescape(match.group(1).strip())
        return ""

    # ── readability-lxml workarounds ─────────────────────────────────

    @staticmethod
    def _handle_blockquote_ulli(html_text: str) -> str:
        """Remove ``<p>`` wrappers inside ``<li>`` elements.

        ``<li><p>text</p></li>`` causes readability-lxml to drop ``<ul>``
        sections inside ``<blockquote>`` after the first one.  Flattening
        to ``<li>text</li>`` fixes this without changing semantics.

        Inline elements (``<strong>``, ``<img>``, ``<a>``, etc.) inside
        the ``<p>`` are preserved — only the ``<p>`` / ``</p>`` tags
        are stripped.
        """

        def _unwrap_li(m: re.Match) -> str:
            inner = m.group(1)
            inner = re.sub(r"<p[^>]*>", "", inner)
            inner = re.sub(r"</p>", "", inner)
            li_open = re.match(r"<li(?:\s[^>]*)?>", m.group(0))
            li_tag = li_open.group(0) if li_open else "<li>"
            return f"{li_tag}{inner}</li>"

        # NOTE: <li(?:\s[^>]*)?> requires whitespace (or nothing) after
        # "li" — prevents matching <link>, <literal>, etc. which also
        # start with "li".
        return re.sub(
            r"<li(?:\s[^>]*)?>(.*?)</li>",
            _unwrap_li,
            html_text,
            flags=re.DOTALL,
        )

    # ── Markdown formatting ────────────────────────────────────────

    @staticmethod
    def _handle_emoji_full_line(markdown: str) -> str:
        """Merge standalone emoji/icon lines with the following paragraph.

        Some sites (e.g. ifanr morning briefings) use CSS ``float: left``
        on a single-emoji ``<p>`` to make it appear inline with the next
        ``<p>``. readability-lxml strips the CSS signal. After markdownify
        the emoji ends up isolated on its own line::

            📈

            标题文本

        We collapse the blank-line separator into a space, producing
        ``📈 标题文本``.
        """
        import re

        # Match a line of 1-6 non-text characters (emoji / dingbats /
        # symbols — anything that isn't a letter, digit, whitespace,
        # CJK, or markdown syntax), followed by one or more blank lines,
        # followed by non-blank content. Collapse the separator.
        return re.sub(
            r'^([ \t]*[^\w\s一-鿿#*>|\-`\d]{1,6})[ \t]*\n([ \t]*\n)+(?=\S)',
            r'\1 ',
            markdown,
            flags=re.MULTILINE,
        )

    @staticmethod
    def _handle_markdown_bold(markdown: str) -> str:
        """Normalize ``**`` bold markers: strip internal spaces, add
        external spaces where markers abut text."""
        parts = markdown.split("**")
        if len(parts) < 2:
            return markdown

        for i in range(1, len(parts), 2):
            parts[i] = parts[i].strip()

        result = [parts[0]]
        for i in range(1, len(parts)):
            prev, cur = parts[i - 1], parts[i]
            if i % 2 == 1:          # entering bold
                if prev and not prev[-1].isspace():
                    result.append(" ")
                result.append(f"**{cur}")
            else:                   # leaving bold
                result.append("**")
                need_space = cur and not cur[0].isspace()
                if need_space or (not cur and i + 1 < len(parts)):
                    result.append(" ")
                result.append(cur)

        return "".join(result)

    @staticmethod
    def _beautify_markdown_formatting(markdown: str) -> str:
        """Post-process trafilatura output: normalize bold formatting and
        remove praise-button noise (``- +1``) from thepaper.cn widgets."""
        markdown = re.sub(r"^- \+1\n+(?=# )", "", markdown, count=1)
        markdown = HtmlParser._handle_emoji_full_line(markdown)
        return HtmlParser._handle_markdown_bold(markdown)

    # ── Unified result builder ─────────────────────────────────────

    @staticmethod
    def _build_result(
        markdown: str,
        title: str = "",
        author: str = "",
        published_at: str = "",
        summary: str = "",
        category: str = "",
        tags: Optional[List[str]] = None,
        quality: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build a unified result dict from extracted content and metadata."""
        if tags:
            tags = [t.lstrip("#") for t in tags if t]
            tags = [t for t in tags if t]
        return {
            "markdown": markdown,
            "title": title,
            "author": author,
            "published_at": published_at,
            "summary": summary,
            "category": category,
            "tags": tags or [],
            "quality": quality or {"hard_fail": False, "kind": "", "flags": []},
        }
