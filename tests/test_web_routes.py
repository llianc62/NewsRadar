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
