# coding=utf-8
"""Distill command — 存量新闻提炼回填。

反连接找出"有正文但无新鲜提炼行"的文章（含 refetch 后 content_hash
失配的过期行），逐条 LLM 提炼并写入 news_distilled / news_embeddings。
失败条目进 failed_tasks 重试体系（指数退避），不在本次运行内重锤。

用法::

    python -m cli distill --start "2026-11-01" --end "2026-11-30"
    python -m cli distill --dry-run          # 只估数量与 token
"""

from cli import app
from config import load_config


@app.command()
def distill(
    start: str = "",
    end: str = "",
    dry_run: bool = False,
):
    """Backfill news distillation for existing articles (date range optional)."""
    from datetime import datetime

    from news.crawler import Crawler
    from storage.postgres import PostgreSQL

    for label, value in (("--start", start), ("--end", end)):
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                raise ValueError(f"{label} 需要 YYYY-MM-DD 格式，收到: {value!r}")

    config = load_config("config/config.yaml")
    db = PostgreSQL(config["postgresql"])
    db.connect()
    db.init_schema()
    try:
        crawler = Crawler(config, pg_db=db)
        result = crawler.backfill_distilled(
            db, date_from=start or None, date_to=end or None, dry_run=dry_run)
    finally:
        db.close()

    if dry_run:
        print(f"[Distill] 待提炼 {result['total']} 篇，"
              f"预估 ~{result['estimated_tokens']} tokens（含失败重试会更高）")
        return
    print(f"[Distill] 完成：成功 {result['success']} / 失败 {result['failed']} "
          f"/ 共 {result['total']}（失败条目已入 failed_tasks 退避重试）")
