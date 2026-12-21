# coding=utf-8
"""fetch-stats failure aggregation: pure grouping + CLI wiring."""

from unittest.mock import MagicMock
from typer.testing import CliRunner
from cli.fetch_stats import aggregate_failure_stats


ROWS = [
    {"task_type": "content_fetch", "status": "pending",
     "context": {"source_name": "虎嗅", "url": "https://www.huxiu.com/a", "error_kind": "waf_challenge"}},
    {"task_type": "content_fetch", "status": "completed",
     "context": {"source_name": "虎嗅", "url": "https://www.huxiu.com/b", "error_kind": "waf_challenge"}},
    {"task_type": "content_fetch", "status": "failed",
     "context": {"source_name": "财联社", "url": "https://www.cls.cn/1", "error_kind": "ssl_eof"}},
    {"task_type": "content_fetch", "status": "completed",
     "context": {"source_name": "财联社", "url": "https://www.cls.cn/2"}},
    {"task_type": "image_download", "status": "failed",
     "context": {"url": "https://cdn.example.com/x.jpg", "error_kind": "proxy_error"}},
]


def test_aggregate_failure_stats_groups_and_shares():
    out = aggregate_failure_stats(ROWS)
    by = {(r["task_type"], r["source"], r["error_kind"]): r for r in out}
    assert by[("content_fetch", "虎嗅", "waf_challenge")]["total"] == 2
    assert by[("content_fetch", "虎嗅", "waf_challenge")]["unresolved"] == 1
    assert by[("content_fetch", "虎嗅", "waf_challenge")]["completed"] == 1
    assert by[("content_fetch", "虎嗅", "waf_challenge")]["share"] == 50.0
    assert by[("content_fetch", "财联社", "ssl_eof")]["share"] == 25.0
    assert by[("content_fetch", "财联社", "legacy")]["total"] == 1
    img = by[("image_download", "-", "proxy_error")]
    assert img["host"] == "cdn.example.com" and img["share"] == 100.0


def test_fetch_stats_cli_clamps_days_and_prints(monkeypatch):
    from cli import app
    fake_pg = MagicMock()
    fake_pg.list_failure_records.return_value = ROWS
    monkeypatch.setattr("cli.fetch_stats.load_config",
                        lambda p: {"postgresql": {}, "crawler": {"failure_retention_days": 7}})
    monkeypatch.setattr("cli.fetch_stats.PostgreSQL", lambda cfg: fake_pg)
    monkeypatch.setattr(fake_pg, "connect", lambda: None)
    monkeypatch.setattr(fake_pg, "close", lambda: None)
    res = CliRunner().invoke(app, ["fetch-stats", "--days", "30"])
    assert res.exit_code == 0, res.output
    fake_pg.list_failure_records.assert_called_once_with(7)
    assert "waf_challenge" in res.output and "50.0" in res.output
