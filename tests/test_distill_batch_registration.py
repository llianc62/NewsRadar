# coding=utf-8
from unittest.mock import MagicMock
from news import distill_batch as dbatch

class FakeScheduler:
    def __init__(self): self.registered = {}
    def register(self, name, job, interval_min=None, times=None):
        self.registered[name] = {"job": job, "interval_min": interval_min, "times": times}
    def has(self, name): return name in self.registered

def _cfg(**over):
    cfg = {
        "analyzer": {"backend": "jieba", "distill": {"skip_sources": []}},
        "agent": {"models": {"distill": {"model": "qwen3:8b",
                  "base_url": "http://localhost:11434/v1", "api_key": "ollama"}}},
        "batch_distill": {"enabled": True, "interval_min": 120},
    }
    return {**cfg, **over}

def test_disabled_does_not_register(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["batch_distill"] = {"enabled": False}
    assert dbatch.register_batch_job(s, cfg, MagicMock(), MagicMock()) is False
    assert not s.has("DistillBatch")

def test_missing_models_not_registered_with_warning(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["agent"] = {"models": {}}
    assert dbatch.register_batch_job(s, cfg, MagicMock(), MagicMock()) is False
    assert not s.has("DistillBatch") and "MODELS_DISTILL" in capsys.readouterr().out

def test_cloud_base_url_refused(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["agent"]["models"]["distill"]["base_url"] = "https://api.deepseek.com"
    assert dbatch.register_batch_job(s, cfg, MagicMock(), MagicMock()) is False
    assert "base_url" in capsys.readouterr().out

def test_enabled_valid_registers_with_interval(capsys):
    s = FakeScheduler()
    assert dbatch.register_batch_job(s, _cfg(), MagicMock(), MagicMock()) is True
    assert s.registered["DistillBatch"]["interval_min"] == 120

def test_backend_agent_still_registers_but_warns(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["analyzer"] = {"backend": "agent", "distill": {"skip_sources": []}}
    assert dbatch.register_batch_job(s, cfg, MagicMock(), MagicMock()) is True
    assert "ANALYZER_BACKEND" in capsys.readouterr().out

def test_register_call_exists_in_daemon_run():
    import inspect
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run)
    assert "register_batch_job" in src and "DistillBatch" not in src  # 名字在 register_batch_job 里

def test_dim_mismatch_blocks_registration(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["knowledge"] = {"embedding_dim": 768}
    db = MagicMock(); db.check_embedding_dim.return_value = "news_embeddings.embedding 列维度过期：vector(1536) vs 配置 768"
    assert dbatch.register_batch_job(s, cfg, db, MagicMock()) is False
    assert not s.has("DistillBatch")
    assert "embedding" in capsys.readouterr().out

def test_load_batch_distill_config_normalizes():
    from config import _load_batch_distill_config
    assert _load_batch_distill_config({}) == {"enabled": False, "interval_min": 120,
        "since": "", "claim_limit": 20, "lease_seconds": 7200, "stall_threshold_hours": 3.0}
    d = _load_batch_distill_config({"batch_distill": {"enabled": True, "interval_min": "60"}})
    assert d["enabled"] is True and d["interval_min"] == 60


def test_registration_initializes_since_at_enable_time(monkeypatch):
    import news.distill_batch as dbatch
    from datetime import datetime as real_dt

    class FakeDatetime:
        @classmethod
        def now(cls):
            return real_dt(2026, 12, 17, 10, 0, 0)

    monkeypatch.setattr(dbatch, "datetime", FakeDatetime)
    s = FakeScheduler()
    db = MagicMock()
    assert dbatch.register_batch_job(s, _cfg(), db, MagicMock()) is True
    db.get_or_init_distill_since.assert_called_once_with("2026-12-17T10:00:00")


def test_registration_uses_explicit_configured_since():
    s = FakeScheduler()
    db = MagicMock()
    cfg = _cfg()
    cfg["batch_distill"] = {
        "enabled": True, "interval_min": 120, "since": "2026-12-01 00:00"}
    assert dbatch.register_batch_job(s, cfg, db, MagicMock()) is True
    db.get_or_init_distill_since.assert_called_once_with("2026-12-01 00:00")


def test_disabled_does_not_init_since():
    s = FakeScheduler()
    db = MagicMock()
    cfg = _cfg(); cfg["batch_distill"] = {"enabled": False}
    assert dbatch.register_batch_job(s, cfg, db, MagicMock()) is False
    db.get_or_init_distill_since.assert_not_called()
