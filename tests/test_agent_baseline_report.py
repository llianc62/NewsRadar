from agent.baseline_report import (
    percentile, render_report, summarize_events, summarize_usage,
)


def test_percentile_handles_empty_and_values():
    assert percentile([], 0.5) == 0
    assert percentile([10, 20, 30], 0.5) == 20
    assert percentile([10, 20, 30], 0.95) == 30


def test_summarize_usage_groups_purpose_and_percentiles():
    rows = [
        {"purpose": "chat", "prompt_tokens": 100, "completion_tokens": 10,
         "cached_tokens": 0, "latency_ms": 50, "ephemeral": False,
         "context_breakdown": {"system": 10, "tools": 20, "facts": 5,
                               "blocks": 0, "top_n_raw": 15,
                               "retrieval": 0, "current": 50, "total": 100}},
        {"purpose": "summarize", "prompt_tokens": 50, "completion_tokens": 20,
         "cached_tokens": 0, "latency_ms": 30, "ephemeral": False,
         "context_breakdown": {}},
    ]
    stats = summarize_usage(rows)
    assert stats["calls"] == 2
    assert stats["by_purpose"]["chat"]["calls"] == 1
    assert stats["by_purpose"]["summarize"]["calls"] == 1
    assert stats["prompt_p95"] == 100
    assert stats["breakdown_avg"]["total"] == 50.0


def test_summarize_events_counts_compaction_and_tool_result():
    rows = [
        {"event": "compaction", "tokens": 950, "latency_ms": 20,
         "detail": {"summarize_calls": 1, "summarize_error": False}},
        {"event": "tool_result", "tokens": 300, "latency_ms": 5,
         "detail": {"name": "search_news", "success": True}},
    ]
    stats = summarize_events(rows)
    assert stats["by_event"]["compaction"]["calls"] == 1
    assert stats["by_event"]["tool_result"]["calls"] == 1
    assert stats["compaction_tokens_p95"] == 950


def test_render_report_contains_required_sections():
    report = render_report([], [], [], days=7)
    assert "Agent 基线报告" in report
    assert "Chat usage" in report
    assert "Compression" in report
    assert "Tool result" in report
