# coding=utf-8
"""Backfill image_origins from recent articles' remote image URLs."""

from typing import Any

import typer

from cli import app
from config import load_config
from news.image_urls import extract_remote_image_urls


def run_backfill_image_origins(pg: Any, days: int) -> dict:
    """Register remote image URLs of recent articles (idempotent)."""
    rows = pg.get_article_contents_for_image_seed(days) or []
    items = []
    for article_url, content in rows:
        for url in extract_remote_image_urls(content or ""):
            items.append((url, article_url or ""))
    inserted = pg.record_image_urls(items) if items else 0
    return {"articles": len(rows), "urls": len(items), "inserted": inserted}


@app.command("backfill-image-origins")
def backfill_image_origins(
    days: int = typer.Option(7, "--days", min=0, help="回填窗口（天）"),
):
    """Seed image_origins from articles updated within the last --days."""
    from storage.postgres import PostgreSQL

    cfg = load_config("config/config.yaml")
    pg = PostgreSQL(cfg.get("postgresql", {}))
    pg.connect()
    pg.init_schema()
    try:
        result = run_backfill_image_origins(pg, days)
    finally:
        pg.close()
    print(f"[ImageOrigins] 文章 {result['articles']} 篇，"
          f"候选 URL {result['urls']} 条，新登记 {result['inserted']} 行")
