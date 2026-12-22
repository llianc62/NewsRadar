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


def run_reconcile_image_origins(pg: Any, storage: Any, days: int) -> dict:
    """Check mapped image_origins rows against S3 objects; clear missing."""
    list_keys = getattr(storage, "list_all_keys", None)
    if not callable(list_keys):
        raise RuntimeError(f"storage 不支持列举对象: {type(storage).__name__}")
    try:
        keys = list_keys("news/")
    except Exception as e:
        raise RuntimeError("S3 对象列举失败") from e
    if keys is None:
        raise RuntimeError("S3 对象列举失败")
    existing = {k for k in keys if "/images/" in k}
    mapped = pg.list_mapped_image_origins(days) or []
    missing = [h for h, key in mapped if key not in existing]
    cleared = pg.clear_missing_image_origins(missing) if missing else 0
    return {"checked": len(mapped), "missing": len(missing), "cleared": cleared}


@app.command("reconcile-image-origins")
def reconcile_image_origins(
    days: int = typer.Option(
        7, "--days", min=1,
        help="检查窗口（天）：过滤 image_origins.updated_at（最近一次写映射/"
             "回置的时间），不是图片首次下载时间；更早的老图需传更大的 --days",
    ),
):
    """Check mapped image_origins rows in the window against S3; reset missing."""
    from storage.files import S3Storage
    from storage.postgres import PostgreSQL

    cfg = load_config("config/config.yaml")
    try:
        storage = S3Storage(cfg.get("storage", {}).get("resource", {}))
    except Exception as e:
        print(f"[ImageOrigins] S3 配置不可用: {e}")
        raise typer.Exit(code=1)
    pg = PostgreSQL(cfg.get("postgresql", {}))
    try:
        pg.connect()
        pg.init_schema()
        result = run_reconcile_image_origins(pg, storage, days)
    except Exception as e:
        print(f"[ImageOrigins] 检查失败: {e}")
        raise typer.Exit(code=1)
    finally:
        pg.close()
    print(f"[ImageOrigins] 检查 {result['checked']} 行，"
          f"缺失 {result['missing']} 行，"
          f"回置待下载 {result['cleared']} 行")
