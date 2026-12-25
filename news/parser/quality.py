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

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_EMPH_RE = re.compile(r"[*_`~]")
_BARE_URL_RE = re.compile(r"https?://\S+")
_SENT_PUNCT_RE = re.compile(r"[。！？!?；;]")
_COMMA_RE = re.compile(r"[，,]")

_GATE_RE = re.compile(
    r"(打开APP阅读|打开APP查看|APP内阅读|下载APP查看|打开APP|点击查看全文|查看全文|"
    r"展开全文|解锁全文|继续阅读|会员专享|VIP专享|付费阅读|订阅后阅读|"
    r"登录后查看|登录查看|登录后阅读|立即登录|免费注册|登录\s*/\s*注册)",
    re.I,
)

_CHROME_RE = re.compile(
    r"(ICP备[0-9A-Za-z\-]*|ICP证|公网安备|违法和不良信息(?:举报)?(?:受理和处置管理办法)?|"
    r"举报电话[:：]?\s*[0-9\-（）()、周一到周五:：0-9\- ]*|举报邮箱[:：]?\s*[^\s，；;,]*|"
    r"清朗[·・]?[^，。；;]*公告|网络辟谣专区|提交举报|"
    r"用户协议|隐私政策|隐私条款|服务条款|付费内容订阅协议|商品购买协议|版权声明|版权所有|免责声明|未经允许|不得转载|"
    r"关于我们|联系我们|广告投放|版权与商务合作|联系方式|意见反馈|商务合作|"
    r"打开APP阅读|打开APP查看|APP内阅读|下载APP查看|点击查看全文|查看全文|展开全文|解锁全文|继续阅读|会员专享|VIP专享|付费阅读|订阅后阅读|登录后查看|登录查看|登录后阅读|立即登录|免费注册|登录\s*[/／]?\s*注册|登录|注册|APP下载|下载[^\s，。]{0,8}APP|下载客户端|扫码|扫一扫|二维码|关注我们|点击关注|"
    r"微信公众号|官方微博|微博@[^\s]*|公众号|客服|"
    r"责任编辑[:：]?\s*\S*|责编[:：]?\s*\S*|原创|"
    r"Copyright|All Rights Reserved|Privacy Policy|Terms of Service|"
    r"展开更多|阅读原文|分享到|上一篇|下一篇|相关阅读|推荐阅读|热点推荐|"
    r"首页|资讯|快讯|行情|日历|APP|VIP会员|大师课|见闻历|法律信息|网站举报|点击这里)",
    re.I,
)

_ERROR_PAGE_RE = re.compile(
    r"(404\s*(警告|错误|Not Found|页面|找不到)|404警告|404错误|Page\s+Not\s+Found|"
    r"页面不存在|内容不存在|文章不存在|页面已删除|该页面不存在|您访问的页面|"
    r"很抱歉[^。]{0,12}(找不到|不存在)|Access Denied|未知领域|Forbidden\s*</|\b403 Forbidden\b)",
    re.I,
)

_STRONG_RE = re.compile(
    r"(未经允许|不得转载|版权所有|免责声明|ICP备|公网安备|举报电话|举报邮箱|"
    r"违法和不良信息|APP下载|下载[^\s，。]{0,8}APP|下载客户端|"
    r"登录\s*[/／]?\s*注册|扫码|扫一扫|打开APP阅读|打开APP查看|"
    r"用户协议|隐私政策|Copyright|All Rights Reserved)",
    re.I,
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


def _shell_clean_nonlink(s: str) -> str:
    s = _MD_IMAGE_RE.sub(" ", s or "")
    s = _MD_LINK_RE.sub(" ", s)
    s = _HTML_IMG_RE.sub(" ", s)
    s = _HTML_VIDEO_RE.sub(" ", s)
    s = _HTML_TAG_RE.sub(" ", s)
    s = _BARE_URL_RE.sub(" ", s)
    s = _LINE_PREFIX_RE.sub("", s)
    s = _MD_EMPH_RE.sub("", s)
    return s


def _shell_metrics(s: str) -> Dict[str, Any]:
    s = s or ""
    vis = visible_text_len(s)
    links = list(_MD_LINK_RE.finditer(s))
    nav_links = [m for m in links if (m.group(1) or "").strip() != "视频"]
    link_chars = sum(
        len(re.sub(r"\s+", "", _MD_EMPH_RE.sub("", m.group(1) or "")))
        for m in nav_links
    )
    link_ratio = link_chars / vis if vis else 0

    no_links = _shell_clean_nonlink(s)
    no_links_visible = len(re.sub(r"\s+", "", no_links))
    chrome_matches = _CHROME_RE.findall(no_links)
    chrome_text = _CHROME_RE.sub(" ", no_links)
    free_text = re.sub(r"\s+", "", chrome_text)
    free_len = len(free_text)

    prose_lines = 0
    for raw in no_links.splitlines():
        free = _CHROME_RE.sub(" ", raw)
        free = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", " ", free)
        free = re.sub(r"0\d{2,3}[- ]?\d{7,8}|021-\d+", " ", free)
        core = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", free)
        if len(core) < 6:
            continue
        if _SENT_PUNCT_RE.search(raw):
            prose_lines += 1
            continue
        if len(core) >= 12 and _COMMA_RE.search(raw):
            prose_lines += 1

    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    link_only_lines = 0
    for ln in lines:
        x = _MD_IMAGE_RE.sub(" ", ln)
        if _MD_LINK_RE.search(x):
            rem = _MD_LINK_RE.sub(" ", x)
            rem = re.sub(r"[\s\*#>\-•·|]+", "", rem)
            if len(rem) <= 2:
                link_only_lines += 1
    link_only_ratio = link_only_lines / len(lines) if lines else 0
    chrome_ratio = 1 - free_len / no_links_visible if no_links_visible else 0

    has_video = "[视频]" in s or bool(_HTML_VIDEO_RE.search(s))
    has_image = bool(_MD_IMAGE_RE.search(s) or _HTML_IMG_RE.search(s))
    gate = bool(_GATE_RE.search(s))

    return dict(
        vis=vis,
        link_ratio=round(link_ratio, 2),
        link_only_ratio=round(link_only_ratio, 2),
        free_len=free_len,
        chrome_ratio=round(chrome_ratio, 2),
        chrome_terms=len(set(x.lower() for x in chrome_matches)),
        prose_lines=prose_lines,
        error=bool(_ERROR_PAGE_RE.search(s)),
        gate=gate,
        has_video=has_video,
        has_image=has_image,
    )


def detect_site_shell(markdown: str) -> Tuple[bool, str]:
    """返回 (是否非正文壳, flag)。flag ∈ {"", "site_shell", "gate_shell", "error_page"}。"""
    a = _shell_metrics(markdown)
    content = markdown or ""

    if a["error"]:
        m = _ERROR_PAGE_RE.search(content)
        if m and m.start() < 120 and a["vis"] < 500:
            return True, "error_page"

    if a["gate"] and a["prose_lines"] == 0 and a["vis"] < 250:
        return True, "gate_shell"

    if a["vis"] <= 0:
        return False, ""
    if a["prose_lines"] > 0:
        return False, ""
    if a["has_video"]:
        return False, ""
    if a["has_image"] and a["chrome_ratio"] < 0.4 and not a["gate"]:
        return False, ""
    if a["free_len"] >= 120:
        return False, ""

    if (a["link_ratio"] >= 0.5
            or a["link_only_ratio"] >= 0.4
            or a["chrome_ratio"] >= 0.5):
        return True, "site_shell"

    if _STRONG_RE.search(content) and a["vis"] < 120:
        return True, "site_shell"

    if a["chrome_terms"] >= 3 and a["chrome_ratio"] >= 0.3 and a["free_len"] < 60:
        return True, "site_shell"

    return False, ""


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

    drop, drop_flag = detect_site_shell(markdown)
    if drop:
        flags.append(drop_flag)

    return {
        "hard_fail": hard_fail,
        "kind": "parse_low_quality" if hard_fail else "",
        "flags": flags,
        "drop": drop,
    }
