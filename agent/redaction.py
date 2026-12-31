"""Deterministic redaction for all persisted agent content.

No unredacted copy is stored: callers redact before any DB/blob/outbox write.
"""

from __future__ import annotations

import re
from typing import Any

_PLACEHOLDER_PREFIX = "[REDACTED:"

DEFAULT_PATTERNS: tuple[tuple[str, str], ...] = (
    (
        "SECRET",
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----"
        r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        r"|\b(?:sk-[A-Za-z0-9_-]{6,}|ghp_[A-Za-z0-9]{20,}"
        r"|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b"
        r"|(?i:\bbearer\s+[A-Za-z0-9._-]{8,}\b"
        r"|\b(?:api[_-]?key|access[_-]?token|secret|password)"
        r"\s*[=:]\s*[\"']?[A-Za-z0-9._-]{6,}[\"']?)",
    ),
    ("EMAIL", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    (
        "ID",
        r"(?<!\d)(?:[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
        r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]"
        r"|[1-9]\d{5}\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3})(?!\d)",
    ),
    ("BANK", r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)"),
    ("PHONE", r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    (
        "ADDRESS",
        r"(?:[\u4e00-\u9fa5]{2,6}(?:省|自治区|特别行政区)"
        r"|[\u4e00-\u9fa5]{2,6}市)"
        r"[\u4e00-\u9fa5]{2,8}(?:区|县|市|旗)"
        r"[\u4e00-\u9fa5A-Za-z0-9]{2,20}(?:路|街|大道|巷|弄)"
        r"\s*\d+\s*号(?:\s*\d+\s*室)?",
    ),
)


class Redactor:
    """Run a fixed, ordered rule set over text and nested values."""

    def __init__(self, enabled: bool = True,
                 extra_patterns: list[dict] | None = None):
        self.enabled = enabled
        compiled: list[tuple[re.Pattern, str]] = []
        for name, pattern in DEFAULT_PATTERNS:
            compiled.append((re.compile(pattern, re.S), name))
        for entry in extra_patterns or []:
            name = str(entry.get("name") or "SECRET").upper()
            regex = entry.get("regex", "")
            try:
                rx = re.compile(regex)
            except re.error as exc:
                raise ValueError(f"invalid redaction regex for {name}: {exc}") from exc
            compiled.append((rx, name))
        self._patterns = compiled

    def redact(self, text: str | None) -> tuple[str | None, int]:
        if text is None:
            return None, 0
        if not self.enabled:
            return text, 0
        total = 0
        # Replace with sentinels first so later patterns never re-match a
        # placeholder (or a number inside the rule name).
        placeholders: list[str] = []

        def _replace(match: re.Match) -> str:
            placeholders.append(f"{_PLACEHOLDER_PREFIX}{current_name}]")
            return f"\x00R{len(placeholders) - 1}\x00"

        out = text
        for rx, current_name in self._patterns:
            out, hits = rx.subn(_replace, out)
            total += hits
        for i, placeholder in enumerate(placeholders):
            out = out.replace(f"\x00R{i}\x00", placeholder)
        return out, total

    def redact_value(self, value: Any) -> tuple[Any, int]:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            out: dict = {}
            total = 0
            for key, item in value.items():
                redacted, hits = self.redact_value(item)
                out[key] = redacted
                total += hits
            return out, total
        if isinstance(value, list):
            out_list = []
            total = 0
            for item in value:
                redacted, hits = self.redact_value(item)
                out_list.append(redacted)
                total += hits
            return out_list, total
        if isinstance(value, tuple):
            out_tuple = []
            total = 0
            for item in value:
                redacted, hits = self.redact_value(item)
                out_tuple.append(redacted)
                total += hits
            return tuple(out_tuple), total
        return value, 0
