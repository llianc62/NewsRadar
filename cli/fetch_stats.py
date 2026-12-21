# coding=utf-8
"""Read-only failure aggregation over failed_tasks.

``python -m cli fetch-stats [--days N] [--task-type content_fetch]``
"""

from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import typer

from cli import app
from config import load_config
from storage.postgres import PostgreSQL


def _context(row: Dict[str, Any]) -> Dict[str, Any]:
    ctx = row.get("context")
    return ctx if isinstance(ctx, dict) else {}


def aggregate_failure_stats(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group failure rows by (task_type, source, host, error_kind)."""
    totals_by_type: Dict[str, int] = {}
    groups: Dict[tuple, Dict[str, Any]] = {}
    for row in rows:
        ctx = _context(row)
        task_type = row.get("task_type") or "-"
        source = ctx.get("source_name") or ctx.get("source_id") or "-"
        host = ctx.get("host") or ""
        if not host:
            url = ctx.get("url") or ctx.get("article_url") or ""
            try:
                host = urlparse(url).hostname or ""
            except Exception:
                host = ""
        host = host or "-"
        error_kind = ctx.get("error_kind") or "legacy"
        key = (task_type, source, host, error_kind)
        group = groups.get(key)
        if group is None:
            group = {
                "task_type": task_type,
                "source": source,
                "host": host,
                "error_kind": error_kind,
                "unresolved": 0,
                "completed": 0,
                "total": 0,
                "share": 0.0,
            }
            groups[key] = group
        status = row.get("status")
        if status in ("pending", "failed"):
            group["unresolved"] += 1
        elif status == "completed":
            group["completed"] += 1
        group["total"] += 1
        totals_by_type[task_type] = totals_by_type.get(task_type, 0) + 1
    for group in groups.values():
        denom = totals_by_type.get(group["task_type"], 0) or 1
        group["share"] = round(group["total"] / denom * 100, 1)
    return sorted(
        groups.values(),
        key=lambda r: (r["task_type"], -r["total"], r["source"],
                       r["host"], r["error_kind"]),
    )


@app.command("fetch-stats")
def fetch_stats(
    days: int = typer.Option(7, "--days", help="Lookback window in days"),
    task_type: Optional[str] = typer.Option(
        None, "--task-type", help="Filter by task_type"),
) -> None:
    """Show failed_tasks counts and shares by source/host/error_kind."""
    cfg = load_config("config/config.yaml")
    retention = int(
        cfg.get("crawler", {}).get("failure_retention_days", 7) or 7)
    days = max(1, min(int(days), retention))
    pg = PostgreSQL(cfg.get("postgresql", {}))
    pg.connect()
    try:
        rows = pg.list_failure_records(days)
    finally:
        pg.close()
    if task_type:
        rows = [r for r in rows if r.get("task_type") == task_type]
    stats = aggregate_failure_stats(rows or [])
    if not stats:
        typer.echo("No failure records.")
        return
    current = None
    for row in stats:
        if row["task_type"] != current:
            current = row["task_type"]
            typer.echo(f"\n[{current}]")
            typer.echo("  source | host | error_kind | unresolved | completed | total | share%")
        typer.echo(
            f"  {row['source']} | {row['host']} | {row['error_kind']} | "
            f"{row['unresolved']} | {row['completed']} | "
            f"{row['total']} | {row['share']:.1f}"
        )
