# coding=utf-8
"""Abstract base class for per-source news fetchers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, List, Optional

from news.models import NewsItem

if TYPE_CHECKING:
    from news.fetcher.runner import HostRateLimiter


class Fetcher(ABC):
    """One configured source (a hot-list platform or an RSS feed) = one instance.

    Attributes:
        source_id: Source identifier from config.
        source_name: Display name.
        source_type: ``"hotlist"`` | ``"rss"``.
        enabled: Whether this instance should be fetched.
    """

    source_id: str
    source_name: str
    source_type: str
    enabled: bool

    @staticmethod
    def _valid(item: NewsItem) -> bool:
        """Item is valid when it has a URL, or (guid and content)."""
        url = (item.url or "").strip()
        if url:
            return True
        return bool((item.guid or "").strip() and (item.content or "").strip())

    def _filter_valid(self, items: List[NewsItem]) -> List[NewsItem]:
        valid: List[NewsItem] = []
        for item in items:
            if self._valid(item):
                valid.append(item)
            else:
                print(
                    f"[Fetcher] Drop invalid item: source={self.source_id} "
                    f"title={item.title!r} url={item.url!r} guid={item.guid!r}"
                )
        return valid

    @abstractmethod
    def fetch_items(self, limiter: Optional["HostRateLimiter"] = None) -> List[NewsItem]:
        """Fetch this source and return validated :class:`NewsItem` objects.

        Request/parse failures are logged internally and yield an empty list.
        """
        ...
