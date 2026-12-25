# coding=utf-8
"""Cloud crawl shard keys + sync key-date parsing."""

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from cli.crawl import _shard_key
from news.crawler import Crawler, _db_key_date


def _make_crawler():
    config = {
        "crawler": {
            "max_workers": 2, "timeout": 30, "max_retry": 3,
            "newsnow": {"enabled": True, "sources": []},
            "rss": {"enabled": True, "sources": []},
        },
        "storage": {"cloud": {}},
        "app": {"timezone": "UTC"},
    }
    return Crawler(config)


def test_crawl_upload_key_is_append_only_shard():
    key = _shard_key("2026-11-30", datetime(2026, 11, 30, 10, 30, 55))
    assert key == "db/2026-11-30/103055.db"
    assert key != "db/2026-11-30.db"


@pytest.mark.parametrize("key,expected", [
    ("db/2026-06-10.db", "2026-06-10"),             # legacy daily key
    ("db/2026-11-30/103055.db", "2026-11-30"),      # append-only shard
    ("db/manual-backup.db", None),                  # unknown → skipped
])
def test_db_key_date(key, expected):
    assert _db_key_date(key) == expected


def test_rows_to_newsdata_normalizes_tracking_params():
    c = _make_crawler()
    rows = [{"url": "https://x.com/a?utm_source=rss&id=1", "source_id": "s"}]
    data = c._rows_to_newsdata(rows, "2026-11-30")
    assert data.items["s"][0].url == "https://x.com/a?id=1"


def test_sync_from_cloud_downloads_shards_and_legacy_skips_unknown(monkeypatch):
    c = _make_crawler()
    storage = MagicMock()
    storage.list_objects.return_value = [
        "db/2026-06-10.db",
        "db/2026-11-30/103055.db",
        "db/manual-backup.db",
    ]
    storage.download_to_temp.return_value = "/nonexistent/tmp.db"
    monkeypatch.setattr("storage.s3.S3Client.init_by_config", lambda cfg: storage)

    pg = MagicMock()
    pg.get_latest_cloud_sync_date.return_value = None
    monkeypatch.setattr(c, "_get_pg_db", lambda: pg)
    monkeypatch.setattr(c, "_read_sqlite_db", lambda path: [])

    c.sync_from_cloud()

    downloaded = [call.args[0] for call in storage.download_to_temp.call_args_list]
    assert downloaded == ["db/2026-06-10.db", "db/2026-11-30/103055.db"]


def test_sync_from_cloud_passes_shard_date_to_rows(monkeypatch):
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
        lambda path: [{"url": "https://x/a", "source_id": "s"}],
    )
    monkeypatch.setattr(c, "enrich_content", lambda *a, **k: None)

    captured = {}

    def fake_rows(rows, date_str):
        captured["date_str"] = date_str
        return MagicMock()

    monkeypatch.setattr(c, "_rows_to_newsdata", fake_rows)

    c.sync_from_cloud()

    assert captured["date_str"] == "2026-11-30"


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
