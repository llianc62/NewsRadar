# coding=utf-8
"""Phoenix (ifeng) 实时更新 event timeline pages.

The server HTML is a client-rendered React shell: ``<div id="root">`` is
empty, ``var allData`` carries only metadata, and all timeline entries come
from the public timeline API.  Parse yields ``parse_empty`` and the browser
lane gets the same shell, which crawl4ai flags as ``script_heavy_shell``.
Fetch the API payload and synthesize an ``<article>`` for the parser instead.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

_API_URL = (
    "https://external-gateway.ifengidc.com/timeline/front/api/timelines/"
    "{event_id}"
)
_TIMELINE_PATH_RE = re.compile(r"^/loc/timeline/event/([A-Za-z0-9]+)/?$")
_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_CST = timezone(timedelta(hours=8))
# First page only: event timelines can hold thousands of historical entries.
_PAGE_SIZE = 50
_TIMEOUT = 15
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def timeline_event_id(url: str) -> str:
    """Return the event id for an ifeng ``/loc/timeline/event/<id>`` URL."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if host != "ifeng.com" and not host.endswith(".ifeng.com"):
        return ""
    match = _TIMELINE_PATH_RE.match(parsed.path or "")
    return match.group(1) if match else ""


def _plain_text(value: Any) -> str:
    return " ".join(_TAG_RE.sub(" ", str(value or "")).split())


def _paragraphs(value: Any) -> str:
    parts = []
    for raw in _BR_RE.split(str(value or "")):
        text = _plain_text(raw)
        if text:
            parts.append(f"<p>{html_lib.escape(text, quote=False)}</p>")
    return "".join(parts)


def _time_text(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ts), tz=_CST).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _safe_url(value: Any) -> str:
    url = str(value or "").strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith(("http://", "https://")):
        return url
    return ""


def render_timeline_html(data: Dict[str, Any]) -> str:
    """Render timeline API JSON into a single ``<article>`` HTML document."""
    nodes = data.get("nodes") or []
    if not isinstance(nodes, list):
        return ""
    timeline = data.get("timeline") or {}
    title = _plain_text(
        (timeline.get("displayTitle") if isinstance(timeline, dict) else "")
        or (timeline.get("title") if isinstance(timeline, dict) else "")
    ) or "时间线"

    sections = []
    first_desc = ""
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_title = _plain_text(node.get("title"))
        desc = _plain_text(node.get("description"))
        time_text = _time_text(node.get("nodeTime"))
        images = [
            u for u in (_safe_url(
                img.get("url") if isinstance(img, dict) else img
            ) for img in (node.get("img") or [])) if u
        ]
        link = node.get("link") if isinstance(node.get("link"), dict) else {}
        link_url = _safe_url(link.get("url"))
        if not (node_title or desc or images or link_url):
            continue
        if not first_desc:
            first_desc = desc
        parts = ["<section>"]
        if node_title:
            parts.append(f"<h2>{html_lib.escape(node_title, quote=False)}</h2>")
        if time_text:
            parts.append(f"<p>{time_text}</p>")
        parts.append(_paragraphs(node.get("description")))
        for img_url in images:
            parts.append(
                f'<p><img src="{html_lib.escape(img_url, quote=True)}" alt=""></p>'
            )
        if link_url:
            label = _plain_text(link.get("title")) or "详情"
            parts.append(
                f'<p><a href="{html_lib.escape(link_url, quote=True)}">'
                f"{html_lib.escape(label, quote=False)}</a></p>"
            )
        parts.append("</section>")
        sections.append("".join(parts))

    if not sections:
        return ""
    head_title = html_lib.escape(title, quote=False)
    meta_desc = html_lib.escape(first_desc[:200], quote=True)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<title>{head_title}</title>"
        f'<meta name="description" content="{meta_desc}">'
        "</head><body><article>"
        f"<h1>{head_title}</h1>{''.join(sections)}"
        "</article></body></html>"
    )


def fetch_timeline_html(url: str, timeout: float = _TIMEOUT) -> str:
    """Fetch the timeline API for *url* and render it; empty string on failure."""
    event_id = timeline_event_id(url)
    if not event_id:
        return ""
    try:
        resp = requests.get(
            _API_URL.format(event_id=event_id),
            params={"page": 1, "size": _PAGE_SIZE, "highlights": 0},
            headers={**_HEADERS, "Referer": url},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.warning("Ifeng timeline API failed for event %s: %s", event_id, e)
        return ""
    if not isinstance(data, dict):
        return ""
    return render_timeline_html(data)
