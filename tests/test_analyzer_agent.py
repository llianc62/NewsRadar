# coding=utf-8
"""AgentAnalyzer 单元测试 — mock LLM，jieba 兜底走真实词典。

仿 test_agent_agent.py 的 MockClient 模式：不调真实 API。
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage

from news.analyzer.agent import AgentAnalyzer, DISTILL_PROMPT


# ── helpers ──────────────────────────────────────────────────────


def make_config(distill_model="test-model", api_key="sk-test",
                retries=1, truncate_chars=3000):
    return {
        "analyzer": {
            "enabled": True,
            "backend": "agent",
            "distill": {
                "max_concurrency": 2,
                "timeout_seconds": 5,
                "retries": retries,
                "truncate_chars": truncate_chars,
            },
        },
        "agent": {
            "models": {
                "distill": {
                    "protocol": "openai",
                    "model": distill_model,
                    "base_url": "http://localhost:1",
                    "api_key": api_key,
                },
            },
        },
    }


VALID_JSON = json.dumps({
    "summary": "央行宣布降准0.5个百分点。",
    "event_type": "policy",
    "entities": [{"name": "美联储", "type": "institution"}],
    "key_facts": ["降准0.5个百分点"],
    "keywords": ["降准", "货币政策"],
    "sentiment": 72,
    "significance": 90,
}, ensure_ascii=False)


class StubClient:
    """按脚本回放 chat() 响应的假 LLM 客户端。"""

    def __init__(self, responses):
        # responses: list[str] 逐次调用消费；耗尽后重复最后一个
        self.responses = list(responses)
        self.calls: list[str] = []

    async def chat(self, messages, tools=None, **kwargs):
        self.calls.append(messages[0]["content"])
        text = self.responses.pop(0) if self.responses else ""
        if isinstance(text, Exception):
            raise text
        return AIMessage(content=text)


def make_analyzer(config, responses, db=None):
    analyzer = AgentAnalyzer(config, db=db)
    analyzer._client = StubClient(responses)
    return analyzer


def make_item(content="央行宣布降准0.5个百分点，释放长期资金约1万亿元。"):
    return {
        "url": "https://example.com/news/1",
        "title": "央行降准",
        "source_name": "测试源",
        "source_id": "test",
        "published_at": "2026-11-30T10:00:00+08:00",
        "content": content,
        "summary": "站点原文摘要",
        "tags": ["原始标签"],
        "sentiment_score": 50,
    }


# ── 配置 fail-fast ──────────────────────────────────────────────


class TestFailFastConfig:
    def test_missing_distill_model_raises(self):
        cfg = make_config()
        del cfg["agent"]["models"]["distill"]["model"]
        with pytest.raises(ValueError, match="MODELS_DISTILL"):
            AgentAnalyzer(cfg)

    def test_missing_api_key_raises(self):
        cfg = make_config(api_key="")
        with pytest.raises(ValueError, match="拒绝启动"):
            AgentAnalyzer(cfg)

    def test_missing_distill_section_raises(self):
        cfg = make_config()
        del cfg["agent"]["models"]["distill"]
        with pytest.raises(ValueError, match="agent.models.distill"):
            AgentAnalyzer(cfg)


# ── 提炼成功路径 ─────────────────────────────────────────────────


class TestDistillSuccess:
    def test_analyze_sentiment_fills_distilled_and_overwrites_summary(self):
        analyzer = make_analyzer(make_config(), [VALID_JSON])
        item = make_item()
        analyzer.analyze_sentiment([item])

        assert item["sentiment_score"] == 72
        assert item["summary"] == "央行宣布降准0.5个百分点。"
        d = item["_distilled"]
        assert d["event_type"] == "policy"
        assert d["significance"] == 90
        assert d["keywords"] == ["降准", "货币政策"]
        assert d["model"] == "test-model"  # 质量追踪戳

    def test_analyze_keywords_reads_distilled_zero_llm_calls(self):
        analyzer = make_analyzer(make_config(), [VALID_JSON])
        item = make_item()
        analyzer.analyze_sentiment([item])
        calls_before = len(analyzer._client.calls)
        analyzer.analyze_keywords([item])
        assert len(analyzer._client.calls) == calls_before  # 0 次新调用
        assert item["tags"] == ["降准", "货币政策"]

    def test_analyze_heat_inherited_from_base(self):
        """热度分继承基类公式（tier_base × decay），LLM 不接管。"""
        analyzer = make_analyzer(make_config(), [VALID_JSON])
        item = make_item()
        item["tier"] = 1
        analyzer.analyze_heat([item])
        assert 0 <= item["heat_score"] <= 100

    def test_prompt_truncates_content(self):
        analyzer = make_analyzer(
            make_config(truncate_chars=100), [VALID_JSON])
        item = make_item(content="正" * 500)
        analyzer.analyze_sentiment([item])
        prompt = analyzer._client.calls[0]
        assert "正" * 100 in prompt
        assert "正" * 101 not in prompt
        # prompt 带标题与来源
        assert "央行降准" in prompt
        assert "测试源" in prompt

    def test_prompt_template_matches_design(self):
        assert "输出严格 JSON" in DISTILL_PROMPT
        assert "significance" in DISTILL_PROMPT


# ── jieba 兜底（组合，非 super()） ────────────────────────────────


class TestJiebaFallback:
    def test_llm_exception_falls_back_to_jieba_and_records_failure(self):
        db = MagicMock()
        analyzer = make_analyzer(
            make_config(), [RuntimeError("network down")], db=db)
        item = make_item()
        analyzer.analyze_sentiment([item])

        # 主表字段由 jieba 兜底回填
        assert "_distilled" not in item
        assert isinstance(item["sentiment_score"], int)
        assert 0 <= item["sentiment_score"] <= 100
        # 失败记 failed_tasks(type='distill')
        db.record_failure.assert_called_once()
        task_type, context = db.record_failure.call_args[0][:2]
        assert task_type == "distill"
        assert context["url"] == item["url"]
        assert "network down" in context["error"]

    def test_garbage_json_exhausts_retries_then_falls_back(self):
        """JSON 坏 → 语义层重试 1 次 → 仍坏 → jieba 兜底。"""
        db = MagicMock()
        analyzer = make_analyzer(
            make_config(retries=1), ["不是JSON", "{还是不是"], db=db)
        item = make_item()
        analyzer.analyze_sentiment([item])

        assert len(analyzer._client.calls) == 2  # 1 + 重试 1
        assert "_distilled" not in item
        assert 0 <= item["sentiment_score"] <= 100
        db.record_failure.assert_called_once()

    def test_bad_json_retry_then_valid_succeeds(self):
        analyzer = make_analyzer(
            make_config(retries=1), ["garbage", VALID_JSON])
        item = make_item()
        analyzer.analyze_sentiment([item])
        assert item["sentiment_score"] == 72
        assert len(analyzer._client.calls) == 2

    def test_code_fenced_json_is_stripped(self):
        fenced = f"```json\n{VALID_JSON}\n```"
        analyzer = make_analyzer(make_config(), [fenced])
        item = make_item()
        analyzer.analyze_sentiment([item])
        assert item["sentiment_score"] == 72

    def test_analyze_keywords_fallback_without_distilled(self):
        analyzer = make_analyzer(make_config(), [VALID_JSON])
        item = make_item(content="央行降准利好股市银行板块估值修复")
        analyzer.analyze_keywords([item])  # 未提炼 → jieba 提取
        assert isinstance(item["tags"], list)
        assert len(item["tags"]) >= 1

    def test_failure_without_db_is_silent(self):
        analyzer = make_analyzer(
            make_config(), [RuntimeError("boom")])
        item = make_item()
        item.pop("url")
        analyzer.analyze_sentiment([item])  # 不抛错
        assert 0 <= item["sentiment_score"] <= 100


# ── 提炼黑名单按源分流 ───────────────────────────────────────────


class TestSkipSources:
    def test_blacklist_skips_llm_whitelist_distills(self):
        """黑名单源走 jieba（无 _distilled），白名单照常提炼。"""
        cfg = make_config()
        cfg["analyzer"]["distill"]["skip_sources"] = ["中国新闻网"]
        analyzer = make_analyzer(cfg, [VALID_JSON])
        black = make_item()
        black["source_name"] = "中国新闻网"
        black.pop("sentiment_score")  # 证明 jieba 路径回填
        white = make_item()
        white["url"] = "https://example.com/news/2"
        white["source_name"] = "财联社"

        analyzer.analyze_sentiment([black, white])

        assert "_distilled" not in black
        assert isinstance(black["sentiment_score"], int)
        assert 0 <= black["sentiment_score"] <= 100
        assert black["summary"] == "站点原文摘要"  # jieba 不碰摘要
        assert white["_distilled"]["sentiment"] == 72
        assert len(analyzer._client.calls) == 1  # 只白名单调 LLM
        assert "财联社" in analyzer._client.calls[0]

    def test_all_blacklisted_makes_zero_llm_calls(self):
        cfg = make_config()
        cfg["analyzer"]["distill"]["skip_sources"] = ["中国新闻网"]
        analyzer = make_analyzer(cfg, [VALID_JSON])
        item = make_item()
        item["source_name"] = "中国新闻网"
        item.pop("sentiment_score")

        analyzer.analyze_sentiment([item])

        assert analyzer._client.calls == []
        assert "_distilled" not in item
        assert isinstance(item["sentiment_score"], int)

    def test_no_skip_sources_config_distills_everything(self):
        """未配置黑名单时行为与改造前完全一致。"""
        analyzer = make_analyzer(make_config(), [VALID_JSON, VALID_JSON])
        items = [make_item(), make_item()]
        items[1]["url"] = "https://example.com/news/2"
        analyzer.analyze_sentiment(items)
        assert all("_distilled" in it for it in items)
        assert len(analyzer._client.calls) == 2


# ── 字段级容错（坏字段置 NULL 整行照存） ────────────────────────────


class TestFieldLevelTolerance:
    def test_bad_event_type_and_scores_become_none(self):
        payload = {
            "summary": "s",
            "event_type": "not-a-type",
            "entities": "oops",
            "key_facts": "oops",
            "keywords": [123, "有效词"],
            "sentiment": 500,
            "significance": "high",
        }
        analyzer = make_analyzer(make_config(), [json.dumps(payload)])
        item = make_item()
        analyzer.analyze_sentiment([item])

        assert item["_distilled"]["event_type"] is None
        assert item["_distilled"]["entities"] == []
        assert item["_distilled"]["key_facts"] == []
        assert item["_distilled"]["keywords"] == ["有效词"]
        # 越界 sentiment 截到 100；非法 significance 置 None 但整行照存
        assert item["_distilled"]["sentiment"] == 100
        assert item["_distilled"]["significance"] is None

    def test_non_dict_json_raises_and_falls_back(self):
        db = MagicMock()
        analyzer = make_analyzer(
            make_config(), ["[1, 2, 3]", "[4]"], db=db)
        item = make_item()
        analyzer.analyze_sentiment([item])
        assert "_distilled" not in item
        assert 0 <= item["sentiment_score"] <= 100
        db.record_failure.assert_called_once()

    def test_missing_summary_keeps_site_summary(self):
        payload = json.loads(VALID_JSON)
        del payload["summary"]
        analyzer = make_analyzer(make_config(), [json.dumps(payload)])
        item = make_item()
        analyzer.analyze_sentiment([item])
        # LLM 没给 summary → 主表摘要保留站点原文
        assert item["summary"] == "站点原文摘要"


# ── distill_batch ─────────────────────────────────────────────────


class TestDistillBatch:
    def test_empty_input_returns_empty(self):
        analyzer = make_analyzer(make_config(), [])
        assert analyzer.distill_batch([]) == []

    def test_results_align_with_input_order(self):
        ok = json.dumps(json.loads(VALID_JSON))
        # 并发 1 保证响应回放顺序与输入顺序一致
        cfg = make_config()
        cfg["analyzer"]["distill"]["max_concurrency"] = 1
        analyzer = make_analyzer(cfg, [RuntimeError("x"), ok])
        items = [make_item(), make_item()]
        results = analyzer.distill_batch(items)
        assert results[0] is None
        # 第二条照常提炼——单条失败不阻断批次
        assert results[1]["sentiment"] == 72
        assert results[1]["event_type"] == "policy"


# ── 异常分类：传输上抛 vs 语义记失败 ─────────────────────────────


class TestTransportErrorClassification:
    def test_transport_error_aborts_remaining_batch(self):
        """并发=1 时首条传输异常即中止，后续条目不调 LLM（CTO 阻塞 2）。"""
        from news.analyzer.agent import DistillTransportError
        db = MagicMock()
        cfg = make_config()
        cfg["analyzer"]["distill"]["max_concurrency"] = 1
        analyzer = make_analyzer(cfg, [ConnectionError("refused"), VALID_JSON], db=db)
        with pytest.raises(DistillTransportError):
            analyzer.distill_batch([make_item(), make_item()])
        assert len(analyzer._client.calls) == 1          # 第二条没被调用
        db.record_failure.assert_not_called()

    def test_semantic_failure_still_records_and_returns_none(self):
        db = MagicMock()
        analyzer = make_analyzer(make_config(), ["not json"], db=db)
        assert analyzer.distill_batch([make_item()]) == [None]
        assert db.record_failure.call_count == 1

    def test_classifier(self):
        from news.analyzer.agent import _is_transport_error
        assert _is_transport_error(ConnectionError("x")) is True
        assert _is_transport_error(TimeoutError("x")) is True
        assert _is_transport_error(RuntimeError("distill JSON 无效: ...")) is False

    def test_api_status_error_classification(self):
        import httpx
        import openai
        from news.analyzer.agent import _is_transport_error
        req = httpx.Request("POST", "http://localhost:11434/v1/chat/completions")
        err503 = openai.APIStatusError("busy", response=httpx.Response(503, request=req), body=None)
        err400 = openai.APIStatusError("bad", response=httpx.Response(400, request=req), body=None)
        assert _is_transport_error(err503) is True
        assert _is_transport_error(err400) is False

    def test_transport_error_in_crawl_path_falls_back_to_jieba_without_raising(self):
        """回滚通道：backend=agent 时传输异常不能中断抓取（CTO 重要项 1）。"""
        db = MagicMock()
        analyzer = make_analyzer(make_config(), [ConnectionError("refused")], db=db)
        items = [make_item(), make_item()]
        analyzer.analyze_sentiment(items)          # 不抛异常
        assert all(it.get("sentiment_score") is not None for it in items)  # jieba 兜底
        assert "_distilled" not in items[0]
        db.record_failure.assert_not_called()


# ── reasoning_effort（qwen3 关 thinking 的 Ollama 参数） ────────────


class TestReasoningEffort:
    def test_reasoning_effort_passed_when_configured(self, monkeypatch):
        captured = {}

        class SpyClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        monkeypatch.setattr("news.analyzer.agent.OpenAIClient", SpyClient)
        cfg = make_config()
        cfg["analyzer"]["distill"]["reasoning_effort"] = "none"
        AgentAnalyzer(cfg)
        assert captured.get("reasoning_effort") == "none"

    def test_reasoning_effort_absent_or_empty_not_passed(self, monkeypatch):
        captured = []

        class SpyClient:
            def __init__(self, **kwargs):
                captured.append(kwargs)

        monkeypatch.setattr("news.analyzer.agent.OpenAIClient", SpyClient)
        AgentAnalyzer(make_config())
        cfg = make_config()
        cfg["analyzer"]["distill"]["reasoning_effort"] = ""
        AgentAnalyzer(cfg)
        assert len(captured) == 2
        assert all("reasoning_effort" not in kw for kw in captured)

    def test_real_client_carries_reasoning_effort(self):
        cfg = make_config()
        cfg["analyzer"]["distill"]["reasoning_effort"] = "none"
        analyzer = AgentAnalyzer(cfg)
        assert analyzer._client.reasoning_effort == "none"
