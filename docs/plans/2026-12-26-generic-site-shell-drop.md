# Generic Site-Shell Drop Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 抓不到真实正文的页面（200 站点壳、被拒 401/403/451、不存在 404/410）在抓取管线里直接丢弃不入库；存量同类噪音连派生行一起清掉。

**Architecture:** `quality.py` 增加纯 markdown 通用壳判据（`site_shell`/`gate_shell`/`error_page`，`drop` 布尔）；`downloader.py` 细分 HTTP 状态并让确定性不可抓状态不重试；`crawler.py` 对 `DROP_KINDS` 走 `_handle_main_drop`（不 persist、不记 failed_tasks、不蒸馏），HTTP 壳/被拒先升级 browser 一次；`storage/postgres.py` 增一个最小删除 helper 供重试任务清理空正文行。

**Tech Stack:** Python 3.12、readability-lxml、crawl4ai 0.9.5、pytest（`uv run pytest`）、PostgreSQL（psycopg2）。

**Spec:** `docs/specs/2026-12-26-generic-site-shell-drop.md`

## Global Constraints

- 只改这些文件：`news/parser/quality.py`、`news/downloader.py`、`news/crawler.py`、`storage/postgres.py`、`tests/test_parser_quality.py`、`tests/test_downloader_errors.py`、`tests/test_crawler_crawl4ai.py`、`tests/test_crawler_escalation.py`、`tests/test_postgres_write.py`、`tests/test_cloud_sync.py`。不改 `news/parser/parser.py`、`news/parser/sites/*`、`web/*`、DB schema、CI `with_content=False` 分支、`_build_result` 默认 quality 字典。
- 爬虫代码里不得出现站点名或 URL 路径白名单（`news/parser/quality.py` 的词表是通用 chrome 词，不含站点名）。
- 判据只对 markdown 文本计算，不依赖 `media_mode`；`assess_parse_quality` 返回新增键 `"drop": bool`，`hard_fail`/`kind` 语义不变。
- drop 的 error_kind 只有三种：`site_shell`、`http_blocked`、`http_not_found`；`gate_shell`/`error_page` 在 crawler 侧也归一成 `site_shell`，子类留在 `flags` 与错误文本。
- `hard_fail` 现有三类、`parse_empty`、`parse_low_quality`、`waf_challenge`、`rate_limited`、`http_4xx`、`http_5xx`、网络类错误维持现有「重试 + 落元数据行」契约。
- HTTP 404/410/401/403/451 只尝试 1 次；429/其余 4xx/5xx/网络错误维持 3 次重试。
- browser 通道：先判 WAF 挑战 HTML（是 → `waf_challenge`，现状重试），再判 `status_code` / `redirected_status_code`，判断必须插在 `return DownloadResponse(ok=True, html=html)` 之前。
- `delete_news` 不级联派生表；派生删除顺序固定：`news_distilled` → `news_embeddings` → `failed_tasks` (`context->>'url'`) → `image_origins` (`referer`) → `news_articles`。
- 文档随分支入库：开工第一步把绝对路径 `/Users/llianc62/ws/NewsRadar/docs/specs/2026-12-26-generic-site-shell-drop.md` 与 `/Users/llianc62/ws/NewsRadar/docs/plans/2026-12-26-generic-site-shell-drop.md` 复制到本分支 `docs/specs/`、`docs/plans/` 并 commit（主 checkout 的未跟踪文件 worker 看不到）。
- 基线：本分支须基于本地 master `3fdbbff`（含 markdownify `3089721`）。
- 全量测试：`uv run pytest -q` 全绿，无 skip 新增。

## Review Focus

1. 混合命中（同一页面既 drop 又现有 `hard_fail`）：`assess_parse_quality` 必须同时报 `hard_fail=True` 与 `drop=True`，`_parse_with_quality` 先判 drop 返回 `("site_shell", ...)` — 由 Task 1 `test_drop_and_hard_fail_both_reported` 与 Task 4 `test_parse_with_quality_drop_precedes_hard_fail` 钉住。
2. 无标点短行的长文章（人民网 563038 型）：`prose_lines == 0` 但 `free_len >= 120`，必须不 drop — 由 Task 1 `test_shell_exemptions_not_drop` 第三例钉住。
3. browser 通道非 2xx 且 html 非空（crawl4ai 不置 `success=False`）：403 页 html 非空必须在 `ok=True` return 前返回 `http_blocked` — 由 Task 2 `test_browser_lane_403_returns_http_blocked_without_retry` 钉住。
4. 403 + WAF 挑战页同时出现：WAF 优先 → `waf_challenge` 升级/重试，不得判 `http_blocked` drop — 由 Task 2 `test_browser_lane_waf_challenge_with_403_stays_waf_challenge` 钉住。
5. 重试任务遇 drop：必须 `mark_failure_completed` 并删空正文行及派生；refetch 任务遇 drop 不删文章 — 由 Task 4 `test_retry_batch_drop_marks_completed_and_deletes_empty_row` 与 `test_retry_batch_refetch_drop_keeps_article` 钉住。

---

### Task 1: quality.py 通用壳判据

**Files:**
- Modify: `news/parser/quality.py`（常量区 `:19-58`；`assess_parse_quality` `:201-247`）
- Test: `tests/test_parser_quality.py`（末尾追加；顶部 import 增加 `detect_site_shell`）

**Interfaces:**
- Consumes: `visible_text_len(markdown: str) -> int`（现有）、`_MD_IMAGE_RE`/`_MD_LINK_RE`/`_HTML_IMG_RE`/`_HTML_VIDEO_RE`/`_LINE_PREFIX_RE`（现有，直接复用，不重复定义）。
- Produces: `detect_site_shell(markdown: str) -> Tuple[bool, str]`：返回 `(True, "site_shell" | "gate_shell" | "error_page")` 或 `(False, "")`；`assess_parse_quality(...)` 返回字典新增 `"drop": bool`，命中时 `flags` 追加对应 flag。

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_parser_quality.py` 末尾，import 行加 `detect_site_shell`）

```python
_SHELL_NAV = (
    "首页\n资讯\n快讯\n行情\n日历\nVIP会员\n大师课\n见闻历\n关于我们\n"
    "广告投放\n联系方式\n意见反馈\nICP备13019121号\n"
    "违法和不良信息举报电话: 021-60675200\n用户协议\n隐私政策\n版权声明\n"
    "版权所有\n© 2024 上海阿牛信息科技有限公司"
)


def test_site_shell_chrome_dom_drop():
    q = assess_parse_quality(_SHELL_NAV)
    assert q["drop"] is True and q["hard_fail"] is False
    assert "site_shell" in q["flags"]
    assert detect_site_shell(_SHELL_NAV) == (True, "site_shell")


def test_gate_shell_drop():
    md = "打开APP阅读全文\n扫码下载华尔街见闻APP\n[打开APP阅读](https://x)"
    q = assess_parse_quality(md)
    assert q["drop"] is True and "gate_shell" in q["flags"]
    assert detect_site_shell(md) == (True, "gate_shell")


def test_error_page_drop():
    md = "# 404\nPage Not Found\n您访问的页面不存在\n返回首页"
    q = assess_parse_quality(md)
    assert q["drop"] is True and "error_page" in q["flags"]
    assert detect_site_shell(md) == (True, "error_page")


def test_drop_flag_absent_on_normal_article():
    md = ("[首页](https://x) [资讯](https://x/2) [快讯](https://x/3)\n\n"
          "公司今天发布公告称，拟以现金方式收购另一家公司股权。")
    q = assess_parse_quality(md)
    assert q["drop"] is False and q["hard_fail"] is False
    assert "site_shell" not in q["flags"] and "gate_shell" not in q["flags"]
    assert "error_page" not in q["flags"]


def test_shell_exemptions_not_drop():
    for md in (
        "![](https://img.x/chart.png)\n\n今日市场涨跌一览",
        "[视频](https://cdn.x/v.mp4)\n\n扫码下载APP\n登录注册",
        "\n".join(["今日要闻第一条"] * 30),
    ):
        assert assess_parse_quality(md)["drop"] is False


def test_drop_and_hard_fail_both_reported():
    md = "![](data:image/png;base64,AAAA)\n\n扫码 下载APP 登录 注册"
    q = assess_parse_quality(md)
    assert q["drop"] is True and q["hard_fail"] is True
    assert "media_only_invalid" in q["flags"] and "site_shell" in q["flags"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_parser_quality.py -q -k "shell or error_page or hard_fail_both"`
Expected: FAIL（`ImportError: cannot import name 'detect_site_shell'`）

- [ ] **Step 3: 实现常量与判据**

在 `news/parser/quality.py` 常量区追加（正则原文照抄，不改写、不删词）：

```python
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
```

修改 `assess_parse_quality`：计算完现有 `hard_fail` 与诊断 flags 之后、`return` 之前加：

```python
    drop, drop_flag = detect_site_shell(markdown)
    if drop:
        flags.append(drop_flag)
```

`return` 字典加 `"drop": drop`（`hard_fail`、`kind` 计算不变；`kind` 仍只由 `hard_fail` 决定）。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_parser_quality.py tests/parser_sites/test_framework.py -q`
Expected: PASS（`test_build_result` 的 `quality == {"hard_fail": False, "kind": "", "flags": []}` 不变，因为 `_build_result` 默认字典未改）

- [ ] **Step 5: Commit**

```bash
git add docs/specs/2026-12-26-generic-site-shell-drop.md docs/plans/2026-12-26-generic-site-shell-drop.md news/parser/quality.py tests/test_parser_quality.py
git commit -m "feat(quality): drop-detection for generic site shells, gates and error pages"
```

---

### Task 2: downloader HTTP 分类 + browser 状态识别

**Files:**
- Modify: `news/downloader.py:70-74`（`classify_http_status`）、`:848-885`（`_download_http` 重试退出）、`:474-491`（`_download_browser` 成功分支）
- Test: `tests/test_downloader_errors.py`（`:113-133` 改断言 + 追加）、`tests/test_crawler_crawl4ai.py`（末尾追加）

**Interfaces:**
- Consumes: 现有 `DownloadResponse(ok, html, error, error_kind)`（不加字段）、`_WafLane._looks_like_waf_challenge`（现有）。
- Produces: `classify_http_status(status: Optional[int]) -> str`，取值 `http_not_found`（404/410）、`http_blocked`（401/403/451）、`rate_limited`（429）、`http_4xx`、`http_5xx`、`unknown`；`_download_browser` 返回 `error_kind` ∈ `{http_not_found, http_blocked, waf_challenge, ...}`。

- [ ] **Step 1: 写失败测试**

`tests/test_downloader_errors.py`：把 `test_http_404_classified_http_4xx` 改名/改断言为：

```python
def test_http_404_classified_not_found_single_attempt(monkeypatch):
    calls = {"n": 0}

    class Resp:
        status_code = 404
        headers = {"Content-Type": "text/html"}
        text = "<html>not found</html>"

        def raise_for_status(self):
            raise requests.exceptions.HTTPError("404 Client Error: Not Found")

    def fake_get(self, url, **kw):
        calls["n"] += 1
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "http_not_found" and calls["n"] == 1
    finally:
        d.close()


@pytest.mark.parametrize("status,kind", [
    (401, "http_blocked"), (403, "http_blocked"), (451, "http_blocked"),
    (404, "http_not_found"), (410, "http_not_found"),
    (429, "rate_limited"), (400, "http_4xx"), (500, "http_5xx"),
    (None, "unknown"),
])
def test_classify_http_status(status, kind):
    from news.downloader import classify_http_status
    assert classify_http_status(status) == kind


def test_http_blocked_single_attempt(monkeypatch):
    calls = {"n": 0}

    class Resp:
        status_code = 403
        headers = {"Content-Type": "text/html"}
        text = "<html>Forbidden</html>"

        def raise_for_status(self):
            raise requests.exceptions.HTTPError("403 Client Error: Forbidden")

    def fake_get(self, url, **kw):
        calls["n"] += 1
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "http_blocked" and calls["n"] == 1
    finally:
        d.close()


def test_http_429_rate_limited_retries_three_times(monkeypatch):
    calls = {"n": 0}

    class Resp:
        status_code = 429
        headers = {"Content-Type": "text/html"}
        text = "<html>slow down</html>"

        def raise_for_status(self):
            raise requests.exceptions.HTTPError("429 Client Error: Too Many Requests")

    def fake_get(self, url, **kw):
        calls["n"] += 1
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "rate_limited" and calls["n"] == 3
    finally:
        d.close()
```

`tests/test_crawler_crawl4ai.py` 末尾追加：

```python
def _status_result(html, status_code=None, redirected_status_code=None):
    r = _FakeRunResult(html)
    r.status_code = status_code
    r.redirected_status_code = redirected_status_code
    return r


def test_browser_lane_403_returns_http_blocked_without_retry(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [_status_result("<html>Forbidden</html>", status_code=403)]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "http_blocked"
        assert _FakeCrawler.starts == 1
    finally:
        d.close()


def test_browser_lane_404_returns_http_not_found(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [_status_result("<html>not found</html>", status_code=404)]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "http_not_found"
    finally:
        d.close()


def test_browser_lane_redirected_403_returns_http_blocked(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [_status_result(
        "<html>Forbidden</html>", status_code=200, redirected_status_code=403)]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "http_blocked"
    finally:
        d.close()


def test_browser_lane_waf_challenge_with_403_stays_waf_challenge(monkeypatch):
    _install_fake_crawl4ai(monkeypatch)
    _FakeCrawler.results = [
        _status_result('<meta name="aliyun_waf_aa">slide to complete', status_code=403),
        _status_result("<html><body>正文</body></html>", status_code=200),
    ]
    d = _lane_downloader()
    try:
        r = d.submit(DownloadRequest(
            url="https://www.huxiu.com/article/1.html", kind="html")).result(timeout=2)
        assert r.ok and "正文" in r.html
        assert _FakeCrawler.starts == 2
    finally:
        d.close()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_downloader_errors.py tests/test_crawler_crawl4ai.py -q -k "404 or classify or blocked or rate_limited or waf_challenge_with_403"`
Expected: FAIL（`http_4xx != http_not_found`；`rate_limited` 未定义等）

- [ ] **Step 3: 实现**

`news/downloader.py` `classify_http_status` 改为：

```python
def classify_http_status(status: Optional[int]) -> str:
    if status in (404, 410):
        return "http_not_found"
    if status in (401, 403, 451):
        return "http_blocked"
    if status == 429:
        return "rate_limited"
    if status is not None and 400 <= status <= 499:
        return "http_4xx"
    if status is not None and 500 <= status <= 599:
        return "http_5xx"
    return "unknown"
```

`_download_http` 重试循环里，在 `if attempt == MAX_IMMEDIATE_RETRIES: break` 之前加：

```python
            if last_kind in ("http_not_found", "http_blocked"):
                break
```

`_download_browser` 把原来的成功分支：

```python
            html = getattr(result, "html", "") or ""
            if html and not looks_like_waf_challenge(html):
                return DownloadResponse(ok=True, html=html)
```

改为（WAF 优先，状态码其次，最后才是 ok）：

```python
            html = getattr(result, "html", "") or ""
            if html and looks_like_waf_challenge(html):
                last_error = "WAF challenge detected"
                last_kind = "waf_challenge"
                if attempt < max_retry:
                    self._recycle_browser()
                continue
            for st in (getattr(result, "status_code", None),
                       getattr(result, "redirected_status_code", None)):
                if st in (404, 410):
                    return DownloadResponse(
                        ok=False, error=f"HTTP {st}", error_kind="http_not_found")
                if st in (401, 403, 451):
                    return DownloadResponse(
                        ok=False, error=f"HTTP {st}", error_kind="http_blocked")
            if html:
                return DownloadResponse(ok=True, html=html)
```

（后面的 `last_error = "WAF challenge detected"` / `last_kind = "waf_challenge"` 兜底保持原样。）

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_downloader_errors.py tests/test_downloader_waf.py tests/test_crawler_crawl4ai.py -q`
Expected: PASS（现有 WAF/重试测试不变）

- [ ] **Step 5: Commit**

```bash
git add news/downloader.py tests/test_downloader_errors.py tests/test_crawler_crawl4ai.py
git commit -m "feat(downloader): classify blocked/not-found status, single attempt, browser status check"
```

---

### Task 3: storage.delete_empty_article_by_url

**Files:**
- Modify: `storage/postgres.py`（在 `delete_news` `:3034-3041` 之后新增方法）
- Test: `tests/test_postgres_write.py`（末尾追加；用现有 `db`/`mock_cursor`/`capture_sql` fixture）

**Interfaces:**
- Consumes: 现有 `self.get_conn()`。
- Produces: `PostgreSQL.delete_empty_article_by_url(self, url: str) -> bool`：仅当 `news_articles` 存在该 url 且正文为空时，按固定顺序删派生四表再删主表并返回 True；否则不删任何行返回 False。

- [ ] **Step 1: 写失败测试**（`tests/test_postgres_write.py` 末尾）

```python
def test_delete_empty_article_by_url_skips_when_article_absent_or_has_content(db, mock_cursor):
    mock_cursor.fetchone.return_value = None
    assert db.delete_empty_article_by_url("https://e/a") is False
    assert mock_cursor.execute.call_count == 1
    sql, params = capture_sql(mock_cursor)
    assert "SELECT 1 FROM news_articles" in sql
    assert "TRIM(content) = ''" in sql and params == ("https://e/a",)


def test_delete_empty_article_by_url_deletes_derived_then_article(db, mock_cursor):
    mock_cursor.fetchone.return_value = (1,)
    mock_cursor.rowcount = 1
    assert db.delete_empty_article_by_url("https://e/a") is True
    sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
    assert len(sqls) == 6
    assert "DELETE FROM news_distilled WHERE url" in sqls[1]
    assert "DELETE FROM news_embeddings WHERE url" in sqls[2]
    assert "DELETE FROM failed_tasks WHERE context->>'url'" in sqls[3]
    assert "DELETE FROM image_origins WHERE referer" in sqls[4]
    assert "DELETE FROM news_articles WHERE url" in sqls[5]
    assert "TRIM(content) = ''" in sqls[5]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_postgres_write.py -q -k delete_empty_article`
Expected: FAIL with `AttributeError: 'PostgreSQL' object has no attribute 'delete_empty_article_by_url'`

- [ ] **Step 3: 实现**（`storage/postgres.py`，紧跟 `delete_news` 之后）

```python
    def delete_empty_article_by_url(self, url: str) -> bool:
        """Delete an empty-content article and its derived rows in fixed order.

        ``delete_news`` only removes news_articles; there are no cascades for
        news_distilled / news_embeddings / failed_tasks / image_origins.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM news_articles WHERE url = %s "
                    "AND (content IS NULL OR TRIM(content) = '') LIMIT 1",
                    (url,),
                )
                if cur.fetchone() is None:
                    return False
                cur.execute("DELETE FROM news_distilled WHERE url = %s", (url,))
                cur.execute("DELETE FROM news_embeddings WHERE url = %s", (url,))
                cur.execute(
                    "DELETE FROM failed_tasks WHERE context->>'url' = %s", (url,))
                cur.execute("DELETE FROM image_origins WHERE referer = %s", (url,))
                cur.execute(
                    "DELETE FROM news_articles WHERE url = %s "
                    "AND (content IS NULL OR TRIM(content) = '')",
                    (url,),
                )
                return cur.rowcount > 0
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_postgres_write.py -q -k delete_empty_article`
Expected: 2 PASS

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py tests/test_postgres_write.py
git commit -m "feat(storage): delete empty article with derived rows by URL"
```

---

### Task 4: crawler drop 语义

**Files:**
- Modify: `news/crawler.py`（常量区 ~`:60`；`_parse_with_quality` `:387-403`；`_should_escalate` `:405-409`；`_on_main_download_done` `:790-855`；`_handle_main_failure` 后新增 `_handle_main_drop`；`enrich_content` `_deliver_failure` `:1099-1114`；`sync_from_cloud` `:2568-2575`）
- Test: `tests/test_crawler_escalation.py`（追加）、`tests/test_cloud_sync.py`（追加）；`tests/test_crawler_content_pipeline.py` 只作为回归验证运行，不改动

**Interfaces:**
- Consumes: Task 1 `assess_parse_quality` 的 `"drop"` 键（经 parser 放进 `result["quality"]`）；Task 2 的 `http_not_found`/`http_blocked`；Task 3 `PostgreSQL.delete_empty_article_by_url(url: str) -> bool`。
- Produces: 模块级 `DROP_KINDS = frozenset({"site_shell", "http_blocked", "http_not_found"})`；`Crawler._handle_main_drop(self, batch, art, error: str, error_kind: str, is_retry: bool) -> None`；`art.state == "dropped"`；`enrich_content` 对 drop 的 dict 行写 `raw["_drop"] = True`。

- [ ] **Step 1: 写失败测试**

`tests/test_crawler_escalation.py` 追加（复用现有 `_pg`/`_SeqDL`/`_SyncDL`/`_HtmlParser`/`_retry_task`）：

```python
_SHELL = {"markdown": "x", "title": "T", "author": "", "published_at": "",
          "summary": "", "category": "", "tags": [],
          "quality": {"hard_fail": False, "kind": "", "flags": ["site_shell"],
                      "drop": True}}
_SHELL_MIXED = {"markdown": "x", "title": "T", "author": "", "published_at": "",
                "summary": "", "category": "", "tags": [],
                "quality": {"hard_fail": True, "kind": "parse_low_quality",
                            "flags": ["media_only_invalid", "site_shell"],
                            "drop": True}}


def test_parse_with_quality_drop_precedes_hard_fail(monkeypatch):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>m</html>": _SHELL_MIXED}))
    result, kind, error = c._parse_with_quality("s", "<html>m</html>", "u")
    assert result is None and kind == "site_shell"
    assert error == "Site shell (flags: media_only_invalid, site_shell)"
    c.stop()


def test_should_escalate_drop_kinds():
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    assert c._should_escalate("http", "site_shell") is True
    assert c._should_escalate("http", "http_blocked") is True
    assert c._should_escalate("http", "http_not_found") is False
    assert c._should_escalate("browser", "site_shell") is False
    assert c._should_escalate("browser", "http_blocked") is False
    c.stop()


def test_main_batch_site_shell_escalates_then_drops_without_persist(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>shell1</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>shell2</html>"),
    })

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>shell1</html>": _SHELL, "<html>shell2</html>": _SHELL}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 0
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_not_called()
    pg.save_news_data.assert_not_called()
    pg.mark_failure_retried.assert_not_called()
    pg.mark_failure_completed.assert_not_called()
    c.stop()


def test_main_batch_http_not_found_drops_without_browser(monkeypatch):
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SyncDL({("https://e.com/a", "http"): DownloadResponse(
        ok=False, error="HTTP 404", error_kind="http_not_found")})

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 0
    assert [r.type for r in dl.requests] == ["http"]
    pg.record_failure.assert_not_called()
    pg.save_news_data.assert_not_called()
    c.stop()


def test_main_batch_http_blocked_escalates_browser_then_drops(monkeypatch):
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    blocked = DownloadResponse(ok=False, error="HTTP 403", error_kind="http_blocked")
    dl = _SyncDL({("https://e.com/a", "http"): blocked, ("https://e.com/a", "browser"): blocked})

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 0
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_not_called()
    pg.save_news_data.assert_not_called()
    c.stop()


def test_retry_batch_drop_marks_completed_and_deletes_empty_row(monkeypatch):
    pg = _pg()
    pg.cleanup_expired_failures.return_value = 0
    pg.get_pending_failures.return_value = [_retry_task()]
    pg.get_missing_content_articles.return_value = []
    pg.article_has_content.return_value = False
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SyncDL({("https://e.com/a", "http"): DownloadResponse(
        ok=False, error="HTTP 404", error_kind="http_not_found")})
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.retry_failed_tasks()
    assert res["content_success"] == 0
    pg.mark_failure_completed.assert_called_once_with(9)
    pg.delete_empty_article_by_url.assert_called_once_with("https://e.com/a")
    pg.record_failure.assert_not_called()
    pg.mark_failure_retried.assert_not_called()
    c.stop()


def test_retry_batch_refetch_drop_keeps_article(monkeypatch):
    pg = _pg()
    pg.cleanup_expired_failures.return_value = 0
    task = _retry_task()
    task["context"]["refetch_article_id"] = 5
    pg.get_pending_failures.return_value = [task]
    pg.get_missing_content_articles.return_value = []
    pg.article_has_content.return_value = False
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SyncDL({("https://e.com/a", "http"): DownloadResponse(
        ok=False, error="HTTP 404", error_kind="http_not_found")})
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    c.retry_failed_tasks()
    pg.mark_failure_completed.assert_called_once_with(9)
    pg.delete_empty_article_by_url.assert_not_called()
    c.stop()


def test_enrich_content_site_shell_marks_drop(monkeypatch):
    import threading
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}},
                pg_db=pg, host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>shell1</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>shell2</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>shell1</html>": _SHELL, "<html>shell2</html>": _SHELL}))
    raw = {"url": "https://e.com/a", "source_id": "s", "title": "t"}
    t = threading.Thread(target=lambda: c.enrich_content(raw), daemon=True)
    t.start(); t.join(2)
    assert not t.is_alive(), "enrich 同步回调升级死锁"
    assert raw.get("_drop") is True
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_not_called()
    c.stop()


def test_fetch_parse_item_http_not_found_raises_without_browser(monkeypatch):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}},
                pg_db=_pg(), host_policy=HostChannelPolicy(seed_domains=set()))
    dl = _SeqDL({("https://e.com/a", "http"): DownloadResponse(
        ok=False, error="HTTP 404", error_kind="http_not_found")})
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    with pytest.raises(Exception, match="页面下载失败"):
        c._fetch_parse_item("https://e.com/a")
    assert [r.type for r in dl.requests] == ["http"]
    c.stop()
```

`tests/test_cloud_sync.py` 追加：

```python
def test_sync_from_cloud_filters_dropped_rows(monkeypatch):
    c = _make_crawler()
    storage = MagicMock()
    storage.list_objects.return_value = ["db/2026-11-30/103055.db"]
    storage.download_to_temp.return_value = "/nonexistent/tmp.db"
    monkeypatch.setattr("storage.s3.S3Client.init_by_config", lambda cfg: storage)

    pg = MagicMock()
    pg.get_latest_cloud_sync_date.return_value = None
    pg.save_news_data.return_value = {"processed": 1, "skipped": 0}
    monkeypatch.setattr(c, "_get_pg_db", lambda: pg)
    monkeypatch.setattr(
        c, "_read_sqlite_db",
        lambda path: [
            {"url": "https://x/a", "source_id": "s"},
            {"url": "https://x/b", "source_id": "s"},
        ],
    )

    def fake_enrich(*rows, **kw):
        rows[0]["_drop"] = True

    monkeypatch.setattr(c, "enrich_content", fake_enrich)
    captured = {}

    def fake_rows(rows, date_str):
        captured["urls"] = [r["url"] for r in rows]
        return MagicMock()

    monkeypatch.setattr(c, "_rows_to_newsdata", fake_rows)
    c.sync_from_cloud()
    assert captured["urls"] == ["https://x/b"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_crawler_escalation.py tests/test_cloud_sync.py -q -k "drop or shell or http_not_found or blocked"`
Expected: FAIL（`_parse_with_quality` 返回 `parse_low_quality`/`parse_empty` 而非 `site_shell`；`delete_empty_article_by_url` 未调用等）

- [ ] **Step 3: 实现**

`news/crawler.py` 模块级（`_QUALITY_FLAGS_RE` 附近）加：

```python
DROP_KINDS = frozenset({"site_shell", "http_blocked", "http_not_found"})
```

`_parse_with_quality` 在拿完 `quality` 后、`hard_fail` 判断前：

```python
        if quality.get("drop"):
            flags = quality.get("flags") or []
            error = f"Site shell (flags: {', '.join(flags)})"
            return None, "site_shell", error
```

`_should_escalate`：

```python
    def _should_escalate(self, current_type: str, error_kind: str) -> bool:
        return (
            current_type == "http"
            and error_kind in ("waf_challenge", "parse_empty",
                               "parse_low_quality", "site_shell",
                               "http_blocked")
        )
```

新增 `_handle_main_drop`（放 `_handle_main_failure` 之后）：

```python
    def _handle_main_drop(
        self, batch, art, error: str, error_kind: str, is_retry: bool,
    ) -> None:
        art.error = error
        art.error_kind = error_kind
        url = _item_get(art.item, "url", "") or ""
        if self._stopping():
            with batch.lock:
                if art.state != "persisted":
                    art.state = "stopped"
            return
        if is_retry or art.task_id is not None:
            if art.task_id is not None:
                try:
                    pg = self._get_pg_db()
                    pg.mark_failure_completed(art.task_id)
                    if _item_get(art.item, "refetch_article_id", None) is None and url:
                        pg.delete_empty_article_by_url(clean_url(url))
                except Exception as e:
                    print(f"[Crawler] drop cleanup error: {e}")
            print(f"[Crawler] Dropped ({error_kind}): {url}")
            with batch.lock:
                if art.state != "persisted":
                    art.state = "dropped"
            return
        print(f"[Crawler] Dropped ({error_kind}): {url}")
        with batch.lock:
            if art.state != "persisted":
                art.state = "dropped"
```

`_on_main_download_done`：
- `if not resp.ok:` 分支里、`self._note_type_failure(url, art.type, kind)`（`:822`）之后、`_handle_main_failure` 调用前加：

```python
                if kind in DROP_KINDS:
                    self._handle_main_drop(
                        batch, art, resp.error or "HTML download failed",
                        kind, is_retry)
                    return
```

- `if result is None:` 分支里 `_handle_main_failure` 调用前加（保留原有 print）：

```python
                if kind in DROP_KINDS:
                    self._note_type_failure(url, art.type, kind)
                    self._handle_main_drop(batch, art, error, kind, is_retry)
                    return
```

（两处都必须放在 `_should_escalate` 判断之后、`_handle_main_failure` 之前。）

`enrich_content` 的 `_deliver_failure`：在 `if can_escalate: ... return` 之后、`_record_content_fetch_failure` 之前加：

```python
            if kind in DROP_KINDS:
                if isinstance(raw, dict):
                    raw["_drop"] = True
                return
```

`sync_from_cloud`：在 `self.enrich_content(*rows)` 之后、`news_data = self._rows_to_newsdata(rows, date_str)` 之前加：

```python
                    rows = [r for r in rows
                            if not (isinstance(r, dict) and r.get("_drop"))]
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_crawler_escalation.py tests/test_crawler_content_pipeline.py tests/test_crawler_crawl4ai.py tests/test_cloud_sync.py tests/test_failure_retry.py -q`
Expected: PASS（现有 `parse_empty`/`parse_low_quality`/WAF/失败落元数据测试全部不变）

- [ ] **Step 5: 全量测试与提交**

Run: `uv run pytest -q`
Expected: 全部 PASS（0 failed；原 1842 用例 + 新增）

```bash
git add news/crawler.py tests/test_crawler_escalation.py tests/test_cloud_sync.py
git commit -m "feat(crawler): drop site shells, blocked and not-found pages without persisting"
```

---

### Task 5: 合并上线后存量清理与验收（需主人批准合并后执行）

**Files:** 无代码改动；一次性脚本不提交（放 `/tmp`），产出为 DB 状态与验证记录。

**前置门（硬性）：** PR 评审 bot 通过 + 主人明确批准合并。未获批准前不得执行本任务任何一步。

- [ ] **Step 1: 合并并重启**

```bash
git switch master && git merge --ff-only <impl-branch>
launchctl kickstart -k gui/$(id -u)/com.newsradar.daemon
sleep 3
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/
```
Expected: 输出 `200`；`launchctl list | grep newsradar` 新 PID。

- [ ] **Step 2: 备份**

```bash
docker exec newsradar-pg pg_dump -U newsradar -Fc newsradar > "$HOME/newsradar-backup-$(date +%Y%m%d-%H%M).dump"
ls -l "$HOME"/newsradar-backup-*.dump | tail -1
```
Expected: 备份文件存在且非空；失败则停止后续步骤。

- [ ] **Step 3: 一次性清理（合并日当场扫描，不写死 ID）**

```bash
cd /Users/llianc62/ws/NewsRadar && .venv/bin/python - <<'PY'
import psycopg2
from news.parser.quality import assess_parse_quality

conn = psycopg2.connect(host="localhost", port=5432, dbname="newsradar",
                        user="newsradar", password="newsradar")
scan = conn.cursor(name="noise_scan")
scan.itersize = 500
scan.execute("SELECT id, url, source_id, content FROM news_articles "
             "WHERE content IS NOT NULL AND content <> ''")
noise_ids, noise_urls = [], []
by_source = {}
for aid, url, source_id, content in scan:
    q = assess_parse_quality(content)
    flags = q.get("flags") or []
    # 设计批准口径：v4 壳命中 + 恰好 95 条 wallstreetcn raw 模板；
    # 其它站点（juejin/people/huxiu）的 template_noise 不在批准范围，不删。
    is_wsc_template = ("template_noise" in flags
                       and source_id in ("wallstreetcn-news", "wallstreetcn-hot"))
    if q.get("drop") or is_wsc_template:
        noise_ids.append(aid); noise_urls.append(url)
        by_source[source_id] = by_source.get(source_id, 0) + 1
scan.close()
cur = conn.cursor()
cur.execute("""
    SELECT id, url FROM news_articles
    WHERE (content IS NULL OR TRIM(content) = '')
      AND url ~ '^https?://(www\\.)?wallstreetcn\\.com/(member|premium)/articles/[0-9]+'
""")
vip = cur.fetchall()
vip_ids = [r[0] for r in vip]; vip_urls = [r[1] for r in vip]
print("noise rows:", len(noise_ids), by_source)
print("vip empty rows:", len(vip_ids))
urls = sorted(set(noise_urls + vip_urls))
assert urls, "nothing selected"
# pre-check：待删 URL 若仍挂在未入选的行上，跳过该 URL 的派生删除（避免护主行派生孤儿化）
keep_check = cur
keep_check.execute(
    "SELECT DISTINCT url FROM news_articles WHERE url = ANY(%s) AND id <> ALL(%s)",
    (urls, noise_ids + vip_ids),
)
still_live = {r[0] for r in keep_check.fetchall()}
if still_live:
    print("WARNING: skip derived delete for URLs still on kept rows:", len(still_live))
derived_urls = [u for u in urls if u not in still_live]
with open("/tmp/shell_drop_cleanup_urls.txt", "w") as f:
    f.write("\n".join(urls))
cur.execute("DELETE FROM news_distilled WHERE url = ANY(%s)", (derived_urls,))
cur.execute("DELETE FROM news_embeddings WHERE url = ANY(%s)", (derived_urls,))
cur.execute("DELETE FROM failed_tasks WHERE context->>'url' = ANY(%s)", (derived_urls,))
cur.execute("DELETE FROM image_origins WHERE referer = ANY(%s)", (derived_urls,))
cur.execute("DELETE FROM news_articles WHERE id = ANY(%s)", (noise_ids + vip_ids,))
conn.commit()
print("deleted derived + articles:", len(urls), "urls,", len(noise_ids) + len(vip_ids), "rows")
PY
```
Expected:
- 打印 `noise rows:`（设计时 ~372，合并日可漂移；分布含 wallstreetcn-news / wallstreetcn-hot / guancha / juejin 的 `site_shell`）与 `vip empty rows:`（设计时 757）；
- 硬校验：`by_source` 中来自 `juejin`/`people`/`huxiu` 的条目只能来自 `q["drop"]`，不得是纯 `template_noise`（这些站点的 `template_noise` 行若仍留在库，复跑确认未删）；`noise rows` 总数应接近「v4 壳当场命中数 + wallstreetcn 模板 ≈95」；
- 若打印 `WARNING: skip derived delete ...` 为非 0，先停下报告再决定；
- 脚本无 exception；`/tmp/shell_drop_cleanup_urls.txt` 为本次删掉的全部 URL 清单。

- [ ] **Step 4: 清理后核对**

1. 用 `/tmp/shell_drop_cleanup_urls.txt` 验证本次删掉的 URL 零残留（输出应为 `0|0|0|0|0`）：

```bash
docker cp /tmp/shell_drop_cleanup_urls.txt newsradar-pg:/tmp/shell_urls.txt
docker exec -i newsradar-pg psql -U newsradar -d newsradar -tA <<'SQL'
CREATE TEMP TABLE u(url TEXT);
\copy u FROM '/tmp/shell_urls.txt'
SELECT (SELECT count(*) FROM news_articles a JOIN u ON a.url=u.url),
       (SELECT count(*) FROM news_distilled d JOIN u ON d.url=u.url),
       (SELECT count(*) FROM news_embeddings e JOIN u ON e.url=u.url),
       (SELECT count(*) FROM failed_tasks f JOIN u ON f.context->>'url'=u.url),
       (SELECT count(*) FROM image_origins i JOIN u ON i.referer=u.url);
SQL
```
Expected: `0|0|0|0|0`。

2. 重新跑 Step 3 的 noise/VIP 选择查询（只 SELECT），两个计数都必须为 `0`。
3. `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/news/646182` → `404`。
4. 手动 fetch 一个会员 URL：

```bash
curl -s -X POST http://127.0.0.1:8000/api/news/fetch -H 'Content-Type: application/json' \
  -d '{"url":"https://wallstreetcn.com/member/articles/3788818"}'
sleep 20
docker exec -i newsradar-pg psql -U newsradar -d newsradar -tAc \
  "SELECT count(*) FROM news_articles WHERE url='https://wallstreetcn.com/member/articles/3788818'"
```
Expected: 返回 `{"ok": true, ...}`；通知为 failed（错误含 `Site shell`）；计数为 `0`。

- [ ] **Step 5: 观察下一轮抓取并汇报**

等下一轮 daemon 抓取结束（或手动触发一轮），检查日志：
- 有 `[Crawler] Dropped (site_shell|http_not_found|http_blocked):` 行且都是真噪音；
- 无新增壳正文行（复跑 Step 3 的 noise 选择计数为 0）与 VIP 空行；
- 正常文章入库数量与基线相比无明显下降；`hot-news` 页面正常渲染。

汇报内容：清理行数（noise / VIP / 派生四表）、孤儿检查前后值、646182 404、手动 fetch 结果、日志观察到 dropped 样本、全量测试结果。

---

### 实施完成后的自检（执行者提交前逐条打勾）

- [ ] `uv run pytest -q` 全绿，无 skip 新增
- [ ] `git diff master -- news/ | grep -nE '^\+.*(wallstreetcn|guancha|juejin)'` 无输出（本次新增代码无站点名规则）
- [ ] 混合样例（drop + hard_fail）、浏览器 403 非空 html、WAF+403、重试 drop 删空行、refetch drop 保留文章 五个测试存在且通过
- [ ] 文档 `docs/specs/` 与 `docs/plans/` 两份已在本分支提交
- [ ] 未改 schema、web、parser base、`with_content=False` 分支
