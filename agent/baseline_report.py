"""Aggregate P0-0 observation rows into the Markdown baseline report."""

from __future__ import annotations

import math
from typing import Any

from .observability import estimate_tokens


def percentile(values: list[int], p: float) -> int:
    """Nearest-rank percentile; empty input returns 0."""
    if not values:
        return 0
    ordered = sorted(int(v) for v in values)
    rank = max(1, math.ceil(p * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _breakdown(row: dict) -> dict:
    b = row.get("context_breakdown") or {}
    return b if isinstance(b, dict) else {}


def summarize_usage(rows: list[dict]) -> dict:
    rows = list(rows or [])
    calls = len(rows)
    prompts = [_int(r.get("prompt_tokens")) for r in rows]
    completions = [_int(r.get("completion_tokens")) for r in rows]
    cached = [_int(r.get("cached_tokens")) for r in rows]
    latencies = [_int(r.get("latency_ms")) for r in rows]

    purpose_prompts: dict[str, list[int]] = {}
    purpose_completions: dict[str, list[int]] = {}
    purpose_cached: dict[str, list[int]] = {}
    purpose_latencies: dict[str, list[int]] = {}
    for r in rows:
        p = r.get("purpose") or "unknown"
        purpose_prompts.setdefault(p, []).append(_int(r.get("prompt_tokens")))
        purpose_completions.setdefault(p, []).append(_int(r.get("completion_tokens")))
        purpose_cached.setdefault(p, []).append(_int(r.get("cached_tokens")))
        purpose_latencies.setdefault(p, []).append(_int(r.get("latency_ms")))
    by_purpose = {}
    for p, ps in purpose_prompts.items():
        ls = purpose_latencies[p]
        by_purpose[p] = {
            "calls": len(ps),
            "prompt_tokens": sum(ps),
            "completion_tokens": sum(purpose_completions[p]),
            "cached_tokens": sum(purpose_cached[p]),
            "latency_ms": sum(ls),
            "prompt_p50": percentile(ps, 0.50),
            "prompt_p90": percentile(ps, 0.90),
            "prompt_p95": percentile(ps, 0.95),
            "prompt_max": max(ps) if ps else 0,
            "latency_p95": percentile(ls, 0.95),
        }

    sums: dict[str, float] = {}
    for r in rows:
        for k, v in _breakdown(r).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                sums[k] = sums.get(k, 0.0) + float(v)
    breakdown_avg = (
        {k: round(v / calls, 2) for k, v in sums.items()} if calls else {}
    )

    return {
        "calls": calls,
        "total_prompt_tokens": sum(prompts),
        "total_completion_tokens": sum(completions),
        "total_cached_tokens": sum(cached),
        "prompt_p50": percentile(prompts, 0.50),
        "prompt_p90": percentile(prompts, 0.90),
        "prompt_p95": percentile(prompts, 0.95),
        "prompt_max": max(prompts) if prompts else 0,
        "completion_p95": percentile(completions, 0.95),
        "latency_p95": percentile(latencies, 0.95),
        "by_purpose": by_purpose,
        "ephemeral_calls": sum(1 for r in rows if r.get("ephemeral")),
        "breakdown_avg": breakdown_avg,
    }


def summarize_events(rows: list[dict]) -> dict:
    rows = list(rows or [])
    grouped: dict[str, dict[str, list[int]]] = {}
    for r in rows:
        event = r.get("event") or "unknown"
        g = grouped.setdefault(event, {"tokens": [], "latency_ms": []})
        g["tokens"].append(_int(r.get("tokens")))
        g["latency_ms"].append(_int(r.get("latency_ms")))
    by_event = {
        event: {
            "calls": len(g["tokens"]),
            "tokens": sum(g["tokens"]),
            "latency_ms": sum(g["latency_ms"]),
            "tokens_p95": percentile(g["tokens"], 0.95),
            "latency_p95": percentile(g["latency_ms"], 0.95),
        }
        for event, g in grouped.items()
    }
    compactions = [r for r in rows if r.get("event") == "compaction"]
    return {
        "calls": len(rows),
        "by_event": by_event,
        "compaction_tokens_p95": percentile(
            [_int(r.get("tokens")) for r in compactions], 0.95),
        "tool_result_tokens_p95": percentile(
            [_int(r.get("tokens")) for r in rows
             if r.get("event") == "tool_result"], 0.95),
        "compaction_summarize_calls": sum(
            _int((r.get("detail") or {}).get("summarize_calls"))
            for r in compactions if isinstance(r.get("detail"), dict)),
        "compaction_errors": sum(
            1 for r in compactions
            if isinstance(r.get("detail"), dict)
            and r["detail"].get("summarize_error")),
    }


def _message_fields(row: Any) -> tuple[Any, str, str]:
    if isinstance(row, dict):
        return row.get("session_id"), row.get("role") or "", row.get("content") or ""
    return row[0], row[1] or "", row[2] or ""


def _history_stats(message_rows: list[Any]) -> dict:
    per_session: dict[Any, int] = {}
    role_counts: dict[str, int] = {}
    tokens: list[int] = []
    chars: list[int] = []
    for row in message_rows:
        session_id, role, content = _message_fields(row)
        per_session[session_id] = per_session.get(session_id, 0) + 1
        role_counts[role] = role_counts.get(role, 0) + 1
        tokens.append(estimate_tokens(content))
        chars.append(len(content))
    counts = list(per_session.values())
    return {
        "messages": len(message_rows),
        "sessions": len(per_session),
        "by_role": role_counts,
        "session_messages_p50": percentile(counts, 0.50),
        "session_messages_p95": percentile(counts, 0.95),
        "session_messages_max": max(counts) if counts else 0,
        "tokens_p50": percentile(tokens, 0.50),
        "tokens_p95": percentile(tokens, 0.95),
        "tokens_max": max(tokens) if tokens else 0,
        "chars_p50": percentile(chars, 0.50),
        "chars_p95": percentile(chars, 0.95),
        "chars_max": max(chars) if chars else 0,
    }


def render_report(usage_rows: list[dict], event_rows: list[dict],
                  message_rows: list[Any], *, days: int) -> str:
    u = summarize_usage(usage_rows)
    e = summarize_events(event_rows)
    h = _history_stats(message_rows or [])

    lines = [f"# Agent 基线报告（最近 {days} 天）", ""]

    lines += ["## Chat usage", ""]
    if u["calls"] == 0:
        lines.append("无 usage 记录。")
    else:
        lines += [
            f"- 调用数: {u['calls']}（ephemeral: {u['ephemeral_calls']}）",
            f"- prompt tokens: total={u['total_prompt_tokens']} "
            f"p50={u['prompt_p50']} p90={u['prompt_p90']} "
            f"p95={u['prompt_p95']} max={u['prompt_max']}",
            f"- completion tokens: total={u['total_completion_tokens']} "
            f"p95={u['completion_p95']}",
            f"- cached tokens: total={u['total_cached_tokens']}",
            f"- latency_ms: p95={u['latency_p95']}",
            "",
            "| purpose | calls | prompt total | prompt p50 | prompt p95 | completion | cached | latency p95 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for purpose, g in sorted(u["by_purpose"].items()):
            lines.append(
                f"| {purpose} | {g['calls']} | {g['prompt_tokens']} | "
                f"{g['prompt_p50']} | {g['prompt_p95']} | "
                f"{g['completion_tokens']} | {g['cached_tokens']} | "
                f"{g['latency_p95']} |"
            )
        if u["breakdown_avg"]:
            lines += [
                "",
                "### Context breakdown (avg tokens)",
                "",
                "| key | avg |",
                "|---|---|",
            ]
            for key, value in sorted(u["breakdown_avg"].items()):
                lines.append(f"| {key} | {value} |")

    lines += ["", "## Compression", ""]
    if e["by_event"].get("compaction") is None:
        lines.append("无 compaction 事件。")
    else:
        c = e["by_event"]["compaction"]
        s = u["by_purpose"].get("summarize")
        lines += [
            f"- compaction 次数: {c['calls']}",
            f"- compaction tokens p95: {e['compaction_tokens_p95']}",
            f"- compaction latency_ms p95: {c['latency_p95']}",
            f"- summarize 调用数: {e['compaction_summarize_calls']} "
            f"（事件记录）",
            f"- compaction 摘要错误数: {e['compaction_errors']}",
        ]
        if s:
            lines.append(
                f"- summarize usage: calls={s['calls']} "
                f"prompt_total={s['prompt_tokens']} "
                f"prompt_p95={s['prompt_p95']} "
                f"completion_total={s['completion_tokens']} "
                f"latency_p95={s['latency_p95']}"
            )

    lines += ["", "## Tool result", ""]
    tool = e["by_event"].get("tool_result")
    if tool is None:
        lines.append("无 tool_result 事件。")
    else:
        lines += [
            f"- tool_result 次数: {tool['calls']}",
            f"- tool_result tokens total: {tool['tokens']}",
            f"- tool_result tokens p95: {e['tool_result_tokens_p95']}",
            f"- tool_result tokens max: "
            f"{max((_int(r.get('tokens')) for r in event_rows if r.get('event') == 'tool_result'), default=0)}",
        ]

    lines += [
        "", "## History", "",
        f"- 消息数: {h['messages']}，会话数: {h['sessions']}",
    ]
    if h["messages"]:
        roles = ", ".join(f"{k}={v}" for k, v in sorted(h["by_role"].items()))
        lines += [
            f"- 角色分布: {roles}",
            f"- 每会话消息数: p50={h['session_messages_p50']} "
            f"p95={h['session_messages_p95']} max={h['session_messages_max']}",
            f"- 单条消息估算 tokens: p50={h['tokens_p50']} "
            f"p95={h['tokens_p95']} max={h['tokens_max']}",
            f"- 单条消息字符数: p50={h['chars_p50']} "
            f"p95={h['chars_p95']} max={h['chars_max']}",
        ]
    lines.append("")
    return "\n".join(lines)
