# coding=utf-8
"""Rewrite legacy bare ``images/<file>`` targets to dated S3 paths."""

import re
from datetime import datetime, timedelta
from typing import Dict, Iterable, Mapping, Optional, Set, Tuple

_KEY_RE = re.compile(r"^news/(\d{4}-\d{2}-\d{2})/images/(.+)$")
_MD_IMAGE_TARGET_RE = re.compile(r"(!\[[^\]]*\]\()([^\s)]+)([^)]*\))")
_HTML_IMAGE_SRC_RE = re.compile(r'(<img\b[^>]*?\bsrc=)(["\'])([^"\']+)(\2)', re.IGNORECASE)

_LEGACY_PREFIX = "images/"


def build_image_object_dates(keys: Iterable[str]) -> Dict[str, Set[str]]:
    """Group S3 keys ``news/YYYY-MM-DD/images/<name>`` by file name."""
    dates_by_name: Dict[str, Set[str]] = {}
    for key in keys:
        m = _KEY_RE.match(key)
        if m:
            dates_by_name.setdefault(m.group(2), set()).add(m.group(1))
    return dates_by_name


def choose_legacy_image_date(
    dates: Set[str], created_at: datetime, updated_at: datetime
) -> Optional[str]:
    """Pick an existing object date: updated_at, created_at, -1d, +1d."""
    created_date = created_at.date()
    candidates = (
        updated_at.strftime("%Y-%m-%d"),
        created_date.strftime("%Y-%m-%d"),
        (created_date - timedelta(days=1)).strftime("%Y-%m-%d"),
        (created_date + timedelta(days=1)).strftime("%Y-%m-%d"),
    )
    for date_str in candidates:
        if date_str in dates:
            return date_str
    return None


def rewrite_legacy_image_paths(
    content: str,
    dates_by_name: Mapping[str, Set[str]],
    created_at: datetime,
    updated_at: datetime,
) -> Tuple[str, int, int]:
    """Rewrite bare ``images/<name>`` targets; return (new, rewritten, unresolved)."""
    rewritten = 0
    unresolved = 0

    def resolve(target: str) -> str:
        nonlocal rewritten, unresolved
        if not target.startswith(_LEGACY_PREFIX):
            return target
        filename = target[len(_LEGACY_PREFIX):]
        date_str = choose_legacy_image_date(
            dates_by_name.get(filename, set()), created_at, updated_at
        )
        if date_str is None:
            unresolved += 1
            return target
        rewritten += 1
        return f"news/{date_str}/images/{filename}"

    def md_replace(m: re.Match) -> str:
        return f"{m.group(1)}{resolve(m.group(2))}{m.group(3)}"

    def html_replace(m: re.Match) -> str:
        return f"{m.group(1)}{m.group(2)}{resolve(m.group(3))}{m.group(4)}"

    new_content = _MD_IMAGE_TARGET_RE.sub(md_replace, content)
    new_content = _HTML_IMAGE_SRC_RE.sub(html_replace, new_content)
    return new_content, rewritten, unresolved
