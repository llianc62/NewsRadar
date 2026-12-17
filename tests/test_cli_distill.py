# coding=utf-8
"""cli distill 最小用例：注入 build_batch_analyzer 并传入 backfill_distilled。"""
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from cli import app
import cli.distill as distill_mod


class _FakeDB:
    def __init__(self, *args, **kwargs):
        self.closed = False

    def connect(self):
        pass

    def init_schema(self):
        pass

    def close(self):
        self.closed = True


class _FakeCrawler:
    calls = []

    def __init__(self, config, pg_db=None):
        self.config = config
        self.pg_db = pg_db

    def backfill_distilled(self, db, analyzer, *, date_from=None, date_to=None,
                           limit=None, dry_run=False):
        _FakeCrawler.calls.append({
            "db": db, "analyzer": analyzer, "date_from": date_from,
            "date_to": date_to, "limit": limit, "dry_run": dry_run,
        })
        return {"total": 0, "success": 0, "failed": 0,
                "estimated_tokens": 0}


def test_distill_cli_passes_batch_analyzer(monkeypatch):
    cfg = {"postgresql": {}}
    monkeypatch.setattr(distill_mod, "load_config", lambda path: cfg)
    monkeypatch.setattr("storage.postgres.PostgreSQL", _FakeDB)
    monkeypatch.setattr("news.crawler.Crawler", _FakeCrawler)
    analyzer = MagicMock()
    built = {}

    def fake_build(config, db):
        built["config"] = config
        built["db"] = db
        return analyzer

    monkeypatch.setattr("news.distill_batch.build_batch_analyzer", fake_build)
    _FakeCrawler.calls.clear()

    result = CliRunner().invoke(
        app, ["distill", "--start", "2026-11-01", "--limit", "10"])

    assert result.exit_code == 0, result.output
    assert built["config"] is cfg and built["db"] is not None
    assert len(_FakeCrawler.calls) == 1
    call = _FakeCrawler.calls[0]
    assert call["analyzer"] is analyzer
    assert call["date_from"] == "2026-11-01"
    assert call["limit"] == 10
    assert "完成" in result.output


def test_distill_cli_reports_unavailable_config(monkeypatch):
    cfg = {"postgresql": {}}
    monkeypatch.setattr(distill_mod, "load_config", lambda path: cfg)
    monkeypatch.setattr("storage.postgres.PostgreSQL", _FakeDB)
    monkeypatch.setattr("news.crawler.Crawler", _FakeCrawler)

    def fake_build(config, db):
        raise ValueError("MODELS_DISTILL base_url 必须指向本地 Ollama")

    monkeypatch.setattr("news.distill_batch.build_batch_analyzer", fake_build)
    _FakeCrawler.calls.clear()

    with pytest.raises(ValueError, match="cli distill 需要本地 Ollama 提炼配置"):
        CliRunner().invoke(
            app, ["distill", "--start", "2026-11-01", "--limit", "10"],
            catch_exceptions=False)
    assert _FakeCrawler.calls == []
