"""P3 calibration simulation tests."""

from agent.context import BudgetConfig
from agent.calibration import (
    render_calibration_report,
    simulate_budget,
    sweep_budgets,
)


def _budget(preset: str) -> BudgetConfig:
    return BudgetConfig.from_config({
        "context": {"working_budget_preset": preset},
    })


def synthetic_long_session(turns: int = 80, chars: int = 300):
    """Long synthetic session: each turn ~1200 tokens across user+assistant."""
    rows = []
    for i in range(1, turns + 1):
        stamp = f"2026-12-01T{(i // 60) % 24:02d}:{i % 60:02d}:00"
        rows.append({
            "id": i * 2 - 1, "session_id": 1, "turn_id": i,
            "role": "user", "content": "热点" * chars,
            "created_at": stamp,
        })
        rows.append({
            "id": i * 2, "session_id": 1, "turn_id": i,
            "role": "assistant", "content": "热点" * chars,
            "created_at": stamp,
        })
    return rows


def test_simulate_budget_is_monotonic_for_larger_window():
    rows = synthetic_long_session()
    small = simulate_budget(rows, _budget("96k"))
    large = simulate_budget(rows, _budget("256k"))

    assert large["prompt_tokens_total"] >= small["prompt_tokens_total"]
    assert small["hard_limit_violations"] == 0
    assert small["chat_calls"] == 80
    assert small["compactions"] > 0
    assert small["summarize_calls"] > 0
    assert large["compactions"] == 0
    for key in ("chat_calls", "prompt_tokens_total", "prompt_p95",
                "compactions", "summarize_calls", "top_n_tokens_p95",
                "hard_limit_violations"):
        assert key in small


def test_sweep_and_report_names_owner_confirmation():
    rows = synthetic_long_session()
    results = sweep_budgets(
        rows, [_budget("96k"), _budget("128k"), _budget("256k")])
    assert [r["working_budget_tokens"] for r in results] == sorted(
        r["working_budget_tokens"] for r in results)
    assert [r["working_budget_preset"] for r in results] == [
        "96k", "128k", "256k"]
    report = render_calibration_report(
        results, days=7, usage_calls=12,
        events=[
            {"event": "retrieval_search",
             "detail": {"semantic_used": True, "semantic_error": None}},
            {"event": "retrieval_search",
             "detail": {"semantic_used": False, "semantic_error": "down"}},
            {"event": "compaction", "detail": {}},
            {"event": "summary_merge", "detail": {}},
        ])
    lowered = report.lower()
    assert "owner" in lowered and "confirm" in lowered
    assert "retrieval" in lowered and "embedding" in lowered
    assert "compaction" in lowered
    assert "96k" in report and "256k" in report


def test_simulate_budget_flags_hard_limit_violation_and_empty_rows():
    rows = [{
        "id": 1, "session_id": 1, "turn_id": 1, "role": "user",
        "content": "热点" * 50000,
        "created_at": "2026-12-01T00:00:00",
    }]
    result = simulate_budget(rows, _budget("96k"))
    assert result["hard_limit_violations"] >= 1

    empty = simulate_budget([], _budget("96k"))
    assert empty["chat_calls"] == 0
    assert empty["prompt_tokens_total"] == 0
    assert empty["hard_limit_violations"] == 0
