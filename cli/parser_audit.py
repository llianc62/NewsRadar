# coding=utf-8
"""Read-only parser quality audit over recent articles.

``python -m cli parser-audit [--days N]``
"""

from __future__ import annotations

import statistics
from typing import Any, Callable, Dict, List, Set

import typer

from cli import app
from config import load_config
from news.parser import registry
from news.parser.quality import assess_parse_quality
from storage.postgres import PostgreSQL

# source_id → fixture 测试模块名（显式映射，命名无法自动推导）；无映射即缺 fixture
FIXTURE_TEST_MAP: Dict[str, str] = {
    "cankaoxiaoxi": "test_cankaoxiaoxi",
    "cctv-world": "test_cctv",
    "chinanews": "test_chinanews",
    "cls-hot": "test_cls",
    "cls-depth": "test_cls",
    "fastbull-news": "test_fastbull",
    "huxiu": "test_huxiu",
    "ifeng": "test_ifeng",
    "ithome": "test_ithome",
    "juejin": "test_juejin",
    "36kr-news": "test_kr36",
    "samrdprc": "test_samrdprc",
    "sspai": "test_sspai",
    "stcn-hot": "test_stcn",
    "thepaper": "test_thepaper",
    "wallstreetcn-hot": "test_wallstreetcn",
    "wallstreetcn-news": "test_wallstreetcn",
    "xinhua-politics": "test_xinhua",
    "xinhua-finance": "test_xinhua",
    "xinhua-world": "test_xinhua",
    "xueqiu-hot": "test_xueqiu",
    "zaobao": "test_zaobao",
    "jiemian-finance": "test_coverage_fixtures",
    "yicai-news": "test_coverage_fixtures",
    "people": "test_coverage_fixtures",
    "chinacdc": "test_coverage_fixtures",
    "csrc-news": "test_coverage_fixtures",
    "gelonghui-hot": "test_coverage_fixtures",
    "huanqiu": "test_coverage_fixtures",
    "ifanr": "test_coverage_fixtures",
}

FLAG_KEYS = (
    "too_short", "no_image", "media_only_invalid",
    "template_noise", "footer_only_noise",
)
FAILURE_KINDS = ("parse_empty", "parse_low_quality")


def _clamp_days(days: int, retention: int) -> int:
    return max(1, min(int(days), int(retention)))


def _enabled_source_ids(config: Dict[str, Any]) -> Set[str]:
    """newsnow sources 全部 + rss sources 中 enabled is not False。"""
    crawler = config.get("crawler", {}) or {}
    ids: Set[str] = set()
    newsnow_sources = (crawler.get("newsnow", {}) or {}).get("sources", []) or []
    for src in newsnow_sources:
        if isinstance(src, dict) and src.get("id"):
            ids.add(src["id"])
    rss_sources = (crawler.get("rss", {}) or {}).get("sources", []) or []
    for src in rss_sources:
        if not isinstance(src, dict) or not src.get("id"):
            continue
        if src.get("enabled") is not False:
            ids.add(src["id"])
    return ids


def audit_articles(
    rows: List[Dict[str, Any]],
    describe: Callable[..., Dict[str, Any]],
    enabled_ids: Set[str],
) -> List[Dict[str, Any]]:
    """Aggregate per-source quality metrics (empty-content rows excluded from
    length/flag metrics, counted in ``empty_content``)."""
    groups: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        source_id = row.get("source_id") or "-"
        group = groups.get(source_id)
        if group is None:
            info = describe(source_id) or {}
            group = {
                "source_id": source_id,
                "parser": info.get("parser", ""),
                "is_default": bool(info.get("is_default")),
                "active": False,
                "articles": 0,
                "empty_content": 0,
                "avg_len": 0.0,
                "median_len": 0,
                "lens": [],
            }
            for key in FLAG_KEYS:
                group[key] = 0
            groups[source_id] = group
        content = row.get("content")
        if content is None or not str(content).strip():
            group["empty_content"] += 1
            continue
        content = str(content)
        group["articles"] += 1
        group["lens"].append(len(content))
        q = assess_parse_quality(content, media_mode="stored_content")
        for key in FLAG_KEYS:
            if key in q["flags"]:
                group[key] += 1

    out: List[Dict[str, Any]] = []
    for source_id in sorted(groups):
        group = groups[source_id]
        lens = group.pop("lens")
        if lens:
            group["avg_len"] = round(sum(lens) / len(lens), 1)
            group["median_len"] = statistics.median(lens)
        else:
            group["avg_len"] = 0.0
            group["median_len"] = 0
        group["active"] = (
            source_id in enabled_ids
            and (group["articles"] + group["empty_content"]) >= 1
        )
        out.append(group)
    return out


def _failure_counts(
    failure_rows: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Dict[str, int]]]:
    """Group content_fetch parse_empty/parse_low_quality rows by source/kind."""
    counts: Dict[str, Dict[str, Dict[str, int]]] = {}
    for row in failure_rows:
        ctx = row.get("context")
        if not isinstance(ctx, dict):
            continue
        kind = ctx.get("error_kind")
        if kind not in FAILURE_KINDS:
            continue
        source_id = ctx.get("source_id") or "-"
        entry = counts.setdefault(source_id, {}).setdefault(
            kind, {"unresolved": 0, "completed": 0})
        status = row.get("status")
        if status in ("pending", "failed"):
            entry["unresolved"] += 1
        elif status == "completed":
            entry["completed"] += 1
    return counts


@app.command("parser-audit")
def parser_audit(
    days: int = typer.Option(7, "--days", help="Lookback window in days"),
) -> None:
    """Read-only per-source parser type and content quality metrics."""
    cfg = load_config("config/config.yaml")
    retention = int(
        cfg.get("crawler", {}).get("failure_retention_days", 7) or 7)
    days = _clamp_days(days, retention)
    pg = PostgreSQL(cfg.get("postgresql", {}))
    pg.connect()
    try:
        rows = pg.list_articles_for_audit(days) or []
        failure_rows = pg.list_failure_records(
            days, task_types=("content_fetch",)) or []
    finally:
        pg.close()
    enabled = _enabled_source_ids(cfg)
    stats = audit_articles(rows, registry.describe, enabled)
    failures = _failure_counts(failure_rows)
    if not stats:
        typer.echo("No articles in window.")
        return
    typer.echo(
        "source | parser | active | articles | empty | avg_len | median_len | "
        "too_short | no_image | media_only_invalid | template_noise | "
        "footer_only_noise | parse_empty(u/c) | parse_low_quality(u/c) | fixture"
    )
    for row in stats:
        sid = row["source_id"]
        f = failures.get(sid, {})
        pe = f.get("parse_empty", {"unresolved": 0, "completed": 0})
        plq = f.get("parse_low_quality", {"unresolved": 0, "completed": 0})
        fixture = FIXTURE_TEST_MAP.get(sid, "-")
        typer.echo(
            f"{sid} | {row['parser']} | {'yes' if row['active'] else 'no'} | "
            f"{row['articles']} | {row['empty_content']} | {row['avg_len']:.1f} | "
            f"{row['median_len']} | {row['too_short']} | {row['no_image']} | "
            f"{row['media_only_invalid']} | {row['template_noise']} | "
            f"{row['footer_only_noise']} | "
            f"{pe['unresolved']}/{pe['completed']} | "
            f"{plq['unresolved']}/{plq['completed']} | {fixture}"
        )
    active_default = [
        r["source_id"] for r in stats if r["active"] and r["is_default"]
    ]
    missing_fixture = [
        r["source_id"] for r in stats if r["source_id"] not in FIXTURE_TEST_MAP
    ]
    typer.echo("\nActive default-chain sources: " + (", ".join(active_default) or "-"))
    typer.echo("Sources without fixture test: " + (", ".join(missing_fixture) or "-"))
