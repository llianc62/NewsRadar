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

import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
from enum import Enum
from urllib.parse import unquote, urlparse
from typing import Any, Dict, List, Optional, Sequence, Tuple
from concurrent.futures import Future

from news.parser import registry as parser
from news.parser.quality import is_valid_media_url, strip_fenced_blocks
from news.ifeng_timeline import fetch_timeline_html
from news.image_urls import (
    extract_remote_image_urls, normalize_image_url, image_url_hash,
)
from news.models import NewsData, NewsItem
from news.downloader import (
    DownloadRequest, DownloadResponse, Downloader,
    HostChannelPolicy, PRIORITY_HIGH, PRIORITY_LOW, _WAF_DOMAINS,
)
from storage.files import FileStorage, LocalStorage, S3Storage
from utils import (
    format_date_today, format_datetime_now, format_time_now, sanitize_filename,
    get_configured_time, clean_url,
)

logger = logging.getLogger(__name__)


def _item_get(item: Any, key: str, default: Any = None) -> Any:
    """Read an item field from either a dict or a NewsItem."""
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


DROP_KINDS = frozenset({"site_shell", "http_blocked", "http_not_found"})

_QUALITY_FLAGS_RE = re.compile(r"^Low quality content \(flags:\s*(.*)\)$")


def _quality_flags_from_error(error: str) -> List[str]:
    """从 "Low quality content (flags: a, b)" 提取 flags；其余返回 []。"""
    m = _QUALITY_FLAGS_RE.match((error or "").strip())
    if not m:
        return []
    return [f.strip() for f in m.group(1).split(",") if f.strip()]


class OutputStyle(Enum):
    MARKDOWN = "markdown"
    HTML = "html"
    SQLITE = "sqlite"
    POSTGRESQL = "postgresql"


class _MainArticle:
    __slots__ = ("item", "task_id", "state", "error", "error_kind", "type",
                 "persist_error", "persist_attempted")

    def __init__(self, item: Any, task_id: Optional[int] = None):
        self.item = item
        self.task_id = task_id
        self.state = "new"  # new -> wait -> parse -> persisted/failed/stopped
        self.error = ""
        self.error_kind = ""
        self.type = "http"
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
        host_policy: Optional[HostChannelPolicy] = None,
    ):
        self._config = config
        self._host_policy = (
            host_policy if host_policy is not None
            else HostChannelPolicy(seed_domains=_WAF_DOMAINS)
        )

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

        # Downloader pools (lazy, Crawler-level; html and image isolated)
        self._main_downloader: Optional[Downloader] = None
        self._image_downloader: Optional[Downloader] = None
        self._source_runner: Any = None
        self.download_images = bool(cfg.get("download_images", True))
        self.image_max_workers = max(1, int(cfg.get("image_max_workers", 16)))

        # DB connections (lazy or injected)
        self._pg_db = pg_db
        self._sqlite: Any = None

        # Analyzer (lazy) — shared analyzer instance
        self._analyzer: Any = None

        # Embedding client (lazy) — news_embeddings 写入用；
        # KNOWLEDGE_EMBEDDING_* 缺失时为 None（跳过向量写入，不阻塞抓取）
        self._embedding_client: Any = None
        self._embedding_checked: bool = False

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
                    stop_event=self._stop_event,
                    host_policy=self._host_policy,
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

    # ── Escalation helpers (shared by fetch / enrich / main batch) ──

    def _initial_type(self, url: str) -> str:
        return "browser" if self._host_policy.is_browser_first(url) else "http"

    def _parse_with_quality(
        self, source_id: str, html: str, url: str,
    ) -> Tuple[Optional[dict], str, str]:
        """Parse with quality gate. Returns ``(result, error_kind, error)``.

        Judgment order is fixed: drop first (site_shell), then hard_fail
        (parse_low_quality), then None / empty markdown (parse_empty).
        Missing ``quality`` key passes.
        """
        result = self.parser.parse(source_id, html, url)
        quality = (result.get("quality") or {}) if isinstance(result, dict) else {}
        if result is None or quality.get("drop") or quality.get("hard_fail"):
            # ifeng event timelines serve an empty SPA shell; entries live in
            # the timeline API (non-timeline URLs return "" immediately).
            timeline_html = fetch_timeline_html(url)
            if timeline_html:
                result = self.parser.parse(source_id, timeline_html, url)
                quality = (
                    (result.get("quality") or {})
                    if isinstance(result, dict) else {}
                )
        if quality.get("drop"):
            flags = quality.get("flags") or []
            error = f"Site shell (flags: {', '.join(flags)})"
            return None, "site_shell", error
        if quality.get("hard_fail"):
            flags = quality.get("flags") or []
            error = f"Low quality content (flags: {', '.join(flags)})"
            return None, "parse_low_quality", error
        if result is None or not ((result.get("markdown") or "").strip()):
            return None, "parse_empty", "No content extracted"
        return result, "", ""

    def _should_escalate(self, current_type: str, error_kind: str) -> bool:
        return (
            current_type == "http"
            and error_kind in ("waf_challenge", "parse_empty",
                               "parse_low_quality", "site_shell",
                               "http_blocked")
        )

    def _note_type_failure(
        self, url: str, current_type: str, error_kind: str,
    ) -> None:
        if error_kind == "waf_challenge":
            self._host_policy.mark_browser_first(url)
        elif (error_kind == "browser_start_failed"
              and current_type == "browser"):
            self._host_policy.clear_browser_first(url)

    def _fetch_parse_item(self, url: str) -> NewsItem:
        """Download + parse a single URL with the main Downloader."""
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
        current_type = self._initial_type(url)
        while True:
            try:
                resp = downloader.submit(DownloadRequest(
                    url=url, kind="html", priority=PRIORITY_HIGH,
                    type=current_type,
                )).result()
            except Exception as e:
                raise RuntimeError(f"页面下载失败: {e}") from e
            if not resp.ok:
                kind = resp.error_kind or "unknown"
                self._note_type_failure(url, current_type, kind)
                if self._should_escalate(current_type, kind):
                    current_type = "browser"
                    continue
                raise RuntimeError(
                    f"页面下载失败: {resp.error or 'unknown error'}")
            result, kind, error = self._parse_with_quality(
                item.source_id, resp.html, url)
            if result is None:
                if self._should_escalate(current_type, kind):
                    current_type = "browser"
                    continue
                raise Exception(f"无法提取页面正文内容: {error}")
            self._apply_parse_result(item, result)
            return item

    def fetch(
        self,
        url: str,
        output_style: OutputStyle,
        with_content: bool = True,
    ) -> None:
        """Grab a single URL — download, parse, analyze, persist."""
        item = self._fetch_parse_item(url)
        if not with_content:
            item.content = ""
        self._analyze_items(item)
        self.persist(item, output_style=output_style)
        if output_style == OutputStyle.POSTGRESQL:
            self._persist_distilled([item])
            self._persist_embeddings([item])

    def fetch_with_local_images(
        self,
        url: str,
        output_style: OutputStyle,
        with_content: bool = True,
        image_storage: Optional[FileStorage] = None,
    ) -> None:
        """Single-URL grab for local md/html output: download images
        synchronously before writing and replace them with relative
        ``images/xxx`` paths (no image_download failure records)."""
        item = self._fetch_parse_item(url)
        if with_content and item.content:
            storage = (
                image_storage if image_storage is not None
                else self._local_storage
            )
            self._localize_item_images(item, storage)
        elif not with_content:
            item.content = ""
        self._analyze_items(item)
        self.persist(item, output_style=output_style)
        if output_style == OutputStyle.POSTGRESQL:
            self._persist_distilled([item])
            self._persist_embeddings([item])

    def _localize_item_images(self, item: NewsItem, storage: FileStorage) -> None:
        image_urls = []
        for u in self._extract_image_urls(item.content):
            u = (u or "").strip()
            if u and self._is_candidate_image_url(u) and u not in image_urls:
                image_urls.append(u)
        if not image_urls:
            return
        tz = self._config.get("app", {}).get("timezone", "Asia/Shanghai")
        target_dir = f"news/{format_date_today(tz)}/images"
        try:
            downloader = self._get_image_downloader()
        except Exception as e:
            print(f"[Crawler] local image downloader unavailable: {e}")
            return
        url_map: Dict[str, str] = {}
        for image_url in image_urls:
            try:
                resp = downloader.submit(DownloadRequest(
                    url=image_url, kind="image", referer=item.url,
                    priority=PRIORITY_LOW,
                )).result()
            except Exception as e:
                print(f"[Crawler] local image download failed [{image_url}]: {e}")
                continue
            if not resp.ok:
                print(f"[Crawler] local image download failed "
                      f"[{image_url}]: {resp.error}")
                continue
            saved_path, error = self._save_image_response(
                storage, resp, target_dir, image_url)
            if not saved_path:
                print(f"[Crawler] local image save failed "
                      f"[{image_url}]: {error}")
                continue
            filename = saved_path.rsplit("/", 1)[-1]
            url_map[image_url] = f"images/{filename}"
        if not url_map:
            return
        pattern = re.compile("|".join(
            re.escape(u) for u in sorted(url_map, key=len, reverse=True)))
        item.content = pattern.sub(
            lambda m: url_map[m.group(0)], item.content)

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
        self._print_failure_kinds(batch.articles)
        return result

    def _print_failure_kinds(self, articles: List[_MainArticle]) -> None:
        counts: Dict[str, int] = {}
        for art in articles:
            if art.state == "failed":
                kind = art.error_kind or "unknown"
                counts[kind] = counts.get(kind, 0) + 1
        if counts:
            summary = ", ".join(
                f"{k}={counts[k]}" for k in sorted(counts, key=counts.get, reverse=True))
            print(f"[Crawler] Failure kinds: {summary}")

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
                    art.type = self._initial_type(url)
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
                        url=url, kind="html", priority=PRIORITY_HIGH,
                        type=art.type))
                except Exception as e:
                    fut = Future()
                    fut.set_result(DownloadResponse(
                        ok=False, error=str(e) or "submit failed",
                        error_kind="unknown"))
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
            item = art.item
            url = _item_get(item, "url", "") or ""
            if not resp.ok:
                kind = resp.error_kind or "unknown"
                if self._should_escalate(art.type, kind):
                    self._resubmit_main_browser(batch, art, is_retry, kind)
                    return
                self._note_type_failure(url, art.type, kind)
                if kind in DROP_KINDS:
                    self._handle_main_drop(
                        batch, art, resp.error or "HTML download failed",
                        kind, is_retry)
                    return
                self._handle_main_failure(
                    batch, art, resp.error or "HTML download failed",
                    kind, is_retry)
                return
            result, kind, error = self._parse_with_quality(
                _item_get(item, "source_id", "") or "", resp.html, url)
            if result is None:
                if self._should_escalate(art.type, kind):
                    self._resubmit_main_browser(
                        batch, art, is_retry, kind)
                    return
                if kind == "parse_empty":
                    print(f"[Crawler] No content extracted: {url}")
                else:
                    print(f"[Crawler] {error}: {url}")
                self._note_type_failure(url, art.type, kind)
                if kind in DROP_KINDS:
                    self._handle_main_drop(batch, art, error, kind, is_retry)
                    return
                self._handle_main_failure(
                    batch, art, error, kind, is_retry,
                    quality_flags=_quality_flags_from_error(error) or None)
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

    def _resubmit_main_browser(
        self, batch, art, is_retry: bool, error_kind: str,
    ) -> None:
        """Five-step browser resubmit: state/pending under cond, submit unlocked."""
        url = _item_get(art.item, "url", "") or ""
        with batch.cond:
            if batch.cancelled or self._stopping():
                if art.state in ("wait", "parse"):
                    art.state = "stopped"
                return
            self._note_type_failure(url, art.type, error_kind)
            art.type = "browser"
            art.state = "wait"
            batch.pending += 1
        try:
            downloader = self._get_main_downloader()
            fut = downloader.submit(DownloadRequest(
                url=url, kind="html", priority=PRIORITY_HIGH,
                type="browser"))
        except Exception as e:
            fut = Future()
            fut.set_result(DownloadResponse(
                ok=False, error=str(e) or "submit failed",
                error_kind="unknown"))
        fut.add_done_callback(
            lambda f, a=art: self._on_main_download_done(
                batch, a, f, is_retry))

    def _handle_main_failure(
        self, batch, art, error: str, error_kind: str, is_retry: bool,
        quality_flags: Optional[List[str]] = None,
    ) -> None:
        art.error = error
        art.error_kind = error_kind
        if self._stopping():
            with batch.lock:
                if art.state != "persisted":
                    art.state = "stopped"
            return
        if is_retry or art.task_id is not None:
            if art.task_id is not None:
                try:
                    self._get_pg_db().mark_failure_retried(
                        art.task_id, error=error, error_kind=error_kind)
                except Exception as e:
                    print(f"[Crawler] mark_failure_retried error: {e}")
            with batch.lock:
                if art.state != "persisted":
                    art.state = "failed"
            return
        self._record_content_fetch_failure(
            art.item, error, error_kind, quality_flags=quality_flags)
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
        if _item_get(art.item, "refetch_article_id", None) is not None:
            self._finish_refetch_retry(batch, art, is_retry)
            return
        try:
            persist_result = self.persist(
                art.item, output_style=batch.output_style)
        except Exception as e:
            art.persist_error = True
            art.error = str(e) or "persist failed"
            print(f"[Crawler] persist error: {e}")
            if art.task_id is None:
                self._record_content_fetch_failure(
                    art.item, art.error, "persist_failed")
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
            art.error_kind = "persist_failed"
            with batch.lock:
                if not batch.cancelled:
                    art.state = "failed"
            if art.task_id is not None:
                try:
                    self._get_pg_db().mark_failure_retried(
                        art.task_id, error="persist did not write content",
                        error_kind="persist_failed")
                except Exception as e:
                    print(f"[Crawler] mark_failure_retried error: {e}")
            else:
                self._record_content_fetch_failure(
                    art.item, "persist did not write content", "persist_failed")

    def _finish_refetch_retry(
        self, batch, art, is_retry: bool,
    ) -> None:
        """Write a retried refetch result directly to its source article."""
        item = art.item
        article_id = int(_item_get(item, "refetch_article_id"))
        pg = None
        try:
            pg = self._get_pg_db()
            updated = pg.update_article_full(
                article_id,
                tags=_item_get(item, "tags", []) or [],
                author=_item_get(item, "author", "") or "",
                summary=_item_get(item, "summary", "") or "",
                category=_item_get(item, "category", "") or "",
                content=_item_get(item, "content", "") or "",
                published_at=_item_get(item, "published_at", "") or "",
            )
            error = "" if updated else "update_article_full did not update article"
        except Exception as e:
            updated = False
            error = str(e) or "update_article_full failed"

        if updated:
            with batch.lock:
                art.state = "persisted"
            if art.task_id is not None:
                try:
                    pg.mark_failure_completed(art.task_id)
                except Exception as e:
                    print(f"[Crawler] mark_failure_completed error: {e}")
            return

        art.persist_error = True
        art.error = error
        art.error_kind = "persist_failed"
        print(f"[Crawler] refetch update error: {error}")
        with batch.lock:
            if not batch.cancelled:
                art.state = "failed"
        if art.task_id is not None:
            try:
                pg.mark_failure_retried(
                    art.task_id, error=error, error_kind="persist_failed")
            except Exception as e:
                print(f"[Crawler] mark_failure_retried error: {e}")
        else:
            self._record_content_fetch_failure(
                item, error, "persist_failed")

    def _persist_settled(
        self, item: Any, persist_result: Any, output_style: OutputStyle,
    ) -> bool:
        if output_style != OutputStyle.POSTGRESQL:
            return True
        # processed>0 counts batch successes (hotlist conflict skips still
        # report processed) — always read back the DB to confirm content.
        url = _item_get(item, "url", "") or ""
        try:
            pg = self._get_pg_db()
            if url:
                return bool(pg.article_has_content(clean_url(url)))
            guid = _item_get(item, "guid", "") or ""
            if guid:
                return bool(pg.article_has_content_by_guid(
                    _item_get(item, "source_id", "") or "", guid))
        except Exception:
            return False
        return False

    def enrich_content(
        self, *items, refetch_article_id: int | None = None,
    ) -> None:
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
            item.refetch_article_id = refetch_article_id
            if not _item_get(item, "url", "") or _item_get(item, "content", ""):
                continue
            raw_items.append(raw)
            targets.append(item)
        if not targets or self._stopping():
            return

        downloader = self._get_main_downloader()
        cond = threading.Condition()
        state = {"pending": 0, "cancelled": False}

        def _deliver_failure(item, raw, error, kind, current_type,
                             quality_flags=None):
            with cond:
                if state["cancelled"] or self._stopping():
                    return
                self._note_type_failure(item.url, current_type, kind)
                can_escalate = self._should_escalate(current_type, kind)
                if can_escalate:
                    state["pending"] += 1
            if can_escalate:
                _submit(item, raw, "browser")
                return
            if kind in DROP_KINDS:
                if isinstance(raw, dict):
                    raw["_drop"] = True
                return
            self._record_content_fetch_failure(
                item, error, kind, quality_flags=quality_flags)

        def _submit(item, raw, req_type):
            with cond:
                if state["cancelled"] or self._stopping():
                    state["pending"] -= 1
                    cond.notify_all()
                    return
            try:
                fut = downloader.submit(DownloadRequest(
                    url=item.url, kind="html", priority=PRIORITY_HIGH,
                    type=req_type))
            except Exception as e:
                fut = Future()
                fut.set_result(DownloadResponse(
                    ok=False, error=str(e) or "submit failed"))
            fut.add_done_callback(
                lambda f, it=item, r=raw, t=req_type: on_done(it, r, f, t))

        def on_done(item, raw, fut, current_type):
            try:
                with cond:
                    if state["cancelled"]:
                        return
                try:
                    resp = fut.result()
                except Exception as e:
                    resp = DownloadResponse(ok=False, error=str(e))
                with cond:
                    if state["cancelled"] or self._stopping():
                        return
                if resp.error == "stopped":
                    return
                if not resp.ok:
                    _deliver_failure(
                        item, raw, resp.error or "HTML download failed",
                        resp.error_kind or "unknown", current_type)
                    return
                result, kind, error = self._parse_with_quality(
                    _item_get(item, "source_id", "") or "", resp.html,
                    _item_get(item, "url", "") or "",
                )
                if result is None:
                    print(f"[Crawler] No content extracted: {_item_get(item, 'url', '')}")
                    _deliver_failure(
                        item, raw, error, kind, current_type,
                        quality_flags=_quality_flags_from_error(error) or None)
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
            _submit(item, raw, self._initial_type(item.url))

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

    @staticmethod
    def _extract_image_urls(markdown: str) -> List[str]:
        """Extract image URLs from Markdown text (fenced code blocks skipped)."""
        return extract_remote_image_urls(markdown)

    # ═══════════════════════════════════════════════════════════════════
    # Failure Task Recorder
    # ═══════════════════════════════════════════════════════════════════
    def _record_content_fetch_failure(
        self, item: Any, error: str, error_kind: str = "unknown",
        quality_flags: Optional[List[str]] = None,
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
            "published_at": str(_item_get(item, "published_at", "") or ""),
            "error": error,
            "error_kind": error_kind,
        }
        refetch_article_id = _item_get(item, "refetch_article_id", None)
        if refetch_article_id is not None:
            context["refetch_article_id"] = int(refetch_article_id)
        if quality_flags is not None:
            context["quality_flags"] = quality_flags
        try:
            pg = self._get_pg_db()
            task_id = pg.record_failure("content_fetch", context, self.max_retry)
            if task_id:
                print(f"[Crawler] Recorded content_fetch failure: {url}")
        except Exception as e:
            print(f"[Crawler] Failed to record content_fetch failure: {e}")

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
                refetch_id = ctx.get("refetch_article_id", None)
                if refetch_id is None and pg.article_has_content(url):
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
                    refetch_article_id=refetch_id,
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
        """Only valid remote/protocol-relative URLs are downloadable."""
        url = (url or "").strip()
        if not url:
            return False
        low = url.lower()
        if low.startswith(("images/", "/media/", "news/", "data:", "mailto:")):
            return False
        return is_valid_media_url(url)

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
        target_dir: str, url: str, filename_prefix: str = "",
    ) -> Tuple[str, str]:
        """Save downloaded image bytes with up to 3 attempts (2s/4s backoff)."""
        content_type = (resp.content_type or "image/jpeg").split(";")[0].strip()
        filename = f"{filename_prefix}{_image_filename(url, content_type)}"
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
        self, state, cond, key_results, key, entry,
        storage, dl_fut,
    ) -> None:
        result = {"saved_path": "", "error": "stopped", "stopped": True,
                  "error_kind": "stopped"}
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
                              "stopped": True, "error_kind": "stopped"}
                elif not resp.ok:
                    result = {
                        "saved_path": "",
                        "error": resp.error or "Image download failed",
                        "stopped": False,
                        "error_kind": resp.error_kind or "unknown",
                    }
                else:
                    saved_path, error = self._save_image_response(
                        storage, resp, entry["target_dir"], entry["url"],
                        filename_prefix=f"{entry['hash'][:12]}_")
                    if saved_path:
                        result = {"saved_path": saved_path, "error": "",
                                  "stopped": False, "error_kind": ""}
                    else:
                        result = {
                            "saved_path": "",
                            "error": error or "Image save failed",
                            "stopped": False,
                            "error_kind": (
                                "stopped" if error == "stopped"
                                else "image_save_failed"),
                        }
        except Exception as e:
            result = {"saved_path": "", "error": str(e) or "image error",
                      "stopped": False, "error_kind": "unknown"}
        finally:
            with cond:
                key_results[key] = result
                state["pending"] -= 1
                cond.notify_all()

    def update_images(
        self,
        article_urls: Optional[Sequence[str]] = None,
        force: bool = False,
        image_storage: Optional[FileStorage] = None,
    ) -> dict:
        """Consume the ``image_origins`` queue: download pending rows, update
        ``storage_key``. Never modifies ``news_articles``."""
        empty = {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
        if not self.download_images or self._stopping():
            return empty

        try:
            pg = self._get_pg_db()
        except Exception as e:
            logger.warning("Image update: PG unavailable: %s", e)
            return empty

        tz = self._config.get("app", {}).get("timezone", "Asia/Shanghai")
        now = get_configured_time(tz)
        target_dir = f"news/{now.strftime('%Y-%m-%d')}/images"
        storage = (
            image_storage if image_storage is not None
            else self._resource_storage
        )
        scoped = article_urls is not None
        candidates: Dict[str, dict] = {}

        if scoped:
            filter_urls = [clean_url(u) for u in article_urls if u]
            try:
                article_rows = pg.get_article_contents_by_urls(filter_urls) or []
            except Exception as e:
                logger.warning("Image update: article lookup failed: %s", e)
                return empty
            items: List[Tuple[str, str]] = []
            hashes: List[str] = []
            seen_hashes: set = set()
            for article_url, content in article_rows:
                for raw in extract_remote_image_urls(content or ""):
                    items.append((raw, article_url or ""))
                    canonical = normalize_image_url(raw)
                    if not canonical:
                        continue
                    h = image_url_hash(canonical)
                    if h not in seen_hashes:
                        seen_hashes.add(h)
                        hashes.append(h)
            if items:
                try:
                    pg.record_image_urls(items)
                except Exception as e:
                    logger.warning("Image update: register failed: %s", e)
                    return empty
            if not hashes:
                return empty
            try:
                origin_rows = pg.get_image_origins_by_hashes(sorted(hashes)) or []
            except Exception as e:
                logger.warning("Image update: origin lookup failed: %s", e)
                return empty
            for row in origin_rows:
                if not force and row.get("storage_key"):
                    continue
                h = row.get("original_url_hash") or ""
                url = row.get("original_url") or ""
                if not h or not url:
                    continue
                candidates[h] = {
                    "hash": h,
                    "original_url": url,
                    "referer": row.get("referer") or "",
                    "due_ids": set(),
                    "failure_ids": set(),
                    "url": url,
                    "target_dir": target_dir,
                }
        else:
            if force:
                logger.warning(
                    "Image update: force is ignored on full cycles")

            try:
                due_tasks = pg.get_pending_failures(
                    "image_download",
                    limit=self.retry_batch_size,
                    backoff_base_minutes=self.retry_backoff_base_minutes,
                ) or []
            except Exception as e:
                logger.warning("Image update: claim failures error: %s", e)
                due_tasks = []
            try:
                failure_rows = pg.list_failure_contexts("image_download") or []
            except Exception as e:
                logger.warning("Image update: list failure contexts error: %s", e)
                failure_rows = []

            failure_ids_by_norm: Dict[str, set] = {}
            valid_failure_norms: set = set()
            for fr in failure_rows:
                ctx = fr.get("context") or {}
                norm = normalize_image_url(ctx.get("url") or "")
                if not norm or not is_valid_media_url(norm):
                    continue
                failure_ids_by_norm.setdefault(norm, set()).add(fr["id"])
                valid_failure_norms.add(norm)

            due_ids_by_norm: Dict[str, set] = {}
            for task in due_tasks:
                ctx = task.get("context") or {}
                norm = normalize_image_url(ctx.get("url") or "")
                if not norm or not is_valid_media_url(norm):
                    try:
                        pg.mark_failure_completed(task["id"])
                    except Exception as e:
                        logger.warning(
                            "Image update: mark invalid failure completed error: %s", e)
                    continue
                due_ids_by_norm.setdefault(norm, set()).add(task["id"])

            try:
                pending_rows = pg.get_pending_image_origins() or []
            except Exception as e:
                logger.warning("Image update: pending lookup error: %s", e)
                pending_rows = []
            pending_by_url: Dict[str, dict] = {}
            for row in pending_rows:
                url = row.get("original_url") or ""
                if not url or not is_valid_media_url(url):
                    continue
                pending_by_url[url] = row

            due_hashes = sorted({image_url_hash(n) for n in due_ids_by_norm})
            row_by_hash: Dict[str, dict] = {}
            if due_hashes:
                try:
                    origin_rows = pg.get_image_origins_by_hashes(due_hashes) or []
                except Exception as e:
                    logger.warning("Image update: origin lookup error: %s", e)
                    origin_rows = []
                row_by_hash = {
                    r.get("original_url_hash"): r for r in origin_rows
                    if r.get("original_url_hash")
                }

            def _make_entry(h: str, url: str, referer: str) -> dict:
                return {
                    "hash": h,
                    "original_url": url,
                    "referer": referer or "",
                    "due_ids": set(),
                    "failure_ids": set(),
                    "url": url,
                    "target_dir": target_dir,
                }

            for norm, ids in due_ids_by_norm.items():
                norm_hash = image_url_hash(norm)
                pending_row = pending_by_url.get(norm)
                if (pending_row is not None
                        and pending_row.get("storage_key") is None):
                    entry_hash = (
                        pending_row.get("original_url_hash") or norm_hash)
                    entry = _make_entry(
                        entry_hash, norm, pending_row.get("referer") or "")
                else:
                    row = row_by_hash.get(norm_hash)
                    if row is None:
                        continue  # no origin row: leave for 7-day cleanup
                    if row.get("storage_key"):
                        for tid in sorted(ids):
                            try:
                                pg.mark_failure_completed(tid)
                            except Exception as e:
                                logger.warning(
                                    "Image update: mark failure completed error: %s", e)
                        continue
                    entry_hash = row.get("original_url_hash") or norm_hash
                    entry = _make_entry(
                        entry_hash, norm, row.get("referer") or "")
                entry["due_ids"] = set(ids)
                entry["failure_ids"] = set(failure_ids_by_norm.get(norm, set()))
                candidates[entry_hash] = entry

            blocked = valid_failure_norms - set(due_ids_by_norm.keys())
            for norm, row in pending_by_url.items():
                if norm in blocked:
                    continue
                h = row.get("original_url_hash") or image_url_hash(norm)
                if h in candidates:
                    continue
                entry = _make_entry(h, norm, row.get("referer") or "")
                entry["failure_ids"] = set(failure_ids_by_norm.get(norm, set()))
                candidates[h] = entry

        if not candidates or self._stopping():
            return {"scanned": len(candidates), "downloaded": 0,
                    "failed": 0, "applied": 0}

        try:
            downloader = self._get_image_downloader()
        except Exception as e:
            logger.warning("Image update: downloader unavailable: %s", e)
            return {"scanned": len(candidates), "downloaded": 0,
                    "failed": 0, "applied": 0}

        cond = threading.Condition()
        state = {"pending": 0, "cancelled": False}
        key_results: Dict[tuple, dict] = {}
        key_entries: Dict[tuple, dict] = {}
        for h, entry in candidates.items():
            key = (id(storage), entry["target_dir"], entry["original_url"])
            key_entries.setdefault(key, entry)

        for key, entry in key_entries.items():
            with cond:
                if self._stopping():
                    state["cancelled"] = True
                if state["cancelled"]:
                    break
                state["pending"] += 1
            try:
                dl_fut = downloader.submit(DownloadRequest(
                    url=entry["original_url"], kind="image",
                    referer=entry["referer"] or "",
                    priority=PRIORITY_LOW))
            except Exception as e:
                dl_fut = Future()
                dl_fut.set_result(DownloadResponse(
                    ok=False, error=str(e) or "submit failed"))
            dl_fut.add_done_callback(
                lambda f, k=key, e=entry: self._on_image_download_done(
                    state, cond, key_results, k, e, storage, f))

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
            return {"scanned": len(candidates), "downloaded": downloaded,
                    "failed": 0, "applied": 0}

        saved_by_hash: Dict[str, str] = {}
        failed_by_hash: Dict[str, Tuple[str, str]] = {}
        for key, entry in key_entries.items():
            res = key_results.get(key) or {
                "saved_path": "", "error": "no result", "stopped": False,
                "error_kind": "unknown"}
            h = entry["hash"]
            if res.get("saved_path"):
                saved_by_hash[h] = res["saved_path"]
            else:
                failed_by_hash[h] = (
                    res.get("error") or "Image download failed",
                    res.get("error_kind") or "unknown",
                )

        applied = 0
        for h, saved_path in saved_by_hash.items():
            entry = candidates[h]
            try:
                ok = pg.set_image_origin_storage_key(h, saved_path)
            except Exception as e:
                logger.warning(
                    "Image update: set storage_key error (%s): %s", h, e)
                ok = False
            if not ok:
                logger.warning(
                    "Image update: storage_key not written for %s", h)
                continue
            applied += 1
            ids = sorted(entry["due_ids"] | entry["failure_ids"])
            if ids:
                try:
                    pg.mark_failures_completed(ids)
                except Exception as e:
                    logger.warning(
                        "Image update: mark failures completed error: %s", e)

        for h, (error, kind) in failed_by_hash.items():
            entry = candidates[h]
            if entry["due_ids"]:
                for tid in sorted(entry["due_ids"]):
                    try:
                        pg.mark_failure_retried(
                            tid, error=error, error_kind=kind)
                    except Exception as e:
                        logger.warning(
                            "Image update: mark failure retried error: %s", e)
            elif not entry["failure_ids"]:
                context = {
                    "url": entry["original_url"],
                    "article_url": entry["referer"],
                    "target_dir": entry["target_dir"],
                    "error": error,
                    "error_kind": kind,
                }
                try:
                    pg.record_failure(
                        "image_download", context, self.max_retry)
                except Exception as e:
                    logger.warning(
                        "Image update: record image failure error: %s", e)

        return {"scanned": len(candidates), "downloaded": len(saved_by_hash),
                "failed": len(failed_by_hash), "applied": applied}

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
                "error_kind": "backfill_missing",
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
                self._print_failure_kinds(batch.articles)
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
                    rows = [r for r in rows
                            if not (isinstance(r, dict) and r.get("_drop"))]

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
        ``pg_db`` —— DB 生命周期归 daemon。stop 后不新建 Downloader/线程/浏览器；
        ``_get_analyzer()`` 与 ``_get_embedding_client()`` 有意不限制。
        """
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True

        for attr in ("_main_downloader", "_image_downloader"):
            dl = getattr(self, attr)
            if dl is not None:
                try:
                    dl.stop()
                except Exception as e:
                    print(f"[Crawler] stop error ({attr}): {e}")
                setattr(self, attr, None)
        if self._sqlite is not None:
            try:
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

    def close(self) -> None:
        """Close DB connections, downloader pools, and other resources."""
        self._stop_analyzer_worker()
        for attr in ("_main_downloader", "_image_downloader"):
            dl = getattr(self, attr)
            if dl is not None:
                try:
                    dl.close()
                except Exception as e:
                    print(f"[Crawler] close error ({attr}): {e}")
                setattr(self, attr, None)
        if self._pg_db is not None:
            self._pg_db.close()
            self._pg_db = None
        if self._sqlite is not None:
            self._sqlite.cleanup()
            self._sqlite = None
        if self._embedding_client is not None:
            self._embedding_client.close()
            self._embedding_client = None
