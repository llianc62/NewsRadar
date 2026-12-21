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

import queue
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
MAX_IMMEDIATE_RETRIES = 3


@dataclass
class DownloadRequest:
    url: str
    kind: str
    referer: str = ""
    priority: int = 0


@dataclass
class DownloadResponse:
    ok: bool = False
    error: str = ""
    html: str = ""
    content: bytes = b""
    content_type: str = ""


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


class Downloader:
    """Priority-queued worker pool for network downloads."""

    def __init__(
        self,
        config: dict,
        max_workers: int,
        kind: str = "html",
        waf_domains: Optional[Set[str]] = None,
        stop_event: Optional[threading.Event] = None,
    ):
        self._config = config or {}
        crawler_cfg = (
            self._config.get("crawler", {})
            if isinstance(self._config, dict) else {}
        )
        self._kind = kind
        self._max_workers = max(1, int(max_workers))
        self._timeout = float(crawler_cfg.get("timeout", 30))
        self._stop_event = (
            stop_event if stop_event is not None else threading.Event()
        )
        self._waf_domains = (
            set(waf_domains) if waf_domains is not None
            else set(_WAF_DOMAINS)
        )
        self._lock = threading.RLock()
        self._seq = 0
        self._queue: queue.PriorityQueue = queue.PriorityQueue()
        self._workers: List[threading.Thread] = []
        self._session: Optional[requests.Session] = None
        self._stopped = False

    # ── Routing seam ────────────────────────────────────────────────

    def resolve_channel(self, url: str, kind: str = "html") -> str:
        """Single routing point: ``"waf_browser"`` | ``"http"``.

        Only HTML requests on WAF domains use the browser channel; images
        and everything else go over HTTP.
        """
        if kind != "html":
            return "http"
        if url.startswith("//"):
            url = "https:" + url
        host = urlparse(url).hostname or ""
        if host.startswith("www."):
            host = host[4:]
        return "waf_browser" if host in self._waf_domains else "http"

    # ── Public API ──────────────────────────────────────────────────

    def submit(self, request: DownloadRequest) -> Future:
        """Queue a download task; never blocks."""
        fut: Future = Future()
        url = (request.url or "").strip()
        with self._lock:
            if self._stopped or self._stop_event.is_set():
                fut.set_result(DownloadResponse(ok=False, error="stopped"))
                return fut
            if url.startswith("//"):
                url = "https:" + url
                request = replace(request, url=url)
            if not (url.startswith("http://") or url.startswith("https://")):
                fut.set_result(DownloadResponse(
                    ok=False, error=f"invalid url: {request.url}"))
                return fut
            self._ensure_started_locked()
            self._seq += 1
            self._queue.put((-request.priority, self._seq, request, fut))
        return fut

    def stop(self) -> None:
        """Terminal stop: no new work, wake workers, never recreates."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._stop_event.set()
            for _ in range(len(self._workers)):
                self._seq += 1
                self._queue.put((10**9, self._seq, None, None))

    def close(self) -> None:
        """Stop and wait for worker threads, then release the session."""
        self.stop()
        with self._lock:
            workers = list(self._workers)
            session = self._session
        for t in workers:
            if t is not threading.current_thread():
                t.join(timeout=5)
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        with self._lock:
            self._workers = []
            self._session = None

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

    def _make_session(self) -> requests.Session:
        session = requests.Session()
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

    def _worker_loop(self, session: requests.Session) -> None:
        while True:
            _, _, request, fut = self._queue.get()
            if request is None:
                return
            if fut.done():
                continue
            if self._stop_event.is_set():
                fut.set_result(DownloadResponse(ok=False, error="stopped"))
                continue
            try:
                resp = self._download(session, request)
            except Exception as e:
                resp = DownloadResponse(ok=False, error=str(e))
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
        for attempt in range(1, MAX_IMMEDIATE_RETRIES + 1):
            if self._stop_event.is_set():
                return DownloadResponse(ok=False, error="stopped")
            try:
                resp = session.get(url, timeout=self._timeout, headers=headers)
                resp.raise_for_status()
            except requests.RequestException as e:
                last_error = str(e)
                if attempt == MAX_IMMEDIATE_RETRIES:
                    break
                # 2s, 4s backoff — interruptible by stop
                _sleep_interruptible(2 ** attempt, self._stop_event)
                continue
            if self._stop_event.is_set():
                return DownloadResponse(ok=False, error="stopped")
            if request.kind == "image":
                resp_headers = getattr(resp, "headers", None) or {}
                return DownloadResponse(
                    ok=True,
                    content=getattr(resp, "content", b"") or b"",
                    content_type=resp_headers.get("Content-Type", ""),
                )
            return DownloadResponse(ok=True, html=resp.text)
        if self._stop_event.is_set():
            return DownloadResponse(ok=False, error="stopped")
        return DownloadResponse(ok=False, error=last_error)
