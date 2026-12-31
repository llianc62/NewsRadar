# coding=utf-8
"""Unified Downloader — WorkerPool for HTML / image network tasks.

One class serves both pipelines (each with its own instance and pool):

* main content pipeline — ``kind="html"`` (WAF domains use browser lanes)
* image update pipeline — ``kind="image"`` (HTTP only)

Network I/O is queued as atomic ``DownloadRequest`` tasks; parsing / saving
/ persistence run as continuations in the completing worker after all
internal locks are released.  ``crawl4ai`` is imported lazily inside the
WAF browser lane only, so importing this module never loads it.
"""

from __future__ import annotations

import asyncio
import os
import queue
import random
import re
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

_WAF_DOMAINS: frozenset[str] = frozenset(
    {"xueqiu.com", "huxiu.com", "juejin.cn", "36kr.com"})
_WAF_CHALLENGE_SIGNS = (
    "aliyun_waf_aa", "滑动验证",
    "Access Verification", "slide to complete",
    "__waf_verification_challenge", "正在进行安全检测",
)
_WAF_STATUS_CODES = frozenset({403, 412, 429, 503})
_WAF_STRONG_COOKIE_SIGNS = ("acw_sc__v2", "__jsluid_s", "__jsl_clearance")
_SCRIPT_STYLE_RE = re.compile(r"<script\b.*?</script>|<style\b.*?</style>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_TITLE_META_SCRIPT_RE = re.compile(
    r"<title\b.*?</title>|<meta\b[^>]*>|<script\b(?![^>]*\bsrc\s*=)[^>]*>.*?</script>",
    re.I | re.S)
MAX_IMMEDIATE_RETRIES = 3
# Task priorities (higher runs first): HTML content high, images low
PRIORITY_HIGH = 10
PRIORITY_LOW = 0


def classify_request_error(exc: BaseException) -> str:
    """Map a requests exception to a stable ``error_kind``."""
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy_error"
    if isinstance(exc, requests.exceptions.InvalidURL):
        return "invalid_url"
    if isinstance(exc, requests.exceptions.SSLError):
        text = str(exc)
        if "EOF" in text or "UNEXPECTED_EOF" in text or "SSLEOFError" in text:
            return "ssl_eof"
        return "ssl_error"
    if isinstance(exc, requests.exceptions.Timeout):
        return "timeout"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "connection_error"
    return "unknown"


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


def looks_like_waf_challenge(html: str) -> bool:
    """Strict WAF challenge page check.

    A sign in the visible body only counts when the visible text is tiny;
    a sign inside title/meta/script counts even in a long document.
    """
    html = html or ""
    matched = [s for s in _WAF_CHALLENGE_SIGNS if s in html]
    if not matched:
        return False
    structured = " ".join(
        m.group(0) for m in _TITLE_META_SCRIPT_RE.finditer(html))
    if any(s in structured for s in matched):
        return True
    visible = _TAG_RE.sub(" ", _SCRIPT_STYLE_RE.sub(" ", html))
    visible = " ".join(visible.split())
    return len(visible) < 200


def _header_text(headers: Any) -> str:
    if not headers:
        return ""
    if hasattr(headers, "items"):
        try:
            return " ".join(f"{k}: {v}" for k, v in headers.items())
        except Exception:
            return str(headers)
    return str(headers)


def looks_like_waf_response(
    status: Optional[int],
    headers: Any,
    body: str,
) -> bool:
    """Decide whether an HTTP response is a WAF challenge page."""
    body = body or ""
    effective = 200 if status is None else status
    if 200 <= effective < 400:
        return looks_like_waf_challenge(body)
    if effective not in _WAF_STATUS_CODES:
        return False
    if looks_like_waf_challenge(body):
        return True
    header_text = _header_text(headers).lower()
    return any(sign in header_text for sign in _WAF_STRONG_COOKIE_SIGNS)


def _bare_host(url_or_host: str) -> str:
    """Normalize a URL or bare hostname: lowercase, strip one leading ``www.``.

    Accepts a full URL (scheme or protocol-relative) or a bare hostname
    (with optional port); path-bearing scheme-less strings are not parsed.
    """
    raw = (url_or_host or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        host = urlparse("https:" + raw).hostname or ""
    elif "://" in raw:
        host = urlparse(raw).hostname or ""
    else:
        host = raw.split(":", 1)[0]
    host = host.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


class HostChannelPolicy:
    """Per-process sticky HTTP/browser routing policy.

    Static ``seed_domains`` are always browser-first; hosts learned from
    WAF hard signals are browser-first for the lifetime of the process.
    """

    def __init__(self, seed_domains: Any = _WAF_DOMAINS):
        self._lock = threading.Lock()
        self._seed = {_bare_host(d) for d in seed_domains if _bare_host(d)}
        self._learned: Set[str] = set()

    def is_browser_first(self, url_or_host: str) -> bool:
        host = _bare_host(url_or_host)
        if not host:
            return False
        with self._lock:
            return host in self._seed or host in self._learned

    def mark_browser_first(self, url_or_host: str) -> None:
        host = _bare_host(url_or_host)
        if not host:
            return
        with self._lock:
            self._learned.add(host)

    def clear_browser_first(self, url_or_host: str) -> None:
        host = _bare_host(url_or_host)
        if not host:
            return
        with self._lock:
            self._learned.discard(host)

    def lane_key(self, url_or_host: str) -> str:
        return _bare_host(url_or_host)


def _normalize_bypass_hosts(value: Any) -> List[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return ["csrc.gov.cn"]
    hosts: List[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        raw = item.strip()
        if not raw:
            continue
        if raw.startswith("//"):
            host = urlparse("https:" + raw).hostname or ""
        elif "://" in raw:
            host = urlparse(raw).hostname or ""
        else:
            host = raw.split("/", 1)[0].split(":", 1)[0]
        host = host.strip().lower()
        if host.startswith("www."):
            host = host[4:]
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _browser_kwargs() -> Dict[str, Any]:
    return dict(
        browser_type="undetected",
        headless=True,
        # 阿里云 WAF 按浏览器会话(profile/cookie)拉黑：每页回收并重启浏览器进程，
        # 避免后续文章复用同一会话命中滑块挑战。
        max_pages_before_recycle=1,
        extra_args=[
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ],
    )


@dataclass
class DownloadRequest:
    url: str
    kind: str
    referer: str = ""
    priority: int = 0
    type: str = "auto"


@dataclass
class DownloadResponse:
    ok: bool = False
    error: str = ""
    html: str = ""
    content: bytes = b""
    content_type: str = ""
    error_kind: str = ""


def _sleep_interruptible(
    seconds: float,
    stop_event: Optional[threading.Event],
) -> None:
    """Sleep *seconds*, waking immediately when *stop_event* is set."""
    if stop_event is not None:
        stop_event.wait(seconds)
    else:
        time.sleep(seconds)


def _hook_response_encoding(response, *args, **kwargs):
    """Fix encoding when the server omits charset (RFC 2616 ISO-8859-1)."""
    if response.encoding == "ISO-8859-1":
        response.encoding = response.apparent_encoding
    return response


class _WafLane:
    """Per-domain browser lane: own queue, worker, event loop, browser.

    One lane handles one WAF domain serially (concurrency 1) with its own
    minimum request interval and retry budget; different domains run in
    parallel.  Lane state is ``starting | ready | failed`` with
    ``start_error`` capturing the real startup failure.
    """

    def __init__(self, downloader: "Downloader", domain: str):
        self._downloader = downloader
        self.domain = domain
        self.status = "starting"
        self.start_error = ""
        self._lock = threading.Lock()
        self._accepting = True
        self._stopped = False
        self._queue: queue.Queue = queue.Queue()
        self._start_done = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._crawler: Any = None
        self._last_request_ts = 0.0
        self._loop_thread = threading.Thread(
            target=self._run_loop, name=f"waf-lane-loop-{domain}", daemon=True)
        self._worker_thread = threading.Thread(
            target=self._run_worker, name=f"waf-lane-{domain}", daemon=True)

    def start(self) -> None:
        self._loop_thread.start()
        self._worker_thread.start()

    def _stopping(self) -> bool:
        return self._stopped or self._downloader._stopping()

    def submit(self, request: DownloadRequest, fut: Future) -> None:
        error = ""
        error_kind = ""
        with self._lock:
            if self._stopped or self._downloader._stopping():
                error = "stopped"
                error_kind = "stopped"
            elif self.status == "failed":
                error = f"browser lane start failed: {self.start_error}"
                error_kind = "browser_start_failed"
            elif not self._accepting:
                error = "stopped"
                error_kind = "stopped"
            else:
                self._queue.put((request, fut))
                return
        if not fut.done():
            fut.set_result(
                DownloadResponse(ok=False, error=error, error_kind=error_kind))

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._accepting = False
            pending = self._drain_locked()
            self._queue.put((None, None))
        for _, fut in pending:
            if not fut.done():
                fut.set_result(DownloadResponse(
                    ok=False, error="stopped", error_kind="stopped"))
        self._start_done.set()
        self._close_browser()
        self._stop_loop()

    def join(self, timeout: float = 5.0) -> None:
        for t in (self._worker_thread, self._loop_thread):
            if t is not None and t is not threading.current_thread():
                t.join(timeout=timeout)

    def _drain_locked(self) -> list:
        pending = []
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item[0] is not None:
                pending.append(item)
        return pending

    # ── event loop / browser thread ─────────────────────────────────

    def _run_loop(self) -> None:
        if self._stopping():
            self._start_done.set()
            return
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        crawler = None
        try:
            os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")
            from crawl4ai import AsyncWebCrawler, BrowserConfig
            crawler = AsyncWebCrawler(config=BrowserConfig(**_browser_kwargs()))
            loop.run_until_complete(crawler.start())
        except Exception as e:
            if not self._stopping():
                with self._lock:
                    self.status = "failed"
                    self.start_error = str(e) or e.__class__.__name__
                    self._accepting = False
            self._start_done.set()
            try:
                loop.close()
            except Exception:
                pass
            return
        self._crawler = crawler
        if self._stopping():
            try:
                loop.run_until_complete(crawler.close())
            except Exception:
                self._downloader._force_stop_crawl4ai_driver(crawler, loop)
            self._crawler = None
            self._start_done.set()
            try:
                loop.close()
            except Exception:
                pass
            return
        with self._lock:
            if self.status == "starting":
                self.status = "ready"
        self._start_done.set()
        loop.run_forever()
        try:
            loop.close()
        except Exception:
            pass

    # ── worker thread ───────────────────────────────────────────────

    def _run_worker(self) -> None:
        self._start_done.wait()
        if self._stopping():
            self._finish_pending("stopped", "stopped")
            return
        if self.status == "failed":
            self._finish_pending(
                f"browser lane start failed: {self.start_error}",
                "browser_start_failed")
            return
        while True:
            request, fut = self._queue.get()
            if request is None:
                return
            if fut.done():
                continue
            if self._stopping():
                if not fut.done():
                    fut.set_result(DownloadResponse(
                        ok=False, error="stopped", error_kind="stopped"))
                continue
            try:
                resp = self._download_browser(request)
            except Exception as e:
                resp = DownloadResponse(
                    ok=False, error=str(e) or e.__class__.__name__,
                    error_kind="browser_error")
            if not fut.done():
                fut.set_result(resp)

    def _finish_pending(self, error: str, error_kind: str) -> None:
        with self._lock:
            pending = self._drain_locked()
        for _, fut in pending:
            if not fut.done():
                fut.set_result(DownloadResponse(
                    ok=False, error=error, error_kind=error_kind))

    def _download_browser(self, request: DownloadRequest) -> DownloadResponse:
        downloader = self._downloader
        max_retry = max(1, int(downloader._crawler_cfg.get("max_retry", 3)))
        last_error = "crawl4ai fetch failed"
        last_kind = "browser_error"
        for attempt in range(1, max_retry + 1):
            if self._stopping():
                return DownloadResponse(
                    ok=False, error="stopped", error_kind="stopped")
            if self.status == "failed":
                return DownloadResponse(
                    ok=False,
                    error=f"browser lane start failed: {self.start_error}",
                    error_kind="browser_start_failed")
            if self._crawler is None:
                return DownloadResponse(
                    ok=False, error="crawl4ai fetch failed",
                    error_kind="browser_error")
            from crawl4ai import CrawlerRunConfig
            run_config = CrawlerRunConfig(
                magic=True,
                simulate_user=True,
                override_navigator=True,
                page_timeout=int(downloader._timeout * 1000),
            )
            self._throttle()
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    self._crawler.arun(url=request.url, config=run_config),
                    self._loop,
                )
                result = fut.result(timeout=downloader._timeout + 30)
            except Exception as e:
                last_error = str(e) or e.__class__.__name__
                last_kind = "browser_error"
                if attempt < max_retry:
                    self._recycle_browser()
                continue
            if self._stopping():
                return DownloadResponse(
                    ok=False, error="stopped", error_kind="stopped")
            if not getattr(result, "success", False):
                last_error = (
                    getattr(result, "error_message", "")
                    or "crawl4ai fetch failed")
                last_kind = "browser_error"
                if attempt < max_retry:
                    self._recycle_browser()
                continue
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
            last_error = "WAF challenge detected"
            last_kind = "waf_challenge"
            if attempt < max_retry:
                self._recycle_browser()
        return DownloadResponse(ok=False, error=last_error, error_kind=last_kind)

    @staticmethod
    def _looks_like_waf_challenge(html: str) -> bool:
        return looks_like_waf_challenge(html)

    def _throttle(self) -> None:
        interval = float(
            self._downloader._crawler_cfg.get("waf_request_interval", 3) or 0)
        if interval <= 0:
            return
        now = time.monotonic()
        if self._last_request_ts:
            wait = interval - (now - self._last_request_ts) + random.uniform(0, 1)
            if wait > 0:
                self._downloader._wait(wait)
        self._last_request_ts = time.monotonic()

    def _recycle_browser(self) -> None:
        if self._stopping():
            return
        self._close_browser()
        if self._stopping():
            return
        crawler = None
        try:
            os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")
            from crawl4ai import AsyncWebCrawler, BrowserConfig
            crawler = AsyncWebCrawler(config=BrowserConfig(**_browser_kwargs()))
            fut = asyncio.run_coroutine_threadsafe(crawler.start(), self._loop)
            fut.result(timeout=120)
        except Exception as e:
            with self._lock:
                self.status = "failed"
                self.start_error = str(e) or e.__class__.__name__
                self._accepting = False
            return
        self._crawler = crawler

    def _close_browser(self) -> None:
        crawler = self._crawler
        loop = self._loop
        self._crawler = None
        if crawler is None or loop is None or loop.is_closed():
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(crawler.close(), loop)
            fut.result(timeout=30)
        except Exception:
            # close() 卡在坏浏览器上时兜底回收 playwright driver
            self._downloader._force_stop_crawl4ai_driver(crawler, loop)

    def _stop_loop(self) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        t = self._loop_thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=10)


class Downloader:
    """Priority-queued worker pool for network downloads."""

    def __init__(
        self,
        config: dict,
        max_workers: int,
        kind: str = "html",
        waf_domains: Optional[Set[str]] = None,
        stop_event: Optional[threading.Event] = None,
        host_policy: Optional[HostChannelPolicy] = None,
    ):
        self._config = config or {}
        crawler_cfg = (
            self._config.get("crawler", {})
            if isinstance(self._config, dict) else {}
        )
        self._crawler_cfg = crawler_cfg
        self._kind = kind
        self._max_workers = max(1, int(max_workers))
        self._timeout = float(crawler_cfg.get("timeout", 30))
        # stop() only sets the private event; an injected/shared event
        # (e.g. daemon scheduler.stop_event) is read-only so stopping one
        # Crawler round never poisons subsequent rounds.
        self._own_stop_event = threading.Event()
        self._shared_stop_event = stop_event
        self._host_policy = (
            host_policy if host_policy is not None else HostChannelPolicy(
                seed_domains=waf_domains if waf_domains is not None
                else _WAF_DOMAINS)
        )
        self._proxy_bypass_hosts = _normalize_bypass_hosts(
            crawler_cfg.get("proxy_bypass_hosts", ["csrc.gov.cn"]))
        self._lock = threading.RLock()
        self._seq = 0
        self._queue: queue.PriorityQueue = queue.PriorityQueue()
        self._workers: List[threading.Thread] = []
        self._lanes: Dict[str, _WafLane] = {}
        self._session: Optional[requests.Session] = None
        self._direct_session: Optional[requests.Session] = None
        self._stopped = False

    # ── Stop state ──────────────────────────────────────────────────

    def _stopping(self) -> bool:
        return (
            self._own_stop_event.is_set()
            or (self._shared_stop_event is not None
                and self._shared_stop_event.is_set())
        )

    def _wait(self, seconds: float) -> None:
        """Sleep up to *seconds*, waking on private or shared stop."""
        if self._shared_stop_event is None:
            _sleep_interruptible(seconds, self._own_stop_event)
            return
        deadline = time.monotonic() + max(0.0, seconds)
        while not self._stopping():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._own_stop_event.wait(min(remaining, 0.05))

    # ── Routing seam ────────────────────────────────────────────────

    def resolve_channel(
        self,
        url: str,
        kind: str = "html",
        requested: str = "auto",
    ) -> str:
        """Single routing point: ``"browser"`` | ``"http"``."""
        if kind != "html":
            return "http"
        if requested == "http":
            return "http"
        if requested == "browser":
            return "browser"
        if requested != "auto":
            raise ValueError(f"invalid request type: {requested}")
        return "browser" if self._host_policy.is_browser_first(url) else "http"

    # ── Public API ──────────────────────────────────────────────────

    def submit(self, request: DownloadRequest) -> Future:
        """Queue a download task; never blocks."""
        fut: Future = Future()
        url = (request.url or "").strip()
        with self._lock:
            if self._stopped or self._stopping():
                fut.set_result(DownloadResponse(
                    ok=False, error="stopped", error_kind="stopped"))
                return fut
            if url.startswith("//"):
                url = "https:" + url
                request = replace(request, url=url)
            if not (url.startswith("http://") or url.startswith("https://")):
                fut.set_result(DownloadResponse(
                    ok=False, error=f"invalid url: {request.url}",
                    error_kind="invalid_url"))
                return fut
            channel = self.resolve_channel(url, request.kind, request.type)
            if channel == "browser":
                domain = self._host_policy.lane_key(url)
                lane = self._lanes.get(domain)
                if lane is None:
                    lane = _WafLane(self, domain)
                    lane.start()
                    self._lanes[domain] = lane
            else:
                lane = None
                self._ensure_started_locked()
                self._seq += 1
                self._queue.put((-request.priority, self._seq, request, fut))
        if lane is not None:
            lane.submit(request, fut)
        return fut

    def stop(self) -> None:
        """Terminal stop: no new work, wake workers, never recreates."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._own_stop_event.set()
            lanes = list(self._lanes.values())
            for _ in range(len(self._workers)):
                self._seq += 1
                self._queue.put((10**9, self._seq, None, None))
        for lane in lanes:
            try:
                lane.stop()
            except Exception:
                pass

    def close(self) -> None:
        """Stop and wait for worker threads, then release the session."""
        self.stop()
        with self._lock:
            workers = list(self._workers)
            lanes = list(self._lanes.values())
            sessions = [s for s in (self._session, self._direct_session)
                        if s is not None]
        for t in workers:
            if t is not threading.current_thread():
                t.join(timeout=5)
        for lane in lanes:
            lane.join()
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass
        with self._lock:
            self._workers = []
            self._session = None
            self._direct_session = None

    def _force_stop_crawl4ai_driver(self, crawler: Any, loop: Any) -> None:
        """Best-effort: stop the crawl4ai playwright driver after close() hung."""
        pw = None
        try:
            pw = crawler.crawler_strategy.browser_manager.playwright
        except Exception:
            pw = None
        if pw is None or not hasattr(pw, "stop"):
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(pw.stop(), loop)
            fut.result(timeout=10)
        except Exception:
            pass

    # ── Internals ───────────────────────────────────────────────────

    def _ensure_started_locked(self) -> None:
        if self._workers:
            return
        session = self._make_session()
        self._session = session
        for i in range(self._max_workers):
            t = threading.Thread(
                target=self._worker_loop, args=(session,),
                name=f"downloader-{self._kind}-{i}", daemon=True,
            )
            t.start()
            self._workers.append(t)

    def _make_session(self, trust_env: bool = True) -> requests.Session:
        session = requests.Session()
        session.trust_env = trust_env
        adapter = HTTPAdapter(
            pool_maxsize=self._max_workers,
            pool_connections=self._max_workers,
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko)"
            ),
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        session.hooks["response"].append(_hook_response_encoding)
        return session

    def _bypass_proxy(self, url: str) -> bool:
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return False
        for d in self._proxy_bypass_hosts:
            if host == d or host.endswith("." + d):
                return True
        return False

    def _session_for_url(
        self,
        url: str,
        normal_session: requests.Session,
    ) -> requests.Session:
        if not self._bypass_proxy(url):
            return normal_session
        with self._lock:
            if self._direct_session is None:
                self._direct_session = self._make_session(trust_env=False)
            return self._direct_session

    def _worker_loop(self, session: requests.Session) -> None:
        while True:
            _, _, request, fut = self._queue.get()
            if request is None:
                return
            if fut.done():
                continue
            if self._stopping():
                fut.set_result(DownloadResponse(
                    ok=False, error="stopped", error_kind="stopped"))
                continue
            try:
                resp = self._download(session, request)
            except Exception as e:
                resp = DownloadResponse(
                    ok=False, error=str(e),
                    error_kind=classify_request_error(e))
            if not fut.done():
                fut.set_result(resp)

    def _download(
        self,
        session: requests.Session,
        request: DownloadRequest,
    ) -> DownloadResponse:
        return self._download_http(session, request)

    def _download_http(
        self,
        session: requests.Session,
        request: DownloadRequest,
    ) -> DownloadResponse:
        url = request.url
        headers = {"Referer": request.referer} if request.referer else None
        last_error = "HTTP request failed"
        last_kind = "unknown"
        use_fresh = False
        for attempt in range(1, MAX_IMMEDIATE_RETRIES + 1):
            if self._stopping():
                return DownloadResponse(
                    ok=False, error="stopped", error_kind="stopped")
            temp_session = None
            status = None
            if use_fresh:
                temp_session = self._make_session(
                    trust_env=not self._bypass_proxy(url))
                req_session = temp_session
                use_fresh = False
            else:
                req_session = self._session_for_url(url, session)
            try:
                resp = req_session.get(
                    url, timeout=self._timeout, headers=headers)
                status = getattr(resp, "status_code", None)
                if request.kind != "image":
                    text = getattr(resp, "text", "") or ""
                    waf_headers = getattr(resp, "headers", None) or {}
                    cookies = getattr(resp, "cookies", None)
                    if cookies:
                        merged = dict(waf_headers) if hasattr(waf_headers, "items") else {}
                        try:
                            merged.update(
                                {f"cookie_{k}": v for k, v in cookies.items()})
                        except Exception:
                            pass
                        waf_headers = merged
                    if looks_like_waf_response(status, waf_headers, text):
                        return DownloadResponse(
                            ok=False, error="WAF challenge detected",
                            error_kind="waf_challenge")
                resp.raise_for_status()
            except requests.exceptions.HTTPError as e:
                last_error = str(e)
                last_kind = classify_http_status(status)
                if last_kind == "unknown":
                    last_kind = classify_request_error(e)
            except requests.RequestException as e:
                last_error = str(e)
                last_kind = classify_request_error(e)
            else:
                if self._stopping():
                    return DownloadResponse(
                        ok=False, error="stopped", error_kind="stopped")
                if request.kind == "image":
                    resp_headers = getattr(resp, "headers", None) or {}
                    return DownloadResponse(
                        ok=True,
                        content=getattr(resp, "content", b"") or b"",
                        content_type=resp_headers.get("Content-Type", ""),
                    )
                return DownloadResponse(ok=True, html=text)
            finally:
                if temp_session is not None:
                    try:
                        temp_session.close()
                    except Exception:
                        pass
            if last_kind in ("http_not_found", "http_blocked"):
                break
            if attempt == MAX_IMMEDIATE_RETRIES:
                break
            if last_kind == "ssl_eof":
                use_fresh = True
                delay = 2 ** attempt + random.uniform(0, 1)
            else:
                delay = 2 ** attempt
            # 2s, 4s backoff — interruptible by private or shared stop
            self._wait(delay)
        if self._stopping():
            return DownloadResponse(
                ok=False, error="stopped", error_kind="stopped")
        return DownloadResponse(
            ok=False, error=last_error, error_kind=last_kind)
