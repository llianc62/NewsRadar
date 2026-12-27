#!/usr/bin/env python3
"""Read-only P3 budget calibration report (never mutates config or DB)."""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg2.extras

from agent.calibration import render_calibration_report, simulate_budget
from agent.context import BudgetConfig

_PRESETS = ("96k", "128k", "192k", "256k", "384k")
_SUM_KEYS = (
    "chat_calls", "prompt_tokens_total", "compactions", "summarize_calls",
    "hard_limit_violations", "merged_blocks", "evicted_blocks", "turns",
)
_MAX_KEYS = ("prompt_p95", "top_n_tokens_p95")


def _parse_presets(value: str) -> list[str]:
    presets = [p.strip().lower() for p in value.split(",") if p.strip()]
    invalid = [p for p in presets if p not in _PRESETS]
    if invalid:
        raise argparse.ArgumentTypeError(
            f"invalid preset(s): {', '.join(invalid)}")
    return presets


def _parse_top_n(value: str) -> list[int]:
    result = []
    for raw in value.split(","):
        text = raw.strip()
        if not text:
            continue
        try:
            number = int(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"invalid top-n: {text}") from exc
        if number not in (1, 2, 3):
            raise argparse.ArgumentTypeError("top-n must be 1, 2 or 3")
        result.append(number)
    if not result:
        raise argparse.ArgumentTypeError("at least one top-n value required")
    return result


def _candidate_budgets(config: dict, presets: list[str],
                       top_n_values: list[int]) -> list[BudgetConfig]:
    base_context = dict(config.get("context") or {})
    base_context.pop("working_budget_tokens", None)
    raw_models = (config.get("agent") or {}).get("models") or {}
    models: dict = {}
    for alias, model_cfg in raw_models.items():
        if not isinstance(model_cfg, dict):
            models[alias] = model_cfg
            continue
        copied = dict(model_cfg)
        budget_override = copied.get("budget")
        if isinstance(budget_override, dict):
            cleaned = dict(budget_override)
            for key in ("working_budget_preset", "working_budget_tokens",
                        "top_n_turns"):
                cleaned.pop(key, None)
            copied["budget"] = cleaned
        models[alias] = copied
    candidates: list[BudgetConfig] = []
    for preset in presets:
        for top_n in top_n_values:
            context = dict(base_context)
            context["working_budget_preset"] = preset
            context["top_n_turns"] = top_n
            candidates.append(BudgetConfig.from_config({
                "context": context,
                "agent": {"models": models},
            }))
    return candidates


def _simulate_sessions(
    session_rows: dict[int, list[dict]], budget: BudgetConfig,
) -> dict:
    total = {key: 0 for key in _SUM_KEYS}
    p95: dict[str, int] = {key: 0 for key in _MAX_KEYS}
    for rows in session_rows.values():
        result = simulate_budget(
            rows, budget, fixed_tokens=budget.fixed_overhead_tokens)
        for key in _SUM_KEYS:
            total[key] += int(result.get(key) or 0)
        for key in _MAX_KEYS:
            p95[key] = max(p95[key], int(result.get(key) or 0))
    total.update(p95)
    total["working_budget_tokens"] = budget.working_budget_tokens
    total["working_budget_preset"] = budget.working_budget_preset
    total["preset"] = budget.working_budget_preset
    total["top_n_turns"] = budget.top_n_turns
    return total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Agent P3 calibration report (read-only)")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--out", default="")
    parser.add_argument("--presets", type=_parse_presets,
                        default=_parse_presets(",".join(_PRESETS)))
    parser.add_argument("--top-n", type=_parse_top_n,
                        default=_parse_top_n("1,2,3"))
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be >= 1")

    from config import load_config
    from storage.postgres import PostgreSQL

    config = load_config("config/config.yaml")
    pg = PostgreSQL(config["postgresql"])
    pg.connect()
    try:
        with pg.get_conn() as conn:
            with conn.cursor(
                    cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                interval = f"{int(args.days)} days"
                cur.execute(
                    """SELECT id, session_id, turn_id, role, content,
                              created_at
                       FROM agent_messages
                       WHERE created_at >= NOW() - %s::interval
                         AND role IN ('user', 'assistant', 'tool')
                       ORDER BY session_id ASC, created_at ASC, id ASC
                       LIMIT 50000""",
                    (interval,),
                )
                message_rows = cur.fetchall()
                cur.execute(
                    """SELECT COUNT(*) AS calls
                       FROM agent_usage
                       WHERE created_at >= NOW() - %s::interval""",
                    (interval,),
                )
                usage_row = cur.fetchone() or {}
                usage_calls = int(usage_row.get("calls") or 0)
                cur.execute(
                    """SELECT event, detail
                       FROM agent_context_events
                       WHERE created_at >= NOW() - %s::interval
                       ORDER BY created_at ASC
                       LIMIT 50000""",
                    (interval,),
                )
                event_rows = cur.fetchall()
    finally:
        pg.close()

    session_rows: dict[int, list[dict]] = {}
    for row in message_rows or []:
        session_id = int(row.get("session_id") or 0)
        session_rows.setdefault(session_id, []).append(dict(row))
    candidates = _candidate_budgets(
        config, args.presets, args.top_n)
    results = [_simulate_sessions(session_rows, budget)
               for budget in candidates]
    results.sort(key=lambda r: (
        int(r.get("prompt_tokens_total") or 0),
        int(r.get("working_budget_tokens") or 0),
        int(r.get("turns") or 0),
    ))
    report = render_calibration_report(
        results, days=args.days, usage_calls=usage_calls,
        events=[dict(r) for r in (event_rows or [])])
    print(report)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
