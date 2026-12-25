# coding=utf-8
"""Web service configuration — Jinja2 environment, SVG icons, template rendering.

Leaf module with no dependencies on other web.* modules.
"""

import html as html_lib
import re
from pathlib import Path
from urllib.parse import urlparse

import mistune
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

# SVG icon map (v8 editorial — stroke-width 1.5, 22x22 nav, 24x24 others)
ICONS = {
    # ── Navigation (22x22, stroke-width 1.5) ──
    "home": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 10l8-7 8 7"/><path d="M6 9v10h4v-5h4v5h4V9"/></svg>',
    "flame": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/></svg>',
    "chart-column": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="14" width="3" height="6" rx="0.5"/><rect x="8" y="10" width="3" height="10" rx="0.5"/><rect x="13" y="6" width="3" height="14" rx="0.5"/><rect x="18" y="12" width="3" height="8" rx="0.5"/><path d="M4.5 13l4.5-5 4.5 3 5-8" opacity="0.35"/></svg>',
    "trending-up": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M3 18l5-6 4 4 9-10"/><path d="M16 6h5v5"/></svg>',
    "file-text": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3h10l5 5v13a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/><path d="M16 3v5h5"/><path d="M8 12h5"/><path d="M8 16h8"/></svg>',
    "compass": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/><line x1="12" y1="2" x2="12" y2="8"/><line x1="12" y1="16" x2="12" y2="22"/><line x1="2" y1="12" x2="8" y2="12"/><line x1="16" y1="12" x2="22" y2="12"/></svg>',
    "sliders": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="5" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="12" cy="19" r="1.5"/><line x1="4" y1="5" x2="10.5" y2="5"/><line x1="13.5" y1="5" x2="20" y2="5"/><line x1="4" y1="12" x2="10.5" y2="12"/><line x1="13.5" y1="12" x2="20" y2="12"/><line x1="4" y1="19" x2="10.5" y2="19"/><line x1="13.5" y1="19" x2="20" y2="19"/></svg>',
    "sparkles": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3z"/><path d="M19 14l.7 2 2 .7-2 .7-.7 2-.7-2-2-.7 2-.7.7-2z"/></svg>',
    "users": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="7" r="4"/><path d="M3 21v-2a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v2"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/><path d="M21 21v-2a4 4 0 0 0-3-3.85"/></svg>',
    "book": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M4 19.5V4.5A2.5 2.5 0 0 1 6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5z"/><path d="M12 6v11"/><path d="M8 8h8"/></svg>',
    "cpu": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 1v3"/><path d="M15 1v3"/><path d="M9 20v3"/><path d="M15 20v3"/><path d="M1 9h3"/><path d="M20 9h3"/><path d="M1 15h3"/><path d="M20 15h3"/></svg>',
    "radio": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="2"/><path d="M16.24 7.76a6 6 0 0 1 0 8.49m-8.48-.01a6 6 0 0 1 0-8.49m11.31-2.82a10 10 0 0 1 0 14.14m-14.14 0a10 10 0 0 1 0-14.14"/></svg>',

    # ── Content / utility ──
    "fire": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M12 21c3.5-3.5 5-7 5-10a5 5 0 1 0-10 0c0 3 1.5 6.5 5 10z"/></svg>',
    "trending-up-lg": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3 18l5-6 4 4 9-10"/><path d="M16 6h5v5"/></svg>',
    "clock": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/></svg>',
    "list": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6h16"/><path d="M4 12h16"/><path d="M4 18h10"/></svg>',
    "x": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6L6 18"/><path d="M6 6l12 12"/></svg>',

    # ── Notification ──
    "bell": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>',
    "refresh": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/></svg>',
    "check-circle": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M20 6L9 17l-5-5"/></svg>',
    "x-circle": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M18 6L6 18M6 6l12 12"/></svg>',
    "arrow-up": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 16a1 1 0 0 0 1-1v-2a1 1 0 0 1 1-1h3.293a.707.707 0 0 0 .5-1.207l-6.939-6.939a1.207 1.207 0 0 0-1.708 0l-6.94 6.94a.707.707 0 0 0 .5 1.206H8a1 1 0 0 1 1 1v2a1 1 0 0 0 1 1z"/><path d="M9 20h6"/></svg>',
    "trash": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 11v6"/><path d="M14 11v6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M3 6h18"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>',
    "alert-triangle": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
    "gauge": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/></svg>',
}

# Markdown-to-HTML converter (GitHub Flavoured Markdown)
_md_renderer = mistune.create_markdown(
    escape=False,  # allow raw HTML in source (some articles need it)
    plugins=["strikethrough", "footnotes", "table", "task_lists"],
)


_IMG_TAG_RE = re.compile(r"<img\b[^>]*>")
_STANDALONE_IMG_P_RE = re.compile(r"<p>\s*(<img\b[^>]*>)\s*</p>")
_IMG_ALT_RE = re.compile(r'\balt="([^"]*)"')
_GENERIC_CAPTION_ALTS = frozenset({
    "image", "img", "图片", "图像", "image.png", "photo", "figure",
    "error-img", "在这里插入图片描述", "飞书文档 - 图片",
})

_VIDEO_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".ogg": "video/ogg",
    ".ogv": "video/ogg",
}
_VIDEO_BLOCK_RE = re.compile(
    r'<p>\s*<a href="([^"]+)"[^>]*>\s*视频\s*</a>\s*'
    r'(?:'
    r'</p>(?:\s*<figure class="article-figure">\s*(<img\b[^>]*>)'
    r'(?:<figcaption>.*?</figcaption>)?\s*</figure>)?'
    r'|(?:<br\s*/?>\s*)?(<img\b[^>]*>)?\s*</p>'
    r')',
    re.DOTALL,
)


def _video_mime(href: str) -> str:
    """Return MIME type when href points at a natively playable video."""
    parsed = urlparse(html_lib.unescape(href))
    if parsed.scheme not in ("http", "https"):
        return ""
    return _VIDEO_MIME_TYPES.get(Path(parsed.path).suffix.lower(), "")


def _tag_attr(tag: str, name: str) -> str:
    match = re.search(rf'\b{name}="([^"]*)"', tag)
    return match.group(1) if match else ""


def _add_lazy_loading(html: str) -> str:
    """Add loading="lazy" to every <img> tag that lacks it."""
    def _lazy(tag: str) -> str:
        if re.search(r"\sloading=", tag):
            return tag
        if tag.endswith("/>"):
            return tag[:-2].rstrip() + ' loading="lazy" />'
        return tag[:-1].rstrip() + ' loading="lazy">'
    return _IMG_TAG_RE.sub(lambda m: _lazy(m.group(0)), html)
def _add_no_referrer(html: str) -> str:
    """Add referrerpolicy="no-referrer" to external <img> tags that lack it."""
    def _no_ref(tag: str) -> str:
        if re.search(r"referrerpolicy=", tag, re.IGNORECASE):
            return tag
        src = re.search(r'\bsrc=("([^"]*)"|\'([^\']*)\')', tag)
        if not src:
            return tag
        value = src.group(2) if src.group(2) is not None else src.group(3)
        if not (value.startswith("http://") or value.startswith("https://")
                or value.startswith("//")):
            return tag
        if tag.endswith("/>"):
            return tag[:-2].rstrip() + ' referrerpolicy="no-referrer" />'
        return tag[:-1].rstrip() + ' referrerpolicy="no-referrer">'
    return _IMG_TAG_RE.sub(lambda m: _no_ref(m.group(0)), html)


def _figure_standalone_images(html: str) -> str:
    """Turn <p><img ...></p> into <figure> + <figcaption> (alt is already HTML-escaped)."""
    def _figure(m: re.Match) -> str:
        tag = m.group(1)
        alt = _IMG_ALT_RE.search(tag)
        alt_text = alt.group(1).strip() if alt else ""
        caption = ""
        if alt_text and alt_text.lower() not in _GENERIC_CAPTION_ALTS:
            caption = f"<figcaption>{alt_text}</figcaption>"
        return f'<figure class="article-figure">{tag}{caption}</figure>'
    return _STANDALONE_IMG_P_RE.sub(_figure, html)


def _video_cards(html: str) -> str:
    """Turn standalone native-video links (+ adjacent thumbnail) into players."""
    def _replace(m: re.Match) -> str:
        href = m.group(1)
        mime = _video_mime(href)
        if not mime:
            return m.group(0)
        img_tag = m.group(2) or m.group(3) or ""
        poster = _tag_attr(img_tag, "src") if img_tag else ""
        alt = _tag_attr(img_tag, "alt") if img_tag else ""
        poster_attr = f' poster="{poster}"' if poster else ""
        label = alt or "视频"
        return (
            '<figure class="article-video">'
            '<div class="article-video-frame">'
            f'<video controls preload="none" playsinline{poster_attr} '
            f'aria-label="{label}">'
            f'<source src="{href}" type="{mime}">'
            '</video>'
            '</div>'
            f'<figcaption><a class="article-video-source" href="{href}" '
            'target="_blank" rel="noopener">在新窗口打开视频</a></figcaption>'
            '</figure>'
        )
    return _VIDEO_BLOCK_RE.sub(_replace, html)


def _markdown_filter(text: str) -> Markup:
    """Jinja2 filter: convert Markdown text to safe HTML."""
    if not text:
        return Markup("")
    html = _add_lazy_loading(_md_renderer(text))
    html = _add_no_referrer(html)
    html = _figure_standalone_images(html)
    return Markup(_video_cards(html))


# Jinja2 Environment
env = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR),
    autoescape=select_autoescape(["html"]),
)

env.filters["markdown"] = _markdown_filter
env.globals["icon_svg"] = lambda name: ICONS.get(name, "")
env.globals["len"] = len


def render_template(name: str, **context) -> str:
    """Render a Jinja2 template."""
    template = env.get_template(name)
    return template.render(**context)
