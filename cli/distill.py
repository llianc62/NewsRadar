# coding=utf-8
"""Distill command — 存量新闻提炼回填。

反连接找出"有正文但无新鲜提炼行"的文章（含 refetch 后 content_hash
失配的过期行），逐条 LLM 提炼并写入 news_distilled / news_embeddings。
失败条目进 failed_tasks 重试体系（指数退避），不在本次运行内重锤。

用法::

    python -m cli distill --start "2026-11-01" --end "2026-11-30"
    python -m cli distill --all --limit 5000   # 无日期范围须显式 --all
    python -m cli distill --start ... --dry-run  # 只估数量与 token
"""

import typer

from cli import app
from config import load_config

# 无日期范围时的默认单次上限——防止一条无 LIMIT 的全库反连接
# （带正文逐行 sha256）拖垮库
DEFAULT_LIMIT = 5000


@app.command()
def distill(
    start: str = "",
    end: str = "",
    backfill_all: bool = typer.Option(
        False, "--all",
        help="不带 --start/--end 时显式确认回填（仍受 --limit 上限约束）"),
    limit: int = typer.Option(
        DEFAULT_LIMIT, "--limit", min=1, help="单次回填条数上限"),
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

    if not (start or end) and not backfill_all:
        raise ValueError(
            "不带 --start/--end 时需显式 --all 确认全库回填"
            "（建议先用 --dry-run --limit 评估）")

    config = load_config("config/config.yaml")
    db = PostgreSQL(config["postgresql"])
    db.connect()
    db.init_schema()
    try:
        from news.distill_batch import build_batch_analyzer
        crawler = Crawler(config, pg_db=db)
        try:
            analyzer = build_batch_analyzer(config, db)
        except ValueError as e:
            raise ValueError(
                f"cli distill 需要本地 Ollama 提炼配置（MODELS_DISTILL_* 指向 "
                f"localhost 且 batch_distill 段存在）；当前配置不可用：{e}") from e
        result = crawler.backfill_distilled(
            db, analyzer, date_from=start or None, date_to=end or None,
            limit=limit, dry_run=dry_run)
    finally:
        db.close()

    if dry_run:
        print(f"[Distill] 待提炼 {result['total']} 篇，"
              f"预估 ~{result['estimated_tokens']} tokens（含失败重试会更高）")
        return
    print(f"[Distill] 完成：成功 {result['success']} / 失败 {result['failed']} "
          f"/ 共 {result['total']}（失败条目已入 failed_tasks 退避重试；"
          f"超出 --limit 的部分下次运行继续）")
