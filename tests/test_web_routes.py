"""Web 新闻路由测试 - /hot-news 日期参数校验（Task 12）。"""

from __future__ import annotations

from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from web.app import create_app


def _make_client() -> TestClient:
    db = MagicMock()
    db.is_connected = True
    db.get_recent_news.return_value = []
    db.get_news_count.return_value = 0
    db.get_stats.return_value = {
        "total_count": 0, "today_count": 0,
        "t1_count": 0, "t2_count": 0, "t3_count": 0, "t4_count": 0,
        "by_source": [
            {"source_id": "s1", "source_name": "源A", "cnt": 5},
            {"source_id": "s2", "source_name": "源B", "cnt": 3},
        ],
    }
    db.get_sentiment_counts.return_value = {
        "positive": 0, "negative": 0, "neutral": 0,
    }
    db.get_keyword_counts.return_value = []
    db.get_high_impact_count.return_value = 0
    return TestClient(create_app(db, {}, agent_config={}))


def test_hot_news_invalid_date_from_returns_400():
    with _make_client() as client:
        resp = client.get("/hot-news", params={"date_from": "abc"})
    assert resp.status_code == 400


def test_hot_news_valid_date_from_returns_200():
    with _make_client() as client:
        resp = client.get("/hot-news", params={"date_from": "2026-11-30"})
    assert resp.status_code == 200


def test_hot_news_source_filter_passed_to_db():
    """source 多值参数透传到 db 调用（source_ids），active chip 渲染源名。"""
    with _make_client() as client:
        resp = client.get(
            "/hot-news", params=[("source", "s1"), ("source", "s2")]
        )
    assert resp.status_code == 200
    assert client.app.state.db.get_recent_news.call_args.kwargs["source_ids"] == ["s1", "s2"]
    assert client.app.state.db.get_stats.call_args.kwargs["source_ids"] == ["s1", "s2"]
    assert client.app.state.db.get_news_count.call_args.kwargs["source_ids"] == ["s1", "s2"]
    assert client.app.state.db.get_sentiment_counts.call_args.kwargs["source_ids"] == ["s1", "s2"]
    assert client.app.state.db.get_keyword_counts.call_args.kwargs["source_ids"] == ["s1", "s2"]
    assert client.app.state.db.get_high_impact_count.call_args.kwargs["source_ids"] == ["s1", "s2"]
    # active chip 用 source_name 展示已选源
    assert "源A" in resp.text


def test_hot_news_no_source_passes_none():
    with _make_client() as client:
        resp = client.get("/hot-news")
    assert resp.status_code == 200
    assert client.app.state.db.get_recent_news.call_args.kwargs["source_ids"] is None


def test_hot_news_source_tag_row_rendered():
    """tag 行渲染全部源（不随已选源收缩），选中源标 active。"""
    with _make_client() as client:
        resp = client.get("/hot-news", params=[("source", "s1")])
    assert resp.status_code == 200
    # 选中的 s1 与未选中的 s2 都在 tag 行里
    assert "toggleSource('s1')" in resp.text
    assert "toggleSource('s2')" in resp.text
    assert 'class="keyword-tag active"' in resp.text


def test_hot_news_links_keep_source_param():
    """源筛选已选时，层级/情绪链接与分页链接都带 source 参数（跨筛选不丢参）。"""
    with _make_client() as client:
        client.app.state.db.get_news_count.return_value = 45  # 渲染分页条
        resp = client.get("/hot-news", params=[("source", "s1"), ("page", "2")])
    assert resp.status_code == 200
    # 层级/情绪链接（control_deck 手拼 href，无 &amp; 转义）
    assert "&source=s1" in resp.text
    # 分页链接（hot_news.html 用 &amp; 转义）
    assert "&amp;source=s1" in resp.text
