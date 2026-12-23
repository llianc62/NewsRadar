# coding=utf-8
"""Backfill image_origins from recent articles' remote image URLs."""

import hashlib
from typing import Any, Optional

import typer

from cli import app
from config import load_config
from news.image_paths import build_image_object_dates, rewrite_legacy_image_paths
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


def run_migrate_legacy_image_paths(
    pg: Any,
    storage: Any,
    apply: bool,
    batch_size: int = 500,
    limit: Optional[int] = None,
) -> dict:
    """Rewrite legacy bare image paths to dated S3 paths (dry-run unless apply)."""
    list_keys = getattr(storage, "list_all_keys", None)
    if not callable(list_keys):
        raise RuntimeError(f"storage 不支持列举对象: {type(storage).__name__}")
    try:
        keys = list_keys("news/")
    except Exception as e:
        raise RuntimeError("S3 对象列举失败") from e
    if keys is None:
        raise RuntimeError("S3 对象列举失败")
    dates_by_name = build_image_object_dates(keys)
    if not dates_by_name:
        raise RuntimeError("S3 未发现图片对象")

    scanned = 0
    changed_articles = 0
    rewritten_refs = 0
    unresolved_refs = 0
    hash_updates = 0
    conflicts = 0
    after_id = 0
    while True:
        if limit is not None and scanned >= limit:
            break
        take = batch_size if limit is None else min(batch_size, limit - scanned)
        rows = pg.get_legacy_image_articles(after_id, take)
        if not rows:
            break
        updates = []
        rewritten_by_id = {}
        for article_id, url, created_at, updated_at, content in rows:
            new_content, rewritten, unresolved = rewrite_legacy_image_paths(
                content, dates_by_name, created_at, updated_at
            )
            scanned += 1
            unresolved_refs += unresolved
            if new_content == content:
                continue
            old_hash = new_hash = None
            if url:
                old_hash = hashlib.sha256(
                    (content or "")[:4000].encode("utf-8")
                ).hexdigest()
                new_hash = hashlib.sha256(
                    new_content[:4000].encode("utf-8")
                ).hexdigest()
                if new_hash == old_hash:
                    old_hash = new_hash = None
            updates.append((article_id, content, new_content, url, old_hash, new_hash))
            rewritten_by_id[article_id] = rewritten
        if not apply:
            changed_articles += len(updates)
            rewritten_refs += sum(rewritten_by_id.values())
            hash_updates += sum(1 for u in updates if u[4] is not None)
        elif updates:
            articles_updated, hashes_updated, conflict_ids = (
                pg.apply_legacy_image_updates(updates)
            )
            conflict_set = set(conflict_ids)
            changed_articles += articles_updated
            hash_updates += hashes_updated
            conflicts += len(conflict_ids)
            rewritten_refs += sum(
                rewritten for article_id, rewritten in rewritten_by_id.items()
                if article_id not in conflict_set
            )
        after_id = rows[-1][0]

    return {
        "scanned": scanned,
        "changed_articles": changed_articles,
        "rewritten_refs": rewritten_refs,
        "unresolved_refs": unresolved_refs,
        "hash_updates": hash_updates,
        "conflicts": conflicts,
        "applied": apply,
    }


@app.command("migrate-legacy-image-paths")
def migrate_legacy_image_paths(
    apply: bool = typer.Option(
        False, "--apply", help="真正写入数据库；默认只演练(不写库)"),
    batch_size: int = typer.Option(
        500, "--batch-size", min=1, help="每批读取/提交行数"),
    limit: Optional[int] = typer.Option(
        None, "--limit", min=1, help="只扫描前 N 篇文章用于小批量验证"),
):
    """把正文旧裸 images/ 路径迁移为带日期路径（默认演练不写库）。"""
    from storage.files import S3Storage
    from storage.postgres import PostgreSQL

    cfg = load_config("config/config.yaml")
    try:
        storage = S3Storage(cfg.get("storage", {}).get("resource", {}))
    except Exception as e:
        print(f"[LegacyImagePaths] S3 配置不可用: {e}")
        raise typer.Exit(code=1)
    pg = PostgreSQL(cfg.get("postgresql", {}))
    try:
        pg.connect()
        pg.init_schema()
        result = run_migrate_legacy_image_paths(
            pg, storage, apply=apply, batch_size=batch_size, limit=limit)
    except Exception as e:
        print(f"[LegacyImagePaths] 迁移失败: {e}")
        raise typer.Exit(code=1)
    finally:
        pg.close()
    if apply:
        print(f"[LegacyImagePaths] 已迁移：扫描 {result['scanned']} 篇（LIKE 超集），"
              f"改写 {result['changed_articles']} 篇，"
              f"共 {result['rewritten_refs']} 处，"
              f"未解析 {result['unresolved_refs']} 处，"
              f"实际更新提炼 hash {result['hash_updates']} 行")
        if result["conflicts"] > 0:
            print(f"[LegacyImagePaths] 并发冲突 {result['conflicts']} 篇，"
                  f"未覆盖新正文；可重跑补齐")
    else:
        print(f"[LegacyImagePaths] 演练：扫描 {result['scanned']} 篇（LIKE 超集），"
              f"待改写 {result['changed_articles']} 篇，"
              f"共 {result['rewritten_refs']} 处，"
              f"未解析 {result['unresolved_refs']} 处，"
              f"将尝试更新提炼 hash {result['hash_updates']} 条"
              f"（仅命中当前 hash 匹配的提炼行）（未写库，加 --apply 执行）")
