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
        assert cfg["interval_min"] == 120 and cfg["enabled"] is False
        assert cfg["claim_limit"] == 20 and cfg["lease_seconds"] == 7200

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


class TestJobRun:
    def _job(self, claim_rows, distill_result=None, raise_transport=False, stop_event=None):
        pg = MagicMock()
        pg.claim_missing_distilled_articles.return_value = claim_rows
        pg.get_or_init_distill_since.return_value = "2026-12-16 00:00"
        pg.apply_distill_result.return_value = True
        crawler = MagicMock()
        crawler._content_hash.return_value = "h1"
        if raise_transport:
            from news.analyzer.agent import DistillTransportError
            crawler._distill_article.side_effect = DistillTransportError("down")
        else:
            crawler._distill_article.return_value = distill_result or {"summary": "摘要"}
        analyzer = MagicMock()
        job = dbatch.DistillBatchJob(LOCAL_CFG, pg, crawler, analyzer, stop_event=stop_event)
        return job, pg, crawler

    def test_run_claims_applies_embeds_and_runs_retry_backfill(self):
        row = {"url": "u1", "title": "t", "source_name": "s",
               "published_at": "2026-12-16", "content": "正文" * 10}
        job, pg, crawler = self._job([row])
        out = job.run()
        assert out["claimed"] == 1 and out["success"] == 1
        pg.get_or_init_distill_since.assert_called_once()
        pg.apply_distill_result.assert_called_once_with("u1", "h1", {"summary": "摘要"})
        crawler._persist_embeddings.assert_called()
        crawler._retry_distill_failures.assert_called_once()
        crawler.backfill_distilled.assert_called_once()
        assert crawler.method_calls[-2:] == [m for m in crawler.method_calls if m[0] in ("_retry_distill_failures", "backfill_distilled")]

    def test_transport_error_aborts_batch_and_releases_claims(self):
        rows = [{"url": "u1", "content": "x", "title": "t", "source_name": "s", "published_at": "p"},
                {"url": "u2", "content": "y", "title": "t", "source_name": "s", "published_at": "p"}]
        job, pg, crawler = self._job(rows, raise_transport=True)
        out = job.run()
        assert out["aborted"] == "transport"
        pg.release_distill_claims.assert_called_once_with(["u1", "u2"])
        crawler._retry_distill_failures.assert_not_called()   # 熔断后不跑 retry/backfill

    def test_empty_claim_returns_early(self):
        job, pg, crawler = self._job([])
        out = job.run()
        assert out["claimed"] == 0
        crawler._distill_article.assert_not_called()

    def test_stop_event_releases_remaining_claims_and_skips_retry(self):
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
        pg.release_distill_claims.assert_called_with(["u2"])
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
