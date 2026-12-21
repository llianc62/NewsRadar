# coding=utf-8
"""Parallel source fetching: per-host rate limiter + SourceRunner."""

from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Sequence

from news.fetcher.fetcher import Fetcher
from news.models import NewsItem
from utils import DEFAULT_TIMEZONE


class HostRateLimiter:
    """Shared per-hostname rate limiter (min interval + jitter).

    Same host requests are serialized and spaced by ``interval_ms``;
    different hosts proceed in parallel.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        # host -> (lock, [next_allowed_monotonic])
        self._hosts: Dict[str, tuple] = {}

    def wait(self, host: str, interval_ms: float, jitter_ratio: float = 0.0) -> None:
        interval = max(0.0, float(interval_ms) / 1000.0)
        if interval and jitter_ratio:
            interval = max(
                0.0, interval + random.uniform(-jitter_ratio, jitter_ratio) * interval
            )
        with self._guard:
            state = self._hosts.get(host)
            if state is None:
                state = (threading.Lock(), [0.0])
                self._hosts[host] = state
        lock, next_allowed = state
        with lock:
            if interval <= 0:
                return
            now = time.monotonic()
            if next_allowed[0] > now:
                time.sleep(next_allowed[0] - now)
                now = time.monotonic()
            next_allowed[0] = now + interval


class SourceRunner:
    """Run all enabled Fetchers in parallel and merge in config order."""

    def __init__(
        self,
        fetchers: Sequence[Fetcher],
        source_workers: int = 8,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        self._fetchers = list(fetchers)
        self._source_workers = max(1, int(source_workers))
        self._stop_event = stop_event
        self._limiter = HostRateLimiter()

    @classmethod
    def from_config(cls, config: dict, stop_event=None) -> "SourceRunner":
        from news.fetcher.newsnow import NewsnowFetcher
        from news.fetcher.rss import RssFetcher

        crawler_cfg = config.get("crawler", {})
        fetchers: List[Fetcher] = []

        newsnow_cfg = crawler_cfg.get("newsnow", {})
        if newsnow_cfg.get("enabled", True):
            for source in newsnow_cfg.get("sources", []):
                if not source.get("id"):
                    continue
                fetcher = NewsnowFetcher(config, source)
                if fetcher.enabled:
                    fetchers.append(fetcher)

        rss_cfg = crawler_cfg.get("rss", {})
        if rss_cfg.get("enabled", False):
            timezone = config.get("app", {}).get("timezone", DEFAULT_TIMEZONE)
            for feed in rss_cfg.get("sources", []):
                if not feed.get("id") or not feed.get("url"):
                    continue
                fetcher = RssFetcher(config, feed, timezone=timezone)
                if fetcher.enabled:
                    fetchers.append(fetcher)

        workers = max(1, int(crawler_cfg.get("source_workers", 8)))
        return cls(fetchers, source_workers=workers, stop_event=stop_event)

    def fetch_all(self) -> List[NewsItem]:
        if not self._fetchers:
            return []
        if self._stop_event is not None and self._stop_event.is_set():
            return []

        results: List[List[NewsItem]] = [[] for _ in self._fetchers]
        with ThreadPoolExecutor(max_workers=self._source_workers) as executor:
            future_to_idx = {}
            for idx, fetcher in enumerate(self._fetchers):
                if self._stop_event is not None and self._stop_event.is_set():
                    break
                future_to_idx[executor.submit(fetcher.fetch_items, self._limiter)] = idx
            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    fetched = future.result()
                except Exception as e:
                    source_id = getattr(self._fetchers[idx], "source_id", idx)
                    print(f"[SourceRunner] Source {source_id} failed (non-fatal): {e}")
                    continue
                if fetched:
                    results[idx] = list(fetched)

        merged: List[NewsItem] = []
        for fetched in results:
            merged.extend(fetched)
        return merged
