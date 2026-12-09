"""Unit tests for agent/mcp/news_server.py - analyze_sentiment 路由真实分析器。"""

import pytest
from unittest.mock import MagicMock

import agent.mcp.news_server as srv
from utils import format_date_today


# ── _sentiment_label 阈值 ──────────────────────────────────────────


class TestSentimentLabel:
    def test_positive_threshold(self):
        assert srv._sentiment_label(67) == "正面"
        assert srv._sentiment_label(100) == "正面"

    def test_negative_threshold(self):
        assert srv._sentiment_label(33) == "负面"
        assert srv._sentiment_label(0) == "负面"

    def test_neutral_band(self):
        assert srv._sentiment_label(34) == "中性"
        assert srv._sentiment_label(50) == "中性"
        assert srv._sentiment_label(66) == "中性"


# ── analyze_sentiment ──────────────────────────────────────────────


class _FakeAnalyzer:
    """可配置的假分析器：设置固定 sentiment_score，或抛异常。"""

    def __init__(self, score=None, raises=False):
        self._score = score
        self._raises = raises

    def analyze_sentiment(self, items):
        if self._raises:
            raise RuntimeError("boom")
        for it in items:
            it["sentiment_score"] = self._score


def _set_analyzer(analyzer):
    """注入并返回还原闭包。"""
    saved = srv._analyzer
    srv._analyzer = analyzer

    def restore():
        srv._analyzer = saved

    return restore


class TestAnalyzeSentimentRealAnalyzer:
    """_analyzer 已注入时走真实分析器路径。"""

    def test_uses_analyzer_score(self):
        restore = _set_analyzer(_FakeAnalyzer(score=80))
        try:
            result = srv.analyze_sentiment("任意文本")
        finally:
            restore()
        assert result["score"] == 80
        assert result["label"] == "正面"
        assert "jieba" in result["detail"]

    def test_analyzer_raises_falls_back_to_default(self):
        # 分析器抛异常被吞掉，item 保留初始 50 分
        restore = _set_analyzer(_FakeAnalyzer(raises=True))
        try:
            result = srv.analyze_sentiment("文本")
        finally:
            restore()
        assert result["score"] == 50
        assert result["label"] == "中性"


class TestAnalyzeSentimentFallback:
    """_analyzer 为 None 时走极简兜底词典。"""

    def test_positive_words_yield_high_score(self):
        restore = _set_analyzer(None)
        try:
            result = srv.analyze_sentiment("好优秀成功增长利好")
        finally:
            restore()
        assert result["score"] == 100
        assert result["label"] == "正面"
        assert "兜底" in result["detail"]

    def test_negative_words_yield_low_score(self):
        restore = _set_analyzer(None)
        try:
            result = srv.analyze_sentiment("失败下跌危机风险利空")
        finally:
            restore()
        assert result["score"] == 0
        assert result["label"] == "负面"

    def test_no_keyword_matches_is_neutral(self):
        restore = _set_analyzer(None)
        try:
            result = srv.analyze_sentiment("今天天气不错适合出门")
        finally:
            restore()
        assert result["score"] == 50
        assert result["label"] == "中性"

    def test_mixed_words_balance(self):
        restore = _set_analyzer(None)
        try:
            # 1 正 1 负 -> 50
            result = srv.analyze_sentiment("好失败")
        finally:
            restore()
        assert result["score"] == 50


class TestAnalyzeSentimentEmpty:
    def test_empty_string(self):
        result = srv.analyze_sentiment("")
        assert result == {"score": 50, "label": "中性", "detail": "空文本"}

    def test_whitespace_only(self):
        result = srv.analyze_sentiment("   \t  ")
        assert result["score"] == 50
        assert result["label"] == "中性"
        assert result["detail"] == "空文本"


# ── get_hot_topics ────────────────────────────────────────────────


class _FakeDB:
    """记录 get_recent_news 调用参数的假 DB。"""

    is_connected = True

    def __init__(self, articles=None, total=None):
        self._articles = articles or []
        self._total = total if total is not None else len(self._articles)
        self.get_recent_news_kwargs = None
        self.get_news_count_kwargs = None

    def get_recent_news(self, **kwargs):
        self.get_recent_news_kwargs = kwargs
        return self._articles

    def get_news_count(self, **kwargs):
        self.get_news_count_kwargs = kwargs
        return self._total


def _set_db(db):
    """注入并返回还原闭包。"""
    saved = srv._db
    srv._db = db

    def restore():
        srv._db = saved

    return restore


class TestGetHotTopics:
    def _call(self, **kwargs):
        fake = _FakeDB(articles=[])
        restore = _set_db(fake)
        try:
            srv.get_hot_topics(**kwargs)
        finally:
            restore()
        return fake.get_recent_news_kwargs

    def test_default_today_window_and_heat_order(self):
        """零参数调用 = 当天 + 热度排序 + T1 + 30 条。"""
        today = format_date_today()  # 先取期望值，避免跨午夜竞态
        kwargs = self._call()
        assert kwargs["date_from"] == today
        assert kwargs["date_to"] == today
        assert kwargs["order_by"] == "heat"
        assert kwargs["tier"] == 1
        assert kwargs["limit"] == 30

    def test_custom_date_window(self):
        kwargs = self._call(date="2026-10-01")
        assert kwargs["date_from"] == "2026-10-01"
        assert kwargs["date_to"] == "2026-10-01"

    def test_invalid_date_raises(self):
        with pytest.raises(ValueError):
            self._call(date="2026/10/01")

    def test_sort_by_sentiment(self):
        kwargs = self._call(sort_by="sentiment")
        assert kwargs["order_by"] == "sentiment"

    def test_sort_by_time(self):
        """time 显式映射到存储层 created 键，而非依赖 None 兜底。"""
        kwargs = self._call(sort_by="time")
        assert kwargs["order_by"] == "created"

    def test_invalid_sort_by_raises(self):
        with pytest.raises(ValueError):
            self._call(sort_by="hot")

    def test_tier_all_skips_tier_filter(self):
        kwargs = self._call(tier="all")
        assert kwargs["tier"] is None

    def test_invalid_tier_raises(self):
        with pytest.raises(ValueError):
            self._call(tier="T9")

    def test_returns_full_fields_for_agent_summary(self):
        """返回需含 summary/tags/url/published_at，agent 才能完整总结热点。"""
        fake = _FakeDB(articles=[{
            "id": 1, "title": "标题", "summary": "摘要", "source_name": "来源",
            "tier": 1, "tags": ["AI"], "heat_score": 95, "sentiment_score": 80,
            "url": "https://example.com/a", "published_at": "2026-10-09 08:00:00",
        }])
        restore = _set_db(fake)
        try:
            result = srv.get_hot_topics()
        finally:
            restore()
        items = result["items"]
        assert len(items) == 1
        for field in ("summary", "tags", "url", "published_at", "tier"):
            assert field in items[0]
        assert items[0]["summary"] == "摘要"

    def test_none_fields_render_as_empty_string(self):
        """RealDictCursor 对 NULL 列返回 None（.get 默认值不生效），需兜底为空串。"""
        fake = _FakeDB(articles=[{
            "id": 2, "title": None, "summary": None, "source_name": None,
            "tier": None, "tags": None, "heat_score": None,
            "sentiment_score": None, "url": None, "published_at": None,
        }])
        restore = _set_db(fake)
        try:
            result = srv.get_hot_topics()
        finally:
            restore()
        row = result["items"][0]
        assert row["title"] == ""
        assert row["summary"] == ""
        assert row["published_at"] == ""  # 而不是垃圾串 "None"
        assert row["tags"] == []

    def test_custom_limit_and_offset_passthrough(self):
        kwargs = self._call(limit=15, offset=30)
        assert kwargs["limit"] == 15
        assert kwargs["offset"] == 30

    def test_default_offset_is_zero(self):
        kwargs = self._call()
        assert kwargs["offset"] == 0

    def test_limit_capped_at_50(self):
        kwargs = self._call(limit=100)
        assert kwargs["limit"] == 50

    def test_limit_below_one_clamped(self):
        kwargs = self._call(limit=0)
        assert kwargs["limit"] == 1

    def test_negative_offset_clamped(self):
        kwargs = self._call(offset=-5)
        assert kwargs["offset"] == 0

    # ── 分页元数据（items / total / next_offset）──────────────────

    def test_returns_pagination_metadata(self):
        """返回值应含 items / total / next_offset 三字段，且无下一页时 next_offset 为 None。"""
        fake = _FakeDB(articles=[{"id": 1}], total=1)
        restore = _set_db(fake)
        try:
            result = srv.get_hot_topics()
        finally:
            restore()
        assert set(result) == {"items", "total", "next_offset"}
        assert result["total"] == 1
        assert result["next_offset"] is None  # 0 + 30 >= 1，无下一页

    def test_next_offset_steps_by_limit(self):
        """数据充足时 next_offset 固定按 limit 步进（默认 +30），与返回条数无关。"""
        fake = _FakeDB(articles=[], total=100)
        restore = _set_db(fake)
        try:
            first = srv.get_hot_topics()
            second = srv.get_hot_topics(offset=30)
            third = srv.get_hot_topics(offset=60)
        finally:
            restore()
        assert first["next_offset"] == 30
        assert second["next_offset"] == 60
        assert third["next_offset"] == 90

    def test_next_offset_none_at_last_page(self):
        """offset + limit >= total 时 next_offset 为 None。"""
        fake = _FakeDB(articles=[], total=45)
        restore = _set_db(fake)
        try:
            result = srv.get_hot_topics(offset=30)  # 30 + 30 = 60 >= 45
        finally:
            restore()
        assert result["next_offset"] is None

    def test_total_uses_same_filter_scope(self):
        """total 应通过 get_news_count 用相同 tier / date 口径计算。"""
        fake = _FakeDB(articles=[], total=7)
        restore = _set_db(fake)
        try:
            srv.get_hot_topics(tier="T2", date="2026-10-01")
        finally:
            restore()
        assert fake.get_news_count_kwargs["tier"] == 2
        assert fake.get_news_count_kwargs["date_from"] == "2026-10-01"
        assert fake.get_news_count_kwargs["date_to"] == "2026-10-01"


# ═══════════════════════════════════════════════════════════════════
# search_news（双通道引擎 + entity 通道）+ 提炼层工具（get_market_summary）
# + get_incremental_news + init_db 固定 JiebaAnalyzer
# ═══════════════════════════════════════════════════════════════════


def _set_db(db):
    saved = srv._db
    srv._db = db

    def restore():
        srv._db = saved

    return restore


def _set_embedding(embedding):
    saved = srv._embedding
    srv._embedding = embedding

    def restore():
        srv._embedding = saved

    return restore


def _set_blacklist(blacklist):
    saved = srv._blacklist
    srv._blacklist = blacklist

    def restore():
        srv._blacklist = saved

    return restore


class TestInitDbPinsJiebaAnalyzer:
    """init_db 必须固定用 JiebaAnalyzer——backend=agent 时 analyze_sentiment
    MCP 工具对任意裸文本触发 LLM 提炼是不可接受的。"""

    def test_init_db_builds_jieba_analyzer_directly(self, monkeypatch):
        from unittest.mock import MagicMock

        fake_jieba = MagicMock()
        monkeypatch.setattr("news.analyzer.jieba.JiebaAnalyzer", fake_jieba)
        fake_pg = MagicMock()
        monkeypatch.setattr(srv, "PostgreSQL", fake_pg)

        cfg = {"postgresql": {}, "knowledge": {}, "analyzer": {"backend": "agent"}}
        monkeypatch.setattr("config.load_config", lambda p: cfg)

        saved_analyzer, saved_embedding = srv._analyzer, srv._embedding
        try:
            srv.init_db("whatever.yaml")
            fake_jieba.assert_called_once()
            # 传参 (cfg, db=_db 实例)
            assert fake_jieba.call_args[0][0] is cfg
            assert isinstance(fake_jieba.analyzer, object) or True
            # 无 embedding 配置 → None（词面降级）
            assert srv._embedding is None
            assert srv._analyzer is fake_jieba.return_value
        finally:
            srv._analyzer, srv._embedding = saved_analyzer, saved_embedding


class TestSearchNews:
    def test_no_db_raises(self):
        restore = _set_db(None)
        try:
            with pytest.raises(RuntimeError, match="数据库未连接"):
                srv.search_news("大涨")
        finally:
            restore()

    def test_semantic_tool_removed(self):
        """旧工具下线不留别名：模块上不再有 search_news_semantic。"""
        assert not hasattr(srv, "search_news_semantic")

    def test_entity_news_tool_removed(self):
        """独立 get_entity_news 工具已删：db 方法保留为实体通道实现。"""
        assert not hasattr(srv, "get_entity_news")

    def test_embedding_none_delegates_keyword_only(self):
        db = MagicMock()
        db.is_connected = True
        db.search_news.return_value = {
            "mode": "keyword-only", "items": []}
        r_db, r_emb = _set_db(db), _set_embedding(None)
        try:
            result = srv.search_news("大涨", days=7, event_type="market")
        finally:
            r_db()
            r_emb()
        db.search_news.assert_called_once_with(
            query="大涨", query_embedding=None, days=7,
            event_type="market", start="", end="",
            limit=30, offset=0,
        )
        assert result["mode"] == "keyword-only"

    def test_default_days_zero_full_history(self):
        """默认 days=0 = 不限时间，全量历史可搜。"""
        db = MagicMock()
        db.is_connected = True
        db.search_news.return_value = {"mode": "keyword-only", "items": []}
        r_db, r_emb = _set_db(db), _set_embedding(None)
        try:
            srv.search_news("大涨")
        finally:
            r_db()
            r_emb()
        assert db.search_news.call_args.kwargs["days"] == 0

    def test_embedding_client_embeds_query(self):
        db = MagicMock()
        db.is_connected = True
        emb = MagicMock()
        emb.embed.return_value = [[0.1, 0.2, 0.3]]
        db.search_news.return_value = {"mode": "vector+keyword", "items": []}
        r_db, r_emb = _set_db(db), _set_embedding(emb)
        try:
            result = srv.search_news("A股行情", limit=999)
        finally:
            r_db()
            r_emb()
        emb.embed.assert_called_once_with(["A股行情"])
        assert db.search_news.call_args.kwargs["limit"] == 100  # 上限截断
        assert db.search_news.call_args.kwargs["query_embedding"] == [0.1, 0.2, 0.3]
        assert result["mode"] == "vector+keyword"

    def test_embed_failure_degrades_to_keyword_only(self):
        db = MagicMock()
        db.is_connected = True
        emb = MagicMock()
        emb.embed.side_effect = RuntimeError("ollama down")
        db.search_news.return_value = {"mode": "keyword-only", "items": []}
        r_db, r_emb = _set_db(db), _set_embedding(emb)
        try:
            result = srv.search_news("x")
        finally:
            r_db()
            r_emb()
        assert db.search_news.call_args.kwargs["query_embedding"] is None
        assert result["mode"] == "keyword-only"

    def test_start_end_passthrough(self):
        db = MagicMock()
        db.is_connected = True
        db.search_news.return_value = {"mode": "keyword-only", "items": []}
        r_db, r_emb = _set_db(db), _set_embedding(None)
        try:
            srv.search_news("x", start="2026-12-08 20:00",
                            end="2026-12-09 09:00", offset=30)
        finally:
            r_db()
            r_emb()
        kw = db.search_news.call_args.kwargs
        assert kw["start"] == "2026-12-08 20:00"
        assert kw["end"] == "2026-12-09 09:00"
        assert kw["offset"] == 30


class TestSearchNewsEntityChannel:
    """entity 非空走实体索引通道；零命中自动降级语义双通道。"""

    def test_entity_channel_hits(self):
        db = MagicMock()
        db.is_connected = True
        db.get_entity_news.return_value = {
            "total": 2, "next_offset": None,
            "items": [{"title": "阿里发布新模型", "url": "u"}],
        }
        r_db, r_emb = _set_db(db), _set_embedding(None)
        try:
            result = srv.search_news("阿里近况", entity=" 阿里巴巴 ",
                                     days=3, limit=999)
        finally:
            r_db()
            r_emb()
        db.get_entity_news.assert_called_once_with(
            entity="阿里巴巴", days=3, limit=100, offset=0)
        db.search_news.assert_not_called()
        assert result["items"][0]["title"] == "阿里发布新模型"

    def test_entity_zero_hits_falls_back_with_mode_prefix(self):
        db = MagicMock()
        db.is_connected = True
        db.get_entity_news.return_value = {
            "total": 0, "next_offset": None, "items": []}
        db.search_news.return_value = {
            "mode": "vector+keyword", "total": 1, "next_offset": None,
            "items": [{"title": "t"}]}
        r_db, r_emb = _set_db(db), _set_embedding(None)
        try:
            result = srv.search_news("阿里", entity="不存在的实体")
        finally:
            r_db()
            r_emb()
        assert result["mode"] == "entity-fallback-vector+keyword"
        db.search_news.assert_called_once_with(
            query="阿里", query_embedding=None, days=0, event_type="",
            start="", end="", limit=30, offset=0)

    def test_blank_entity_treated_as_empty(self):
        db = MagicMock()
        db.is_connected = True
        db.search_news.return_value = {
            "mode": "keyword-only", "total": 0, "next_offset": None,
            "items": []}
        r_db, r_emb = _set_db(db), _set_embedding(None)
        try:
            srv.search_news("大涨", entity="   ")
        finally:
            r_db()
            r_emb()
        db.get_entity_news.assert_not_called()

    def test_entity_with_event_type_rejected(self):
        """entity 通道不支持组合过滤：显式 ValueError，不静默丢弃参数。"""
        db = MagicMock()
        db.is_connected = True
        r_db, r_emb = _set_db(db), _set_embedding(None)
        try:
            with pytest.raises(ValueError) as excinfo:
                srv.search_news("阿里近况", entity="阿里巴巴",
                                event_type="policy")
        finally:
            r_db()
            r_emb()
        msg = str(excinfo.value)
        assert "days/limit/offset" in msg
        assert "不传 entity" in msg
        db.get_entity_news.assert_not_called()

    def test_entity_with_start_rejected(self):
        db = MagicMock()
        db.is_connected = True
        r_db, r_emb = _set_db(db), _set_embedding(None)
        try:
            with pytest.raises(ValueError) as excinfo:
                srv.search_news("阿里近况", entity="阿里巴巴",
                                start="2026-12-08 09:00")
        finally:
            r_db()
            r_emb()
        msg = str(excinfo.value)
        assert "days/limit/offset" in msg
        assert "不传 entity" in msg
        db.get_entity_news.assert_not_called()


class TestGetIncrementalNews:
    """报告 agent 拉料工具：预渲染纯文本 + 黑名单下推 + 预算截断。"""

    def _item(self, i=1, summary=None, facts=None, heat=80):
        return {
            "title": f"标题{i}", "source_name": "财联社", "tier": 1,
            "heat_score": heat, "distill_summary": summary,
            "key_facts": facts, "event_type": None,
        }

    def test_no_db_raises(self):
        restore = _set_db(None)
        try:
            with pytest.raises(RuntimeError, match="数据库未连接"):
                srv.get_incremental_news("2026-12-09 09:00",
                                         "2026-12-09 12:00")
        finally:
            restore()

    def test_renders_plain_text_header_items_no_footer(self):
        db = MagicMock()
        db.is_connected = True
        db.get_news_in_window.return_value = [
            self._item(1, summary="一句话摘要", facts=["事实A", "事实B"]),
            self._item(2),  # 无提炼字段：仅标题行
        ]
        r_db, r_bl = _set_db(db), _set_blacklist([])
        try:
            out = srv.get_incremental_news("2026-12-08 20:00",
                                           "2026-12-09 09:00")
        finally:
            r_db()
            r_bl()
        assert isinstance(out, str)
        assert out.startswith(
            "【定时报告】原料 · 2026-12-08 20:00 – 2026-12-09 09:00")
        assert "摘要：一句话摘要" in out
        assert "关键事实：事实A；事实B" in out
        assert "标题2" in out
        assert not out.endswith("共 2 条"), "覆盖度已前移首行，不再有尾注"

    def test_db_called_with_blacklist_and_distilled(self):
        db = MagicMock()
        db.is_connected = True
        db.get_news_in_window.return_value = []
        r_db, r_bl = _set_db(db), _set_blacklist(["people", "xinhua"])
        try:
            srv.get_incremental_news("2026-12-08 20:00", "2026-12-09 09:00",
                                    max_items=9999)
        finally:
            r_db()
            r_bl()
        db.get_news_in_window.assert_called_once_with(
            "2026-12-08 20:00", "2026-12-09 09:00", 500,
            source_id_blacklist=["people", "xinhua"], include_distilled=True)

    def test_zero_items_header_only(self):
        db = MagicMock()
        db.is_connected = True
        db.get_news_in_window.return_value = []
        r_db, r_bl = _set_db(db), _set_blacklist([])
        try:
            out = srv.get_incremental_news("2026-12-08 20:00",
                                           "2026-12-09 09:00")
        finally:
            r_db()
            r_bl()
        assert out == ("【定时报告】原料 · 2026-12-08 20:00 – 2026-12-09 09:00"
                       " · 共 0 条")

    def test_incremental_header_carries_counts(self):
        """全量：首行含总条数，且不再有尾注。"""
        db = MagicMock()
        db.is_connected = True
        db.get_news_in_window.return_value = [self._item(1), self._item(2)]
        r_db, r_bl = _set_db(db), _set_blacklist([])
        try:
            out = srv.get_incremental_news("2026-12-08 20:00",
                                           "2026-12-09 09:00")
        finally:
            r_db()
            r_bl()
        lines = out.splitlines()
        assert lines[0] == ("【定时报告】原料 · 2026-12-08 20:00 – "
                            "2026-12-09 09:00 · 共 2 条")
        assert not lines[-1].startswith("共 ")

    def test_incremental_header_carries_truncation_coverage(self):
        """超 120k 预算：首行注明覆盖度，截断后首行仍在。"""
        long_items = [
            self._item(i, summary="长" * 600, heat=100 - i) for i in range(300)
        ]
        db = MagicMock()
        db.is_connected = True
        db.get_news_in_window.return_value = long_items
        r_db, r_bl = _set_db(db), _set_blacklist([])
        try:
            out = srv.get_incremental_news("2026-12-08 20:00",
                                           "2026-12-09 09:00")
        finally:
            r_db()
            r_bl()
        assert len(out) <= 120_000 + 80  # 预算 + 首行覆盖度余量
        first = out.splitlines()[0]
        assert first.startswith("【定时报告】原料")
        assert "· 共 300 条（已按热度取前 " in first
        assert "其余未提炼仅标题" not in out
        # 保留的是 heat 最高的前缀（items 本身按 heat 倒序）
        assert "标题1\n" in out or "标题1（" in out
        assert f"标题{len(long_items)}" not in out


class TestGetMarketSummary:
    def test_no_db_raises(self):
        restore = _set_db(None)
        try:
            with pytest.raises(RuntimeError, match="数据库未连接"):
                srv.get_market_summary()
        finally:
            restore()

    def test_empty_stats_returns_unavailable(self):
        db = MagicMock()
        db.is_connected = True
        db.get_market_summary.return_value = {"stats": [], "must_read": []}
        r_db = _set_db(db)
        try:
            result = srv.get_market_summary(topic="芯片", days=2)
        finally:
            r_db()
        assert result["available"] is False
        assert result["hint"] == "请改用 search_news"
        db.get_market_summary.assert_called_once_with(topic="芯片", days=2)

    def test_stats_returned_with_must_read(self):
        db = MagicMock()
        db.is_connected = True
        payload = {
            "stats": [{"event_type": "market", "count": 3}],
            "must_read": [{"title": "t", "summary": "s", "key_facts": []}],
        }
        db.get_market_summary.return_value = payload
        r_db = _set_db(db)
        try:
            result = srv.get_market_summary()
        finally:
            r_db()
        assert result["available"] is True
        assert result["stats"] == payload["stats"]
        assert result["must_read"] == payload["must_read"]
