"""热点新闻页前端回归：自动刷新间隔 30 分钟、.content-cards 不再平滑滚动。"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from web.app import create_app

APP_CSS = Path(__file__).resolve().parents[1] / "web" / "static" / "css" / "app.css"


def _make_client() -> TestClient:
    db = MagicMock()
    db.is_connected = True
    db.get_recent_news.return_value = []
    db.get_news_count.return_value = 0
    db.get_stats.return_value = {
        "total_count": 0, "today_count": 0,
        "t1_count": 0, "t2_count": 0, "t3_count": 0, "t4_count": 0,
        "by_source": [],
    }
    db.get_sentiment_counts.return_value = {
        "positive": 0, "negative": 0, "neutral": 0,
    }
    db.get_keyword_counts.return_value = []
    db.get_high_impact_count.return_value = 0
    return TestClient(create_app(db, {}, agent_config={}))


def test_hot_news_auto_refresh_interval_is_30_minutes():
    with _make_client() as client:
        resp = client.get("/hot-news")
    assert resp.status_code == 200
    assert "var INTERVAL_MS = 30 * 60 * 1000;" in resp.text
    assert "5 * 60 * 1000" not in resp.text


def test_content_cards_has_no_smooth_scroll():
    css = APP_CSS.read_text(encoding="utf-8")
    match = re.search(r"\.content-cards\s*\{([^}]*)\}", css)
    assert match is not None, ".content-cards rule missing from app.css"
    block = match.group(1)
    # 非空断言：确认抽到的是真正的 .content-cards 规则块
    assert "overflow-y: auto" in block
    assert "padding: 24px 28px 40px 28px" in block
    assert "scroll-behavior" not in block
