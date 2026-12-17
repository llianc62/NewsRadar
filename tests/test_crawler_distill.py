# coding=utf-8
"""Crawler 新闻提炼派生层挂接的单元测试 — mock pg + mock analyzer。

不依赖真实 PG / LLM / embedding 服务（集成验证见
tests/test_news_distill_integration.py）。
"""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock

import pytest

from news.crawler import Crawler, OutputStyle


VALID_DISTILLED = {
    "summary": "LLM 摘要",
    "event_type": "market",
    "entities": [{"name": "阿里", "type": "company"}],
    "key_facts": ["涨2.1%"],
    "keywords": ["A股"],
    "sentiment": 70,
    "significance": 60,
    "model": "test-model",
}


@pytest.fixture
def mock_pg():
    return MagicMock()


@pytest.fixture
def crawler(mock_pg):
    config = {
        "crawler": {
            "max_workers": 2, "timeout": 30, "max_retry": 3,
            "retry_batch_size": 50, "failure_retention_days": 7,
            "newsnow": {"sources": []}, "rss": {"sources": []},
        },
        "storage": {},
        "app": {"timezone": "UTC"},
        "knowledge": {},  # 无 embedding 配置
    }
    return Crawler(config, pg_db=mock_pg)


def _item(url="https://example.com/1", distilled=True, content="正文" * 10):
    item = {
        "url": url,
        "title": "标题",
        "source_name": "来源",
        "source_id": "src",
        "published_at": "2026-11-30T10:00:00+08:00",
        "content": content,
        "summary": "站点摘要",
        "tags": [],
    }
    if distilled:
        item["_distilled"] = dict(VALID_DISTILLED)
    return item


class FakeAgentAnalyzer:
    """带 distill_batch 的假 AgentAnalyzer。"""

    def __init__(self, results):
        self._results = results
        self.calls = []

    def distill_batch(self, items):
        self.calls.append(list(items))
        return self._results


# ── _persist_distilled ────────────────────────────────────────────


class TestPersistDistilled:
    def test_rows_built_with_content_hash(self, crawler, mock_pg):
        item = _item()
        crawler._persist_distilled([item])
        mock_pg.upsert_distilled.assert_called_once()
        rows = mock_pg.upsert_distilled.call_args[0][0]
        assert len(rows) == 1
        r = rows[0]
        assert r["url"] == "https://example.com/1"
        assert r["content_hash"] == hashlib.sha256(
            item["content"][:4000].encode()).hexdigest()
        assert r["summary"] == "LLM 摘要"
        assert r["model"] == "test-model"

    def test_items_without_distilled_or_url_skipped(self, crawler, mock_pg):
        crawler._persist_distilled([_item(distilled=False), {"content": "x"}])
        mock_pg.upsert_distilled.assert_not_called()

    def test_empty_input_no_db_call(self, crawler, mock_pg):
        crawler._persist_distilled([])
        mock_pg.upsert_distilled.assert_not_called()


# ── _persist_embeddings ───────────────────────────────────────────


class TestPersistEmbeddings:
    def test_missing_embedding_config_skips(self, crawler, mock_pg):
        # knowledge.embedding_api_key 缺失 → 只跳过并记日志，不炸
        crawler._persist_embeddings([_item()])
        mock_pg.upsert_news_embeddings.assert_not_called()

    def test_embed_text_uses_contextual_header(self, crawler, mock_pg):
        stub = MagicMock()
        stub.embed.return_value = [[0.1, 0.2]]
        crawler._embedding_client = stub
        crawler._embedding_checked = True
        crawler._persist_embeddings([_item()])
        texts = stub.embed.call_args[0][0]
        assert texts[0] == "标题\n来源\n2026-11-30\nLLM 摘要"
        mock_pg.upsert_news_embeddings.assert_called_once_with(
            [("https://example.com/1", [0.1, 0.2])])

    def test_embed_failure_skips_batch_not_raises(self, crawler, mock_pg):
        stub = MagicMock()
        stub.embed.side_effect = RuntimeError("ollama down")
        crawler._embedding_client = stub
        crawler._embedding_checked = True
        crawler._persist_embeddings([_item()])  # 不抛错
        mock_pg.upsert_news_embeddings.assert_not_called()


# ── _distill_article / _retry_one_distill ─────────────────────────


def test_distill_article_returns_dict_without_persisting(crawler, mock_pg):
    analyzer = MagicMock(); analyzer.distill_batch.return_value = [VALID_DISTILLED]
    out = crawler._distill_article(mock_pg, {"url": "u1", "title": "t", "source_name": "s",
                                              "published_at": "2026-12-16", "content": "正文" * 10}, analyzer)
    assert out == VALID_DISTILLED
    mock_pg.upsert_distilled.assert_not_called()
    mock_pg.apply_distill_result.assert_not_called()


class TestRetryOneDistill:
    def test_missing_url_marks_completed(self, crawler, mock_pg):
        ok = crawler._retry_one_distill(
            mock_pg, {"id": 9, "context": {}}, FakeAgentAnalyzer([]))
        assert ok is False
        mock_pg.mark_failure_completed.assert_called_once_with(9)

    def test_no_content_marks_completed(self, crawler, mock_pg):
        mock_pg.get_news_content.return_value = None
        ok = crawler._retry_one_distill(
            mock_pg, {"id": 9, "context": {"url": "u"}}, FakeAgentAnalyzer([]))
        assert ok is False
        mock_pg.mark_failure_completed.assert_called_once_with(9)

    def test_success_persists_and_marks_completed(self, crawler, mock_pg):
        analyzer = FakeAgentAnalyzer([dict(VALID_DISTILLED)])
        mock_pg.get_news_content.return_value = {
            "url": "u", "title": "t", "source_name": "s",
            "published_at": None, "content": "c",
        }
        mock_pg.apply_distill_result.return_value = True
        ok = crawler._retry_one_distill(
            mock_pg, {"id": 9, "context": {"url": "u"}}, analyzer)
        assert ok is True
        mock_pg.apply_distill_result.assert_called_once_with(
            "u", hashlib.sha256(b"c").hexdigest(), dict(VALID_DISTILLED))
        mock_pg.upsert_distilled.assert_not_called()
        mock_pg.upsert_news_embeddings.assert_not_called()  # 无 embedding 配置
        mock_pg.mark_failure_completed.assert_called_once_with(9)

    def test_guard_zero_rows_marks_retried(self, crawler, mock_pg):
        analyzer = FakeAgentAnalyzer([dict(VALID_DISTILLED)])
        mock_pg.get_news_content.return_value = {
            "url": "u", "title": "t", "source_name": "s",
            "published_at": None, "content": "c",
        }
        mock_pg.apply_distill_result.return_value = False
        ok = crawler._retry_one_distill(
            mock_pg, {"id": 9, "context": {"url": "u"}}, analyzer)
        assert ok is False
        mock_pg.mark_failure_retried.assert_called_once()
        mock_pg.mark_failure_completed.assert_not_called()

    def test_distill_failure_marks_retried(self, crawler, mock_pg):
        analyzer = FakeAgentAnalyzer([None])
        mock_pg.get_news_content.return_value = {
            "url": "u", "title": "t", "source_name": "s",
            "published_at": None, "content": "c",
        }
        ok = crawler._retry_one_distill(
            mock_pg, {"id": 9, "context": {"url": "u"}}, analyzer)
        assert ok is False
        mock_pg.apply_distill_result.assert_not_called()
        mock_pg.mark_failure_retried.assert_called_once()


def test_retry_distill_failures_propagates_transport_error(crawler, mock_pg):
    from news.analyzer.agent import DistillTransportError
    analyzer = MagicMock()
    analyzer.distill_batch.side_effect = DistillTransportError("down")
    mock_pg.get_pending_failures.return_value = [
        {"id": 1, "context": {"url": "u1"}},
        {"id": 2, "context": {"url": "u2"}},
    ]
    mock_pg.get_news_content.return_value = {"url": "u1", "title": "t",
        "source_name": "s", "published_at": "2026-12-16", "content": "正文" * 10}
    with pytest.raises(DistillTransportError):
        crawler._retry_distill_failures(analyzer)
    assert len(analyzer.distill_batch.call_args_list) == 1   # 第一条即中止


# ── backfill_distilled ────────────────────────────────────────────


class TestBackfillDistilled:
    def test_backfill_uses_injected_analyzer_even_when_backend_jieba(self, crawler, mock_pg):
        # crawler 的 config 无 analyzer 段 → _get_analyzer() 是 JiebaAnalyzer；注入 analyzer 仍必须执行
        mock_pg.claim_missing_distilled_articles.return_value = []
        analyzer = MagicMock(); analyzer.distill_batch.return_value = [VALID_DISTILLED]
        result = crawler.backfill_distilled(mock_pg, analyzer, days=7)
        assert result["total"] == 0
        mock_pg.claim_missing_distilled_articles.assert_called()

    def test_dry_run_returns_estimate_without_distill(self, crawler, mock_pg):
        analyzer = FakeAgentAnalyzer([])
        mock_pg.get_missing_distilled_articles.return_value = [
            _item(content="字" * 3000), _item(url="u2", content="字" * 1000)]
        result = crawler.backfill_distilled(
            mock_pg, analyzer, date_from="2026-11-01", date_to="2026-11-30",
            limit=5000, dry_run=True)
        assert result["total"] == 2
        # 每篇截断 3000 字 → (3000+1000)/2 = 2000
        assert result["estimated_tokens"] == 2000
        mock_pg.record_failure.assert_not_called()
        assert analyzer.calls == []  # 未触发 LLM

    def test_no_days_no_limit_raises(self, crawler, mock_pg):
        """无窗口无上限 = 无 LIMIT 全库反连接——必须显式拒绝。"""
        with pytest.raises(ValueError, match="limit"):
            crawler.backfill_distilled(mock_pg, FakeAgentAnalyzer([]), date_from="2026-11-01")
        mock_pg.claim_missing_distilled_articles.assert_not_called()

    def test_explicit_limit_passes_through(self, crawler, mock_pg):
        mock_pg.claim_missing_distilled_articles.return_value = []
        crawler.backfill_distilled(mock_pg, FakeAgentAnalyzer([]), date_from="2026-11-01", limit=123)
        assert mock_pg.claim_missing_distilled_articles.call_args.kwargs["limit"] == 123

    def test_backfill_claims_applies_and_releases(self, crawler, mock_pg):
        analyzer = FakeAgentAnalyzer([dict(VALID_DISTILLED)])
        rows = [
            {"url": "u1", "title": "t", "source_id": "s",
             "source_type": "rss", "source_name": "n",
             "published_at": None, "content": "c"},
        ]
        mock_pg.claim_missing_distilled_articles.return_value = rows
        mock_pg.apply_distill_result.return_value = True
        result = crawler.backfill_distilled(mock_pg, analyzer, days=7)
        assert result == {"total": 1, "success": 1, "failed": 0}
        mock_pg.apply_distill_result.assert_called_once_with(
            "u1", hashlib.sha256(b"c").hexdigest(), dict(VALID_DISTILLED))
        mock_pg.release_distill_claims.assert_called_once_with(["u1"])
        mock_pg.record_failure.assert_not_called()

    def test_backfill_semantic_failure_counts_failed_without_record(self, crawler, mock_pg):
        analyzer = FakeAgentAnalyzer([None])
        mock_pg.claim_missing_distilled_articles.return_value = [
            {"url": "u1", "title": "t", "source_id": "s",
             "source_type": "rss", "source_name": "n",
             "published_at": None, "content": "c"}]
        result = crawler.backfill_distilled(mock_pg, analyzer, days=7)
        assert result == {"total": 1, "success": 0, "failed": 1}
        mock_pg.apply_distill_result.assert_not_called()
        mock_pg.record_failure.assert_not_called()
        mock_pg.release_distill_claims.assert_called_once_with(["u1"])

    def test_backfill_propagates_transport_error_and_releases_claims(self, crawler, mock_pg):
        from news.analyzer.agent import DistillTransportError
        analyzer = MagicMock()
        analyzer.distill_batch.side_effect = DistillTransportError("down")
        mock_pg.claim_missing_distilled_articles.return_value = [
            {"url": "u1", "title": "t", "source_name": "s", "published_at": "p", "content": "正文" * 10},
            {"url": "u2", "title": "t", "source_name": "s", "published_at": "p", "content": "正文" * 10},
        ]
        with pytest.raises(DistillTransportError):
            crawler.backfill_distilled(mock_pg, analyzer, days=7)
        mock_pg.release_distill_claims.assert_called_once_with(["u1", "u2"])

    def test_days_window_passes_batch_limit(self, crawler, mock_pg):
        mock_pg.claim_missing_distilled_articles.return_value = []
        crawler.backfill_distilled(mock_pg, FakeAgentAnalyzer([]), days=7)
        kwargs = mock_pg.claim_missing_distilled_articles.call_args.kwargs
        assert kwargs["limit"] == crawler.retry_batch_size
        assert "since" in kwargs

    def test_backfill_passes_skip_sources_from_config(self, crawler, mock_pg):
        """堵口: backfill 查询必须排除黑名单源,否则省的 token 原样烧回。"""
        crawler._config["analyzer"] = {
            "distill": {"skip_sources": ["中国新闻网", "观察者网"]}}
        mock_pg.claim_missing_distilled_articles.return_value = []
        crawler.backfill_distilled(mock_pg, FakeAgentAnalyzer([]), days=7)
        kwargs = mock_pg.claim_missing_distilled_articles.call_args.kwargs
        assert kwargs["skip_sources"] == ["中国新闻网", "观察者网"]

    def test_backfill_without_analyzer_config_passes_empty_list(
            self, crawler, mock_pg):
        mock_pg.claim_missing_distilled_articles.return_value = []
        crawler.backfill_distilled(mock_pg, FakeAgentAnalyzer([]), days=7)
        kwargs = mock_pg.claim_missing_distilled_articles.call_args.kwargs
        assert kwargs["skip_sources"] == []


# ── retry_failed_tasks 汇总 / 门控 ────────────────────────────────


class TestRetrySummary:
    def test_result_includes_distill_keys(self, crawler, mock_pg):
        crawler._analyzer = object()  # jieba → distill 全跳过
        mock_pg.get_pending_failures.return_value = []
        mock_pg.get_missing_content_articles.return_value = []
        result = crawler.retry_failed_tasks()
        assert result["distill_retried"] == 0
        assert result["distill_success"] == 0
        assert result["distill_backfilled"] == 0

    def test_retry_failed_tasks_runs_distill_when_backend_agent_rollback(
            self, crawler, mock_pg, monkeypatch):
        analyzer = MagicMock()
        monkeypatch.setattr(crawler, "_get_analyzer", lambda: analyzer)
        crawler._retry_distill_failures = MagicMock(return_value={"total": 0, "success": 0})
        crawler.backfill_distilled = MagicMock(return_value={"total": 0, "success": 0})
        crawler.retry_failed_tasks()
        crawler._retry_distill_failures.assert_called_once_with(analyzer)
        crawler.backfill_distilled.assert_called_once()

    def test_retry_failed_tasks_skips_distill_when_backend_jieba(self, crawler, mock_pg):
        # 真实 config 无 agent 档 → _get_analyzer() 返回 JiebaAnalyzer
        crawler._retry_distill_failures = MagicMock()
        crawler.backfill_distilled = MagicMock()
        crawler.retry_failed_tasks()
        crawler._retry_distill_failures.assert_not_called()
        crawler.backfill_distilled.assert_not_called()
