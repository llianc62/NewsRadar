# NewsRadar 抓取源稳定性治理实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 实现 item 75 设计：HTTP 默认下载、WAF/解析空按需升级 browser、`error_kind` 统一分类与 `fetch-stats` 统计、SSL 新连接重试、`csrc.gov.cn` 代理直连；不改 RSS/NewsNow 源接口行为。

**Architecture:** `Downloader` 仍是纯下载层（按 `DownloadRequest.type=auto|http|browser` 路由，统一返回 `error_kind`，HTTP 路径识别 WAF 硬信号、处理 SSL/代理直连）；`Crawler` 持有进程级共享 `HostChannelPolicy`，在解析后用最小质量判据决定是否对当前 URL 升级 browser，并把失败类型写入 `failed_tasks.context`；`cli fetch-stats` 只读聚合 `content_fetch`/`image_download` 任务行。

**Tech Stack:** Python 3.12、pytest、requests、typer、PostgreSQL(psycopg2)、crawl4ai（保持懒加载，仅 browser lane 内导入）。

**Spec:** `docs/specs/2026-12-22-fetch-source-stability.md`

## Global Constraints

- 五角色命名不变（`Fetcher`/`Downloader`/`Parser`/`Storage`/`Crawler`）；继续使用 `NewsItem`；不改 Storage 唯一键与图片 lazy pipeline。
- 不记录 RSS/NewsNow 源接口（feed）失败；不改 `news/fetcher/*`、`SourceRunner`、`fetch_feed`/`fetch_data`/`fetch_items` 返回与行为；`failed_tasks` 不新增 `feed_fetch` 行。
- `_WAF_DOMAINS = {"xueqiu.com", "huxiu.com", "juejin.cn", "36kr.com"}` 保留为静态种子；host 规范化 = hostname 小写、去一个前导 `www.`；种子**精确匹配**，不扩子域；学习集合用完整规范化 hostname。
- 学习为进程内粘性：无 TTL、不落库；`clear_browser_first` 只删学习条目不动种子；`parse_empty` 只升级当前 URL，不调用 `mark_browser_first`；任何路径 `waf_challenge` 都调用 `mark_browser_first`；`browser_start_failed` 调用 `clear_browser_first`。
- `waf_request_interval` 默认保持 3 秒，`max_retry` 保持 3，不引入自适应间隔；`_WafLane._throttle` 行为不变。
- `error_kind` 取值：`waf_challenge`、`ssl_eof`、`ssl_error`、`proxy_error`、`timeout`、`connection_error`、`http_4xx`、`http_5xx`、`parse_empty`、`browser_error`、`browser_start_failed`、`persist_failed`、`image_save_failed`、`invalid_url`、`backfill_missing`、`stopped`、`unknown`。
- WAF 2xx 判据必须为强组合（挑战标记 + 去脚本/标签后可见文本极短，或 title/meta/挑战脚本命中强标记）；正文出现“滑动验证”等词的正常长文不判 WAF；`acw_tc` 不得单独作为 WAF 信号。`kind=="image"` 不做 WAF 响应检查。
- `DownloadResponse.ok=False, error="stopped"` 与 `error="WAF challenge detected"`、`browser lane start failed: <err>` 的精确文案保持；`DownloadRequest.type` 取值为 `"auto" | "http" | "browser"`。
- 主批次/enrich 升级重提交五步硬顺序：cond 内置状态=`wait` 且 `pending += 1` → 释放全部锁 → `submit` → `add_done_callback` → 回调 `finally` 执行一次 `pending -= 1`；升级判定必须先于 `_handle_main_failure`/空正文 persist/`mark_failure_retried`；主批次 `batch.lock` 不可重入，绝不可持锁 `submit`。
- `PostgreSQL.mark_failure_retried(task_id, error="", error_kind="")`：`error_kind` 为空时不修改已有 `error_kind`；只对 `status='pending'` 生效。
- 不新增数据库表；`fetch-stats` 只读；不改 Web/CLI 其它入口语义（`_fetch_parse_item` 空 markdown 改为升级失败后抛 `Exception` 是唯一预期行为变化）。
- 测试命令统一用 `uv run pytest -q ...`；不要修改本任务无关文件；不要自行合并/推送远端（PR 由协调者处理）。工作区须为从 `origin/master` 新建的干净 worktree；不要把主 checkout 现有的本地 `config/config.yaml` 改动（如 `batch_distill.enabled`）混入提交。
- WAF 状态码集合固定为 `{403, 412, 429, 503}`（不含 400/405）；headers/cookies 查找大小写不敏感（先把键名转小写比较）；`_bare_host` 只接受 URL 或 hostname（含端口可截断），不解析带路径的无 scheme 字符串。
- 测试中的 fake response 必须显式提供 `error_kind`（不得由实现从 `error` 文本反推 kind）；实现只用 `resp.error_kind or "unknown"`。

## Review Focus

- 主批次升级在 `submit()` 同步完成 future（内联回调）时不得死锁，且 `pending` 必须按 `1→2→1→0` 收敛；测试钉在 Task 6 的 `test_main_batch_sync_future_escalation_no_deadlock`。
- 普通文章正文含“滑动验证”或普通 429 带 `acw_tc` 时不得被判 WAF / 升级 browser；测试钉在 Task 1 的负例。
- 普通批次 `persist` 抛异常必须记 `error_kind="persist_failed"` 且文章仍 `failed`、不影响同批其他文章；测试钉在 Task 4。
- 已学 host（非种子）触发 `browser_start_failed` 必须清除学习条目且不再升级；测试钉在 Task 5/6。
- `_fetch_parse_item` 遇到空 markdown 只升级一次 browser，再失败就抛普通 `Exception`，不能循环；测试钉在 Task 5。

---

### Task 0: 文档入库

**Files:**
- Create: `docs/specs/2026-12-22-fetch-source-stability.md`
- Create: `docs/plans/2026-12-22-fetch-source-stability.md`

**Interfaces:**
- Produces: 设计稿与实施稿随分支入库，供后续任务对照。

- [ ] **Step 1: 复制两份文档到本工作区并提交**

在当前 worktree 根目录执行（源是主 checkout 的绝对路径，目标是当前 worktree 相对路径；若目标文件已存在则保留当前 worktree 版本，不覆盖）：

```bash
[ -f docs/specs/2026-12-22-fetch-source-stability.md ] || cp /Users/llianc62/ws/NewsRadar/docs/specs/2026-12-22-fetch-source-stability.md docs/specs/2026-12-22-fetch-source-stability.md
[ -f docs/plans/2026-12-22-fetch-source-stability.md ] || cp /Users/llianc62/ws/NewsRadar/docs/plans/2026-12-22-fetch-source-stability.md docs/plans/2026-12-22-fetch-source-stability.md
git add docs/specs/2026-12-22-fetch-source-stability.md docs/plans/2026-12-22-fetch-source-stability.md
git commit -m "docs: add item 75 source stability spec and plan"
```

预期：commit 成功，工作区干净（除运行产物）。

---

### Task 1: Downloader 错误分类与 WAF 硬信号

**Files:**
- Modify: `news/downloader.py`（`DownloadResponse`、`_WAF_CHALLENGE_SIGNS` 附近、`_download_http`、`_download_browser`、`_WafLane`）
- Test: `tests/test_downloader_errors.py`

**Interfaces:**
- Produces:
  - `DownloadResponse.error_kind: str = ""`
  - `classify_request_error(exc: BaseException) -> str`
  - `classify_http_status(status: int) -> str`
  - `looks_like_waf_challenge(html: str) -> bool`
  - `looks_like_waf_response(status: Optional[int], headers: Any, body: str) -> bool`
  - `_WafLane._looks_like_waf_challenge(html) -> bool`（委托模块函数，旧测试兼容）

- [ ] **Step 1: 写失败测试**

```python
# tests/test_downloader_errors.py + tests/test_config.py（新增 test_waf_request_interval_stays_three）
def test_waf_request_interval_stays_three():
    from config import load_config
    assert load_config("config/config.yaml")["crawler"]["waf_request_interval"] == 3
```

```python
# tests/test_downloader_errors.py
import requests
from news.downloader import (
    DownloadRequest, DownloadResponse, Downloader,
    classify_request_error, looks_like_waf_response,
)


def test_classify_request_error_kinds():
    assert classify_request_error(
        requests.exceptions.SSLError("SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF')")
    ) == "ssl_eof"
    assert classify_request_error(
        requests.exceptions.SSLError("certificate verify failed")
    ) == "ssl_error"
    assert classify_request_error(
        requests.exceptions.ProxyError("Unable to connect to proxy")
    ) == "proxy_error"
    assert classify_request_error(requests.exceptions.ReadTimeout("read timed out")) == "timeout"
    assert classify_request_error(requests.exceptions.ConnectTimeout("timeout")) == "timeout"
    assert classify_request_error(requests.exceptions.ConnectionError("refused")) == "connection_error"
    assert classify_request_error(requests.exceptions.InvalidURL("bad")) == "invalid_url"
    assert classify_request_error(requests.exceptions.RequestException("boom")) == "unknown"


def test_waf_response_strict_negatives():
    long_body = "<html><body><h1>教程</h1><p>" + "滑动验证码识别方法讲解 " * 40 + "</p></body></html>"
    assert looks_like_waf_response(200, {}, long_body) is False
    assert looks_like_waf_response(
        429, {"Set-Cookie": "acw_tc=abc; Path=/"}, "Too Many Requests") is False
    assert looks_like_waf_response(403, {}, "<html><body>Forbidden</body></html>") is False


def test_waf_response_positives():
    assert looks_like_waf_response(
        200, {}, "<html><head><title>滑动验证</title></head></html>") is True
    assert looks_like_waf_response(
        200, {}, '<p class="title">正在进行安全检测...</p>') is True
    assert looks_like_waf_response(
        403, {}, "<html><body>正在进行安全检测...</body></html>") is True
    # 强组合第二条件：长正文但挑战标记位于 title/meta/script
    long_body = "<html><head><title>滑动验证</title></head><body><p>" + "正常文章内容" * 60 + "</p></body></html>"
    assert looks_like_waf_response(200, {}, long_body) is True
    # 非 2xx + acw_sc__v2 强 cookie
    assert looks_like_waf_response(
        403, {"Set-Cookie": "acw_sc__v2=abc; Path=/"}, "<html></html>") is True
    # status=None / 3xx / 空 body / 缺 headers 兜底
    assert looks_like_waf_response(None, {}, "<html><body>ok</body></html>") is False
    assert looks_like_waf_response(302, {}, "") is False
    assert looks_like_waf_response(302, {}, "<html><head><title>滑动验证</title></head></html>") is True


def test_waf_response_non_2xx_no_retry_and_image_skips_waf(monkeypatch):
    calls = {"n": 0}
    class Resp:
        status_code = 403
        headers = {"Content-Type": "text/html"}
        text = "<html><body>正在进行安全检测...</body></html>"
        content = b"img"
        def raise_for_status(self): pass
    def fake_get(self, url, **kw):
        calls["n"] += 1
        return Resp()
    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "waf_challenge" and calls["n"] == 1
    finally:
        d.close()
    d2 = Downloader({}, max_workers=1, kind="image")
    try:
        r2 = d2.submit(DownloadRequest(url="https://e.com/a.jpg", kind="image")).result(timeout=2)
        assert r2.ok and r2.content == b"img"  # image 不做 WAF 检查
    finally:
        d2.close()


def test_http_2xx_waf_returns_error_kind_without_retry(monkeypatch):
    calls = {"n": 0}

    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html><head><title>滑动验证</title></head><body></body></html>"
        def raise_for_status(self): pass

    def fake_get(self, url, **kw):
        calls["n"] += 1
        return Resp()

    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r.ok and r.error_kind == "waf_challenge"
        assert r.error == "WAF challenge detected"
        assert calls["n"] == 1
    finally:
        d.close()


def test_http_404_classified_http_4xx(monkeypatch):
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
        assert not r.ok and r.error_kind == "http_4xx" and calls["n"] == 3
    finally:
        d.close()


def test_http_response_missing_headers_ok(monkeypatch):
    class Resp:
        status_code = 200
        text = "<html><body>ok</body></html>"
        def raise_for_status(self): pass
    monkeypatch.setattr("news.downloader.requests.Session.get", lambda self, url, **kw: Resp())
    d = Downloader({}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and "ok" in r.html
    finally:
        d.close()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_downloader_errors.py`
Expected: FAIL（ImportError / AttributeError：classify_request_error、looks_like_waf_response、error_kind 尚未定义）

- [ ] **Step 3: 在 `news/downloader.py` 实现分类与 WAF 判据**

- 定义 `DownloadResponse.error_kind: str = ""`。
- 实现 `classify_request_error`：按异常类型与顺序判断——`ProxyError`→`proxy_error`；`InvalidURL`→`invalid_url`；`SSLError` 文本含 `EOF`/`SSLEOFError`/`UNEXPECTED_EOF`→`ssl_eof` 否则 `ssl_error`；`Timeout`（含 ConnectTimeout/ReadTimeout）→`timeout`；`ConnectionError`→`connection_error`；`RequestException`→`unknown`。实现 `classify_http_status(status)`：400–499→`http_4xx`，否则 500–599→`http_5xx`。
- 实现 `looks_like_waf_challenge(html)`：匹配现有 `_WAF_CHALLENGE_SIGNS`，仅当（去 `<script>`/`<style>`/标签后可见文本长度 < 200）或命中位于 `<title>`/`<meta>`/`<script>` 内时返回 True；长正文提到“滑动验证”等词返回 False。`_WafLane._looks_like_waf_challenge` 委托该函数。
- 实现 `looks_like_waf_response(status, headers, body)`：`status` 为 None 时按 200 处理；2xx/3xx 用 `looks_like_waf_challenge`；`status in (403, 412, 429, 503)`（固定集合，不含 400/405）时还检查 anti-bot cookie/header（如 `acw_sc__v2`、`__jsluid_s`、`__jsl_clearance`；`acw_tc` 不算）或挑战 body；`headers` 键名比较大小写不敏感（转小写匹配）；`headers`/cookies 缺失用 `getattr`/空字典兜底。
- `_download_http`：`session.get` 后先测 WAF（仅 `kind=="html"`）：若 `looks_like_waf_response(getattr(resp,"status_code",None), getattr(resp,"headers",{}), getattr(resp,"text",""))` 返回 `DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge")`（不重试）；否则 `raise_for_status()`；`HTTPError`/状态错误归 `http_4xx`/`http_5xx`，其他 `RequestException` 用 `classify_request_error`；保留 3 次尝试与 2s/4s 退避；最终返回 `DownloadResponse(ok=False, error=last_error, error_kind=last_kind)`；fake response 可能缺 `headers`/`cookies`/`status_code`，全部用 `getattr` 兜底。
- `_download_browser`：成功 HTML 判定用 `looks_like_waf_challenge`；挑战/空 html 返回 `error_kind="waf_challenge"`（空 html 保持错误文本 `"WAF challenge detected"`）；`arun` 异常或 `result.success=False` 归 `browser_error`；启动失败保持 `browser_start_failed` 与 `"browser lane start failed: <err>"`；不传 `error_kind` 的 stop 仍 `error="stopped"`、`error_kind="stopped"`。
- 更新 `tests/test_downloader_waf.py` 现有 lane 用例补充 `r.error_kind` 断言：启动失败→`browser_start_failed`、挑战重试最终成功/全失败→`waf_challenge`、stop→`stopped`；新增 `arun` 抛异常或 `success=False` 返回 `browser_error` 用例。

- [ ] **Step 4: 跑新旧 downloader 测试**

Run: `uv run pytest -q tests/test_downloader_errors.py tests/test_downloader.py tests/test_downloader_waf.py`
Expected: PASS（现有 `test_waf_challenge_*` 与 HTTP 重试测试保持通过）

- [ ] **Step 5: Commit**

```bash
git add news/downloader.py tests/test_downloader_errors.py
git commit -m "feat(downloader): classify fetch errors and detect WAF responses"
```

---

### Task 2: HostChannelPolicy 与 `DownloadRequest.type`

**Files:**
- Modify: `news/downloader.py`（`DownloadRequest`、`Downloader.__init__`/`resolve_channel`/`submit`/lane 选择）
- Modify: `news/crawler.py`（删除重复 `_WAF_DOMAINS`，import 自 downloader；`Crawler.__init__` 增加 `host_policy=None`）
- Test: `tests/test_downloader_waf.py`、`tests/test_crawler_crawl4ai.py`

**Interfaces:**
- Produces:
  - `HostChannelPolicy(seed_domains: Iterable[str] = _WAF_DOMAINS)`；方法 `is_browser_first(url_or_host) -> bool`、`mark_browser_first(url_or_host) -> None`、`clear_browser_first(url_or_host) -> None`、`lane_key(url_or_host) -> str`
  - `DownloadRequest.type: str = "auto"`（`"auto"|"http"|"browser"`）
  - `Downloader.__init__(config, max_workers, kind="html", waf_domains=None, stop_event=None, host_policy=None)`
  - `Downloader.resolve_channel(url, kind="html", requested="auto") -> "browser" | "http"`
  - `Crawler.__init__(config, pg_db=None, stop_event=None, host_policy=None)`，`self._host_policy` 存在；`Downloader` 同时收到 `waf_domains` 与 `host_policy` 时 `host_policy` 优先。

- [ ] **Step 1: 更新并新增测试**

修改 `tests/test_downloader_waf.py::test_channel_seam_bare_domains_and_image_never_browser` 的**两处**期望值 `"waf_browser"` 为 `"browser"`（www.huxiu.com 与直接域名/图片 html 请求）；新增：

```python
from news.downloader import HostChannelPolicy
import threading

def test_host_channel_policy_exact_seed_and_learning():
    p = HostChannelPolicy(seed_domains={"huxiu.com"})
    assert p.is_browser_first("https://www.huxiu.com/a") is True
    assert p.is_browser_first("https://huxiu.com/a") is True
    assert p.is_browser_first("https://m.huxiu.com/a") is False
    assert p.is_browser_first("https://huxiu.com.evil.com/a") is False
    p.mark_browser_first("https://m.huxiu.com/a")
    assert p.is_browser_first("https://m.huxiu.com/b") is True
    assert p.lane_key("https://www.m.huxiu.com/a") == "m.huxiu.com"
    p.clear_browser_first("https://m.huxiu.com/a")
    assert p.is_browser_first("https://m.huxiu.com/b") is False
    p.clear_browser_first("https://www.huxiu.com/a")
    assert p.is_browser_first("https://huxiu.com/a") is True


def test_host_channel_policy_concurrent_read_write():
    p = HostChannelPolicy(seed_domains={"huxiu.com"})
    errors = []
    def worker(i):
        try:
            for n in range(100):
                p.mark_browser_first(f"https://t{i}.example/{n}")
                p.is_browser_first(f"https://t{(i + 1) % 8}.example/{n}")
                p.clear_browser_first(f"https://t{i}.example/{n}")
        except Exception as e:
            errors.append(e)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads: t.start()
    for t in threads: t.join(5)
    assert not errors and p.is_browser_first("https://www.huxiu.com/a") is True


def test_resolve_channel_requested_type_and_invalid():
    p = HostChannelPolicy(seed_domains={"huxiu.com"})
    d = Downloader({}, max_workers=1, host_policy=p)
    try:
        assert d.resolve_channel("https://www.huxiu.com/a", requested="http") == "http"
        assert d.resolve_channel("https://e.com/a", requested="browser") == "browser"
        assert d.resolve_channel("https://e.com/a", requested="auto") == "http"
        assert d.resolve_channel("https://www.huxiu.com/a.jpg", kind="image", requested="browser") == "http"
        with pytest.raises(ValueError):
            d.resolve_channel("https://e.com/a", requested="bogus")
    finally:
        d.close()
```

在 `tests/test_downloader_waf.py` 中另增显式 browser 路由未知 host 用例（用该文件现有 `_install_fake_crawl4ai`、`FakeCrawler.results = [FakeResult()]`）：
提交 `DownloadRequest(url="https://new-waf.example/a", kind="html", type="browser")`，断言 `r.ok` 且 `FakeCrawler.starts >= 1`。
修改 `tests/test_crawler_crawl4ai.py::test_waf_domains_route_html_to_browser_and_image_to_http` 期望 `"browser"`。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_downloader_waf.py::test_host_channel_policy_exact_seed_and_learning tests/test_downloader_waf.py::test_resolve_channel_requested_type`
Expected: FAIL（HostChannelPolicy / type 未定义）

- [ ] **Step 3: 实现**

- `HostChannelPolicy`：锁保护 `seed_domains` / `learned` 两个 set；`_bare_host` 对含 `://` 用 `urlparse(...).hostname`，否则按 URL hostname 输入处理（截断端口/路径不是契约，调用方只传 URL 或裸 hostname），小写并去一个前导 `www.`；`is_browser_first` 判断 host 在种子或学习集合；`mark_browser_first` 加学习集合；`clear_browser_first` 只 discard 学习集合；`lane_key` 返回 `_bare_host`。
- `Downloader.__init__`：保存 `self._host_policy`；若传 `host_policy` 用它，否则用 `waf_domains`（None 时 `_WAF_DOMAINS`）创建；保留 `self._waf_domains` 仅当需要兼容内部引用可去掉，测试不依赖该属性。
- `resolve_channel(url, kind="html", requested="auto")`：非 html 或 requested=="http" 返回 `"http"`；requested=="browser" 返回 `"browser"`；requested 非法值抛 `ValueError`；auto 查 `self._host_policy.is_browser_first(url)`。
- `submit`：按 `resolve_channel(url, request.kind, request.type)` 分流；browser lane 字典 key 改为 `self._host_policy.lane_key(url)`（原 `_waf_domain_name` 行为保持去 www）；请求 type 默认 auto 兼容旧调用。
- `Crawler`：删除本地 `_WAF_DOMAINS` 定义，改从 `news.downloader` 导入 `_WAF_DOMAINS, HostChannelPolicy`；`__init__` 增加 `host_policy=None`，`self._host_policy = host_policy if host_policy is not None else HostChannelPolicy(seed_domains=_WAF_DOMAINS)`；`_get_main_downloader()` 传 `host_policy=self._host_policy`（不再传 `waf_domains`）；`_get_image_downloader()` 保持 `waf_domains=frozenset()`（图片永远 http）。

- [ ] **Step 4: 跑测试**

Run: `uv run pytest -q tests/test_downloader_waf.py tests/test_crawler_crawl4ai.py tests/test_image_update.py::test_get_image_downloader_config_and_http_channel`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add news/downloader.py news/crawler.py tests/test_downloader_waf.py tests/test_crawler_crawl4ai.py
git commit -m "feat(downloader): add host channel policy and request type routing"
```

---

### Task 3: SSL 新连接重试与 `proxy_bypass_hosts`

**Files:**
- Modify: `news/downloader.py`（`_download_http`、双 session、close）
- Modify: `config.py`（`_load_crawler_config` 新增并规范化 `proxy_bypass_hosts`）
- Modify: `config/config.yaml`、`config/README.md`
- Test: `tests/test_downloader_errors.py`、`tests/test_config.py`

**Interfaces:**
- Produces:
  - 配置 `crawler.proxy_bypass_hosts: list[str]`，默认 `["csrc.gov.cn"]`，加载时规范化（strip、小写、去 scheme/path/port/前导 `www.`，忽略空项/非法项）。
  - `Downloader._make_session(trust_env: bool = True) -> requests.Session`（同类 headers/hook/adapters 设置）；`Downloader._bypass_proxy(url: str) -> bool`（host 等于列表项或以 `.d` 结尾）；`close()` 关闭普通与直连 session。

- [ ] **Step 1: 写失败测试**

```python
# 追加到 tests/test_downloader_errors.py
def test_ssl_eof_retries_with_fresh_session(monkeypatch):
    calls = []
    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html>ok</html>"
        def raise_for_status(self): pass
    def fake_get(self, url, **kw):
        calls.append(id(self))
        if len(calls) == 1:
            raise requests.exceptions.SSLError(
                "SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred')")
        return Resp()
    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({"crawler": {"timeout": 5}}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and len(calls) == 2 and calls[0] != calls[1]
    finally:
        d.close()


def test_ssl_cert_error_does_not_rebuild_session(monkeypatch):
    calls = []
    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html>ok</html>"
        def raise_for_status(self): pass
    def fake_get(self, url, **kw):
        calls.append(id(self))
        if len(calls) == 1:
            raise requests.exceptions.SSLError("certificate verify failed")
        return Resp()
    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({"crawler": {"timeout": 5}}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and calls[0] == calls[1]
    finally:
        d.close()


def test_proxy_bypass_uses_direct_session(monkeypatch):
    seen = []
    closed = []
    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html>ok</html>"
        def raise_for_status(self): pass
    def fake_get(self, url, **kw):
        seen.append((url, self.trust_env))
        return Resp()
    def fake_close(self):
        closed.append(id(self))
    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader.requests.Session.close", fake_close)
    d = Downloader({"crawler": {"proxy_bypass_hosts": ["www.csrc.gov.cn"]}}, max_workers=1)
    try:
        assert d.submit(DownloadRequest(url="http://www.csrc.gov.cn/a", kind="html")).result(timeout=2).ok
        assert d.submit(DownloadRequest(url="https://content.csrc.gov.cn/b", kind="html")).result(timeout=2).ok
        assert d.submit(DownloadRequest(url="https://example.com/a", kind="html")).result(timeout=2).ok
        assert seen[0] == ("http://www.csrc.gov.cn/a", False)
        assert seen[1] == ("https://content.csrc.gov.cn/b", False)
        assert seen[2] == ("https://example.com/a", True)
    finally:
        d.close()
    assert len(set(closed)) >= 2  # 普通与直连 session 都关闭


def test_ssl_eof_twice_uses_fresh_session_each_retry_and_final_kind(monkeypatch):
    calls = []
    class Resp:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        text = "<html>ok</html>"
        def raise_for_status(self): pass
    def fake_get(self, url, **kw):
        calls.append(id(self))
        if len(calls) <= 2:
            raise requests.exceptions.SSLError(
                "SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred')")
        return Resp()
    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({"crawler": {"timeout": 5}}, max_workers=1)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and len(calls) == 3
        assert calls[1] != calls[0] and calls[2] != calls[1]
    finally:
        d.close()
    calls2 = []
    def fake_fail(self, url, **kw):
        calls2.append(id(self))
        raise requests.exceptions.SSLError(
            "SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred')")
    monkeypatch.setattr("news.downloader.requests.Session.get", fake_fail)
    d2 = Downloader({"crawler": {"timeout": 5}}, max_workers=1)
    try:
        r2 = d2.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert not r2.ok and r2.error_kind == "ssl_eof" and len(calls2) == 3
    finally:
        d2.close()
```

`tests/test_config.py` 新增：
```python
def test_proxy_bypass_hosts_normalized_and_default(tmp_path):
    from config import load_config
    base = "agent:\n  models:\n    distill:\n      protocol: openai\n      model: m\n      api_key: k\n"
    p = tmp_path / "a.yaml"
    p.write_text(base + "crawler:\n  proxy_bypass_hosts:\n    - ' HTTPS://WWW.CSRC.GOV.CN/path '\n    - 'foo.com:443'\n    - ''\n", encoding="utf-8")
    assert load_config(str(p))["crawler"]["proxy_bypass_hosts"] == ["csrc.gov.cn", "foo.com"]
    p2 = tmp_path / "b.yaml"
    p2.write_text(base, encoding="utf-8")
    assert load_config(str(p2))["crawler"]["proxy_bypass_hosts"] == ["csrc.gov.cn"]
```
并更新 `test_crawler_config_exposes_consumed_keys` 的 key 元组加入 `"proxy_bypass_hosts"`。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_downloader_errors.py::test_ssl_eof_retries_with_fresh_session tests/test_config.py::test_proxy_bypass_hosts_normalized_and_default`
Expected: FAIL

- [ ] **Step 3: 实现**

- `config.py`：新增 `_normalize_proxy_bypass_hosts(value)`（非 list 时回退默认；逐项去空白、小写、去 scheme、去路径/端口、去前导 `www.`、去空），`_load_crawler_config` 增加 `"proxy_bypass_hosts": _normalize_proxy_bypass_hosts(crawler.get("proxy_bypass_hosts", ["csrc.gov.cn"]))`；`config/config.yaml` crawler 段添加 `proxy_bypass_hosts: ["csrc.gov.cn"]`；`config/README.md` 写明默认值与 `trust_env=False` 副作用（忽略环境代理/NO_PROXY/REQUESTS_CA_BUNDLE/CURL_CA_BUNDLE/.netrc）。
- `Downloader.__init__`：保存 `self._crawler_cfg`、`self._proxy_bypass_hosts`（读取 config 已规范列表；下载器单独构造时自行做同样规范化），`self._direct_session = None`。
- `_make_session(trust_env=True)` 用 common builder；`_session_for_url(url, normal_session)` 返回 `normal_session` 或懒创建的 `self._direct_session`（在锁内创建，`trust_env=False`）；`_ensure_started_locked` 仍创建 normal session；`_worker_loop`/`_download_http` 根据 URL 选 session；`close()` 一并关闭并置空 `_direct_session`。
- `_download_http`：记录 `last_kind`；捕获 `RequestException` 后 `last_kind = classify_request_error(e)`；若 `last_kind=="ssl_eof"` 且还有下一次尝试，标记 `use_fresh = True`，**下一次**尝试用一次性新建 `_make_session(trust_env=not self._bypass_proxy(url))` 发请求并在该次 try/finally 关闭（不是重发当前失败请求）；下一次若再遇 `ssl_eof` 再新建；若下一次是普通错误则回到原 session；最终失败 `error_kind` 为最后一次尝试的 kind；退避 `self._wait(2 ** attempt + (random.uniform(0, 1) if last_kind=="ssl_eof" else 0))`（经 `_wait` 可打断）。
- 无效 URL 分支在 `submit` 中返回 `DownloadResponse(ok=False, error=..., error_kind="invalid_url")`；stopped 返回 `error_kind="stopped"`。

- [ ] **Step 4: 跑测试**

Run: `uv run pytest -q tests/test_downloader_errors.py tests/test_downloader.py tests/test_config.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add news/downloader.py config.py config/config.yaml config/README.md tests/test_downloader_errors.py tests/test_config.py
git commit -m "feat(downloader): retry SSL EOF with fresh session and bypass proxy for csrc"
```

---

### Task 4: `error_kind` 失败生命周期、persist 失败与图片失败

**Files:**
- Modify: `storage/postgres.py`（`mark_failure_retried`）
- Modify: `news/crawler.py`（`_MainArticle.error_kind`、`_record_content_fetch_failure`、`_handle_main_failure`、`_finish_parsed_article`、`_persist_settled` 调用点、`_on_image_download_done`、`_save_image_response`、`update_images`、`_backfill_missing_content_failures`、`fetch_all`/`retry_failed_tasks` 失败分类日志）
- Test: `tests/test_failure_retry.py`、`tests/test_image_update.py`、`tests/test_crawler_content_pipeline.py`

**Interfaces:**
- Produces:
  - `PostgreSQL.mark_failure_retried(task_id: int, error: str = "", error_kind: str = "") -> None`
  - `Crawler._record_content_fetch_failure(item, error: str, error_kind: str = "unknown") -> None`
  - `Crawler._handle_main_failure(batch, art, error: str, error_kind: str, is_retry: bool) -> None`（同步写 `art.error_kind`）
  - `_MainArticle.error_kind: str`（`__slots__` 增加）
  - `_on_image_download_done` 的 result dict 增加 `"error_kind": str`；`_save_image_response` 返回值保持 `(path, error)`，保存失败由调用方写 `error_kind="image_save_failed"`。
  - backfill 新建任务 context 带 `"error_kind": "backfill_missing"`；图片失败 context 带 `"error"`/`"error_kind"`。

- [ ] **Step 1: 写/改测试**

`tests/test_failure_retry.py`：
- 新增 `test_mark_failure_retried_accepts_error_kind`：`pg_db.mark_failure_retried(42, error="http error", error_kind="http_5xx")`；断言 `"jsonb_build_object('error_kind', %s)"` 在 SQL，且 `call_args[1] == ("http error", "http_5xx", 42)`（精确绑定顺序）。
- 保留/扩展 `test_mark_failure_retried_accepts_error`：`pg_db.mark_failure_retried(42, error="connection timeout")` 断言 `call_args[1] == ("connection timeout", 42)` 且 SQL **不含** `error_kind`（空 kind 不覆盖既有字段）。
- 更新以下**全部 6 处** `mock_pg.mark_failure_retried.assert_called_once_with(...)`（逐项固定预期 kind，禁止猜）：
  1. `test_retry_persist_without_content_does_not_mark_completed`（约 :735）：`(12, error="persist did not write content", error_kind="persist_failed")`。
  2. `test_retry_marks_only_persisted_items_completed`（约 :762）：`(2, error="persist did not write content", error_kind="persist_failed")`。
  3. `test_retry_failure_uses_mark_failure_retried_with_error`（约 :824）：`(3, error="No content extracted", error_kind="parse_empty")`。
  4. `test_retry_http_failure_keeps_original_error`（约 :848）：`(4, error="503 Service Unavailable", error_kind="unknown")`（该 fake 响应不带 error_kind）。
  5. `test_backfill_records_first_then_batch_settles`（约 :917）：`(5, error="No content extracted", error_kind="parse_empty")`。
  6. `test_backfill_failure_enters_backoff`（约 :1099）：`(5, error="HTTP failed after retries", error_kind="unknown")`（该 fake 响应不带 error_kind）。
- `test_retry_persist_failure_keeps_task_pending` 保持不调用 `mark_failure_retried`（persist 异常重试保持 pending）。
- `test_backfill_records_and_returns_candidate` 断言 ctx 增加 `error_kind == "backfill_missing"`。
- 新增/更新 content_pipeline：`test_persist_exception_marks_failed_without_crash` 改为断言 `pg.record_failure.assert_called_once()` 且 `ctx["error_kind"] == "persist_failed"`、`ctx["error"]=="db down"`；`test_hotlist_skip_not_settled` 同样断言 `persist_failed` 记录；`test_html_failure...` 用 `DownloadResponse(ok=False, error="HTTP 500", error_kind="http_5xx")` 并断言 `ctx["error_kind"]=="http_5xx"`。
- `tests/test_image_update.py`：`FakePg.mark_failure_retried(self, task_id, error="", error_kind="")` 把 `(task_id, error, error_kind)` 存入 `self.retried`；实现只用 `resp.error_kind or "unknown"`，**不得从 error 文本反推 kind**；测试 fake 显式带 error_kind：
  - `test_update_images_due_task_failure_marks_retried_real_error`：`DownloadResponse(ok=False, error="HTTP 500", error_kind="http_5xx")` → `pg.retried == [(30, "HTTP 500", "http_5xx")]`。
  - `test_update_images_due_task_invalid_url_marks_retried_with_error`：`DownloadResponse(ok=False, error="invalid url: article.coverUrl", error_kind="invalid_url")` → `pg.retried == [(50, "invalid url: article.coverUrl", "invalid_url")]`。
  - 新增独立用例 `test_update_images_due_task_proxy_error_propagates_kind`：`DownloadResponse(ok=False, error="proxy down", error_kind="proxy_error")` → `(task_id, "proxy down", "proxy_error")`。
  - `test_update_images_save_failure_records_failure`（新任务路径）断言 recorded context `error_kind=="image_save_failed"` 且含 `error`；新增到期任务保存失败用例 `test_update_images_due_task_save_failure_marks_image_save_failed`：有 due id、FakeStorage fail_save，断言 `pg.retried[0][0]==id`、`pg.retried[0][2]=="image_save_failed"`、错误文本非空、`pg.completed == []`。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_failure_retry.py::TestMarkFailureRetried tests/test_crawler_content_pipeline.py::test_persist_exception_marks_failed_without_crash tests/test_image_update.py::test_update_images_due_task_failure_marks_retried_real_error`
Expected: FAIL

- [ ] **Step 3: 实现**

- `storage/postgres.py::mark_failure_retried(task_id, error="", error_kind="")`：保留现有 SQL；当 `error_kind` 非空时 context 追加 `|| jsonb_build_object('error_kind', %s)` 并把 params 设为 `(error, error_kind, task_id)`；空时 params 保持 `(error, task_id)` 且 SQL 不提 `error_kind`。
- `_MainArticle.__slots__` 增加 `"error_kind"`，初值 `""`；`_handle_main_failure` 设置 `art.error_kind = error_kind`；`fetch_all` 在 `_run_main_batch` 结束后打印 `[Crawler] Failure kinds: ...`（按 `batch.articles` 的 `state=="failed"` 聚合 `error_kind` 计数，没有失败时不打印）；`retry_failed_tasks` 在 content retry batch 结束后同样打印一行失败分类计数（只加日志，不改返回 dict 结构）。
- `Crawler._record_content_fetch_failure(item, error, error_kind="unknown")`：context 增加 `"error_kind": error_kind`（error_kind 由调用方传入 `resp.error_kind or "unknown"` 或 `"parse_empty"`/`"persist_failed"`/`"backfill_missing"`；实现不解析 error 文本）。
- `_handle_main_failure(batch, art, error, error_kind, is_retry)`：task_id 分支 `mark_failure_retried(task_id, error=error, error_kind=error_kind)`；非重试 `_record_content_fetch_failure(item, error, error_kind)`。
- 本任务同步更新 `_on_main_download_done` 现有两处调用：下载失败传 `resp.error_kind or "unknown"`，解析 None 传 `"parse_empty"`（升级逻辑留到 Task 6）。
- `_finish_parsed_article`：persist 异常普通批次（task_id None）调用 `_record_content_fetch_failure(art.item, error, "persist_failed")`（重试批次保持现状不标）；`_persist_settled` 为 false 时：task_id None 调用 `_record_content_fetch_failure(art.item, "persist did not write content", "persist_failed")`，task_id 存在 `mark_failure_retried(task_id, error="persist did not write content", error_kind="persist_failed")`。
- `_backfill_missing_content_failures`：context 增加 `"error_kind": "backfill_missing"`。
- 图片：`_on_image_download_done` 初始 result 增加 `"error_kind": "stopped"`；resp 失败取 `resp.error_kind or "unknown"`；保存失败 `image_save_failed`；`update_images` 同时记录每个 URL 的错误文本和 kind（`failed_kind_by_url`），到期 `mark_failure_retried(task_id, error=..., error_kind=...)`，新任务 `record_failure` context 增加 `"error": err, "error_kind": kind`；`_record_content_fetch_failure` 后续线路由在 Task5/6 传入真实 kind。
- 保持 `_record_content_fetch_failure(item, error)` 两参数调用兼容（默认 unknown）。

- [ ] **Step 4: 跑测试**

Run: `uv run pytest -q tests/test_failure_retry.py tests/test_image_update.py tests/test_crawler_content_pipeline.py`
Expected: PASS（除 Task5/6 将改变的新升级行为外，现有用例需在此步同步更新通过；如后续行为变化导致测试需更新，在 Task5/6 改）

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py news/crawler.py tests/test_failure_retry.py tests/test_image_update.py tests/test_crawler_content_pipeline.py
git commit -m "feat(crawler): persist error_kind across failure lifecycle and image failures"
```

---

### Task 5: Crawler 最小质量判据与同步路径升级（fetch / enrich）

**Files:**
- Modify: `news/crawler.py`（新增 helper；`_fetch_parse_item`、`enrich_content` 升级；`_record_content_fetch_failure` 调用点）
- Test: `tests/test_crawler_escalation.py`（新建）

**Interfaces:**
- Produces:
  - `Crawler._initial_type(url: str) -> str`：`self._host_policy.is_browser_first(url)` → `"browser"` else `"http"`。
  - `Crawler._parse_with_quality(source_id: str, html: str, url: str) -> Tuple[Optional[dict], str]`：parser 返回 `None` 或 `(result.get("markdown") or "").strip()==""` → `(None, "parse_empty")`，否则 `(result, "")`。
  - `Crawler._should_escalate(current_type: str, error_kind: str) -> bool`：`current_type=="http" and error_kind in ("waf_challenge", "parse_empty")`。
  - `Crawler._note_type_failure(url: str, current_type: str, error_kind: str) -> None`：`error_kind=="waf_challenge"` → `mark_browser_first(url)`；`error_kind=="browser_start_failed" and current_type=="browser"` → `clear_browser_first(url)`。

- [ ] **Step 1: 写同步路径失败测试**

```python
# tests/test_crawler_escalation.py
from concurrent.futures import Future
import time
from unittest.mock import MagicMock
import pytest
from news.crawler import Crawler, OutputStyle
from news.downloader import DownloadRequest, DownloadResponse, HostChannelPolicy
from news.models import NewsItem


def _pg(has_content=True):
    pg = MagicMock()
    pg.save_news_data.return_value = {"processed": 1, "skipped": 0}
    pg.article_has_content.return_value = has_content
    pg.record_failure.return_value = 1
    pg.get_urls_with_content.return_value = set()
    pg.get_pending_failures.return_value = []
    pg.get_missing_content_articles.return_value = []
    pg.cleanup_expired_failures.return_value = 0
    return pg


class _SeqDL:
    def __init__(self, responses_by_type):
        self.responses = responses_by_type
        self.requests = []
        self.futures = {}
    def submit(self, req):
        self.requests.append(req)
        fut = Future()
        self.futures[req.url] = fut
        res = self.responses[(req.url, req.type)] if (req.url, req.type) in self.responses else self.responses.get((req.url, None))
        if res is not None:
            fut.set_result(res)
        return fut


class _HtmlParser:
    def __init__(self, results_by_html):
        self.results_by_html = results_by_html
    def parse(self, source_id, html, url=""):
        return self.results_by_html.get(html)


_OK = {"markdown": "正文", "title": "T", "author": "", "published_at": "",
       "summary": "", "category": "", "tags": []}


def test_fetch_parse_item_waf_challenge_marks_host_and_escalates(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    cfg = {"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}
    c = Crawler(cfg, pg_db=_pg(), host_policy=policy)
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>real</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>real</html>": _OK}))
    item = c._fetch_parse_item("https://e.com/a")
    assert item.content == "正文"
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is True
    c.stop()


def test_fetch_parse_item_parse_empty_does_not_learn_and_raises_after_browser(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}, pg_db=_pg(), host_policy=policy)
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise2</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({}))
    with pytest.raises(Exception, match="无法提取页面正文内容"):
        c._fetch_parse_item("https://e.com/a")
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is False
    c.stop()


def test_fetch_parse_item_browser_start_failed_clears_learned_host(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    policy.mark_browser_first("https://e.com/a")
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}, pg_db=_pg(), host_policy=policy)
    dl = _SeqDL({("https://e.com/a", "browser"): DownloadResponse(ok=False, error="browser lane start failed: x", error_kind="browser_start_failed")})
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    with pytest.raises(RuntimeError, match="页面下载失败"):
        c._fetch_parse_item("https://e.com/a")
    assert [r.type for r in dl.requests] == ["browser"]  # 不降级 HTTP
    assert policy.is_browser_first("https://e.com/a") is False
    c.stop()


def test_enrich_content_parse_empty_escalates_without_learning(monkeypatch):
    import threading
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}, pg_db=pg, host_policy=policy)
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>ok</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>ok</html>": _OK}))
    raw = {"url": "https://e.com/a", "source_id": "s", "title": "t"}
    t = threading.Thread(target=lambda: c.enrich_content(raw), daemon=True)
    t.start(); t.join(2)
    assert not t.is_alive(), "enrich 同步回调升级死锁"
    assert raw["content"] == "正文"
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is False
    pg.record_failure.assert_not_called()
    c.stop()


def test_enrich_cancelled_does_not_resubmit_or_learn(monkeypatch):
    import threading
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    ev = threading.Event()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}},
                pg_db=pg, host_policy=policy, stop_event=ev)
    dl = _SeqDL({})  # 手工控制 future
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({}))
    raw = {"url": "https://e.com/a", "source_id": "s", "title": "t"}
    t = threading.Thread(target=lambda: c.enrich_content(raw), daemon=True)
    t.start()
    deadline = time.monotonic() + 2
    while not dl.requests and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(dl.requests) == 1 and dl.requests[0].type == "http"
    ev.set()
    dl.futures["https://e.com/a"].set_result(
        DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"))
    t.join(2)
    assert not t.is_alive()
    assert len(dl.requests) == 1
    assert policy.is_browser_first("https://e.com/a") is False
    pg.record_failure.assert_not_called()
    c.stop()


def test_parse_with_quality_empty_markdown_and_image_only(monkeypatch):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>empty</html>": {"markdown": "   "},
        "<html>img</html>": {"markdown": "![x](images/a.jpg)"},
    }))
    assert c._parse_with_quality("s", "<html>empty</html>", "u") == (None, "parse_empty")
    result, kind = c._parse_with_quality("s", "<html>img</html>", "u")
    assert result is not None and kind == ""
    c.stop()


@pytest.mark.parametrize("kind", [
    "ssl_eof", "proxy_error", "http_4xx", "timeout",
    "browser_start_failed", "browser_error", "unknown",
])
def test_should_escalate_negative_kinds(kind):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    assert c._should_escalate("http", kind) is False
    assert c._should_escalate("browser", "waf_challenge") is False
    assert c._should_escalate("http", "waf_challenge") is True
    assert c._should_escalate("http", "parse_empty") is True
    c.stop()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_crawler_escalation.py`
Expected: FAIL

- [ ] **Step 3: 实现**

- 在 `Crawler` 添加 `_initial_type`、`_parse_with_quality`、`_should_escalate`、`_note_type_failure`（签名见 Interfaces；`_note_type_failure` 调 policy 的 `mark_browser_first`/`clear_browser_first`）。
- `_fetch_parse_item`：按 §Interfaces 逻辑同步循环——初始 `current_type = self._initial_type(url)`；`submit(DownloadRequest(url=url, kind="html", priority=PRIORITY_HIGH, type=current_type))`；`resp` 非 ok：`_note_type_failure`；若 `_should_escalate` 则 `current_type="browser"` 再试一次；否则抛 `RuntimeError(f"页面下载失败: {resp.error or 'unknown error'}")`（submit 抛异常保持同类错误包装）。resp ok 时 `_parse_with_quality`；失败若可升级则 browser 再试，否则抛普通 `Exception(f"无法提取页面正文内容: {url}")`。browser 再失败不再循环。成功后沿用 `_apply_parse_result`。
- `enrich_content`：初始 `DownloadRequest(..., type=self._initial_type(item.url))`；回调签名增加当前 type（闭包/参数）；resp 失败或 parse_empty 时先检查 `state["cancelled"]` 与 `_stopping()`——若已取消/停止则置 stopped/不重提交且**不调用** `_note_type_failure`（取消后不得污染 policy）；否则在 cond 内完成 `_note_type_failure`（仅 `waf_challenge` 写学习、`browser_start_failed` 清学习）并设 `pending += 1`、释放全部锁后 `submit(type="browser")`、新回调携带 `"browser"`、当前回调 finally 仍 `pending -= 1`；不可升级才记录失败（`_record_content_fetch_failure(item, err, "No content extracted" 时的 kind 为 parse_empty；resp 失败用 `resp.error or "HTML download failed"` 与 `resp.error_kind or "unknown"`）。成功后 `_apply_parse_result` 并写回 dict/NewsItem。
- 更新既有用例 `tests/test_crawler_content_pipeline.py:450 test_enrich_content_records_failure_on_parse_none` 断言 `context["error_kind"] == "parse_empty"`（不是新增重复用例）；同步调整该文件现有 fake `DownloadResponse` 需带 error_kind 的断言。
- 更新 `test_crawler_content_pipeline.py` 的既有 `test_enrich_content_records_failure_on_parse_none`（:450）断言 `error_kind=="parse_empty"`；`FakeDownloader` 如需按 type 区分可保留现有按 url 行为。
- 不改 `fetch_all(with_content=False)` 等无关路径。

- [ ] **Step 4: 跑测试**

Run: `uv run pytest -q tests/test_crawler_escalation.py tests/test_crawler_content_pipeline.py`
Expected: PASS（按需调整原有断言为新 error_kind/请求次数）

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py tests/test_crawler_escalation.py tests/test_crawler_content_pipeline.py
git commit -m "feat(crawler): escalate HTTP to browser for sync fetch and enrich paths"
```

---

### Task 6: 主批次升级协议与 retry 批次

**Files:**
- Modify: `news/crawler.py`（`_MainArticle.__slots__/__init__`、`_run_main_batch`、`_on_main_download_done`、`_handle_main_failure`、`_resubmit_browser` helper）
- Test: `tests/test_crawler_escalation.py`、`tests/test_crawler_stop.py`、`tests/test_failure_retry.py`

**Interfaces:**
- Consumes: Task 5 helper（`_initial_type`、`_parse_with_quality`、`_should_escalate`、`_note_type_failure`）
- Produces: `_MainArticle.type`（初值由 `_run_main_batch` 设显式 `"http"|"browser"`）；`_on_main_download_done` 按五步协议升级；`_handle_main_failure` 接收 `error_kind`。

- [ ] **Step 1: 写主批次失败测试**

```python
# 追加到 tests/test_crawler_escalation.py

class _SyncDL:
    """submit 内同步 set_result，触发内联回调。"""
    def __init__(self, responses):
        self.responses = responses
        self.requests = []
    def submit(self, req):
        self.requests.append(req)
        fut = Future()
        fut.set_result(self.responses[(req.url, req.type)])
        return fut


def test_main_batch_sync_future_escalation_no_deadlock(monkeypatch):
    import threading
    import news.crawler as crawler_mod
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    batches = []
    class _RecordingBatch(crawler_mod._MainBatch):
        def __init__(self, *a, **kw):
            object.__setattr__(self, "pending_history", [0])
            super().__init__(*a, **kw)
            batches.append(self)
        def __setattr__(self, k, v):
            object.__setattr__(self, k, v)
            if k == "pending":
                hist = object.__getattribute__(self, "pending_history")
                if hist[-1] != v:
                    hist.append(v)
    monkeypatch.setattr(crawler_mod, "_MainBatch", _RecordingBatch)
    c = Crawler({"app": {"timezone": "Asia/Shanghai"},
                 "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>real</html>"),
    })
    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]
    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>real</html>": _OK}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("res", c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)), daemon=True)
    t.start(); t.join(2)
    assert not t.is_alive(), "升级同步回调死锁"
    assert box["res"]["persisted"] == 1 and box["res"]["failed"] == 0
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is True
    assert batches and batches[0].pending_history == [0, 1, 2, 1, 0]
    assert min(batches[0].pending_history) >= 0
    pg.record_failure.assert_not_called()
    c.stop()


def test_main_batch_parse_empty_failure_records_once(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise1</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise2</html>"),
    })
    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]
    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_called_once()
    assert pg.record_failure.call_args[0][1]["error_kind"] == "parse_empty"
    pg.mark_failure_retried.assert_not_called()
    assert pg.save_news_data.call_count == 1  # 仅最终失败元数据一次，升级前不 persist
    assert policy.is_browser_first("https://e.com/a") is False
    c.stop()


def _retry_task(task_id=9, url="https://e.com/a"):
    return {"id": task_id, "task_type": "content_fetch",
            "context": {"url": url, "source_id": "s", "title": "A"},
            "retry_times": 0, "max_retry": 3, "last_retry": None,
            "status": "pending", "created_at": "2026-12-22 00:00:00",
            "updated_at": "2026-12-22 00:00:00"}


def test_retry_batch_escalation_success_marks_completed(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    pg.cleanup_expired_failures.return_value = 0
    pg.get_pending_failures.return_value = [_retry_task()]
    pg.get_missing_content_articles.return_value = []
    pg.article_has_content.side_effect = [False, True]
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>real</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({"<html>real</html>": _OK}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.retry_failed_tasks()
    assert res["content_success"] == 1
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.mark_failure_completed.assert_called_once_with(9)
    pg.mark_failure_retried.assert_not_called()
    pg.record_failure.assert_not_called()
    c.stop()


def test_retry_batch_escalation_failure_marks_retried_with_kind(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    pg.cleanup_expired_failures.return_value = 0
    pg.get_pending_failures.return_value = [_retry_task()]
    pg.get_missing_content_articles.return_value = []
    pg.article_has_content.return_value = False
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.retry_failed_tasks()
    assert res["content_success"] == 0
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.mark_failure_retried.assert_called_once_with(
        9, error="No content extracted", error_kind="parse_empty")
    pg.mark_failure_completed.assert_not_called()
    pg.record_failure.assert_not_called()
    c.stop()


def test_main_batch_browser_start_failed_clears_learned_and_no_escalation(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    policy.mark_browser_first("https://e.com/a")
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 1}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "browser"): DownloadResponse(ok=False, error="browser lane start failed: x", error_kind="browser_start_failed"),
    })
    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]
    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["failed"] == 1
    assert [r.type for r in dl.requests] == ["browser"]
    assert policy.is_browser_first("https://e.com/a") is False
    pg.record_failure.assert_called_once()
    c.stop()


def test_main_batch_browser_waf_challenge_marks_and_does_not_escalate(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    policy.mark_browser_first("https://e.com/a")
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 1}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "browser"): DownloadResponse(ok=False, error="WAF challenge detected", error_kind="waf_challenge"),
    })
    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]
    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["failed"] == 1
    assert [r.type for r in dl.requests] == ["browser"]
    assert policy.is_browser_first("https://e.com/a") is True
    assert pg.record_failure.call_args[0][1]["error_kind"] == "waf_challenge"
    c.stop()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_crawler_escalation.py::test_main_batch_sync_future_escalation_no_deadlock tests/test_crawler_escalation.py::test_main_batch_parse_empty_failure_records_once tests/test_crawler_escalation.py::test_main_batch_browser_start_failed_clears_learned_and_no_escalation`
Expected: FAIL

- [ ] **Step 3: 实现**

- `_MainArticle.__slots__` 增加 `"type"`；`__init__` 设 `self.type = "http"`（随后由 `_run_main_batch` 赋值）。
- `_run_main_batch`：每个 url article 在 `batch.cond` 内设 state wait 前/后设置 `art.type = self._initial_type(url)`；提交 `DownloadRequest(url=url, kind="html", priority=PRIORITY_HIGH, type=art.type)`。
- 新增内部 `_resubmit_main_browser(self, batch, art, is_retry, error_kind)`：
  1. `with batch.cond`: 若 `batch.cancelled or self._stopping()` → `art.state="stopped"`，return（**不调用 `_note_type_failure`**，取消后不污染学习）；否则调用 `self._note_type_failure(url, art.type, error_kind)`（仅 `waf_challenge` 会 mark；`parse_empty` 是 no-op），再 `art.type="browser"; art.state="wait"; batch.pending += 1`；
  2. 离开锁后 `try: dl = self._get_main_downloader(); fut = dl.submit(DownloadRequest(url=url, kind="html", priority=PRIORITY_HIGH, type="browser"))`；异常构造已完成失败 future，`error_kind="unknown"`；
  3. `fut.add_done_callback(lambda f, a=art: self._on_main_download_done(batch, a, f, is_retry))`。
  注意 helper 不负责 `pending -= 1`（由当前回调 finally 和新回调 finally 各扣一次）。
- `_on_main_download_done` 重排：
  - 先取 resp；stop/stopped 处理保持现有；
  - 记 `error_kind = resp.error_kind or "unknown"`；
  - 非 ok：若 `self._should_escalate(art.type, error_kind)` → **不提前 mark**，直接 `_resubmit_main_browser(batch, art, is_retry, error_kind)` 并 return（不 `_handle_main_failure`）；否则 `self._note_type_failure(url, art.type, error_kind)` 后 `_handle_main_failure(batch, art, resp.error or "HTML download failed", error_kind, is_retry)` 并 return；
  - ok：`result, qkind = self._parse_with_quality(source_id, resp.html, url)`；若 result None：若 `self._should_escalate(art.type, "parse_empty")` → 不记失败、直接 `_resubmit_main_browser(batch, art, is_retry, "parse_empty")` return；否则 `_handle_main_failure(batch, art, "No content extracted", "parse_empty", is_retry)` return；
  - 成功：`_apply_parse_result` + `_finish_parsed_article` 保持。
  - `_note_type_failure` 只在最终失败或升级 helper 取消检查通过后执行（解决取消期间污染学习的问题）；`_handle_main_failure` 最终失败时所有错误带 `error_kind`。
  - 保持 finally `batch.pending -= 1; notify_all`。
- retry 批次：`_MainArticle(item, task_id=tid)` 仍按 `is_retry=True` 走同一路径；升级成功标 completed，最终失败 `mark_failure_retried(..., error_kind=...)`，不重复 record。
- 调整 `_handle_main_failure` 签名调用处；确保 `_finish_parsed_article` persist 相关 Task4 行为保持。

- [ ] **Step 4: 跑测试与回归**

Run: `uv run pytest -q tests/test_crawler_escalation.py tests/test_crawler_content_pipeline.py tests/test_crawler_stop.py tests/test_failure_retry.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py tests/test_crawler_escalation.py tests/test_crawler_content_pipeline.py tests/test_crawler_stop.py tests/test_failure_retry.py
git commit -m "feat(crawler): add five-step main-batch browser escalation protocol"
```

---

### Task 7: `fetch-stats` 统计查询 CLI

**Files:**
- Modify: `storage/postgres.py`（新增 `list_failure_records`）
- Create: `cli/fetch_stats.py`
- Modify: `cli/__init__.py`
- Test: `tests/test_fetch_stats.py`

**Interfaces:**
- Produces:
  - `PostgreSQL.list_failure_records(days: int, task_types: Tuple[str, ...] = ("content_fetch", "image_download")) -> List[dict]`：返回 `[{"task_type","status","context"}]`，SQL 按 `created_at >= NOW() - make_interval(days => %s)` 过滤。
  - `cli.fetch_stats.aggregate_failure_stats(rows: List[dict]) -> List[dict]`：分组键 `(task_type, source, host, error_kind)`；`source = context.source_name or context.source_id or "-"`；`host = context.host 或 urlparse(context.url 或 context.article_url).hostname or "-"`；`error_kind = context.error_kind or "legacy"`；统计 `unresolved`（status pending/failed）与 `completed`，`total` 与 `share`（该 task_type 内百分比，保留 1 位）；按 task_type、total 降序排序。
  - CLI 命令 `fetch-stats` 参数 `--days`（int 默认 7）与 `--task-type`（Optional[str]）；天数 clamp 到 `[1, failure_retention_days]`；输出按 task_type 的分组计数/占比和未解决/已完成列；不写库。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_fetch_stats.py
from unittest.mock import MagicMock
from typer.testing import CliRunner
from cli.fetch_stats import aggregate_failure_stats


ROWS = [
    {"task_type": "content_fetch", "status": "pending",
     "context": {"source_name": "虎嗅", "url": "https://www.huxiu.com/a", "error_kind": "waf_challenge"}},
    {"task_type": "content_fetch", "status": "completed",
     "context": {"source_name": "虎嗅", "url": "https://www.huxiu.com/b", "error_kind": "waf_challenge"}},
    {"task_type": "content_fetch", "status": "failed",
     "context": {"source_name": "财联社", "url": "https://www.cls.cn/1", "error_kind": "ssl_eof"}},
    {"task_type": "content_fetch", "status": "completed",
     "context": {"source_name": "财联社", "url": "https://www.cls.cn/2"}},
    {"task_type": "image_download", "status": "failed",
     "context": {"url": "https://cdn.example.com/x.jpg", "error_kind": "proxy_error"}},
]


def test_aggregate_failure_stats_groups_and_shares():
    out = aggregate_failure_stats(ROWS)
    by = {(r["task_type"], r["source"], r["error_kind"]): r for r in out}
    assert by[("content_fetch", "虎嗅", "waf_challenge")]["total"] == 2
    assert by[("content_fetch", "虎嗅", "waf_challenge")]["unresolved"] == 1
    assert by[("content_fetch", "虎嗅", "waf_challenge")]["completed"] == 1
    assert by[("content_fetch", "虎嗅", "waf_challenge")]["share"] == 50.0
    assert by[("content_fetch", "财联社", "ssl_eof")]["share"] == 25.0
    assert by[("content_fetch", "财联社", "legacy")]["total"] == 1
    img = by[("image_download", "-", "proxy_error")]
    assert img["host"] == "cdn.example.com" and img["share"] == 100.0


def test_fetch_stats_cli_clamps_days_and_prints(monkeypatch):
    from cli import app
    fake_pg = MagicMock()
    fake_pg.list_failure_records.return_value = ROWS
    monkeypatch.setattr("cli.fetch_stats.load_config",
                        lambda p: {"postgresql": {}, "crawler": {"failure_retention_days": 7}})
    monkeypatch.setattr("cli.fetch_stats.PostgreSQL", lambda cfg: fake_pg)
    monkeypatch.setattr(fake_pg, "connect", lambda: None)
    monkeypatch.setattr(fake_pg, "close", lambda: None)
    res = CliRunner().invoke(app, ["fetch-stats", "--days", "30"])
    assert res.exit_code == 0, res.output
    fake_pg.list_failure_records.assert_called_once_with(7)
    assert "waf_challenge" in res.output and "50.0" in res.output
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_fetch_stats.py`
Expected: FAIL（模块/命令不存在）

- [ ] **Step 3: 实现**

- `storage/postgres.py::list_failure_records` 查询：
  `SELECT task_type, status, context FROM failed_tasks WHERE task_type = ANY(%s) AND created_at >= NOW() - make_interval(days => %s)`（参数 `(list(task_types), days)`）；返回列表字典。
- `cli/fetch_stats.py`：实现 `aggregate_failure_stats`（纯 Python，无 DB），typer 命令 `fetch_stats` 注册名 `fetch-stats`；`load_config("config/config.yaml")`，读取 retention（clamp `days = max(1, min(days, retention_days))`），连接 `PostgreSQL(cfg["postgresql"])`，调用 `list_failure_records(days)`；关闭连接；打印按 task_type 分组的结果行（包含 source/host/error_kind/unresolved/completed/total/share%）；`--task-type` 可用于过滤。文件顶部导入 `typer`，`from cli import app`。
- `cli/__init__.py` 增加 `import cli.fetch_stats  # noqa: F401 - register fetch-stats`。

- [ ] **Step 4: 跑测试**

Run: `uv run pytest -q tests/test_fetch_stats.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py cli/fetch_stats.py cli/__init__.py tests/test_fetch_stats.py
git commit -m "feat(cli): add fetch-stats failure aggregation command"
```

---

### Task 8: daemon 共享 HostChannelPolicy、文档同步与全量回归

**Files:**
- Modify: `main.py`（`NewsRadarDaemon.__init__`、`_crawl_job`、`_sync_job`、`_image_update_job`、`run` 中 Web crawler 与 `batch_crawler`）
- Modify: `tests/test_main_daemon.py`
- Modify: `docs/crawler.md`、`docs/storage.md`、`CLAUDE.md`
- Test: `tests/test_main_daemon.py`

**Interfaces:**
- Consumes: Task 2 `HostChannelPolicy` / `Crawler(..., host_policy=...)`
- Produces: daemon 级 `self._host_channel_policy = HostChannelPolicy()`，每轮 Crawler 与 Web/batch Crawler 共用实例。

- [ ] **Step 1: 写失败测试**

在 `tests/test_main_daemon.py` 更新 `_job_daemon()` 增加 `daemon._host_channel_policy = HostChannelPolicy()`；新增：

```python
@pytest.mark.asyncio
async def test_daemon_shares_host_policy_across_jobs(monkeypatch):
    from news.downloader import HostChannelPolicy
    captured = []
    class _FakeCrawler:
        def __init__(self, *a, **kw):
            captured.append(kw.get("host_policy"))
        def crawl_cycle(self): return {"success": True, "summary": "ok", "count": 0}
        def sync_cycle(self): return {"success": True, "summary": "ok", "count": 0}
        def update_images(self): return {"scanned": 0}
        def stop(self): pass
    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    await daemon._crawl_job()
    await daemon._sync_job()
    await daemon._image_update_job()
    assert len(captured) == 3
    assert captured[0] is daemon._host_channel_policy
    assert captured[1] is captured[0] and captured[2] is captured[0]


def test_run_wires_web_and_batch_crawlers_to_shared_policy():
    import inspect
    from main import NewsRadarDaemon
    init_src = inspect.getsource(NewsRadarDaemon.__init__)
    assert "HostChannelPolicy()" in init_src
    run_src = inspect.getsource(NewsRadarDaemon.run)
    assert run_src.count("host_policy=self._host_channel_policy") >= 2
    assert "crawler = Crawler(" in run_src and "batch_crawler = Crawler(" in run_src
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_main_daemon.py::test_daemon_shares_host_policy_across_jobs`
Expected: FAIL

- [ ] **Step 3: 实现与文档同步**

- `main.py`：import `HostChannelPolicy`；`__init__` 设 `self._host_channel_policy = HostChannelPolicy()`；`_crawl_job`/`_sync_job`/`_image_update_job` 构造 `Crawler(..., host_policy=self._host_channel_policy)`；`run()` 中 Web `crawler` 与 `batch_crawler` 也以同一关键字传入 `host_policy=self._host_channel_policy`。
- 同步 `docs/crawler.md`：移除静态域名唯一路由/旧 `resolve_channel` 值描述，写 `DownloadRequest.type`、`HostChannelPolicy` 种子精确匹配、粘性学习、`clear_browser_first`、HTTP→browser 升级（`waf_challenge` 学 host / `parse_empty` 只升 URL）、WAF 2xx 严格判据、`waf_request_interval` 仍 3s、错误分类、SSL 新 session 重试、`proxy_bypass_hosts` 与 `trust_env=False` 副作用、`fetch-stats` 只统计 content/image 任务行。
- 同步 `docs/storage.md`：记录 `failed_tasks.context.error_kind` 取值、`mark_failure_retried(..., error_kind=...)` 行为、不新增 `feed_fetch` 行、`fetch-stats` 只读聚合口径。
- 同步 `CLAUDE.md` 对应条目（下载器路由、WAF lane、错误处理/失败任务说明）；`config/README.md` 写 `proxy_bypass_hosts` 默认值与副作用；确保文档不含过时的 5s/自适应/feed_fetch/`waf_browser` 文案。

- [ ] **Step 4: 全量测试回归**

Run: `uv run pytest -q tests/test_downloader_errors.py tests/test_downloader.py tests/test_downloader_waf.py tests/test_crawler_crawl4ai.py tests/test_crawler_content_pipeline.py tests/test_crawler_stop.py tests/test_crawler_escalation.py tests/test_failure_retry.py tests/test_image_update.py tests/test_fetch_stats.py tests/test_config.py tests/test_main_daemon.py`
Expected: PASS

然后：`uv run pytest -q`
Expected: PASS（若遇到需要真实 PostgreSQL/docker 的既有集成测试不可跑，记录具体用例与原因，不跳过声称通过）

- [ ] **Step 5: Commit**

```bash
git add main.py tests/test_main_daemon.py docs/crawler.md docs/storage.md CLAUDE.md config/README.md
git commit -m "feat(daemon): share host channel policy and sync source stability docs"
```

---

### 附：提交 PR 前自检（实施者执行，不另行改范围）

- [ ] `git log --oneline` 能看到 Task 0–8 的提交；工作区无未预期改动。
- [ ] 确认未修改 `news/fetcher/*`、`news/fetcher/runner.py`、`utils.py::http_get_with_retry` 行为；既有 RSS/NewsNow 测试保持通过。
- [ ] 确认 `DownloadResponse(error="stopped")`、`error="WAF challenge detected"`、`browser lane start failed: ...` 精确文案未变。
- [ ] 报告中写明：改了哪些文件、各测试命令与结果、未验证项（真实 PG/docker 集成测试、真实外部 WAF/SSL 行为、`fetch-stats` 实库查询等）。
