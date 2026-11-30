#!/usr/bin/env python3
"""迁移脚本：将 news_articles.url 统一为 normalize_url 归一后的形式。

背景：抓取管线已改为入库前剥掉 utm 等跟踪参数（news/crawler.py
normalize_item_urls）。存量行里仍躺着带参数的原始 URL——不迁移的话，
同一文章会在 ``(source_id, url)`` UPSERT 键上分裂成两行（旧行带 utm、
新行干净）。

行为：
  1. 全表读出 (id, source_id, url, has_content, created_at)；
  2. 按 (source_id, 归一后url) 分组；组内保留「有正文优先、否则最新」的
     一行 UPDATE 为归一 URL，其余行 DELETE（同文重复行合并）；
  3. URL 本就干净的单行不动（幂等，可重复跑）。

用法（务必先备份，见下方提示）：
    python scripts/migrate_normalize_urls.py --dry-run
    python scripts/migrate_normalize_urls.py --execute
"""

import argparse
import sys
import os
from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg2
import psycopg2.extras

from utils import normalize_url


def plan_url_merge(rows: List[Dict]) -> Tuple[List[Tuple[Dict, str]], List[Dict]]:
    """Pure planning: rows -> (updates, deletes).

    ``rows`` items need keys: id, source_id, url, has_content, created_at.
    updates = [(row, new_url)]; deletes = [row]. Keeper per group: has_content
    first (stable sort by created_at desc within). DELETE 先于 UPDATE 执行,
    避免与组内已处于归一 URL 的行撞唯一键。
    """
    groups: Dict[Tuple[str, str], List[Dict]] = defaultdict(list)
    for row in rows:
        norm = normalize_url(row["url"] or "")
        row["_norm"] = norm
        groups[(row["source_id"], norm)].append(row)

    updates: List[Tuple[Dict, str]] = []
    deletes: List[Dict] = []
    for members in groups.values():
        # 先按 created_at 倒序（新→旧），再按 has_content 稳定排序：
        # 有正文者胜出，同正文状态时最新的胜出
        members.sort(key=lambda m: m["created_at"] or datetime.min, reverse=True)
        members.sort(key=lambda m: not m["has_content"])
        keeper = members[0]
        deletes.extend(members[1:])
        if keeper["url"] != keeper["_norm"]:
            updates.append((keeper, keeper["_norm"]))
    return updates, deletes


def _print_summary(total: int, updates, deletes) -> None:
    merged = [d for d in deletes]
    print(f"扫描行数: {total}")
    print(f"待删除(同文重复行): {len(deletes)}")
    print(f"待更新 URL: {len(updates)}")
    for d in deletes[:15]:
        print(f"  DELETE id={d['id']} {d['source_id']} {d['url'][:90]}")
    for row, new_url in updates[:15]:
        print(f"  UPDATE id={row['id']} {row['source_id']}")
        print(f"    {row['url'][:90]}")
        print(f"    -> {new_url[:90]}")
    shown = min(len(deletes), 15) + min(len(updates), 15)
    if shown and (len(deletes) > 15 or len(updates) > 15):
        print("  ... 其余省略")


def migrate(dry_run: bool = False) -> None:
    from config import load_config

    config = load_config()
    pg = config["postgresql"]
    conn = psycopg2.connect(
        host=pg["host"], port=pg["port"], database=pg["database"],
        user=pg["user"], password=pg["password"],
    )
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """SELECT id, source_id, url,
                          (content IS NOT NULL AND content <> '') AS has_content,
                          created_at
                   FROM news_articles"""
            )
            rows = list(cur.fetchall())
        if not rows:
            print("news_articles 为空,无事可做。")
            return

        updates, deletes = plan_url_merge([dict(r) for r in rows])
        _print_summary(len(rows), updates, deletes)

        if dry_run:
            print("\n[Dry Run] 未执行任何写操作。使用 --execute 执行迁移。")
            return
        if not deletes and not updates:
            print("\n所有 URL 已是归一形式,无需迁移。")
            return

        print("\n执行迁移(单事务)...")
        with conn.cursor() as cur:
            # 先删同文重复行,再更新保留行,避免撞 (source_id, url) 唯一键
            if deletes:
                cur.execute(
                    "DELETE FROM news_articles WHERE id = ANY(%s)",
                    ([d["id"] for d in deletes],),
                )
                print(f"已删除 {cur.rowcount} 行")
            for row, new_url in updates:
                cur.execute(
                    "UPDATE news_articles SET url = %s, updated_at = NOW() "
                    "WHERE id = %s",
                    (new_url, row["id"]),
                )
        conn.commit()
        print(f"迁移完成: 删除 {len(deletes)} 行, 更新 {len(updates)} 行 URL。")
    finally:
        conn.close()


if __name__ == "__main__":
    print(
        "提示: 本脚本会删除同文重复行。建议先备份:\n"
        "  pg_dump -t news_articles <db> > news_articles_backup.sql\n"
    )
    parser = argparse.ArgumentParser(description="归一化 news_articles.url")
    parser.add_argument("--dry-run", action="store_true", help="预览变更,不实际执行")
    parser.add_argument("--execute", action="store_true", help="确认执行迁移")
    args = parser.parse_args()
    if not args.dry_run and not args.execute:
        print("请指定 --dry-run 预览或 --execute 执行迁移。")
        sys.exit(1)
    migrate(dry_run=args.dry_run)
