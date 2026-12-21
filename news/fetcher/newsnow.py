# coding=utf-8
"""NewsNow hot-list API fetcher.

Provides:
- ``NewsFetcher`` — low-level HTTP client for the NewsNow API
- ``NewsnowFetcher`` — per-platform :class:`Fetcher` subclass
"""

import json
import random
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple, Union
from urllib.parse import urlparse

import requests

from news.fetcher.fetcher import Fetcher
from news.models import NewsItem
from utils import MAX_IMMEDIATE_RETRIES, clean_url

# Default request headers (Chrome UA, Accept JSON, zh-CN)
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/91.0.4472.124 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
    "Cache-Control": "no-cache",
}


# ═══════════════════════════════════════════════════════════════════
# NewsFetcher — low-level NewsNow API client
# ═══════════════════════════════════════════════════════════════════


class NewsFetcher:
    """Low-level HTTP client for the NewsNow hot-list API.

    Handles retry with exponential backoff for a single platform request.
    Used internally by :class:`NewsnowFetcher`.
    """

    def __init__(self, url: str, timeout: int = 20):
        self.url = url
        self.timeout = timeout

    def fetch_data(
        self,
        id_info: Union[str, Tuple[str, str]],
        max_retries: int = MAX_IMMEDIATE_RETRIES - 1,  # was 2
    ) -> Tuple[Optional[str], str, str]:
        """Fetch data for a single platform with exponential backoff.

        Args:
            id_info: Platform ID string, or (platform_id, alias) tuple.
            max_retries: Maximum retry attempts (default = up to 3 total).

        Returns:
            (response_text, platform_id, alias) tuple.
            response_text is None when all attempts fail.
        """
        if isinstance(id_info, tuple):
            id_value, alias = id_info
        else:
            id_value = id_info
            alias = id_value

        url = f"{self.url}?id={id_value}&latest"

        for attempt in range(max_retries + 1):
            try:
                response = requests.get(
                    url,
                    headers=_DEFAULT_HEADERS,
                    timeout=self.timeout,
                )
                response.raise_for_status()

                data_json = json.loads(response.text)
                status = data_json.get("status", "unknown")

                if status not in ("success", "cache"):
                    raise ValueError(f"Unexpected response status: {status}")

                status_label = "fresh" if status == "success" else "cached"
                print(f"Fetched {id_value} successfully ({status_label})")
                return response.text, id_value, alias

            except Exception as e:
                if attempt < max_retries:
                    # Exponential backoff: base 3-5s, double each retry
                    base = random.uniform(3, 5)
                    wait = base * (2 ** attempt)
                    print(
                        f"Request for {id_value} failed: {e}. "
                        f"Retrying in {wait:.2f}s (attempt {attempt + 1}/{max_retries})..."
                    )
                    time.sleep(wait)
                else:
                    print(f"Request for {id_value} failed after {max_retries} retries: {e}")
                    return None, id_value, alias

        return None, id_value, alias


# ═══════════════════════════════════════════════════════════════════
# NewsnowFetcher — per-source Fetcher subclass
# ═══════════════════════════════════════════════════════════════════


class NewsnowFetcher(Fetcher):
    """Fetch one hot-list platform from the NewsNow API."""

    def __init__(self, config: dict, source: dict):
        cfg = config.get("crawler", {}).get("newsnow", {})
        self.source_id = source.get("id", "") or ""
        self.source_name = source.get("name", self.source_id) or self.source_id
        self.source_type = "hotlist"
        self.enabled = bool(
            cfg.get("enabled", True) and source.get("enabled", True)
            and self.source_id
        )
        self._interval = cfg.get("interval", 1000)
        self._timeout = cfg.get("timeout", 30)
        self._url = cfg.get("url", "https://newsnow.busiyi.world/api/s")
        self._client = NewsFetcher(url=self._url, timeout=self._timeout)

    def fetch_items(self, limiter=None) -> List[NewsItem]:
        if not self.enabled:
            return []

        host = urlparse(self._url).hostname or ""
        if limiter is not None:
            limiter.wait(host, self._interval, jitter_ratio=0.15)

        response, _, _ = self._client.fetch_data(
            (self.source_id, self.source_name))
        if not response:
            return []

        try:
            data = json.loads(response)
            updated_ts = data.get("updatedTime")
            if updated_ts:
                published_date = datetime.fromtimestamp(
                    updated_ts / 1000
                ).strftime("%Y-%m-%d")
            else:
                published_date = datetime.now().strftime("%Y-%m-%d")

            raw_items = data.get("items", [])
            total = len(raw_items)
            merged: Dict[str, NewsItem] = {}
            order: List[str] = []

            for index, item in enumerate(raw_items, 1):
                title = item.get("title")
                if title is None or isinstance(title, float) or not str(title).strip():
                    continue
                title = str(title).strip()
                url = clean_url(item.get("url", "") or "")
                mobile_url = item.get("mobileUrl", "") or ""
                rank_entry = [index, total]

                if title in merged:
                    merged[title].ranks.append(rank_entry)
                    continue

                if total > 0:
                    heat = round(max(0, min(100, (1 - index / total) * 100)))
                else:
                    heat = 0
                merged[title] = NewsItem(
                    title=title,
                    source_id=self.source_id,
                    source_name=self.source_name,
                    source_type="hotlist",
                    url=url,
                    mobile_url=mobile_url,
                    rank=index,
                    guid="",
                    published_at=published_date,
                    ranks=[rank_entry],
                    heat_score=heat,
                )
                order.append(title)

            return self._filter_valid([merged[t] for t in order])
        except Exception as e:
            print(f"[NewsnowFetcher] Parse error for {self.source_id}: {e}")
            return []
