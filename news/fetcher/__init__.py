# coding=utf-8
"""News fetcher package.

Provides a pluggable fetcher hierarchy for different news data sources::

    Fetcher (abstract base)
    ├── NewsnowFetcher — NewsNow hot-list API (one platform per instance)
    └── RssFetcher     — RSS/Atom/JSON Feed (one feed per instance)
    SourceRunner       — parallel fetch + config-order merge
"""

from news.fetcher.fetcher import Fetcher
from news.fetcher.newsnow import NewsnowFetcher
from news.fetcher.rss import RssFetcher
from news.fetcher.runner import HostRateLimiter, SourceRunner

__all__ = [
    "Fetcher", "NewsnowFetcher", "RssFetcher",
    "HostRateLimiter", "SourceRunner",
]
