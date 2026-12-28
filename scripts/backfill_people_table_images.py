#!/usr/bin/env python3
"""回填人民日报（people）正文中被 markdownify 丢弃的表格内图片。

人民网版式把正文图放在 ``<table><td>`` 里；旧版 markdownify 丢弃
单元格内图片，正文只留下空表格占位。本脚本用修复后的 parser 重抓
受影响文章并回填 content（同事务登记 image_origins），再走现有
图片更新管线下载。

候选口径：``source_id='people'`` 且 content 含空图片表格占位
（``|  |`` / ``| --- |`` / ``|  |``）；回填后占位行变为图片 markdown，
不再命中（脚本可重复执行）。仅当重抓后图片数增加才写库。

用法：
    python scripts/backfill_people_table_images.py            # 默认 dry-run
    python scripts/backfill_people_table_images.py --apply
    python scripts/backfill_people_table_images.py --apply --limit 50
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import load_config  # noqa: E402
from news.crawler import Crawler  # noqa: E402
from news.image_urls import extract_remote_image_urls  # noqa: E402

# markdownify 把 td 内图片丢掉后留下的单列表格空占位。
EMPTY_IMAGE_TABLE_RE = r"\|[ \t]*\|\n\|[ \t-]*---[ \t-]*\|\n\|[ \t]*\|"


def fetch_candidates(pg, source_id="people", days=None, limit=None):
    sql = """SELECT id, url, content FROM news_articles
             WHERE source_id = %s AND content ~ %s"""
    params = [source_id, EMPTY_IMAGE_TABLE_RE]
    if days is not None:
        sql += " AND created_at >= NOW() - make_interval(days => %s)"
        params.append(days)
    sql += " ORDER BY id DESC"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    with pg.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall() or []
    return [(int(r[0]), r[1], r[2] or "") for r in rows]


def backfill(crawler, pg, *, apply=False, source_id="people",
             days=None, limit=None):
    candidates = fetch_candidates(
        pg, source_id=source_id, days=days, limit=limit)
    stats = {"candidates": len(candidates), "recoverable": 0, "updated": 0,
             "unchanged": 0, "failed": 0}
    updated_urls = []
    for article_id, url, old_content in candidates:
        old_count = len(extract_remote_image_urls(old_content))
        try:
            item = crawler._fetch_parse_item(url)
        except Exception as e:
            stats["failed"] += 1
            print(f"[Backfill] skip id={article_id} {url}: {e}")
            continue
        new_content = item.content or ""
        new_count = len(extract_remote_image_urls(new_content))
        if new_count <= old_count:
            stats["unchanged"] += 1
            continue
        stats["recoverable"] += 1
        if not apply:
            print(f"[Backfill][dry-run] id={article_id} {url}: "
                  f"images {old_count} -> {new_count}")
            continue
        try:
            ok = pg.update_article_content(article_id, new_content)
        except Exception as e:
            stats["failed"] += 1
            print(f"[Backfill] write failed id={article_id} {url}: {e}")
            continue
        if not ok:
            stats["failed"] += 1
            print(f"[Backfill] article missing id={article_id} {url}")
            continue
        stats["updated"] += 1
        updated_urls.append(url)
        print(f"[Backfill] updated id={article_id} {url}: "
              f"images {old_count} -> {new_count}")
    if apply and updated_urls:
        try:
            img_stats = crawler.update_images(article_urls=updated_urls)
            stats["images"] = img_stats
            print(f"[Backfill] image pipeline: {img_stats}")
        except Exception as e:
            stats["failed"] += 1
            print(f"[Backfill] image pipeline failed (image_origins already "
                  f"registered, daemon image job will retry): {e}")
    return stats


def main():
    parser = argparse.ArgumentParser(
        description="回填人民日报正文表格内丢失的图片")
    parser.add_argument("--apply", action="store_true",
                        help="写入数据库并触发图片下载（默认只预演）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只预演、不写库（默认行为）")
    parser.add_argument("--source-id", default="people",
                        help="限制 source_id（默认 people）")
    parser.add_argument("--days", type=int, default=None,
                        help="只处理最近 N 天创建的文章（默认全部历史）")
    parser.add_argument("--limit", type=int, default=None,
                        help="最多处理 N 篇（抽样/小批量验证用）")
    args = parser.parse_args()
    if args.apply and args.dry_run:
        parser.error("--apply 与 --dry-run 不能同时使用")

    from storage.postgres import PostgreSQL

    config = load_config("config/config.yaml")
    pg = PostgreSQL(config.get("postgresql", {}))
    pg.connect()
    pg.init_schema()
    crawler = Crawler(config, pg_db=pg)
    try:
        stats = backfill(
            crawler, pg, apply=args.apply, source_id=args.source_id,
            days=args.days, limit=args.limit,
        )
    finally:
        crawler.close()
        pg.close()
    print(f"[Backfill] done: {stats}")


if __name__ == "__main__":
    main()
