"""Deterministic token-only budget calibration simulation (P3)."""

from __future__ import annotations

import json
import math
from typing import Any

from .context import BudgetConfig, TokenCounter


def _percentile(values: list[int], pct: float = 95) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1,
                      math.ceil((pct / 100.0) * len(ordered)) - 1))
    return int(ordered[rank])


def _row_sort_key(row: dict) -> tuple:
    created = row.get("created_at")
    if hasattr(created, "isoformat"):
        created = created.isoformat()
    try:
        row_id = int(row.get("id") or 0)
    except (TypeError, ValueError):
        row_id = 0
    return (str(created or ""), row_id)


def _group_turns(rows: list[dict], counter: TokenCounter) -> list[int]:
    ordered = sorted(
        (r for r in (rows or []) if isinstance(r, dict)),
        key=_row_sort_key,
    )
    groups: list[list[dict]] = []
    index: dict[Any, list[dict]] = {}
    for pos, row in enumerate(ordered):
        turn_id = row.get("turn_id")
        key = ("turn", turn_id) if turn_id is not None else ("row", pos)
        if key not in index:
            index[key] = []
            groups.append(index[key])
        index[key].append(row)
    return [
        sum(counter.estimate_text(str(r.get("content") or "")) for r in group)
        for group in groups
    ]


def _split_retained(
    turns: list[int], budget: BudgetConfig,
) -> tuple[list[int], int]:
    retained: list[int] = []
    total = 0
    for cost in reversed(turns):
        if len(retained) >= budget.top_n_turns:
            break
        if total + cost > budget.top_n_max_tokens:
            break
        retained.append(cost)
        total += cost
    retained.reverse()
    return retained, len(turns) - len(retained)


def _append_raw_blocks(
    blocks: list[dict], costs: list[int], block_target: int,
) -> None:
    for cost in costs:
        if blocks and blocks[-1]["state"] == "raw" \
                and not blocks[-1].get("sealed"):
            blocks[-1]["raw_tokens"] += cost
            blocks[-1]["tokens"] = blocks[-1]["raw_tokens"]
            if blocks[-1]["raw_tokens"] >= block_target:
                blocks[-1]["sealed"] = True
        else:
            blocks.append({
                "state": "raw",
                "raw_tokens": cost,
                "tokens": cost,
                "sealed": cost >= block_target,
                "merge_depth": 0,
            })


def _merge_candidate(
    blocks: list[dict], budget: BudgetConfig,
) -> int | None:
    need = budget.summary_merge_min_blocks
    if len(blocks) < need:
        return None
    candidates = blocks[:need]
    if any(b["state"] == "raw" for b in candidates):
        return None
    max_depth = max(int(b.get("merge_depth") or 0) for b in candidates)
    if max_depth >= budget.summary_merge_max_depth:
        return None
    new_depth = max_depth + 1
    if new_depth > budget.summary_merge_max_depth:
        return None
    return new_depth


def simulate_budget(
    rows: list[dict], budget: BudgetConfig, *,
    fixed_tokens: int = 8000, facts_tokens: int = 0,
) -> dict:
    """Approximate prompt token cost for a candidate BudgetConfig.

    Models each turn as top-N full fidelity turns + active block summaries.
    When input reaches ``trigger_tokens`` raw blocks are summarized oldest
    first (up to ``max_blocks_per_compaction`` per pass, looping passes until
    below trigger or no raw blocks remain), then merged/evicted as fallback.
    """
    counter = TokenCounter()
    turn_costs = _group_turns(rows, counter)
    blocks: list[dict] = []
    materialized = 0
    chat_calls = 0
    prompt_tokens_total = 0
    prompt_values: list[int] = []
    top_n_values: list[int] = []
    compactions = 0
    summarize_calls = 0
    merges = 0
    evictions = 0
    hard_limit_violations = 0
    hard_limit = (
        budget.working_budget_tokens
        - budget.reserve_output_tokens
        - budget.reserve_safety_tokens
    )

    for i, current_cost in enumerate(turn_costs):
        prior = turn_costs[:i]
        retained, overflow_count = _split_retained(prior, budget)
        if overflow_count > materialized:
            new_overflow = prior[materialized:overflow_count]
            _append_raw_blocks(blocks, new_overflow,
                               budget.block_target_tokens)
            materialized = overflow_count
        top_n_tokens = sum(retained)

        def input_tokens() -> int:
            return (int(fixed_tokens) + int(facts_tokens)
                    + sum(int(b["tokens"]) for b in blocks)
                    + top_n_tokens + current_cost)

        current_input = input_tokens()
        if current_input >= budget.trigger_tokens:
            compactions += 1
            while current_input >= budget.trigger_tokens:
                raw_indices = [
                    idx for idx, b in enumerate(blocks)
                    if b["state"] == "raw"
                ]
                if raw_indices:
                    processed = 0
                    for idx in raw_indices[:budget.max_blocks_per_compaction]:
                        if current_input < budget.trigger_tokens:
                            break
                        block = blocks[idx]
                        old_tokens = int(block["raw_tokens"])
                        new_tokens = min(old_tokens,
                                         budget.summary_max_tokens)
                        block["state"] = "compressed"
                        block["tokens"] = new_tokens
                        block["summary_tokens"] = new_tokens
                        block["sealed"] = True
                        summarize_calls += 1
                        processed += 1
                        current_input = input_tokens()
                    if processed == 0:
                        break
                    continue
                if current_input < budget.trigger_tokens:
                    break
                new_depth = _merge_candidate(blocks, budget)
                if new_depth is not None:
                    need = budget.summary_merge_min_blocks
                    source = blocks[:need]
                    old_total = sum(int(b["tokens"]) for b in source)
                    merged_tokens = min(old_total,
                                        budget.summary_max_tokens)
                    blocks[:need] = [{
                        "state": "merged",
                        "raw_tokens": 0,
                        "tokens": merged_tokens,
                        "summary_tokens": merged_tokens,
                        "sealed": True,
                        "merge_depth": new_depth,
                    }]
                    summarize_calls += 1
                    merges += 1
                    current_input = input_tokens()
                    continue
                if not blocks:
                    break
                blocks.pop(0)
                evictions += 1
                current_input = input_tokens()

        chat_calls += 1
        prompt_tokens_total += current_input
        prompt_values.append(current_input)
        top_n_values.append(top_n_tokens)
        if current_input > hard_limit:
            hard_limit_violations += 1

    return {
        "working_budget_tokens": budget.working_budget_tokens,
        "working_budget_preset": budget.working_budget_preset,
        "preset": budget.working_budget_preset,
        "top_n_turns": budget.top_n_turns,
        "turns": len(turn_costs),
        "chat_calls": chat_calls,
        "prompt_tokens_total": prompt_tokens_total,
        "prompt_p95": _percentile(prompt_values, 95),
        "compactions": compactions,
        "summarize_calls": summarize_calls,
        "top_n_tokens_p95": _percentile(top_n_values, 95),
        "hard_limit_violations": hard_limit_violations,
        "hard_limit_tokens": hard_limit,
        "merged_blocks": merges,
        "evicted_blocks": evictions,
    }


def sweep_budgets(
    rows: list[dict], candidates: list[BudgetConfig], **kwargs,
) -> list[dict]:
    """Run ``simulate_budget`` for each budget, sorted by prompt tokens."""
    results: list[dict] = []
    for budget in candidates:
        result = dict(simulate_budget(rows, budget, **kwargs))
        result["working_budget_tokens"] = budget.working_budget_tokens
        result["working_budget_preset"] = budget.working_budget_preset
        result["preset"] = budget.working_budget_preset
        results.append(result)
    results.sort(key=lambda r: (
        int(r.get("prompt_tokens_total") or 0),
        int(r.get("working_budget_tokens") or 0),
    ))
    return results


def _event_detail(ev: dict) -> dict:
    detail = ev.get("detail")
    if isinstance(detail, dict):
        return detail
    if isinstance(detail, str) and detail.strip():
        try:
            parsed = json.loads(detail)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def render_calibration_report(
    results: list[dict], *, days: int, usage_calls: int = 0,
    events: list[dict] | None = None,
) -> str:
    """Render a Markdown decision aid; never mutates config or DB."""
    event_rows = [e for e in (events or []) if isinstance(e, dict)]
    event_counts: dict[str, int] = {}
    semantic_used = 0
    for ev in event_rows:
        name = str(ev.get("event") or "")
        if name:
            event_counts[name] = event_counts.get(name, 0) + 1
        if _event_detail(ev).get("semantic_used"):
            semantic_used += 1
    retrieval_searches = event_counts.get("retrieval_search", 0)
    compaction_events = event_counts.get("compaction", 0)

    lines = [
        "# Agent Calibration Report (P3)",
        "",
        f"- Window: last {int(days)} day(s)",
        f"- Observed usage calls: {int(usage_calls)}",
        f"- Observed events: {len(event_rows)}",
        f"- Retrieval searches: {retrieval_searches} "
        f"(embedding semantic used: {semantic_used})",
        f"- Compaction events: {compaction_events}",
        "",
        "> Approximate deterministic token-only simulation: a decision aid, "
        "not an LLM-quality judge.",
        "> Final config values require owner confirmation; this report "
        "does not mutate config or the database.",
        "",
        "| preset | working budget | top-N turns | chat calls "
        "| prompt tokens total | prompt p95 | compactions "
        "| summarize calls | top-N p95 | hard violations |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        lines.append(
            f"| {r.get('working_budget_preset', '?')} "
            f"| {r.get('working_budget_tokens', 0)} "
            f"| {r.get('top_n_turns', '?')} "
            f"| {r.get('chat_calls', 0)} "
            f"| {r.get('prompt_tokens_total', 0)} "
            f"| {r.get('prompt_p95', 0)} "
            f"| {r.get('compactions', 0)} "
            f"| {r.get('summarize_calls', 0)} "
            f"| {r.get('top_n_tokens_p95', 0)} "
            f"| {r.get('hard_limit_violations', 0)} |"
        )
    if event_counts:
        lines.extend(["", "## Event counts", ""])
        for name in sorted(event_counts):
            lines.append(f"- {name}: {event_counts[name]}")
    return "\n".join(lines) + "\n"
