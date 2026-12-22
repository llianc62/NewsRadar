# coding=utf-8
"""Shared remote image URL normalization/extraction/replacement helpers."""

from __future__ import annotations

import hashlib
import html
import re
from typing import Dict, List

from news.parser.quality import is_valid_media_url, strip_fenced_blocks

# Markdown image target: ![alt](url) / ![alt](url "title").
_MD_IMG_RE = re.compile(
    r'(!\[[^\]]*\]\(\s*)((?:https?:)?//[^\s)]+)(\s+"[^"]*")?(\s*\))'
)
# HTML <img ... src="url">; `(?<![-\w])` avoids matching `data-src=`.
_HTML_SRC_RE = re.compile(
    r'(<img\b[^>]*?(?<![-\w])src\s*=\s*)(["\'])([^"\']+)(\2)',
    re.IGNORECASE,
)


def normalize_image_url(raw: str) -> str:
    """Canonical image URL: strip, unescape entities, // -> https://, drop #fragment.

    Query string is kept verbatim; http/https are not merged.
    """
    url = (raw or "").strip()
    if not url:
        return ""
    url = html.unescape(url)
    if url.startswith("//"):
        url = "https:" + url
    return url.split("#", 1)[0]


def image_url_hash(canonical_url: str) -> str:
    """sha256 hex of a canonical image URL."""
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


def extract_remote_image_urls(content: str) -> List[str]:
    r"""Remote image URLs in image target positions, in order, duplicates kept.

    Fenced code blocks are skipped; HTML attributes use ``(?<![-\w])src=``.
    """
    text = strip_fenced_blocks(content or "")
    found = []
    for m in _MD_IMG_RE.finditer(text):
        if is_valid_media_url(m.group(2)):
            found.append((m.start(), m.group(2)))
    for m in _HTML_SRC_RE.finditer(text):
        if is_valid_media_url(m.group(3)):
            found.append((m.start(), m.group(3)))
    found.sort(key=lambda pair: pair[0])
    return [url for _, url in found]


def replace_remote_image_urls(
    content: str, replacements: Dict[str, str],
) -> str:
    """Replace raw remote image URLs in image target positions only.

    Only exact matches against ``replacements`` keys are replaced; Markdown
    titles, HTML quotes/attributes and fenced code blocks are preserved.
    """
    if not content or not replacements:
        return content

    def _md(m: re.Match) -> str:
        repl = replacements.get(m.group(2))
        if repl is None:
            return m.group(0)
        return m.group(1) + repl + (m.group(3) or "") + m.group(4)

    def _html(m: re.Match) -> str:
        repl = replacements.get(m.group(3))
        if repl is None:
            return m.group(0)
        return m.group(1) + m.group(2) + repl + m.group(4)

    out: List[str] = []
    in_fence = False
    for line in content.splitlines(keepends=True):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence:
            out.append(line)
            continue
        line = _MD_IMG_RE.sub(_md, line)
        line = _HTML_SRC_RE.sub(_html, line)
        out.append(line)
    return "".join(out)
