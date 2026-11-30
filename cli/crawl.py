# coding=utf-8
"""Crawl command — cloud CI entry point.

Fetches news from all configured sources, downloads article body,
and persists to SQLite.  This is the fixed cloud-CI workflow; for
manual testing use ``grab-one``.
"""

from cli import app
from config import load_config
from news.crawler import Crawler, OutputStyle


def _shard_key(date: str, now) -> str:
    """S3 key for one append-only DB shard: ``db/<date>/<HHMMSS>.db``."""
    return f"db/{date}/{now.strftime('%H%M%S')}.db"


@app.command()
def crawl():
    """Fetch news from all sources → download content → save to SQLite.

    Cloud CI fixed workflow — no flags needed.
    """
    from pathlib import Path

    from storage.s3 import S3Client
    from utils import get_configured_time

    config = load_config("config/config.yaml")
    tz = config["app"]["timezone"]
    now = get_configured_time(tz)
    date = now.strftime("%Y-%m-%d")
    data_dir = config["storage"]["local"].get("data_path", "output")
    db_path = Path(data_dir) / "db" / f"{date}.db"

    s3 = S3Client.init_by_config(config["storage"]["cloud"])
    if not s3:
        raise ValueError(
            "crawl requires S3 storage. "
            "Configure storage.cloud in config/config.yaml or set CLOUD_S3_* env vars."
        )

    # ── Crawl daily news ───────────────────────
    crawler = Crawler(config)
    crawler.fetch_all(OutputStyle.SQLITE)
    crawler.close()

    # ── Upload SQLite to S3 ──────────────────────────────────────
    if not db_path.exists():
        print(f"[Crawl] DB file not found: {db_path}")
        return

    shard_key = _shard_key(date, now)
    if s3.upload_file(db_path, shard_key, content_type="application/x-sqlite3"):
        print(f"[Crawl] Uploaded {db_path} -> {shard_key}")
    else:
        print(f"[Crawl] Upload failed for {shard_key}")
