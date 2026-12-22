# coding=utf-8
"""正文解析质量评估 — 纯函数，无 IO。

保守质量门：短文本/无图只作诊断 flags；硬失败仅
``media_only_invalid`` / ``template_noise`` / ``footer_only_noise`` 三类。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

# ── 常量（阈值/词表可调）──────────────────────────────────────────

MEDIA_ONLY_INVALID_TEXT = 30
FOOTER_ONLY_TEXT = 100
FOOTER_LINE_RATIO = 0.6
TOO_SHORT_TEXT = 50
TEMPLATE_CSS_MIN = 3
TEMPLATE_BARE_TAG_MIN = 2

TEMPLATE_JS_SNIPPETS = ("var _hmt", "document.createElement")

# 强词：命中即整行命中，不做残余检查
STRONG_BOILERPLATE_WORDS = ("免责声明", "版权所有", "未经允许", "不得转载", "展开更多")
# 模式强词：不写死站点名，如"不代表虎嗅立场"/"不代表本平台立场"
STRONG_BOILERPLATE_PATTERNS = (r"不代表.*立场",)
# 弱词：同行 ≥2 个独立弱词且整行归约后剩余可见字符 <5 才判命中
WEAK_BOILERPLATE_WORDS = ("来源：", "扫码", "客服", "关注我们", "点击关注", "责任编辑")

# 纯 host（不含路径）；youtube 另要求 path 以 /embed 开头
VIDEO_EMBED_HOSTS = frozenset({
    "v.qq.com", "youku.com", "bilibili.com", "ixigua.com", "youtube.com",
})

_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]*)\)")
_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)]*)\)")
_HTML_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_HTML_VIDEO_RE = re.compile(r"<(?:video|source|iframe)\b[^>]*>", re.IGNORECASE)
# `(?<![-\w])` avoids matching `data-src=`
_SRC_ATTR_RE = re.compile(
    r"""(?<![-\w])src\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
    re.IGNORECASE,
)
_CSS_RULE_RE = re.compile(r"\{[^{}]*:[^;{}]*;")
_BARE_TAG_RE = re.compile(r"<script\b|<style\b", re.IGNORECASE)
_LINE_PREFIX_RE = re.compile(r"^\s{0,3}(?:#{1,6}|>|[-*+]|\d+\.)\s*", re.MULTILINE)
_LOCALIZED_PATH_RES = (
    re.compile(r"^news/\d{4}-\d{2}-\d{2}/images/\S+"),
    re.compile(r"^images/\S+"),
    re.compile(r"^/media/\S+"),
)


# ── 基础助手 ─────────────────────────────────────────────────────


def strip_fenced_blocks(markdown: str) -> str:
    """整段移除 ``` 围栏（含围栏行与围栏内内容）。"""
    out: List[str] = []
    in_fence = False
    for line in (markdown or "").splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def is_valid_media_url(url: str, media_mode: str = "parser_output") -> bool:
    """合法媒体 URL：仅 http(s):// 与协议相对 //；stored_content 模式额外
    接受已本地化路径（仅供 parser-audit 扫存量正文）。"""
    u = (url or "").strip()
    if not u or re.search(r"\s", u):
        return False
    if re.match(r"^https?://\S+$", u) or re.match(r"^//\S+$", u):
        return True
    if media_mode == "stored_content":
        return any(p.match(u) for p in _LOCALIZED_PATH_RES)
    return False


def is_video_embed_url(url: str) -> bool:
    """iframe src 是否为已知视频嵌入（纯 host 白名单，youtube 需 /embed 路径）。"""
    u = (url or "").strip()
    if not (u.startswith("http://") or u.startswith("https://") or u.startswith("//")):
        return False
    parsed = urlparse("https:" + u if u.startswith("//") else u)
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    for h in VIDEO_EMBED_HOSTS:
        if host == h or host.endswith("." + h):
            if h == "youtube.com":
                return parsed.path.startswith("/embed")
            return True
    return False


def _src_attr(tag: str) -> Optional[str]:
    m = _SRC_ATTR_RE.search(tag)
    if not m:
        return None
    for g in m.groups():
        if g is not None:
            return g.strip()
    return ""


def _first_token(target: str) -> str:
    t = (target or "").strip()
    return t.split()[0] if t else ""


def _iter_media_refs(markdown: str) -> Iterable[Tuple[str, str]]:
    """遍历 markdown 中的媒体引用：(url, "image" | "video")。"""
    clean = strip_fenced_blocks(markdown or "")
    for m in _MD_IMAGE_RE.finditer(clean):
        yield _first_token(m.group(2)), "image"
    for m in _HTML_IMG_RE.finditer(clean):
        src = _src_attr(m.group(0))
        if src is not None:
            yield src, "image"
    for m in _MD_LINK_RE.finditer(clean):
        if m.group(1).strip() == "视频":
            yield _first_token(m.group(2)), "video"


def count_valid_media(markdown: str, media_mode: str = "parser_output") -> int:
    """markdown 层合法媒体计数：合法图片 + ``[视频](合法URL)`` 链接。"""
    count = 0
    for url, kind in _iter_media_refs(markdown):
        if kind == "video":
            if is_valid_media_url(url):
                count += 1
        elif is_valid_media_url(url, media_mode):
            count += 1
    return count


def fragment_has_valid_media(html: str) -> bool:
    """HTML 片段层是否含合法媒体（img / video / source / 白名单 iframe）。"""
    html = html or ""
    for m in _HTML_IMG_RE.finditer(html):
        src = _src_attr(m.group(0))
        if src is not None and is_valid_media_url(src):
            return True
    for m in _HTML_VIDEO_RE.finditer(html):
        tag = m.group(0)
        src = _src_attr(tag)
        if src is None or not is_valid_media_url(src):
            continue
        if tag[:7].lower().startswith("<iframe"):
            if is_video_embed_url(src):
                return True
        else:
            return True
    return False


def visible_text_len(markdown: str) -> int:
    """剥离 markdown 标记/图片/链接/围栏/空白后的可见字符数。"""
    text = strip_fenced_blocks(markdown or "")
    text = _MD_IMAGE_RE.sub("", text)
    text = _HTML_IMG_RE.sub("", text)
    text = _MD_LINK_RE.sub(lambda m: m.group(1), text)
    text = _LINE_PREFIX_RE.sub("", text)
    text = re.sub(r"[*_`]", "", text)
    text = re.sub(r"\s+", "", text)
    return len(text)


# ── 质量判据 ─────────────────────────────────────────────────────


def _has_template_noise(clean_markdown: str) -> bool:
    if len(_CSS_RULE_RE.findall(clean_markdown)) >= TEMPLATE_CSS_MIN:
        return True
    if any(s in clean_markdown for s in TEMPLATE_JS_SNIPPETS):
        return True
    return len(_BARE_TAG_RE.findall(clean_markdown)) >= TEMPLATE_BARE_TAG_MIN


def _is_boilerplate_line(line: str) -> bool:
    if any(w in line for w in STRONG_BOILERPLATE_WORDS):
        return True
    if any(re.search(p, line) for p in STRONG_BOILERPLATE_PATTERNS):
        return True
    hits = [w for w in WEAK_BOILERPLATE_WORDS if w in line]
    if len(hits) < 2:
        return False
    remainder = line
    for w in hits:
        remainder = remainder.replace(w, "")
    remainder = re.sub(r"[\s\W_]+", "", remainder)
    return len(remainder) < 5


def assess_parse_quality(
    markdown: str, media_mode: str = "parser_output",
) -> Dict[str, Any]:
    """评估 markdown 解析质量，返回 ``{"hard_fail", "kind", "flags"}``。"""
    markdown = markdown or ""
    clean = strip_fenced_blocks(markdown)
    refs = list(_iter_media_refs(clean))
    image_ref_count = sum(1 for _, kind in refs if kind == "image")
    valid_media = count_valid_media(markdown, media_mode)
    text_len = visible_text_len(markdown)

    flags: List[str] = []

    media_only_invalid = (
        len(refs) > 0 and valid_media == 0 and text_len < MEDIA_ONLY_INVALID_TEXT
    )
    if media_only_invalid:
        flags.append("media_only_invalid")

    template_noise = _has_template_noise(clean)
    if template_noise:
        flags.append("template_noise")

    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    boiler_ratio = (
        sum(1 for ln in lines if _is_boilerplate_line(ln)) / len(lines)
        if lines else 0.0
    )
    boiler_hit = boiler_ratio >= FOOTER_LINE_RATIO
    footer_only_noise = (
        boiler_hit and text_len < FOOTER_ONLY_TEXT and valid_media == 0
    )
    if footer_only_noise:
        flags.append("footer_only_noise")

    hard_fail = media_only_invalid or template_noise or footer_only_noise

    # 诊断 flags（不硬失败）
    if text_len < TOO_SHORT_TEXT and valid_media == 0:
        flags.append("too_short")
    if image_ref_count == 0:
        flags.append("no_image")
    if boiler_hit and not footer_only_noise:
        flags.append("suspect_noise")

    return {
        "hard_fail": hard_fail,
        "kind": "parse_low_quality" if hard_fail else "",
        "flags": flags,
    }
