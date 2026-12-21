# coding=utf-8
"""News crawler — fetch, content enrichment, and storage.

Provides the :class:`Crawler` class with two public entry points:

* ``fetch(url, output_style)`` — grab a single URL, parse content, save.
* ``fetch_all(with_content, output_style)`` — full pipeline from all configured
  sources (NewsNow API + RSS), optionally enriching with article body.

Both persist to the target backend automatically when *output_style*
is :attr:`OutputStyle.SQLITE` or :attr:`OutputStyle.POSTGRESQL`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import random
import re
import threading
import time
import requests
from requests.adapters import HTTPAdapter

from enum import Enum
from urllib.parse import unquote, urlparse
from typing import Any, Dict, List, Optional, Sequence, Tuple
from concurrent.futures import Future, ThreadPoolExecutor, wait

from news.fetcher import NewsnowFetcher, RssFetcher
from news.parser import registry as parser
from news.images import ImageProcessor
from news.models import NewsData, NewsItem
from news.downloader import (
    DownloadRequest, DownloadResponse, Downloader,
    PRIORITY_HIGH, PRIORITY_LOW,
)
from storage.files import FileStorage, LocalStorage, S3Storage
from utils import (
    format_date_today, format_datetime_now, format_time_now, sanitize_filename,
    get_configured_time, http_get_with_retry, clean_url,
)


def _item_get(item: Any, key: str, default: Any = None) -> Any:
    """Read an item field from either a dict or a NewsItem."""
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


class OutputStyle(Enum):
    MARKDOWN = "markdown"
    HTML = "html"
    SQLITE = "sqlite"
    POSTGRESQL = "postgresql"


class StorageTarget(Enum):
    """Public enum for selecting the image storage backend.

    Used by :meth:`Crawler.fetch` so callers never access private members.
    """

    LOCAL = "local"
    RESOURCE = "resource"


class _MainArticle:
    __slots__ = ("item", "task_id", "state", "error", "persist_error",
                 "persist_attempted")

    def __init__(self, item: Any, task_id: Optional[int] = None):
        self.item = item
        self.task_id = task_id
        self.state = "new"  # new -> wait -> parse -> persisted/failed/stopped
        self.error = ""
        self.persist_error = False
        self.persist_attempted = False


class _MainBatch:
    def __init__(self, analyze: bool, output_style: OutputStyle):
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.pending = 0
        self.cancelled = False
        self.articles: List[_MainArticle] = []
        self.analyze = analyze
        self.output_style = output_style


_IMAGE_EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}


def _image_filename(url: str, content_type: str) -> str:
    """Derive a safe filename (and content-type extension) from an image URL."""
    ext = _IMAGE_EXT_MAP.get(content_type, ".jpg")
    _urlparse = urlparse(url if not url.startswith("//") else "https:" + url)
    path = unquote(_urlparse.path or "")
    name = path.rsplit("/", 1)[-1] if "/" in path else path
    name = re.sub(r"[^\w.\-]", "_", name)
    if not name:
        return hashlib.md5(url.encode()).hexdigest()[:12] + ext
    if "." not in name:
        return f"{name}{ext}"
    root, fext = name.rsplit(".", 1)
    fext = f".{fext.lower()}"
    if fext not in _IMAGE_EXT_MAP.values():
        fext = ext
    return f"{root}{fext}"

MAX_IMAGE_PROCESSOR_WORKERS = 20  # Limit for concurrent image downloads

_WAF_DOMAINS: frozenset[str] = frozenset({"xueqiu.com", "huxiu.com", "juejin.cn", "36kr.com"})

_DB_KEY_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _db_key_date(key: str) -> Optional[str]:
    """Extract ``YYYY-MM-DD`` from an S3 DB key.

    Handles both shard keys (``db/2026-11-30/103055.db``) and legacy
    daily keys (``db/2026-06-10.db``); returns None for other names.
    """
    m = _DB_KEY_DATE_RE.search(key)
    return m.group(1) if m else None


class Crawler:
    """News crawler — fetch, enrich, persist.

    Usage::

        crawler = Crawler(config)
        crawler.fetch("https://example.com", OutputStyle.MARKDOWN)
        news_data, tiers = crawler.fetch_all(
            with_content=True, output_style=OutputStyle.POSTGRESQL,
        )
    """

    def __init__(
        self,
        config: dict,
        pg_db: Any = None,
        stop_event: Optional[threading.Event] = None,
    ):
        self._config = config

        # 关闭信号（daemon 注入）：worker 线程在各检查点协作退出。
        # None = 独立脚本，无关闭语义。
        self._stop_event = stop_event

        cfg = config.get("crawler", {})
        self.max_workers = cfg.get("max_workers", 8)
        self.timeout = cfg.get("timeout", 30)
        self.max_retry = cfg.get("max_retry", 3)
        self.failure_retention_days = cfg.get("failure_retention_days", 7)

        # Retry batch size - one retry round processes at most this many
        # tasks per type, so a huge backlog cannot stall a crawl cycle.
        self.retry_batch_size = cfg.get("retry_batch_size", 200)

        # Minimum interval (seconds) between WAF browser requests, plus a
        # random jitter — flattens the per-cycle burst that triggers WAF
        # frequency based challenges.
        self.waf_request_interval = cfg.get("waf_request_interval", 3)

        # Base (minutes) for failed-task retry backoff; doubles each retry.
        # Prevents the hourly cycle from re-hammering the same backlog.
        self.retry_backoff_base_minutes = cfg.get(
            "retry_backoff_base_minutes", 60)

        self.parser = parser

        # Source tiers — built once from config, rarely changes
        self._source_tiers = self._build_source_tiers()

        # File storage — always local (markdown/html file output)
        storage_conf = config.get("storage", {})
        data_dir = storage_conf.get("local", {}).get("data_path", "output")
        self._local_storage = LocalStorage(data_dir)

        # Resource storage — S3 for images when configured, else local filesystem
        resource_cfg = storage_conf.get("resource", {})
        if any(resource_cfg.get(k) for k in (
            "endpoint_url", "bucket_name", "access_key_id", "secret_access_key"
        )):
            self._resource_storage: FileStorage = S3Storage(resource_cfg)
        else:
            self._resource_storage = self._local_storage

        # Thread pool (lazy)
        self._executor: Optional[ThreadPoolExecutor] = None

        # Downloader pools (lazy, Crawler-level; html and image isolated)
        self._main_downloader: Optional[Downloader] = None
        self._image_downloader: Optional[Downloader] = None
        self._source_runner: Any = None
        self.download_images = bool(cfg.get("download_images", True))
        self.image_max_workers = max(1, int(cfg.get("image_max_workers", 16)))

        # DB connections (lazy or injected)
        self._pg_db = pg_db
        self._sqlite: Any = None

        # HTTP session (lazy)
        self._session: Optional[requests.Session] = None

        # Image processor (lazy) — shared across fetch calls
        self._image_processor: Optional[ImageProcessor] = None

        # Analyzer (lazy) — shared analyzer instance
        self._analyzer: Any = None

        # Embedding client (lazy) — news_embeddings 写入用；
        # KNOWLEDGE_EMBEDDING_* 缺失时为 None（跳过向量写入，不阻塞抓取）
        self._embedding_client: Any = None
        self._embedding_checked: bool = False

        # Crawl4AI - async browser for WAF-protected sites.  Runs in a
        # dedicated background event loop thread; the AsyncWebCrawler
        # instance is reused across calls.
        self._crawl4ai_loop: Optional[asyncio.AbstractEventLoop] = None
        self._crawl4ai_loop_thread: Optional[threading.Thread] = None
        self._crawl4ai_crawler: Any = None
        self._last_crawl4ai_fetch_ts: float = 0.0
        self._crawl4ai_lock = threading.Lock()
        self._crawl4ai_arun_lock = threading.Lock()

        # 终态标记与清理权锁：stop() 之后一切懒创建拒绝新建
        self._stopped = False
        self._stop_lock = threading.Lock()

        # 并发安全：延迟资源 double-check 锁 + embedding 调用串行锁
        self._pg_lock = threading.Lock()
        self._sqlite_lock = threading.Lock()
        self._analyzer_lock = threading.Lock()
        self._embedding_lock = threading.RLock()

        # 专用单线程 Analyzer worker：agent 后端的 event loop / ChatOpenAI
        # 仅在此线程创建与调用，多个 continuation 提交任务并等待结果
        self._analyzer_queue: queue.Queue = queue.Queue()
        self._analyzer_worker_thread: Optional[threading.Thread] = None

    # ── Shutdown ─────────────────────────────────────────────────────

    def _stopping(self) -> bool:
        """是否已停止（stop() 终态或 daemon 关闭信号）。"""
        return self._stopped or (
            self._stop_event is not None and self._stop_event.is_set())

    # ── HTTP session ─────────────────────────────────────────────────

    @staticmethod
    def _hook_response_encoding(response, *args, **kwargs):
        """Response hook: correct encoding when the server omits charset.

        RFC 2616 §3.7.1 defaults to ISO-8859-1 when no charset is
        specified, but real-world sites serve UTF-8, GBK, and other
        encodings.  chardet (via ``apparent_encoding``) detects the real
        encoding and we apply it before ``resp.text`` is ever accessed.
        """
        if response.encoding == "ISO-8859-1":
            response.encoding = response.apparent_encoding
        return response

    def session(self) -> requests.Session:
        with self._stop_lock:
            if self._stopped:
                raise RuntimeError("Crawler stopped")
            if self._session is None:
                self._session = requests.Session()
                # 并发线程共享本 session，per-host 池必须 >= max_workers，
                # 否则同源批量抓取（如 nea 全指向 www.nea.gov.cn）连接用完即弃
                adapter = HTTPAdapter(pool_maxsize=self.max_workers,
                                      pool_connections=self.max_workers)
                self._session.mount("http://", adapter)
                self._session.mount("https://", adapter)
                self._session.headers.update({
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko)"
                    ),
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                })
                self._session.hooks["response"].append(self._hook_response_encoding)
            return self._session

    # ── Lazy resources ───────────────────────────────────────────────

    def _get_pg_db(self):
        if self._pg_db is not None:
            return self._pg_db
        with self._pg_lock:
            if self._pg_db is not None:
                return self._pg_db
            from storage.postgres import PostgreSQL
            pg = PostgreSQL(self._config["postgresql"])
            pg.connect()
            pg.init_schema()
            self._pg_db = pg
            return self._pg_db

    def _get_sqlite_db(self):
        if self._sqlite is not None:
            return self._sqlite
        with self._sqlite_lock:
            if self._sqlite is not None:
                return self._sqlite
            from storage.sqlite import Sqlite
            storage_conf = self._config.get("storage", {})
            data_dir = storage_conf.get("local", {}).get("data_path", "output")
            self._sqlite = Sqlite(
                data_dir=data_dir,
                timezone=self._config.get("app", {}).get("timezone", "Asia/Shanghai"),
            )
            return self._sqlite

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._stop_lock:
            if self._stopped:
                raise RuntimeError("Crawler stopped")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=self.max_workers)
            return self._executor

    def _get_image_processor(self) -> ImageProcessor:
        with self._stop_lock:
            if self._stopped:
                raise RuntimeError("Crawler stopped")
            if self._image_processor is None:
                self._image_processor = ImageProcessor(
                    max_workers=MAX_IMAGE_PROCESSOR_WORKERS,
                    stop_event=self._stop_event,
                )
            return self._image_processor

    def _get_analyzer(self):
        if self._analyzer is not None:
            return self._analyzer
        with self._analyzer_lock:
            if self._analyzer is not None:
                return self._analyzer
            from news.analyzer import create_analyzer
            try:
                db = self._get_pg_db()
            except Exception:
                db = None
            self._analyzer = create_analyzer(self._config, db=db)
            return self._analyzer

    # ── Dedicated single-thread analyzer worker ─────────────────────

    def _get_analyzer_worker(self) -> Optional[threading.Thread]:
        with self._stop_lock:
            t = self._analyzer_worker_thread
            if t is not None and t.is_alive():
                return t
            if self._stopped:
                return None
            t = threading.Thread(
                target=self._analyzer_worker_loop,
                name="crawler-analyzer", daemon=True,
            )
            self._analyzer_worker_thread = t
            t.start()
            return t

    def _analyzer_worker_loop(self) -> None:
        while True:
            task = self._analyzer_queue.get()
            if task is None:
                return
            items, done, box = task
            try:
                self._run_analyze_items(items)
            except BaseException as exc:
                box[0] = exc
            finally:
                done.set()

    def _stop_analyzer_worker(self) -> None:
        with self._stop_lock:
            t = self._analyzer_worker_thread
            self._analyzer_worker_thread = None
        if t is None:
            return
        self._analyzer_queue.put(None)
        if t is not threading.current_thread():
            t.join(timeout=5)

    def _build_source_tiers(self) -> dict:
        """Build ``{source_id: {tier, priority}}`` mapping from config."""
        tiers = {}
        for s in self._config.get("crawler", {}).get("newsnow", {}).get("sources", []):
            tiers[s["id"]] = {"tier": s.get("tier", 4), "priority": s.get("priority", 0)}
        for rss in self._config.get("crawler", {}).get("rss", {}).get("sources", []):
            if rss.get("enabled", True):
                tiers[rss["id"]] = {"tier": rss.get("tier", 3), "priority": rss.get("priority", 0)}
        tiers["manual"] = {"tier": 4, "priority": 0}
        return tiers

    # ═══════════════════════════════════════════════════════════════════
    # Public API
    # ═══════════════════════════════════════════════════════════════════

    # ── Downloader / SourceRunner (lazy, test seams) ────────────────

    def _get_source_runner(self):
        if self._source_runner is None:
            from news.fetcher.runner import SourceRunner
            self._source_runner = SourceRunner.from_config(
                self._config, stop_event=self._stop_event)
        return self._source_runner

    def _get_main_downloader(self) -> Downloader:
        with self._stop_lock:
            if self._stopped:
                raise RuntimeError("Crawler stopped")
            if self._main_downloader is None:
                self._main_downloader = Downloader(
                    self._config, max_workers=self.max_workers, kind="html",
                    waf_domains=_WAF_DOMAINS, stop_event=self._stop_event,
                )
            return self._main_downloader

    def _get_image_downloader(self) -> Downloader:
        with self._stop_lock:
            if self._stopped:
                raise RuntimeError("Crawler stopped")
            if self._image_downloader is None:
                self._image_downloader = Downloader(
                    self._config, max_workers=self.image_max_workers,
                    kind="image", waf_domains=frozenset(),
                    stop_event=self._stop_event,
                )
            return self._image_downloader

    # ═══════════════════════════════════════════════════════════════════
    # Public API
    # ═══════════════════════════════════════════════════════════════════

    def fetch(
        self,
        url: str,
        output_style: OutputStyle,
        with_content: bool = True,
    ) -> None:
        """Grab a single URL — download, parse, analyze, persist."""
        if self._stopping():
            raise RuntimeError("daemon is shutting down")
        url = clean_url(url)
        item = NewsItem(
            title="",
            source_id="manual",
            source_type="manual",
            source_name="人工添加",
            url=url,
        )

        downloader = self._get_main_downloader()
        try:
            resp = downloader.submit(
                DownloadRequest(url=url, kind="html", priority=PRIORITY_HIGH)
            ).result()
        except Exception as e:
            raise RuntimeError(f"页面下载失败: {e}") from e
        if not resp.ok:
            raise RuntimeError(f"页面下载失败: {resp.error or 'unknown error'}")

        result = self.parser.parse(item.source_id, resp.html, url)
        if not result:
            raise Exception(f"无法提取页面正文内容: {url}")
        self._apply_parse_result(item, result)
        if not with_content:
            item.content = ""

        self._analyze_items(item)
        self.persist(item, output_style=output_style)
        if output_style == OutputStyle.POSTGRESQL:
            self._persist_distilled([item])
            self._persist_embeddings([item])

    def fetch_all(
        self,
        output_style: OutputStyle,
        with_content: bool = False,
    ) -> dict:
        """Fetch all configured sources; with content, persist each article
        as soon as it is parsed (never waits for images)."""
        timezone = self._config["app"]["timezone"]
        date = format_date_today(timezone)
        time_str = format_time_now(timezone)
        print(f"=== Crawler === {date} {time_str}")

        if self._stopping():
            return {"total": 0, "hotlist": 0, "rss": 0,
                    "persisted": 0, "failed": 0}

        items = self._get_source_runner().fetch_all()
        if self._stopping():
            return {"total": 0, "hotlist": 0, "rss": 0,
                    "persisted": 0, "failed": 0}

        items = self._dedup_items_by_url(items)
        items = self._filter_existing_content_urls(items)

        result = {
            "total": len(items),
            "hotlist": sum(
                1 for it in items
                if _item_get(it, "source_type", "") == "hotlist"),
            "rss": sum(
                1 for it in items
                if _item_get(it, "source_type", "") == "rss"),
            "persisted": 0,
            "failed": 0,
        }

        if not with_content:
            self._analyze_items(*items)
            self.persist(*items, output_style=output_style)
            if output_style == OutputStyle.POSTGRESQL:
                self._persist_distilled(items)
                self._persist_embeddings(items)
            result["persisted"] = len(items)
            print(f"=== Fetch complete: {len(items)} items ===")
            return result

        articles = [_MainArticle(item) for item in items]
        batch = self._run_main_batch(
            articles, analyze=True, output_style=output_style)
        result["persisted"] = sum(
            1 for a in batch.articles if a.state == "persisted")
        result["failed"] = sum(
            1 for a in batch.articles if a.state == "failed")
        print(
            f"=== Fetch complete: {result['total']} items "
            f"(persisted={result['persisted']}, failed={result['failed']}) ==="
        )
        return result

    # ═══════════════════════════════════════════════════════════════════
    # Internal — dict <-> NewsItem boundary helpers
    # ═══════════════════════════════════════════════════════════════════

    def _dict_to_newsitem(self, row: Dict[str, Any]) -> NewsItem:
        tags_val = row.get("tags", [])
        if isinstance(tags_val, str):
            try:
                tags = json.loads(tags_val)
            except (json.JSONDecodeError, TypeError):
                tags = []
        elif isinstance(tags_val, list):
            tags = tags_val
        else:
            tags = []
        ranks_val = row.get("ranks", [])
        if isinstance(ranks_val, str):
            try:
                ranks = json.loads(ranks_val)
            except (json.JSONDecodeError, TypeError):
                ranks = []
        elif isinstance(ranks_val, list):
            ranks = ranks_val
        else:
            ranks = []
        sid = row.get("source_id", "manual") or "manual"
        ti = self._source_tiers.get(sid, {})
        tier = row.get("tier")
        if tier is None:
            tier = ti.get("tier", 4)
        priority = row.get("priority")
        if priority is None:
            priority = ti.get("priority", 0)
        return NewsItem(
            title=row.get("title", "") or "",
            source_id=sid,
            source_name=row.get("source_name", "") or "",
            source_type=row.get("source_type", "hotlist") or "hotlist",
            tier=tier,
            priority=priority,
            url=row.get("url", "") or "",
            mobile_url=row.get("mobile_url", "") or "",
            rank=row.get("rank", 0) or 0,
            guid=row.get("guid", "") or "",
            summary=row.get("summary", "") or "",
            content=row.get("content", "") or "",
            author=row.get("author", "") or "",
            category=row.get("category", "") or "",
            tags=tags,
            ranks=ranks,
            heat_score=row.get("heat_score", 0) or 0,
            sentiment_score=row.get("sentiment_score", 0) or 0,
            published_at=row.get("published_at", "") or "",
            crawled_at=(row.get("crawled_at", "")
                        or row.get("created_at", "") or ""),
        )

    def _writeback_newsitem(self, row: Dict[str, Any], item: NewsItem) -> None:
        for key in ("title", "content", "author", "published_at",
                    "summary", "category", "tags"):
            row[key] = getattr(item, key)

    def _apply_parse_result(self, item: Any, result: Dict[str, Any]) -> None:
        if isinstance(item, dict):
            item["title"] = result.get("title")
            item["author"] = result.get("author", "")
            item["published_at"] = result.get("published_at", "")
            item["summary"] = result.get("summary", "")
            item["category"] = result.get("category", "")
            item["tags"] = result.get("tags", [])
            item["content"] = result["markdown"]
        else:
            item.title = result.get("title")
            item.author = result.get("author", "")
            item.published_at = result.get("published_at", "")
            item.summary = result.get("summary", "")
            item.category = result.get("category", "")
            item.tags = result.get("tags", [])
            item.content = result["markdown"]

    # ═══════════════════════════════════════════════════════════════════
    # Internal — main content pipeline (immediate persist, no images)
    # ═══════════════════════════════════════════════════════════════════

    def _run_main_batch(
        self,
        articles: List[_MainArticle],
        *,
        analyze: bool,
        output_style: OutputStyle,
        is_retry: bool = False,
    ) -> _MainBatch:
        batch = _MainBatch(analyze, output_style)
        batch.articles = list(articles)
        if not batch.articles:
            return batch
        if self._stopping():
            with batch.cond:
                batch.cancelled = True
            for art in batch.articles:
                if art.state == "new":
                    art.state = "stopped"
            return batch

        downloader = None
        inline_articles: List[_MainArticle] = []
        for art in batch.articles:
            item = art.item
            url = _item_get(item, "url", "") or ""
            if url:
                if self._stopping():
                    with batch.cond:
                        batch.cancelled = True
                    art.state = "stopped"
                    continue
                with batch.cond:
                    if batch.cancelled:
                        art.state = "stopped"
                        continue
                    batch.pending += 1
                    art.state = "wait"
                if downloader is None:
                    try:
                        downloader = self._get_main_downloader()
                    except Exception as e:
                        print(f"[Crawler] main downloader unavailable: {e}")
                        with batch.cond:
                            batch.cancelled = True
                            batch.pending -= 1
                            batch.cond.notify_all()
                        art.state = "stopped"
                        continue
                try:
                    fut = downloader.submit(DownloadRequest(
                        url=url, kind="html", priority=PRIORITY_HIGH))
                except Exception as e:
                    fut = Future()
                    fut.set_result(DownloadResponse(
                        ok=False, error=str(e) or "submit failed"))
                fut.add_done_callback(
                    lambda f, a=art: self._on_main_download_done(
                        batch, a, f, is_retry))
            elif _item_get(item, "content"):
                art.state = "inline"
                inline_articles.append(art)
            else:
                art.state = "failed"
                art.error = "missing url and content"

        for art in inline_articles:
            if self._stopping():
                with batch.cond:
                    batch.cancelled = True
            with batch.cond:
                if batch.cancelled:
                    art.state = "stopped"
                    continue
                art.state = "inline"
            self._process_inline_article(batch, art, is_retry)

        with batch.cond:
            while batch.pending > 0 and not batch.cancelled:
                if self._stopping():
                    batch.cancelled = True
                    break
                batch.cond.wait(timeout=0.5)
            for art in batch.articles:
                if art.state in ("new", "wait"):
                    art.state = "stopped"
        return batch

    def _on_main_download_done(self, batch, art, fut, is_retry):
        try:
            with batch.lock:
                if batch.cancelled:
                    if art.state in ("wait", "parse"):
                        art.state = "stopped"
                    return
            try:
                resp = fut.result()
            except Exception as e:
                resp = DownloadResponse(ok=False, error=str(e) or "download failed")
            if self._stopping() or (not resp.ok and resp.error == "stopped"):
                with batch.lock:
                    if art.state in ("wait", "parse"):
                        art.state = "stopped"
                return
            with batch.lock:
                if batch.cancelled:
                    if art.state in ("wait", "parse"):
                        art.state = "stopped"
                    return
                art.state = "parse"
            if not resp.ok:
                self._handle_main_failure(
                    batch, art, resp.error or "HTML download failed", is_retry)
                return
            item = art.item
            result = self.parser.parse(
                _item_get(item, "source_id", "") or "", resp.html,
                _item_get(item, "url", "") or "",
            )
            if not result:
                print(f"[Crawler] No content extracted: {_item_get(item, 'url', '')}")
                self._handle_main_failure(
                    batch, art, "No content extracted", is_retry)
                return
            self._apply_parse_result(item, result)
            self._finish_parsed_article(batch, art, is_retry)
        except Exception as e:
            print(f"[Crawler] Main continuation error: {e}")
            with batch.lock:
                if art.state not in ("persisted", "stopped"):
                    art.state = "failed"
                if not art.error:
                    art.error = str(e) or "continuation error"
        finally:
            with batch.cond:
                batch.pending -= 1
                batch.cond.notify_all()

    def _handle_main_failure(self, batch, art, error: str, is_retry: bool) -> None:
        art.error = error
        if self._stopping():
            with batch.lock:
                if art.state != "persisted":
                    art.state = "stopped"
            return
        if is_retry or art.task_id is not None:
            if art.task_id is not None:
                try:
                    self._get_pg_db().mark_failure_retried(
                        art.task_id, error=error)
                except Exception as e:
                    print(f"[Crawler] mark_failure_retried error: {e}")
            with batch.lock:
                if art.state != "persisted":
                    art.state = "failed"
            return
        self._record_content_fetch_failure(art.item, error)
        if batch.analyze:
            try:
                self._analyze_items([art.item])
            except Exception as e:
                print(f"[Crawler] analyze error (failed article): {e}")
        try:
            self.persist(art.item, output_style=batch.output_style)
        except Exception as e:
            print(f"[Crawler] persist error (failed article): {e}")
        with batch.lock:
            if art.state != "persisted":
                art.state = "failed"

    def _process_inline_article(self, batch, art, is_retry: bool) -> None:
        if self._stopping():
            with batch.lock:
                art.state = "stopped"
            return
        try:
            self._finish_parsed_article(batch, art, is_retry)
        except Exception as e:
            print(f"[Crawler] Inline article error: {e}")
            with batch.lock:
                if art.state not in ("persisted", "stopped"):
                    art.state = "failed"
                if not art.error:
                    art.error = str(e) or "inline error"

    def _finish_parsed_article(self, batch, art, is_retry: bool = False) -> None:
        with batch.lock:
            if batch.cancelled:
                art.state = "stopped"
                return
        if self._stopping():
            with batch.lock:
                art.state = "stopped"
            return
        if batch.analyze:
            try:
                self._analyze_items([art.item])
            except Exception as e:
                print(f"[Crawler] analyze error: {e}")
        with batch.lock:
            if batch.cancelled:
                art.state = "stopped"
                return
        if self._stopping():
            with batch.lock:
                art.state = "stopped"
            return
        art.persist_attempted = True
        try:
            persist_result = self.persist(
                art.item, output_style=batch.output_style)
        except Exception as e:
            art.persist_error = True
            art.error = str(e) or "persist failed"
            print(f"[Crawler] persist error: {e}")
            with batch.lock:
                if not batch.cancelled:
                    art.state = "failed"
            return
        settled = self._persist_settled(
            art.item, persist_result, batch.output_style)
        if settled:
            if batch.output_style == OutputStyle.POSTGRESQL and batch.analyze:
                try:
                    self._persist_distilled([art.item])
                    self._persist_embeddings([art.item])
                except Exception as e:
                    print(f"[Crawler] derived persist error: {e}")
            with batch.lock:
                art.state = "persisted"
            if art.task_id is not None:
                try:
                    self._get_pg_db().mark_failure_completed(art.task_id)
                except Exception as e:
                    print(f"[Crawler] mark_failure_completed error: {e}")
        else:
            art.error = "persist did not write content"
            with batch.lock:
                if not batch.cancelled:
                    art.state = "failed"
            if art.task_id is not None:
                try:
                    self._get_pg_db().mark_failure_retried(
                        art.task_id, error="persist did not write content")
                except Exception as e:
                    print(f"[Crawler] mark_failure_retried error: {e}")

    def _persist_settled(
        self, item: Any, persist_result: Any, output_style: OutputStyle,
    ) -> bool:
        if output_style != OutputStyle.POSTGRESQL:
            return True
        processed = 0
        if isinstance(persist_result, dict):
            try:
                processed = int(persist_result.get("processed", 0) or 0)
            except (TypeError, ValueError):
                processed = 0
        if processed > 0:
            return True
        url = _item_get(item, "url", "") or ""
        if not url:
            return False
        try:
            return bool(self._get_pg_db().article_has_content(url))
        except Exception:
            return False

    def enrich_content(self, *items) -> None:
        """Fill missing article bodies (no analyze, no persist, no images)."""
        targets: List[Any] = []
        raw_items: List[Any] = []
        for raw in items:
            if isinstance(raw, NewsItem):
                item = raw
            elif isinstance(raw, dict):
                item = self._dict_to_newsitem(raw)
            else:
                continue
            if not _item_get(item, "url", "") or _item_get(item, "content", ""):
                continue
            raw_items.append(raw)
            targets.append(item)
        if not targets or self._stopping():
            return

        downloader = self._get_main_downloader()
        cond = threading.Condition()
        state = {"pending": 0, "cancelled": False}

        def on_done(item, raw, fut):
            try:
                with cond:
                    if state["cancelled"]:
                        return
                try:
                    resp = fut.result()
                except Exception as e:
                    resp = DownloadResponse(ok=False, error=str(e))
                if self._stopping() or resp.error == "stopped":
                    return
                if not resp.ok:
                    self._record_content_fetch_failure(
                        item, resp.error or "HTML download failed")
                    return
                result = self.parser.parse(
                    _item_get(item, "source_id", "") or "", resp.html,
                    _item_get(item, "url", "") or "",
                )
                if not result:
                    print(f"[Crawler] No content extracted: {_item_get(item, 'url', '')}")
                    self._record_content_fetch_failure(item, "No content extracted")
                    return
                self._apply_parse_result(item, result)
                if isinstance(raw, dict):
                    self._writeback_newsitem(raw, item)
            except Exception as e:
                print(f"[Crawler] Enrich continuation error: {e}")
            finally:
                with cond:
                    state["pending"] -= 1
                    cond.notify_all()

        for item, raw in zip(targets, raw_items):
            with cond:
                if state["cancelled"] or self._stopping():
                    state["cancelled"] = True
                    break
                state["pending"] += 1
            try:
                fut = downloader.submit(DownloadRequest(
                    url=item.url, kind="html", priority=PRIORITY_HIGH))
            except Exception as e:
                fut = Future()
                fut.set_result(DownloadResponse(
                    ok=False, error=str(e) or "submit failed"))
            fut.add_done_callback(
                lambda f, it=item, r=raw: on_done(it, r, f))

        with cond:
            while state["pending"] > 0 and not state["cancelled"]:
                if self._stopping():
                    state["cancelled"] = True
                    break
                cond.wait(timeout=0.5)

    def _analyze_items(self, *items) -> None:
        """Run sentiment, keywords, and heat via the dedicated analyzer worker.

        All analyzer calls run on one worker thread (the sole owner of the
        agent backend's event loop / ChatOpenAI client); concurrent
        continuations submit and wait for the result.
        """
        items = list(items)
        # Support both _analyze_items(item, ...) and _analyze_items([items])
        flat: List[Any] = []
        for arg in items:
            if isinstance(arg, (list, tuple)):
                flat.extend(arg)
            else:
                flat.append(arg)
        items = flat
        if not items:
            return
        worker = self._get_analyzer_worker()
        if worker is None or worker is threading.current_thread():
            self._run_analyze_items(items)
            return
        done = threading.Event()
        box: List[Any] = [None]
        self._analyzer_queue.put((items, done, box))
        done.wait()
        if box[0] is not None:
            raise box[0]

    def _run_analyze_items(self, items: List[Any]) -> None:
        analyzer = self._get_analyzer()
        if analyzer is None:
            return

        # Sentiment + keywords: analyze items that have content body
        contentful_items = [it for it in items if _item_get(it, "content")]
        if contentful_items:
            analyzer.analyze_sentiment(contentful_items)
            analyzer.analyze_keywords(contentful_items)

        # Heat: compute heat score for ALL items (hotlist + RSS)
        # using tier-base × time-decay formula — no DB roundtrip
        if items:
            # Inject tier from source config (fetcher item dicts
            # don't carry tier — it's added later during persistence)
            for it in items:
                sid = _item_get(it, "source_id", "") or ""
                ti = self._source_tiers.get(sid, {})
                if isinstance(it, dict):
                    it.setdefault("tier", ti.get("tier", 4))
                elif sid in self._source_tiers:
                    it.tier = ti.get("tier", 4)
            analyzer.analyze_heat(items)

    # ═══════════════════════════════════════════════════════════════════
    # Internal — batch content fetch
    # ═══════════════════════════════════════════════════════════════════
    def _run_batch_parse(
        self,
        items: List[Dict[str, Any]],
    ) -> None:
        """Phase 1: download HTML + parse Markdown for all items via thread pool.

        Sets ``item["content"]`` (Markdown) and metadata fields
        (title, author, published_at, summary, category, tags).

        ``_download_and_parse`` internally routes WAF URLs through
        the per-domain Playwright executor.
        """
        valid = [it for it in items if it.get("url") and not it.get("content")]
        if not valid:
            return

        print(f"[Crawler] Phase 1 — downloading & parsing {len(valid)} items "
              f"(workers={self.max_workers})")

        begin = time.time()
        executor = self._get_executor()
        futures = {
            executor.submit(self._download_and_parse, it): it
            for it in valid
        }

        success = 0
        pending = set(futures)
        while pending:
            done, pending = wait(pending, timeout=0.5)
            for future in done:
                try:
                    if future.result():
                        success += 1
                except Exception as e:
                    item = futures[future]
                    print(f"[Crawler] Worker error for {item.get('url', '?')}: {e}")
            if pending and self._stopping():
                # 关闭：不等在途下载（最长 30s/60s），先让本轮已解析条目走完
                # persist；未完成的下一轮补。在途 worker 还会写 item["content"]，
                # 但那只是个别条目，不影响已落库数据。
                print(f"[Crawler] Stop signal — persisting parsed items early, "
                      f"{len(pending)} download(s) deferred to next round")
                break

        elapsed = time.time() - begin
        print(f"[Crawler] Phase 1 done: {success}/{len(valid)} success "
              f"({elapsed:.1f}s)")

    def _get_url_domain(self, url: str) -> str:
        """Extract the hostname portion of *url*, stripping ``www.`` prefix."""
        host = urlparse(url).hostname or ""
        if host.startswith("www."):
            host = host[4:]
        return host

    def _is_waf_domain(self, url: str) -> bool:
        """Check whether *url* hosts on a WAF-protected domain."""
        return self._get_url_domain(url) in _WAF_DOMAINS

    # ═══════════════════════════════════════════════════════════════════
    # Crawl4AI - WAF site HTML download
    # ═══════════════════════════════════════════════════════════════════

    _WAF_CHALLENGE_SIGNS = (
        "aliyun_waf_aa", "aliyunCaptcha", "滑动验证",
        "Access Verification", "slide to complete",
        # 火山引擎 WAF:挑战页 script id 在 head 前 5000 字符内;
        # 正文文案在 body 末尾,页头极长时仅靠文案会漏检。
        "__waf_verification_challenge", "正在进行安全检测",
    )

    def _looks_like_waf_challenge(self, html: Optional[str]) -> bool:
        """检测 HTML 是否是 WAF 验证码挑战页(而非真实正文)。

        crawl4ai 概率性被 WAF 拦截,拿到的可能是滑块验证页面。
        命中则视为抓取失败,触发重试。
        """
        if not html:
            return False
        # 只查前 5000 字符 - WAF 挑战页特征在头部
        head = html[:5000]
        return any(sign in head for sign in self._WAF_CHALLENGE_SIGNS)

    def _ensure_crawl4ai(self) -> None:
        """Lazily start the background event loop + AsyncWebCrawler.

        Thread-safe via double-checked locking - safe to call concurrently
        from multiple worker threads.  The loop runs in a dedicated daemon
        thread; the crawler is reused across all subsequent ``arun()`` calls.
        """
        if self._crawl4ai_crawler is not None:
            return
        with self._crawl4ai_lock:
            if self._crawl4ai_crawler is not None:
                return
            if self._stopping():
                return
            # crawl4ai 在 import 时读取该变量打印云服务广告，必须先于 import 设置
            os.environ.setdefault("CRAWL4AI_NO_CLOUD_NOTICE", "1")
            from crawl4ai import AsyncWebCrawler, BrowserConfig

            loop = asyncio.new_event_loop()
            self._crawl4ai_loop = loop
            ready = threading.Event()

            def _run_loop() -> None:
                asyncio.set_event_loop(loop)
                crawler = AsyncWebCrawler(config=BrowserConfig(
                    browser_type="undetected",
                    headless=True,
                    extra_args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                    ],
                ))
                loop.run_until_complete(crawler.start())
                self._crawl4ai_crawler = crawler
                ready.set()
                loop.run_forever()

            self._crawl4ai_loop_thread = threading.Thread(
                target=_run_loop, daemon=True,
            )
            self._crawl4ai_loop_thread.start()
            # Wait for the crawler to finish starting before returning.
            ready.wait(timeout=120)

    def _recycle_crawl4ai(self) -> None:
        """WAF 挑战后重建浏览器(全新 profile)。

        阿里云 WAF 按浏览器会话(cookie/profile)拉黑:同一浏览器内
        重试只会再次被挑战,必须换全新浏览器才能恢复(实测同 IP 下
        新浏览器立即放行)。持 arun 锁关停,避免并发 arun 打在正被
        关闭的浏览器上。
        """
        with self._crawl4ai_arun_lock:
            with self._crawl4ai_lock:
                if self._crawl4ai_crawler is None:
                    return  # 并发线程已回收过
                self._close_crawl4ai()
            if self._stopping():
                return  # 终态：只关旧浏览器，不重建
            # 锁外重建 — _ensure_crawl4ai 内部自加 _crawl4ai_lock
            self._ensure_crawl4ai()

    def _throttle_waf_request(self) -> None:
        """Enforce a minimum interval between WAF browser requests.

        WAF 频控按突发识别:同轮数十篇 huxiu 背靠背连抓会触发挑战。
        在 arun 锁内、每次请求前 sleep 补足最小间隔 + 随机抖动,把突发
        拉平成约 ``waf_request_interval`` 秒一次的节奏。
        """
        interval = self.waf_request_interval
        if interval <= 0:
            return
        now = time.monotonic()
        # 首次请求不 sleep(尚未有上一次请求作参照),后续按间隔补足 + 抖动。
        if self._last_crawl4ai_fetch_ts:
            wait = interval - (now - self._last_crawl4ai_fetch_ts) + random.uniform(0, 1)
            if wait > 0:
                time.sleep(wait)
        self._last_crawl4ai_fetch_ts = time.monotonic()

    def _download_with_crawl4ai(
        self,
        url: str,
        timeout: int,
    ) -> tuple[Optional[str], str]:
        """Download HTML via crawl4ai (undetected + magic + simulate_user).

        Runs the async ``arun()`` in the background event loop and blocks
        the caller until it completes.

        Returns:
            ``(html, "")`` on success, or ``(None, error_message)`` when all
            retries fail or a WAF challenge page is detected, where
            ``error_message`` is the real reason (the exception text,
            ``result.error_message``, or a WAF-challenge marker).
        """
        if self._stopping():
            return None, "stopped"

        self._ensure_crawl4ai()
        if self._crawl4ai_crawler is None:
            return None, "stopped"
        from crawl4ai import CrawlerRunConfig

        config = CrawlerRunConfig(
            magic=True,
            simulate_user=True,
            override_navigator=True,
            page_timeout=timeout * 1_000,
        )

        last_error = "crawl4ai fetch failed"
        for attempt in range(self.max_retry):
            if self._stopping():
                # 关闭信号:不再开始下一次重试(每次重试含 60s 级导航)
                return None, "stopped"
            try:
                # Serialize arun() calls - AsyncWebCrawler is not thread-safe
                # by default (thread_safe=False), so concurrent arun on a
                # single crawler instance can corrupt state.
                with self._crawl4ai_arun_lock:
                    self._throttle_waf_request()
                    future = asyncio.run_coroutine_threadsafe(
                        self._crawl4ai_crawler.arun(url=url, config=config),
                        self._crawl4ai_loop,
                    )
                    result = future.result(timeout=timeout + 30)
            except Exception as e:
                last_error = str(e)
                print(f"[Crawler] crawl4ai error for {url} "
                      f"(attempt {attempt + 1}/{self.max_retry}): {e}")
                # arun 抛异常(如浏览器进程已死)同样需要换全新浏览器,
                # 否则下一次重试仍打同一个死浏览器。末次尝试后无需回收。
                if attempt + 1 < self.max_retry:
                    self._recycle_crawl4ai()
                continue

            if not result.success:
                last_error = result.error_message or "crawl4ai fetch failed"
                print(f"[Crawler] crawl4ai failed for {url}: "
                      f"{result.error_message}")
                # 导航超时/取回失败同样可能是 WAF 会话拉黑(挂起连接
                # 而非返回滑块页,表现为 page.goto 超时)。同浏览器重试
                # 必再超时,换全新浏览器再重试(末次尝试后无需回收)。
                if attempt + 1 < self.max_retry:
                    self._recycle_crawl4ai()
                continue

            html = result.html
            if html and not self._looks_like_waf_challenge(html):
                return html, ""

            last_error = "WAF challenge detected"
            print(f"[Crawler] crawl4ai WAF challenge for {url}, "
                  f"recycling browser ({attempt + 1}/{self.max_retry})...")
            # WAF 按会话拉黑,同一浏览器内重试必再被挑战 —
            # 换全新浏览器再重试(末次尝试后无需回收)
            if attempt + 1 < self.max_retry:
                self._recycle_crawl4ai()

        return None, last_error

    def _download_and_parse(self, item: Dict[str, Any]) -> bool:
        """Download HTML for a single item, parse to Markdown (no images).

        Sets ``item["content"]`` (Markdown), and metadata fields
        (title, author, published_at, summary, category, tags)
        extracted from the page.

        WAF-protected domains (e.g. xueqiu.com) are routed through
        crawl4ai; all others use the standard ``requests`` session.
        """
        url = item.get("url", "")
        if not url:
            return False
        if self._stopping():
            # 安全边界：不发起下载，条目正文留空，下一轮补全
            return False

        if self._is_waf_domain(url):
            html, error = self._download_with_crawl4ai(url, self.timeout)
            if html is None:
                item["_fetch_error"] = error
                if not self._stopping():
                    self._record_content_fetch_failure(item, error)
                return False
        else:
            resp, error = http_get_with_retry(
                self.session(), url, self.timeout, label=url,
                stop_event=self._stop_event,
            )
            if resp is None:
                print(f"[Crawler] HTTP error for {url}: {error}")
                item["_fetch_error"] = error
                if not self._stopping():
                    self._record_content_fetch_failure(item, error)
                return False
            html = resp.text

        # Pure text parsing — no image processing
        result = self.parser.parse(item["source_id"], html, url)
        if result is None:
            print(f"[Crawler] No content extracted: {url}")
            item["_fetch_error"] = "No content extracted"
            if not self._stopping():
                self._record_content_fetch_failure(item, "No content extracted")
            return False

        item["content"] = result["markdown"]
        # 用 parser 从 HTML 提取的 title 覆盖 RSS/hotlist 的原始 title。
        # RSS feed 可能因编码问题产生乱码标题（无 charset header 时
        # requests 默认按 Latin-1 解码），HTML 页面提取的标题更可靠。
        if result.get("title"):
            item["title"] = result["title"]
        item["author"] = result.get("author", "")
        item["published_at"] = result.get("published_at", "")
        item["summary"] = result.get("summary", "")
        item["category"] = result.get("category", "")
        item["tags"] = result.get("tags", [])
        return True

    def _run_batch_image_download(
        self,
        items: List[Dict[str, Any]],
        image_storage=None,
    ) -> None:
        """Phase 2: download article images in batch and replace URLs in-place.

        Collects all unique image URLs across items, downloads them via
        :class:`ImageProcessor`, then replaces each URL with its access URL.
        Avoids re-extracting URLs per item during replacement — instead
        iterates over the download map directly.

        Args:
            image_storage: :class:`FileStorage` for images.  When None,
                defaults to ``self._image_storage``.  When both are None,
                image download is skipped.
        """
        if image_storage is None:
            print("[Crawler] Phase 2 — S3 not configured, skipping image download")
            return

        tasks: Dict[str, dict] = {}
        for item in items:
            if not item.get("content"):
                continue
            article_url = item.get("url", "")
            date = format_date_today()
            for url in self._extract_image_urls(item["content"]):
                if url in tasks:
                    continue
                target_dir = f"news/{date}/images"
                tasks[url] = {
                    "target_dir": target_dir,
                    "article_url": article_url,
                }

        if not tasks:
            print("[Crawler] Phase 2 — no images found, skipping")
            return
        if self._stopping():
            return

        print(f"[Crawler] Phase 2 — downloading {len(tasks)} unique images")
        processor = self._get_image_processor()
        url_map = processor.download(tasks, storage=image_storage)

        # Record failures for lazy retry
        self._record_image_download_failures(tasks, url_map)

        if not url_map:
            print("[Crawler] Phase 2 done (no images downloaded)")
            return

        # Build a single regex that matches any downloaded image URL.
        # Sort by length descending so longer URLs are tried first —
        # prevents a shorter URL from matching inside a longer one.
        _escaped = [
            re.escape(url) for url in
            sorted(url_map.keys(), key=len, reverse=True)
        ]
        _pattern = re.compile("|".join(_escaped))

        def _replacer(m: re.Match) -> str:
            return url_map[m.group(0)]

        t0 = time.time()
        replaced = 0
        for item in items:
            md = item.get("content", "")
            if not md:
                continue
            new_md, n = _pattern.subn(_replacer, md)
            if n:
                item["content"] = new_md
                replaced += n

        elapsed = time.time() - t0
        article_count = sum(1 for item in items if item.get("content"))
        print(f"[Crawler] Phase 2 done: {replaced} replacements across "
              f"{article_count} articles ({elapsed:.1f}s)")

    # ═══════════════════════════════════════════════════════════════════
    # duplication filter
    # ═══════════════════════════════════════════════════════════════════
    def _dedup_items_by_url(
        self,
        items: List[Any],
    ) -> List[Any]:
        """Deduplicate items by URL, keeping the highest-priority source.

        Items with a URL dedupe by URL: higher source ``priority`` wins;
        equal priority keeps the first encountered.  Items without a URL
        (RSS inline entries) dedupe by ``(source_id, guid)`` keeping the
        first occurrence; items with neither URL nor guid pass through.
        """
        seen: Dict[str, int] = {}       # url -> index in result
        seen_guids: set = set()
        result: List[Any] = []
        duplicates_removed = 0

        for item in items:
            url = _item_get(item, "url", "") or ""
            if not url:
                guid = _item_get(item, "guid", "") or ""
                if not guid:
                    result.append(item)
                    continue
                key = (_item_get(item, "source_id", "") or "", guid)
                if key in seen_guids:
                    duplicates_removed += 1
                    continue
                seen_guids.add(key)
                result.append(item)
                continue

            if url not in seen:
                seen[url] = len(result)
                result.append(item)
                continue

            existing_idx = seen[url]
            existing_item = result[existing_idx]
            existing_sid = _item_get(existing_item, "source_id", "") or ""
            current_sid = _item_get(item, "source_id", "") or ""
            existing_prio = self._source_tiers.get(
                existing_sid, {}).get("priority", 0)
            current_prio = self._source_tiers.get(
                current_sid, {}).get("priority", 0)

            if current_prio > existing_prio:
                result[existing_idx] = item

            duplicates_removed += 1

        if duplicates_removed > 0:
            print(
                f"[Crawler] Dedup: removed {duplicates_removed} duplicate URLs "
                f"(kept {len(result)} of {len(items)} items)"
            )
        return result

    def _filter_existing_content_urls(
        self,
        items: List[Any],
    ) -> List[Any]:
        """Remove items whose content already exists in the DB.

        URL items check by URL; no-URL items (RSS inline) check by
        ``(source_id, guid)``.  If the DB is unavailable, the whole batch
        passes through unchanged (no per-item retries).
        """
        try:
            pg = self._get_pg_db()
        except Exception:
            return items

        url_items = [it for it in items if _item_get(it, "url", "")]
        existing_urls: set = set()
        if url_items:
            try:
                existing_urls = pg.get_urls_with_content(
                    [_item_get(it, "url", "") for it in url_items])
            except Exception:
                pass

        existing_guids: set = set()
        no_url_pairs = [
            (_item_get(it, "source_id", "") or "", _item_get(it, "guid", "") or "")
            for it in items
            if not _item_get(it, "url", "") and _item_get(it, "guid", "")
        ]
        if no_url_pairs:
            by_source: Dict[str, List[str]] = {}
            for sid, guid in no_url_pairs:
                by_source.setdefault(sid, []).append(guid)
            try:
                with pg.get_conn() as conn:
                    with conn.cursor() as cur:
                        for sid, guids in by_source.items():
                            cur.execute(
                                """SELECT guid FROM news_articles
                                   WHERE source_id = %s
                                     AND guid = ANY(%s)
                                     AND content IS NOT NULL
                                     AND content != ''""",
                                (sid, guids),
                            )
                            for row in cur:
                                existing_guids.add((sid, row[0]))
            except Exception:
                pass

        if not existing_urls and not existing_guids:
            return items

        skipped = 0
        filtered = []
        for it in items:
            url = _item_get(it, "url", "") or ""
            if url and url in existing_urls:
                skipped += 1
            elif (not url
                  and (_item_get(it, "source_id", "") or "",
                       _item_get(it, "guid", "") or "") in existing_guids):
                skipped += 1
            else:
                filtered.append(it)

        if skipped:
            print(
                f"[Crawler] Skipping {skipped} items that already have content in DB"
            )
        return filtered

    def _extract_image_urls(self, markdown: str) -> List[str]:
        """Extract image URLs from Markdown text.

        Matches both Markdown image syntax (``![alt](url)``) and inline
        HTML ``<img src="url">`` tags.
        """
        urls: List[str] = []
        # Markdown image: ![alt](url) or ![alt](url "title").
        # Also matches protocol-relative URLs (//i2.chinanews.com.cn/…)
        # which chinanews/huanqiu use for content images.
        urls.extend(re.findall(r'!\[.*?\]\(((?:https?:)?//[^\s)]+)(?:\s+"[^"]*")?\)', markdown))
        # HTML img: <img src="url">
        urls.extend(re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', markdown, re.IGNORECASE))
        return urls

    # ═══════════════════════════════════════════════════════════════════
    # Failure Task Recorder
    # ═══════════════════════════════════════════════════════════════════
    def _record_content_fetch_failure(
        self, item: Any, error: str,
    ) -> None:
        """Record a failed content fetch to the ``failed_tasks`` table."""
        url = _item_get(item, "url", "") or ""
        context = {
            "url": url,
            "source_id": _item_get(item, "source_id", "") or "",
            "source_type": _item_get(item, "source_type", "") or "",
            "source_name": _item_get(item, "source_name", "") or "",
            "title": _item_get(item, "title", "") or "",
            "rank": _item_get(item, "rank", 0) or 0,
            "guid": _item_get(item, "guid", "") or "",
            "mobile_url": _item_get(item, "mobile_url", "") or "",
            "published_at": _item_get(item, "published_at", "") or "",
            "error": error,
        }
        try:
            pg = self._get_pg_db()
            task_id = pg.record_failure("content_fetch", context, self.max_retry)
            if task_id:
                print(f"[Crawler] Recorded content_fetch failure: {url}")
        except Exception as e:
            print(f"[Crawler] Failed to record content_fetch failure: {e}")

    def _record_image_download_failures(
        self,
        tasks: Dict[str, dict],
        results: Dict[str, str],
    ) -> None:
        """For each image URL where result is ``""``, record a failure.

        Args:
            tasks: ``{url: {"target_dir": str, "article_url": str}, ...}``
                (pre-download, for context).
            results: ``{url: saved_path_or_""}`` (post-download, for checking).
        """
        for url, saved_path in results.items():
            if saved_path:
                continue
            t = tasks.get(url, {})
            context = {
                "url": url,
                "target_dir": t.get("target_dir", ""),
                "article_url": t.get("article_url", ""),
            }
            try:
                pg = self._get_pg_db()
                pg.record_failure("image_download", context, self.max_retry)
                print(f"[Crawler] Recorded image_download failure: {url}")
            except Exception as e:
                print(f"[Crawler] Failed to record image_download failure: {e}")

    def _retry_content_fetch_failures(self) -> List[Tuple[NewsItem, int]]:
        """Collect due content_fetch tasks as ``(NewsItem, task_id)`` pairs.

        Only rebuilds candidates for the shared main content batch; the
        actual download/parse/persist settlement happens there (analyze=False).
        Already-populated URLs and empty contexts settle immediately as
        completed.  Per-task exceptions are isolated.
        """
        pg = self._get_pg_db()
        tasks = pg.get_pending_failures(
            task_type="content_fetch", limit=self.retry_batch_size,
            backoff_base_minutes=self.retry_backoff_base_minutes,
        )
        if not tasks:
            return []

        print(f"[Crawler] Retrying {len(tasks)} content_fetch failures...")
        candidates: List[Tuple[NewsItem, int]] = []
        for task in tasks:
            if self._stopping():
                break
            try:
                ctx = task.get("context") or {}
                url = clean_url(ctx.get("url", "") or "")
                if not url:
                    pg.mark_failure_completed(task["id"])
                    continue
                if pg.article_has_content(url):
                    pg.mark_failure_completed(task["id"])
                    print(f"[Crawler] Article already has content, skip retry: {url}")
                    continue
                item = NewsItem(
                    title=ctx.get("title", "") or "",
                    source_id=ctx.get("source_id", "") or "",
                    source_name=ctx.get("source_name", "") or "",
                    source_type=ctx.get("source_type", "hotlist") or "hotlist",
                    url=url,
                    mobile_url=ctx.get("mobile_url", "") or "",
                    rank=ctx.get("rank", 0) or 0,
                    guid=ctx.get("guid", "") or "",
                    published_at=ctx.get("published_at", "") or "",
                )
                candidates.append((item, task["id"]))
            except Exception as e:
                print(f"[Crawler] Retry task {task.get('id')} error "
                      f"(skipped, non-fatal): {e}")
                continue
        return candidates

    # ═══════════════════════════════════════════════════════════════════
    # Image update pipeline (lazy, independent of main content pipeline)
    # ═══════════════════════════════════════════════════════════════════

    @staticmethod
    def _is_candidate_image_url(url: str) -> bool:
        """Remote/protocol-relative URLs or invalid placeholders (not local)."""
        url = (url or "").strip()
        if not url:
            return False
        low = url.lower()
        if low.startswith(("http://", "https://", "//")):
            return True
        if low.startswith(("images/", "/media/", "news/", "data:", "mailto:")):
            return False
        return True  # placeholder/relative → submitted → invalid url failure

    def _scan_image_articles(
        self, pg: Any, article_urls: Optional[List[str]] = None,
    ) -> List[Any]:
        sql = """SELECT id, url, content, updated_at
                 FROM news_articles
                 WHERE updated_at >= NOW() - make_interval(days => %s)
                   AND content IS NOT NULL
                   AND (content ILIKE '%%http%%' OR content ILIKE '%%<img%%'
                        OR content ILIKE '%%![%%')"""
        params: List[Any] = [self.failure_retention_days]
        if article_urls is not None:
            sql += " AND url = ANY(%s)"
            params.append(list(article_urls))
        with pg.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return cur.fetchall()

    def _save_image_response(
        self, storage: FileStorage, resp: DownloadResponse,
        target_dir: str, url: str,
    ) -> Tuple[str, str]:
        """Save downloaded image bytes with up to 3 attempts (2s/4s backoff)."""
        content_type = (resp.content_type or "image/jpeg").split(";")[0].strip()
        filename = _image_filename(url, content_type)
        file_path = f"{target_dir}/{filename}"
        last_error = "save failed"
        for attempt in range(1, 4):
            if self._stopping():
                return "", "stopped"
            try:
                storage.save(resp.content or b"", file_path, content_type)
                return file_path, ""
            except Exception as e:
                last_error = str(e) or "save failed"
                if attempt == 3:
                    print(f"[Crawler] Image save failed [{url}]: {e}")
                    return "", last_error
                time.sleep(2 ** attempt)
        return "", last_error

    def _on_image_download_done(
        self, state, cond, key_results, key_futures, key, entry,
        storage, dl_fut,
    ) -> None:
        result = {"saved_path": "", "error": "stopped", "stopped": True}
        try:
            with cond:
                cancelled = state["cancelled"]
            if not cancelled and not self._stopping():
                try:
                    resp = dl_fut.result()
                except Exception as e:
                    resp = DownloadResponse(
                        ok=False, error=str(e) or "download failed")
                if self._stopping():
                    with cond:
                        state["cancelled"] = True
                    result = {"saved_path": "", "error": "stopped",
                              "stopped": True}
                elif not resp.ok:
                    result = {
                        "saved_path": "",
                        "error": resp.error or "Image download failed",
                        "stopped": False,
                    }
                else:
                    saved_path, error = self._save_image_response(
                        storage, resp, entry["target_dir"], entry["url"])
                    if saved_path:
                        result = {"saved_path": saved_path, "error": "",
                                  "stopped": False}
                    else:
                        result = {
                            "saved_path": "",
                            "error": error or "Image save failed",
                            "stopped": False,
                        }
        except Exception as e:
            result = {"saved_path": "", "error": str(e) or "image error",
                      "stopped": False}
        finally:
            with cond:
                key_results[key] = result
                fut = key_futures.get(key)
                if fut is not None and not fut.done():
                    fut.set_result(result)
                state["pending"] -= 1
                cond.notify_all()

    def update_images(
        self,
        article_urls: Optional[Sequence[str]] = None,
        force: bool = False,
        image_storage: Optional[FileStorage] = None,
    ) -> dict:
        """Lazy image update pipeline: scan recent articles' remote image URLs,
        download each URL once per (storage, target_dir, url), save it under
        ``news/{D}/images/``, then apply per-article replacements at batch end."""
        empty = {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
        if not self.download_images or self._stopping():
            return empty

        try:
            pg = self._get_pg_db()
        except Exception as e:
            print(f"[Crawler] Image update: PG unavailable: {e}")
            return empty

        tz = self._config.get("app", {}).get("timezone", "Asia/Shanghai")
        now = get_configured_time(tz)
        today_target_dir = f"news/{now.strftime('%Y-%m-%d')}/images"
        storage = (
            image_storage if image_storage is not None
            else self._resource_storage
        )
        filter_urls: Optional[List[str]] = None
        if article_urls is not None:
            filter_urls = [clean_url(u) for u in article_urls if u]

        jobs_by_url: Dict[str, dict] = {}
        failure_urls: set = set()
        if not (filter_urls is not None and force):
            try:
                due_tasks = pg.get_pending_failures(
                    task_type="image_download",
                    limit=self.retry_batch_size,
                    backoff_base_minutes=self.retry_backoff_base_minutes,
                ) or []
            except Exception as e:
                print(f"[Crawler] Image update: claim failures error: {e}")
                due_tasks = []
            for task in due_tasks:
                ctx = task.get("context") or {}
                url = ctx.get("url", "") or ""
                if not url:
                    try:
                        pg.mark_failure_completed(task["id"])
                    except Exception:
                        pass
                    continue
                jobs_by_url[url] = {
                    "task_id": task["id"],
                    "target_dir": ctx.get("target_dir", "") or "",
                    "article_url": ctx.get("article_url", "") or "",
                }
            try:
                failure_urls = set(pg.list_failure_urls("image_download"))
            except Exception as e:
                print(f"[Crawler] Image update: list failures error: {e}")
        blocked_urls = failure_urls - set(jobs_by_url.keys())

        try:
            rows = self._scan_image_articles(pg, filter_urls)
        except Exception as e:
            print(f"[Crawler] Image update scan error (non-fatal): {e}")
            return empty

        all_urls_seen: set = set()
        candidates: Dict[str, dict] = {}

        def _entry(url: str) -> dict:
            entry = candidates.get(url)
            if entry is None:
                job = jobs_by_url.get(url)
                if job is not None:
                    target_dir = job["target_dir"] or today_target_dir
                    task_id = job["task_id"]
                    referer = job["article_url"]
                else:
                    target_dir = today_target_dir
                    task_id = None
                    referer = ""
                entry = {
                    "url": url,
                    "target_dir": target_dir,
                    "task_id": task_id,
                    "referer": referer,
                    "article_ids": set(),
                }
                candidates[url] = entry
            return entry

        for row in rows:
            try:
                article_id, article_url, content = row[0], row[1], row[2]
            except Exception:
                continue
            for image_url in self._extract_image_urls(content or ""):
                image_url = (image_url or "").strip()
                if not self._is_candidate_image_url(image_url):
                    continue
                all_urls_seen.add(image_url)
                if not force and image_url in blocked_urls:
                    continue
                entry = _entry(image_url)
                entry["article_ids"].add(article_id)
                if not entry["referer"] and article_url:
                    entry["referer"] = article_url

        if filter_urls is None:
            for url, job in jobs_by_url.items():
                all_urls_seen.add(url)
                entry = _entry(url)
                if not entry["referer"] and job.get("article_url"):
                    entry["referer"] = job["article_url"]

        if not candidates or self._stopping():
            return {"scanned": len(all_urls_seen), "downloaded": 0,
                    "failed": 0, "applied": 0}

        try:
            downloader = self._get_image_downloader()
        except Exception as e:
            print(f"[Crawler] Image update: downloader unavailable: {e}")
            return {"scanned": len(all_urls_seen), "downloaded": 0,
                    "failed": 0, "applied": 0}

        cond = threading.Condition()
        state = {"pending": 0, "cancelled": False}
        key_results: Dict[tuple, dict] = {}
        key_futures: Dict[tuple, Future] = {}
        key_entries: Dict[tuple, dict] = {}
        for url, entry in candidates.items():
            key = (id(storage), entry["target_dir"], url)
            key_entries.setdefault(key, entry)

        for key, entry in key_entries.items():
            with cond:
                if self._stopping():
                    state["cancelled"] = True
                if state["cancelled"]:
                    break
                state["pending"] += 1
            key_futures[key] = Future()
            try:
                dl_fut = downloader.submit(DownloadRequest(
                    url=entry["url"], kind="image",
                    referer=entry["referer"] or "",
                    priority=PRIORITY_LOW))
            except Exception as e:
                dl_fut = Future()
                dl_fut.set_result(DownloadResponse(
                    ok=False, error=str(e) or "submit failed"))
            dl_fut.add_done_callback(
                lambda f, k=key, e=entry: self._on_image_download_done(
                    state, cond, key_results, key_futures, k, e, storage, f))

        with cond:
            while state["pending"] > 0 and not state["cancelled"]:
                if self._stopping():
                    state["cancelled"] = True
                    break
                cond.wait(timeout=0.5)
            cancelled = state["cancelled"]

        if cancelled:
            downloaded = sum(
                1 for r in key_results.values() if r.get("saved_path"))
            return {"scanned": len(all_urls_seen), "downloaded": downloaded,
                    "failed": 0, "applied": 0}

        saved_by_url: Dict[str, str] = {}
        failed_error_by_url: Dict[str, str] = {}
        for key, entry in key_entries.items():
            res = key_results.get(key) or {
                "saved_path": "", "error": "no result", "stopped": False}
            if res.get("saved_path"):
                saved_by_url[entry["url"]] = res["saved_path"]
            else:
                failed_error_by_url[entry["url"]] = (
                    res.get("error") or "Image download failed")
        downloaded = len(saved_by_url)
        failed = len(failed_error_by_url)

        article_mappings: Dict[int, Dict[str, str]] = {}
        for url, saved_path in saved_by_url.items():
            entry = candidates.get(url)
            if entry is None:
                continue
            for aid in entry["article_ids"]:
                article_mappings.setdefault(aid, {})[url] = saved_path

        due_success_urls = [u for u in jobs_by_url if u in saved_by_url]
        if due_success_urls:
            due_mapping = {u: saved_by_url[u] for u in due_success_urls}
            try:
                ref_ids = pg.find_articles_by_image_urls(due_success_urls)
            except Exception as e:
                print(f"[Crawler] find_articles_by_image_urls error: {e}")
                ref_ids = []
            for aid in ref_ids or []:
                mapping = article_mappings.setdefault(aid, {})
                for u, p in due_mapping.items():
                    mapping.setdefault(u, p)

        applied = 0
        apply_failed_urls: set = set()
        for article_id, mapping in article_mappings.items():
            if not mapping:
                continue
            try:
                changed = pg.apply_image_updates(article_id, mapping, storage)
                if changed:
                    applied += 1
            except Exception as e:
                print(f"[Crawler] apply_image_updates error "
                      f"(article={article_id}): {e}")
                for u in mapping:
                    if u in jobs_by_url:
                        apply_failed_urls.add(u)

        for url, entry in candidates.items():
            task_id = entry.get("task_id")
            if task_id is not None:
                if url in saved_by_url:
                    if url in apply_failed_urls:
                        continue
                    try:
                        pg.mark_failure_completed(task_id)
                    except Exception as e:
                        print(f"[Crawler] mark_failure_completed error: {e}")
                else:
                    try:
                        pg.mark_failure_retried(
                            task_id,
                            error=failed_error_by_url.get(
                                url, "Image download failed"))
                    except Exception as e:
                        print(f"[Crawler] mark_failure_retried error: {e}")
            elif url not in saved_by_url:
                context = {
                    "url": url,
                    "target_dir": entry["target_dir"],
                    "article_url": entry["referer"],
                }
                try:
                    pg.record_failure("image_download", context, self.max_retry)
                except Exception as e:
                    print(f"[Crawler] record image failure error: {e}")

        return {"scanned": len(all_urls_seen), "downloaded": downloaded,
                "failed": failed, "applied": applied}

    def _backfill_missing_content_failures(
        self, pg: Any,
    ) -> List[Tuple[NewsItem, int]]:
        """补录"无正文 + 无 pending/failed 记录"的近期文章为待重试候选。

        先 ``record_failure("content_fetch", context, max_retry)`` 建 pending
        任务，再返回 ``(NewsItem, task_id)`` 交给主内容批次（与到期重试任务
        合并，走同一下载/解析/即时持久化流程与结算契约）。
        """
        try:
            rows = list(pg.get_missing_content_articles(
                days=self.failure_retention_days, limit=self.retry_batch_size))
        except Exception as e:
            print(f"[Crawler] Backfill query error (non-fatal): {e}")
            return []
        if not rows:
            return []

        print(f"[Crawler] Backfill: {len(rows)} content-less article(s) "
              f"without a pending/failed task")
        candidates: List[Tuple[NewsItem, int]] = []
        for row in rows:
            if self._stopping():
                break
            url = clean_url(row.get("url", "") or "")
            context = {
                "url": url,
                "source_id": row.get("source_id", ""),
                "source_type": row.get("source_type", ""),
                "source_name": row.get("source_name", ""),
                "title": row.get("title", ""),
                "rank": row.get("rank", 0),
                "guid": row.get("guid", ""),
                "mobile_url": row.get("mobile_url", ""),
                "published_at": row.get("published_at", ""),
                "error": "backfill: content missing",
            }
            try:
                task_id = pg.record_failure(
                    "content_fetch", context, self.max_retry)
                if task_id is None:
                    continue  # 并发下已有记录,交给常规退避
            except Exception as e:
                print(f"[Crawler] Backfill task error (skipped, non-fatal): {e}")
                continue
            item = NewsItem(
                title=context["title"] or "",
                source_id=context["source_id"] or "",
                source_name=context["source_name"] or "",
                source_type=context["source_type"] or "hotlist",
                url=url,
                mobile_url=context["mobile_url"] or "",
                rank=context["rank"] or 0,
                guid=context["guid"] or "",
                published_at=context["published_at"] or "",
            )
            candidates.append((item, task_id))
        return candidates

    # ═══════════════════════════════════════════════════════════════════
    # Internal — 新闻提炼派生层（news_distilled / news_embeddings）
    # ═══════════════════════════════════════════════════════════════════

    @staticmethod
    def _content_hash(content: str) -> str:
        """sha256(正文前 4000 字符)——refetch 后校验提炼行是否过期。"""
        return hashlib.sha256(content[:4000].encode("utf-8")).hexdigest()

    def _get_embedding_client(self):
        """惰性构建 embedding 客户端（复用 KNOWLEDGE_EMBEDDING_*）。

        缺 api_key 时返回 None 并只记一次日志：跳过向量写入、
        不阻塞抓取，检索侧自动走词面单通道。
        """
        with self._embedding_lock:
            if self._embedding_checked:
                return self._embedding_client
            self._embedding_checked = True
            kcfg = self._config.get("knowledge", {})
            if not kcfg.get("embedding_api_key"):
                print("[Crawler] KNOWLEDGE_EMBEDDING_API_KEY 未配置，"
                      "跳过 news_embeddings 写入")
                return None
            try:
                from agent.knowledge.embedding import EmbeddingClient
                self._embedding_client = EmbeddingClient(
                    kcfg["embedding_api_key"],
                    kcfg.get("embedding_base_url", ""),
                    kcfg.get("embedding_model", "text-embedding-3-small"),
                )
            except Exception as e:
                print(f"[Crawler] EmbeddingClient 构建失败，跳过向量写入: {e}")
            return self._embedding_client

    def _persist_distilled(self, items: List[Any]) -> None:
        """把 ``_distilled`` 批量写入 news_distilled（兼容 dict/NewsItem）。"""
        rows = []
        for it in items:
            d = _item_get(it, "_distilled")
            url = _item_get(it, "url", "")
            content = _item_get(it, "content", "")
            if not d or not url or not content:
                continue
            rows.append({
                "url": url,
                "content_hash": self._content_hash(content),
                "summary": d.get("summary"),
                "event_type": d.get("event_type"),
                "entities": d.get("entities") or [],
                "key_facts": d.get("key_facts") or [],
                "significance": d.get("significance"),
                "model": d.get("model"),
            })
        if rows:
            self._get_pg_db().upsert_distilled(rows)

    def _persist_embeddings(self, items: List[Any]) -> None:
        """把提炼成功的条目整篇向量化写入 news_embeddings。

        embed 文本 = 标题\\n来源\\n日期\\n新摘要（contextual retrieval
        技巧，显著改善语义对齐）。embedding 服务不可用则整批跳过。
        embed 调用经实例锁串行（共享 client 非线程安全）。
        """
        texts = []
        urls = []
        for it in items:
            d = _item_get(it, "_distilled")
            url = _item_get(it, "url", "")
            if not d or not url:
                continue
            date = str(_item_get(it, "published_at", "") or "")[:10]
            summary = d.get("summary") or _item_get(it, "summary", "") or ""
            texts.append("\n".join([
                _item_get(it, "title", "") or "",
                _item_get(it, "source_name", "") or "",
                date,
                summary,
            ]))
            urls.append(url)
        if not urls:
            return
        with self._embedding_lock:
            client = self._get_embedding_client()
            if client is None:
                return
            try:
                vectors = client.embed(texts)
            except Exception as e:
                print(f"[Crawler] news embedding 失败（跳过本批）: {e}")
                return
        self._get_pg_db().upsert_news_embeddings(
            [(u, v) for u, v in zip(urls, vectors)])

    def _distill_article(
        self, pg: Any, row: Dict[str, Any], analyzer: Any,
    ) -> Optional[dict]:
        """提炼单篇已入库文章，返回原样结果 dict 或 None（语义失败）。

        不做任何持久化；传输异常（DistillTransportError）透传。
        """
        item = {
            "url": row["url"],
            "title": row.get("title", ""),
            "source_name": row.get("source_name", ""),
            "published_at": str(row.get("published_at") or ""),
            "content": row.get("content", ""),
        }
        return analyzer.distill_batch([item])[0]

    def _retry_one_distill(
        self, pg: Any, task: Dict[str, Any], analyzer: Any,
    ) -> bool:
        """重试单条 distill 任务：重读正文 → 提炼 → 事务落库 → 标 completed。"""
        url = (task.get("context") or {}).get("url", "")
        if not url:
            pg.mark_failure_completed(task["id"])
            return False
        row = pg.get_news_content(url)
        if row is None:
            # 无正文（content 重试尚未成功）——正文补齐后由 backfill
            # 重新入队，当前任务不占重试位
            pg.mark_failure_completed(task["id"])
            return False
        result = self._distill_article(pg, row, analyzer)
        if result is None:
            pg.mark_failure_retried(task["id"], error="distill failed")
            print(f"[Crawler] Retry failed (distill): {url}")
            return False
        ok = pg.apply_distill_result(
            row["url"], self._content_hash(row.get("content") or ""), result)
        if not ok:
            pg.mark_failure_retried(task["id"], error="content changed")
            print(f"[Crawler] Retry skipped (distill, hash guard): {url}")
            return False
        item = {
            "url": row["url"],
            "title": row.get("title", ""),
            "source_name": row.get("source_name", ""),
            "published_at": str(row.get("published_at") or ""),
            "_distilled": result,
        }
        self._persist_embeddings([item])
        pg.mark_failure_completed(task["id"])
        print(f"[Crawler] Retry success (distill): {url}")
        return True

    def _retry_distill_failures(self, analyzer: Any) -> Dict[str, int]:
        """重试 pending 的 distill 失败任务（指数退避由 SQL 侧保证）。"""
        from news.analyzer.agent import DistillTransportError
        pg = self._get_pg_db()
        tasks = pg.get_pending_failures(
            task_type="distill", limit=self.retry_batch_size,
            backoff_base_minutes=self.retry_backoff_base_minutes,
        )
        if not tasks:
            return {"total": 0, "success": 0}

        print(f"[Crawler] Retrying {len(tasks)} distill failures...")
        total = success = 0
        for task in tasks:
            if self._stopping():
                break
            try:
                ok = self._retry_one_distill(pg, task, analyzer)
            except DistillTransportError:
                raise
            except Exception as e:
                print(f"[Crawler] Retry task {task.get('id')} error "
                      f"(skipped, non-fatal): {e}")
                continue
            total += 1
            if ok:
                success += 1
        return {"total": total, "success": success}

    def backfill_distilled(
        self,
        pg: Any,
        analyzer: Any,
        *,
        days: Optional[int] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: Optional[int] = None,
        dry_run: bool = False,
    ) -> Dict[str, int]:
        """补齐"有正文但无新鲜提炼行"的孤儿（同构 content backfill）。

        非 dry_run 按同一滚动窗口读取候选后逐条提炼（无领取表；并发最坏
        重复调用一次本地 LLM，写库逐篇事务幂等）；dry_run 仅反连接计数不调 LLM。

        Raises:
            ValueError: 既无 *days* 窗口又无 *limit*——无上限全库反连接
                （带正文逐行 sha256）不可接受，必须显式约束。
        """
        if days is None and limit is None:
            raise ValueError(
                "backfill_distilled 需要 days 窗口或显式 limit，"
                "拒绝无上限全库回填")

        skip_sources = (
            self._config.get("analyzer", {}).get("distill", {})
            or {}
        ).get("skip_sources") or []
        if dry_run:
            try:
                rows = list(pg.get_missing_distilled_articles(
                    days=days, date_from=date_from, date_to=date_to,
                    limit=self.retry_batch_size if days is not None else limit,
                    skip_sources=skip_sources,
                ))
            except Exception as e:
                print(f"[Crawler] Distill backfill query error (non-fatal): {e}")
                return {"total": 0, "success": 0, "failed": 0}
            # 中文 ≈ 2 字符/token 的量级估算，够决策不够记账
            est = sum(min(len(r.get("content") or ""), 3000) for r in rows) // 2
            return {"total": len(rows), "estimated_tokens": est,
                    "success": 0, "failed": 0}

        try:
            rows = list(pg.get_missing_distilled_articles(
                days=days, date_from=date_from, date_to=date_to,
                limit=self.retry_batch_size if days is not None else limit,
                skip_sources=skip_sources,
            ))
        except Exception as e:
            print(f"[Crawler] Distill backfill query error (non-fatal): {e}")
            return {"total": 0, "success": 0, "failed": 0}

        if not rows:
            return {"total": 0, "success": 0, "failed": 0}

        from news.analyzer.agent import DistillTransportError
        print(f"[Crawler] Backfill: {len(rows)} article(s) without "
              f"fresh distilled row")
        success = failed = 0
        for row in rows:
            if self._stopping():
                break
            url = row.get("url", "")
            try:
                result = self._distill_article(pg, row, analyzer)
            except DistillTransportError:
                raise
            if result is None:
                failed += 1
                continue
            ok = pg.apply_distill_result(
                url, self._content_hash(row.get("content") or ""), result)
            if not ok:
                failed += 1
                continue
            success += 1
            item = {
                "url": url,
                "title": row.get("title", ""),
                "source_name": row.get("source_name", ""),
                "published_at": str(row.get("published_at") or ""),
                "_distilled": result,
            }
            self._persist_embeddings([item])
        return {"total": len(rows), "success": success, "failed": failed}

    def retry_failed_tasks(self) -> dict:
        """Retry previously failed content_fetch and image_download tasks.

        Called by the daemon AFTER ``fetch_all`` in each crawl cycle.
        Does NOT modify ``fetch_all`` — lazy retry is a separate step.

        Returns a summary dict with counts.
        """
        print("\n[Crawler] === Lazy retry: checking failed tasks ===")
        result = {
            "content_retried": 0,
            "content_success": 0,
            "image_retried": 0,
            "image_success": 0,
            "distill_retried": 0,
            "distill_success": 0,
            "distill_backfilled": 0,
        }

        # 0. Drop tasks older than the retention window - stale news is
        # not worth retrying, and the table would grow without bound.
        try:
            deleted = self._get_pg_db().cleanup_expired_failures(
                self.failure_retention_days)
            if deleted:
                print(f"[Crawler] Cleaned up {deleted} failed tasks older "
                      f"than {self.failure_retention_days} days")
        except Exception as e:
            print(f"[Crawler] Failure cleanup error (non-fatal): {e}")

        # 1. Retry due content_fetch failures + backfill orphans in one
        #    main content batch (analyze=False; per-article settlement).
        candidates: List[Tuple[NewsItem, int]] = []
        try:
            candidates.extend(self._retry_content_fetch_failures())
        except Exception as e:
            print(f"[Crawler] Content retry collect error (non-fatal): {e}")
        try:
            candidates.extend(
                self._backfill_missing_content_failures(self._get_pg_db()))
        except Exception as e:
            print(f"[Crawler] Backfill collect error (non-fatal): {e}")

        if candidates:
            try:
                articles = [_MainArticle(item, task_id=tid)
                            for item, tid in candidates]
                batch = self._run_main_batch(
                    articles, analyze=False,
                    output_style=OutputStyle.POSTGRESQL, is_retry=True)
                result["content_retried"] = sum(
                    1 for a in batch.articles if a.persist_attempted)
                result["content_success"] = sum(
                    1 for a in batch.articles if a.state == "persisted")
            except Exception as e:
                print(f"[Crawler] Content retry error (non-fatal): {e}")

        # 2. image_download retry now lives in Crawler.update_images().

        # 3. Retry distill failures + backfill 无提炼行的孤儿
        #    （依赖正文已在库——必须排在 content 重试之后）
        #    门控：仅回滚态（backend=agent）保留爬取周期内蒸馏重试/补齐；
        #    批量态由 DistillBatchJob 驱动。
        analyzer = self._get_analyzer()
        if hasattr(analyzer, "distill_batch"):
            try:
                dist_result = self._retry_distill_failures(analyzer)
                result["distill_retried"] = dist_result["total"]
                result["distill_success"] = dist_result["success"]
                pg = self._get_pg_db()
                backfill = self.backfill_distilled(
                    pg, analyzer, days=self.failure_retention_days)
                result["distill_backfilled"] = backfill["success"]
            except Exception as e:
                print(f"[Crawler] Distill retry error (non-fatal): {e}")

        print(f"[Crawler] Lazy retry done: {result}")
        return result

    # ═══════════════════════════════════════════════════════════════════
    # Internal — persistence (single entry point)
    # ═══════════════════════════════════════════════════════════════════

    def persist(
        self,
        *items: Any,
        output_style: OutputStyle,
    ) -> Any:
        """Persist items via the backend matching *output_style*.

        Returns the backend result dict for PostgreSQL (or None for others).
        """
        data = self._to_newsdata(list(items))

        match output_style:
            case OutputStyle.MARKDOWN:
                self._persist_md(data)
                return None
            case OutputStyle.HTML:
                self._persist_html(data)
                return None
            case OutputStyle.SQLITE:
                return self._persist_sqlite(data)
            case OutputStyle.POSTGRESQL:
                return self._persist_postgresql(data)

    def _to_newsdata(
        self,
        items: List[Any],
    ) -> NewsData:
        """Build a :class:`NewsData` from NewsItem / item dict entries."""
        tz = self._config.get("app", {}).get("timezone", "Asia/Shanghai")
        date = format_date_today(tz)

        by_source: Dict[str, List[NewsItem]] = {}
        for d in items:
            if isinstance(d, NewsItem):
                sid = d.source_id or "manual"
                ti = self._source_tiers.get(sid, {})
                if sid in self._source_tiers:
                    d.tier = ti.get("tier", 4)
                    d.priority = ti.get("priority", 0)
                if not d.published_at:
                    d.published_at = format_datetime_now(tz)
                by_source.setdefault(sid, []).append(d)
                continue
            sid = d.get("source_id", "manual")
            ti = self._source_tiers.get(sid, {})
            by_source.setdefault(sid, []).append(NewsItem(
                title=d.get("title", ""),
                source_id=sid,
                source_name=d.get("source_name", "Manual Grab"),
                source_type=d.get("source_type", "hotlist"),
                tier=ti.get("tier", 4),
                priority=ti.get("priority", 0),
                url=d.get("url", ""),
                mobile_url=d.get("mobile_url", ""),
                rank=d.get("rank", 0),
                guid=d.get("guid", ""),
                published_at=d.get("published_at") or format_datetime_now(tz),
                summary=d.get("summary", ""),
                content=d.get("content", ""),
                author=d.get("author", ""),
                category=d.get("category", ""),
                tags=d.get("tags", []),
                ranks=d.get("ranks", []),
                heat_score=d.get("heat_score", 0),
                sentiment_score=d.get("sentiment_score", 0),
            ))

        return NewsData(date=date, items=by_source)

    # ── Backend-specific persist ─────────────────────────────────────

    def _yaml_str(self, value: str) -> str:
        """Escape a string for safe YAML value output.

        Unquoted when safe; double-quoted with internal escapes otherwise.
        """
        if not value:
            return '""'
        # If the value looks safe (no colons at start, no quotes, no
        # leading/trailing whitespace), return it bare.
        if (
            not value.startswith((" ", "-", ":", "#", "!", ">", "|", "&", "*"))
            and '"' not in value
            and "'" not in value
            and "\n" not in value
        ):
            return value
        # Otherwise double-quote with escapes
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    def _build_frontmatter(self, item: NewsItem) -> str:
        """Build YAML frontmatter block from a :class:`NewsItem`."""
        hostname = ""
        if item.url:
            try:
                hostname = urlparse(item.url).hostname or ""
            except Exception:
                pass

        lines = ["---"]
        if item.title:
            lines.append(f"title: {self._yaml_str(item.title)}")
        if item.url:
            lines.append(f"url: {self._yaml_str(item.url)}")
        if hostname:
            lines.append(f"hostname: {self._yaml_str(hostname)}")
        if item.summary:
            lines.append(f"description: {self._yaml_str(item.summary)}")
        if item.published_at:
            lines.append(f"date: {item.published_at[:10]}")
        lines.append("---\n")
        return "\n".join(lines)

    def _persist_md(self, data: NewsData) -> None:
        """Write each article to a Markdown file via the storage layer.

        A YAML frontmatter block is prepended to the content, built from
        item metadata (title, url, hostname, description, date).
        Filenames are derived from the article title via
        :func:`sanitize_filename` for readability.
        """
        seen: Dict[str, int] = {}
        for source_id, items in data.items.items():
            for item in items:
                safe_title = sanitize_filename(item.title) if item.title else "untitled"
                # Handle duplicate filenames by appending -2, -3, ...
                base = safe_title
                if safe_title in seen:
                    seen[safe_title] += 1
                    safe_title = f"{base}-{seen[safe_title]}"
                else:
                    seen[safe_title] = 1

                full_content = self._build_frontmatter(item) + (item.content or "")

                path = f"news/{data.date}/{safe_title}.md"
                saved = self._local_storage.save(
                    full_content.encode("utf-8"),
                    path,
                    content_type="text/markdown",
                )
                print(f"[Crawler] Saved: {saved}")

    def _persist_html(self, data: NewsData) -> None:
        """Write each article to an HTML file via the storage layer."""
        seen: Dict[str, int] = {}
        for source_id, items in data.items.items():
            for item in items:
                safe_title = sanitize_filename(item.title) if item.title else "untitled"
                base = safe_title
                if safe_title in seen:
                    seen[safe_title] += 1
                    safe_title = f"{base}-{seen[safe_title]}"
                else:
                    seen[safe_title] = 1

                path = f"news/{data.date}/{safe_title}.html"
                saved = self._local_storage.save(
                    (item.content or "").encode("utf-8"),
                    path,
                    content_type="text/html",
                )
                print(f"[Crawler] Saved: {saved}")

    def _persist_sqlite(self, data: NewsData) -> None:
        """Save to SQLite database."""
        db = self._get_sqlite_db()
        result = db.save_news_data(data, self._source_tiers)
        db.cleanup()
        return result

    def _persist_postgresql(self, data: NewsData) -> Any:
        """Save to PostgreSQL and return the save_news_data result dict."""
        db = self._get_pg_db()
        result = db.save_news_data(data, self._source_tiers, crawled_from="local")
        print(f"[Crawler] PG save result: {result}")
        return result

    # ═══════════════════════════════════════════════════════════════════
    # Cloud sync — download S3 SQLite DBs → merge into PostgreSQL
    # ═══════════════════════════════════════════════════════════════════

    def sync_from_cloud(self) -> dict:
        """Download recent SQLite DBs from S3, enrich incremental content,
        and merge into PostgreSQL via UPSERT.

        Queries PostgreSQL for the latest cloud-synced ``updated_at``
        timestamp, then downloads all S3 DB files from that date onwards.
        Within each DB, only rows with ``created_at`` strictly after the
        threshold are enriched and synced — avoiding redundant HTTP
        requests for content that was already synced.

        Uses UPSERT (NOT DO NOTHING) so that previously synced rows get
        their metadata refreshed on re-crawl.
        """
        from datetime import datetime
        from storage.s3 import S3Client

        cloud_config = self._config["storage"]["cloud"]
        cloud_storage = S3Client.init_by_config(cloud_config)
        if not cloud_storage:
            print("[Sync] S3 not configured, skipping")
            return

        # ── Determine sync threshold ──────────────────────────────
        pg_db = self._get_pg_db()
        latest_crawled = pg_db.get_latest_cloud_sync_date()  # datetime or None

        if latest_crawled is not None:
            print(f"\n[Sync] Latest cloud updated_at in PG: {latest_crawled}")
            since_dt = latest_crawled.date()  # for S3 key comparison
            threshold_str = latest_crawled.strftime("%Y-%m-%d %H:%M:%S")  # for row filtering
        else:
            print("[Sync] No cloud records in PG — syncing all available S3 DBs")
            since_dt = None
            threshold_str = None

        # ── Discover DBs on S3 ────────────────────────────────────
        all_keys = cloud_storage.list_objects(prefix="db/", max_keys=5000)
        db_keys: List[str] = []

        for key in all_keys:
            if not key.endswith(".db"):
                continue
            date_str = _db_key_date(key)
            if date_str is None:
                continue  # skip keys with unexpected names
            try:
                key_dt = datetime.strptime(date_str, "%Y-%m-%d").date()
                if since_dt is None or key_dt >= since_dt:
                    db_keys.append(key)
            except ValueError:
                continue  # skip impossible dates

        if not db_keys:
            print("[Sync] No DBs found to sync")
            return

        print(f"[Sync] Found {len(db_keys)} DB(s) to sync: {sorted(db_keys)}")

        # ── Process each day ──────────────────────────────────────
        total_new = 0
        total_skipped = 0

        for key in sorted(db_keys):
            if self._stopping():
                print("[Sync] Stop signal received, aborting remaining DBs")
                break
            date_str = _db_key_date(key)
            print(f"\n[Sync] Processing {date_str}...")

            tmp = cloud_storage.download_to_temp(key)
            if tmp is None:
                print(f"[Sync] Failed to download {key}, skipping")
                continue

            day_new = 0
            day_skipped = 0

            try:
                rows = self._read_sqlite_db(tmp)
                print(f"[Sync] Read {len(rows)} rows from {date_str}.db")

                # ── Incremental filtering ─────────────────────────
                if threshold_str is not None:
                    before = len(rows)
                    rows = [
                        r for r in rows
                        if r.get("created_at", "") > threshold_str
                    ]
                    filtered = before - len(rows)
                    if filtered > 0:
                        print(
                            f"[Sync] Filtered {filtered} rows "
                            f"(created_at <= {threshold_str})"
                        )

                if rows:
                    self.enrich_content(*rows)

                    news_data = self._rows_to_newsdata(rows, date_str)
                    result = pg_db.save_news_data(
                        news_data, self._source_tiers, crawled_from="cloud", skip_existing=False,
                    )
                    day_new = result.get("processed", 0)
                    day_skipped = result.get("skipped", 0)
                    total_new += day_new
                    total_skipped += day_skipped

            except Exception as e:
                print(f"[Sync] Failed to sync {date_str}: {e}")
            finally:
                try:
                    os.unlink(str(tmp))
                except OSError:
                    pass

            print(
                f"[Sync] {date_str} done: {day_new} upserted, {day_skipped} skipped"
            )

        print(
            f"\n[Sync] Complete: {total_new} upserted, {total_skipped} skipped "
            f"({len(db_keys)} day(s) processed)"
        )
        return {
            "upserted": total_new,
            "skipped": total_skipped,
            "days": len(db_keys),
        }

    def _read_sqlite_db(self, db_path) -> List[Dict[str, Any]]:
        """Read all rows from a SQLite news_items table."""
        import sqlite3

        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.execute("SELECT * FROM news_items ORDER BY id")
            return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    def _rows_to_newsdata(
        self, rows: List[Dict[str, Any]], date_str: str
    ) -> NewsData:
        """Convert SQLite rows (optionally enriched) to a NewsData object."""
        items: Dict[str, List[NewsItem]] = {}

        for row in rows:
            source_id = row.get("source_id", "unknown")
            if source_id not in items:
                items[source_id] = []

            # tags may be a JSON string (raw SQLite) or a list (after enrichment)
            tags_val = row.get("tags", [])
            if isinstance(tags_val, str):
                try:
                    tags = json.loads(tags_val)
                except (json.JSONDecodeError, TypeError):
                    tags = []
            elif isinstance(tags_val, list):
                tags = tags_val
            else:
                tags = []

            item = NewsItem(
                title=row.get("title", ""),
                source_id=source_id,
                source_name=row.get("source_name", ""),
                source_type=row.get("source_type", "hotlist"),
                tier=row.get("tier", 4),
                priority=row.get("priority", 0),
                url=clean_url(row.get("url", "")),
                mobile_url=row.get("mobile_url", ""),
                rank=row.get("rank") or 0,
                heat_score=row.get("heat_score") or 0,
                guid=row.get("guid", ""),
                published_at=row.get("published_at") or format_datetime_now(),
                crawled_at=row.get("created_at", ""),
                summary=row.get("summary", ""),
                content=row.get("content", ""),
                author=row.get("author", ""),
                category=row.get("category", ""),
                tags=tags,
            )
            items[source_id].append(item)

        return NewsData(date=date_str, items=items)

    # ── Daemon 周期任务（供 TaskScheduler 注册的 job 调用） ──────

    def crawl_cycle(self) -> dict:
        """完整抓取轮：fetch → persist → 重试失败任务，返回通知用 dict。"""
        # 1. Normal fetch
        result = self.fetch_all(OutputStyle.POSTGRESQL, True)
        total = result.get("total", 0) if result else 0

        # 2. Retry previously failed tasks (separate from fetch_all)
        retry_result = self.retry_failed_tasks()

        # Merge summaries
        parts = []
        if total > 0:
            parts.append(f"抓取 {total} 条")
        else:
            parts.append("抓取完成，无新新闻")
        if retry_result:
            cs = retry_result.get("content_success", 0)
            iss = retry_result.get("image_success", 0)
            if cs or iss:
                parts.append(f"重试成功 content={cs} image={iss}")
        summary = "，".join(parts)

        return {"success": True, "summary": summary, "count": total}

    def sync_cycle(self) -> dict:
        """云端 SQLite → PostgreSQL 同步轮，返回通知用 dict。"""
        cloud_config = self._config["storage"]["cloud"]
        if not (cloud_config.get("bucket_name") and cloud_config.get("endpoint_url")):
            return {"success": True, "summary": "云端未配置 — 已跳过同步", "count": 0}
        result = self.sync_from_cloud()
        total = result.get("upserted", 0) if result else 0
        return {
            "success": True,
            "summary": f"同步完成，新增 {total} 条" if total > 0 else "同步完成，无新数据",
            "count": total,
        }

    def stop(self) -> None:
        """停止并释放本实例自建的资源（终态、幂等、线程安全、不抛异常）。

        与 :meth:`close` 区分：不 ``join`` 在途 worker，也不碰注入的共享
        ``pg_db`` —— DB 生命周期归 daemon。

        stop 后 ``session()`` / ``_get_executor()`` /
        ``_get_image_processor()`` 与 crawl4ai 浏览器拒绝新建；
        ``_get_analyzer()`` 与 ``_get_embedding_client()`` 有意不限制 ——
        drain 仍需要 analyzer，embedding client 是普通对象、随实例 GC 释放。
        """
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True

        # 清理在锁外逐项执行：任何一项失败只记日志，不向调用方抛异常。
        if self._executor is not None:
            try:
                # 不能 cancel_futures=True：直接取消排队 future 不会唤醒
                # as_completed 的 waiter，会让正在 drain 的批次永久阻塞。
                # 排队任务由 worker 入口的 _stopping() 检查秒退。
                self._executor.shutdown(wait=False)
            except Exception as e:
                print(f"[Crawler] stop error (executor): {e}")
            self._executor = None
        if self._image_processor is not None:
            try:
                self._image_processor.stop()
            except Exception as e:
                print(f"[Crawler] stop error (image_processor): {e}")
            self._image_processor = None
        # shortcut: _close_crawl4ai 内部最多等 30s close + 10s join，挂在坏浏览器
        # 上会突破关闭时间上界；真遇到再改为后台线程回收。
        with self._crawl4ai_lock:
            try:
                self._close_crawl4ai()
            except Exception as e:
                print(f"[Crawler] stop error (crawl4ai): {e}")
        if self._session is not None:
            try:
                self._session.close()
            except Exception as e:
                print(f"[Crawler] stop error (session): {e}")
            self._session = None
        if self._sqlite is not None:
            try:
                # daemon 路径 _sqlite 为空（走 POSTGRESQL）；与 close() 对称清理
                self._sqlite.cleanup()
            except Exception as e:
                print(f"[Crawler] stop error (sqlite): {e}")
            self._sqlite = None
        if self._embedding_client is not None:
            try:
                self._embedding_client.close()
            except Exception as e:
                print(f"[Crawler] stop error (embedding_client): {e}")
            self._embedding_client = None
        try:
            self._stop_analyzer_worker()
        except Exception as e:
            print(f"[Crawler] stop error (analyzer_worker): {e}")
        for attr in ("_main_downloader", "_image_downloader"):
            dl = getattr(self, attr)
            if dl is not None:
                try:
                    dl.stop()
                except Exception as e:
                    print(f"[Crawler] stop error ({attr}): {e}")
                setattr(self, attr, None)

    def close(self) -> None:
        """Close connections, thread pools, and resources."""
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None
        if self._image_processor is not None:
            self._image_processor.close()
            self._image_processor = None
        if self._session is not None:
            self._session.close()
            self._session = None
        if self._pg_db is not None:
            self._pg_db.close()
            self._pg_db = None
        if self._sqlite is not None:
            self._sqlite.cleanup()
            self._sqlite = None
        if self._embedding_client is not None:
            self._embedding_client.close()
            self._embedding_client = None
        self._stop_analyzer_worker()
        for attr in ("_main_downloader", "_image_downloader"):
            dl = getattr(self, attr)
            if dl is not None:
                try:
                    dl.close()
                except Exception as e:
                    print(f"[Crawler] close error ({attr}): {e}")
                setattr(self, attr, None)
        with self._crawl4ai_lock:
            self._close_crawl4ai()

    def _close_crawl4ai(self) -> None:
        """Shut down the crawl4ai background loop + crawler.

        Caller must hold ``_crawl4ai_lock``.
        """
        crawler = self._crawl4ai_crawler
        loop = self._crawl4ai_loop
        if crawler is not None and loop is not None:
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    crawler.close(), loop,
                )
                fut.result(timeout=30)
            except Exception as e:
                print(f"[Crawler] crawl4ai close error: {e}")
                # close() 在坏浏览器上可能卡在 browser.close()(等待已
                # 挂起的 CDP 响应)超过 30s。此时若不显式 stop playwright,
                # 后面的 loop.stop() 会丢弃未完成的 close 协程,其末尾的
                # playwright.stop() 不执行 → 每次 recycle 泄漏一个
                # run-driver node 进程。这里兜底强制 stop 回收 driver。
                self._force_stop_crawl4ai_driver(crawler, loop)
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if self._crawl4ai_loop_thread is not None:
            self._crawl4ai_loop_thread.join(timeout=10)
        self._crawl4ai_crawler = None
        self._crawl4ai_loop = None
        self._crawl4ai_loop_thread = None

    def _force_stop_crawl4ai_driver(self, crawler: Any, loop: Any) -> None:
        """Best-effort: stop the crawl4ai playwright driver after close() hung.

        Reaches crawl4ai's internal playwright instance (0.9.x layout:
        ``crawler.crawler_strategy.browser_manager.playwright``) and calls
        ``stop()`` to reap the underlying ``run-driver`` node process.
        Degrades silently if the chain moved or ``stop`` is unavailable.
        """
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
        except Exception as e:
            print(f"[Crawler] crawl4ai driver force-stop error: {e}")



