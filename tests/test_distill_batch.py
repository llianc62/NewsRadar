# coding=utf-8
from unittest.mock import MagicMock
import pytest
from news import distill_batch as dbatch

LOCAL_CFG = {
    "analyzer": {"backend": "jieba",
                 "distill": {"truncate_chars": 3000, "retries": 1, "skip_sources": []}},
    "agent": {"models": {"distill": {"model": "qwen3:8b",
                                     "base_url": "http://localhost:11434/v1",
                                     "api_key": "ollama"}}},
    "crawler": {"failure_retention_days": 7},
    "batch_distill": {"enabled": True, "interval_min": 120, "claim_limit": 2},
}


class TestConfig:
    def test_load_defaults(self):
        cfg = dbatch.load_batch_config({})
        assert cfg == {
            "enabled": False, "interval_min": 120, "claim_limit": 20,
            "reasoning_effort": "none", "stall_threshold_hours": 3.0,
        }
        assert "since" not in cfg and "lease_seconds" not in cfg

    def test_load_reasoning_effort_override(self):
        assert dbatch.load_batch_config(
            {"batch_distill": {"reasoning_effort": ""}}
        )["reasoning_effort"] == ""

    def test_validate_missing_models(self):
        cfg = {"batch_distill": {"enabled": True}, "analyzer": {"backend": "jieba"}}
        warns = dbatch.validate_batch_config(cfg)
        assert any("MODELS_DISTILL" in w for w in warns)

    def test_validate_cloud_base_url(self):
        cfg = {"analyzer": {"backend": "jieba"},
               "agent": {"models": {"distill": {"model": "x",
                         "base_url": "https://api.deepseek.com", "api_key": "k"}}}}
        assert any("base_url" in w for w in dbatch.validate_batch_config(cfg))

    def test_validate_backend_agent_warning(self):
        cfg = dict(LOCAL_CFG); cfg["analyzer"] = {"backend": "agent"}
        assert any("ANALYZER_BACKEND" in w for w in dbatch.validate_batch_config(cfg))

    def test_build_rejects_cloud_base_url(self):
        cfg = {"analyzer": {"distill": {}},
               "agent": {"models": {"distill": {"model": "x",
                         "base_url": "https://api.deepseek.com", "api_key": "k"}}}}
        with pytest.raises(ValueError):
            dbatch.build_batch_analyzer(cfg)


class TestBuildBatchAnalyzerReasoningEffort:
    def _spy(self, monkeypatch):
        captured = {}

        class SpyClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        monkeypatch.setattr("news.analyzer.agent.OpenAIClient", SpyClient)
        return captured

    def test_default_passes_none(self, monkeypatch):
        captured = self._spy(monkeypatch)
        dbatch.build_batch_analyzer(LOCAL_CFG)
        assert captured.get("reasoning_effort") == "none"

    def test_empty_override_not_passed(self, monkeypatch):
        captured = self._spy(monkeypatch)
        cfg = {**LOCAL_CFG, "batch_distill": {
            **LOCAL_CFG["batch_distill"], "reasoning_effort": ""}}
        dbatch.build_batch_analyzer(cfg)
        assert "reasoning_effort" not in captured


class TestJobRun:
    def _job(self, candidates, distill_result=None, raise_transport=False,
             stop_event=None, cfg=None):
        pg = MagicMock()
        pg.get_missing_distilled_articles.return_value = candidates
        pg.apply_distill_result.return_value = True
        crawler = MagicMock()
        crawler._content_hash.return_value = "h1"
        if raise_transport:
            from news.analyzer.agent import DistillTransportError
            crawler._distill_article.side_effect = DistillTransportError("down")
        else:
            crawler._distill_article.return_value = (
                distill_result if distill_result is not None else {"summary": "摘要"})
        analyzer = MagicMock()
        job = dbatch.DistillBatchJob(
            cfg or LOCAL_CFG, pg, crawler, analyzer, stop_event=stop_event)
        return job, pg, crawler

    def test_run_reads_window_applies_embeds_and_runs_retry_backfill(self):
        row = {"url": "u1", "title": "t", "source_name": "s",
               "published_at": "2026-12-16", "content": "正文" * 10}
        job, pg, crawler = self._job([row])
        out = job.run()
        assert out["success"] == 1
        pg.get_missing_distilled_articles.assert_any_call(
            days=7, limit=2, skip_sources=[])
        pg.apply_distill_result.assert_called_once_with("u1", "h1", {"summary": "摘要"})
        crawler._persist_embeddings.assert_called()
        crawler._retry_distill_failures.assert_called_once()
        crawler.backfill_distilled.assert_called_once()
        assert crawler.backfill_distilled.call_args.kwargs["days"] == 7
        assert crawler.method_calls[-2:] == [
            m for m in crawler.method_calls
            if m[0] in ("_retry_distill_failures", "backfill_distilled")]

    def test_candidate_query_uses_configured_skip_sources(self):
        cfg = {**LOCAL_CFG,
               "analyzer": {"backend": "jieba",
                            "distill": {"skip_sources": ["观察者网"]}}}
        job, pg, crawler = self._job([], cfg=cfg)
        job.run()
        pg.get_missing_distilled_articles.assert_called_once_with(
            days=7, limit=2, skip_sources=["观察者网"])

    def test_transport_error_aborts_batch(self):
        rows = [{"url": "u1", "content": "x", "title": "t", "source_name": "s", "published_at": "p"},
                {"url": "u2", "content": "y", "title": "t", "source_name": "s", "published_at": "p"}]
        job, pg, crawler = self._job(rows, raise_transport=True)
        out = job.run()
        assert out["aborted"] == "transport"
        assert crawler._distill_article.call_count == 1
        crawler._retry_distill_failures.assert_not_called()   # 熔断后不跑 retry/backfill

    def test_empty_candidates_skips_distill(self):
        job, pg, crawler = self._job([])
        out = job.run()
        assert out["success"] == 0
        crawler._distill_article.assert_not_called()

    def test_in_memory_dedup_skips_attempted_url_in_same_round(self):
        """候选查询无行锁/无 claim：同一 url 本轮已试过就不再重复调用 LLM。"""
        row = {"url": "u1", "title": "t", "source_name": "s",
               "published_at": "p", "content": "正文" * 10}
        job, pg, crawler = self._job([row], distill_result=None)
        crawler._distill_article.return_value = None  # 语义失败（模拟未记入 failed_tasks）
        out = job.run()
        assert out["failed"] == 1
        assert crawler._distill_article.call_count == 1
        assert pg.get_missing_distilled_articles.call_count == 2
        crawler._retry_distill_failures.assert_called_once()  # 本轮正常结束后仍跑 retry/backfill

    def test_stop_event_stops_and_skips_retry(self):
        import threading
        stop = threading.Event()
        rows = [{"url": "u1", "title": "t", "source_name": "s",
                 "published_at": "p", "content": "正文" * 10},
                {"url": "u2", "title": "t", "source_name": "s",
                 "published_at": "p", "content": "正文" * 10}]
        job, pg, crawler = self._job(rows, stop_event=stop)

        def _distill(pg_, row_, analyzer_):
            stop.set()                      # 第一篇处理完即停机
            return {"summary": "摘要"}

        crawler._distill_article.side_effect = _distill
        out = job.run()
        assert out.get("stopped") is True
        assert crawler._distill_article.call_count == 1
        crawler._retry_distill_failures.assert_not_called()


class TestEmbeddingBackfill:
    def test_writes_missing_embeddings(self):
        pg = MagicMock()
        pg.get_missing_embedding_articles.return_value = [
            {"url": "u1", "title": "标题", "source_name": "来源",
             "published_at": "2026-12-16", "content": "正文", "summary": "摘要"}]
        crawler = MagicMock()
        n = dbatch.run_embedding_backfill(pg, crawler, limit=10)
        assert n == 1
        item = crawler._persist_embeddings.call_args[0][0][0]
        assert item["url"] == "u1" and item["_distilled"]["summary"] == "摘要"
