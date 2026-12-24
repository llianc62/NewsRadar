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
            {"source_name": "源A", "cnt": 5},
            {"source_name": "源B", "cnt": 3},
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
    """source 多值参数透传到 db 调用（source_names），active chip 渲染源名。"""
    with _make_client() as client:
        resp = client.get(
            "/hot-news", params=[("source", "源A"), ("source", "源B")]
        )
    assert resp.status_code == 200
    assert client.app.state.db.get_recent_news.call_args.kwargs["source_names"] == ["源A", "源B"]
    assert client.app.state.db.get_news_count.call_args.kwargs["source_names"] == ["源A", "源B"]
    assert client.app.state.db.get_sentiment_counts.call_args.kwargs["source_names"] == ["源A", "源B"]
    assert client.app.state.db.get_keyword_counts.call_args.kwargs["source_names"] == ["源A", "源B"]
    # 全局栏（即时影响/情绪分布/今日热点）不随已选源收缩（facet 只影响层级以下）
    assert "source_names" not in client.app.state.db.get_high_impact_count.call_args.kwargs
    # active chip 用 source_name 展示已选源
    assert "源A" in resp.text


def test_hot_news_no_source_passes_none():
    with _make_client() as client:
        resp = client.get("/hot-news")
    assert resp.status_code == 200
    assert client.app.state.db.get_recent_news.call_args.kwargs["source_names"] is None


def test_hot_news_source_tag_row_rendered():
    """tag 行渲染全部源（不随已选源收缩），选中源标 active。"""
    with _make_client() as client:
        resp = client.get("/hot-news", params=[("source", "源A")])
    assert resp.status_code == 200
    # 选中的 源A 与未选中的 源B 都在 tag 行里（tojson 形式：单引号属性 + JSON 字符串）
    assert """onclick='toggleSource("\\u6e90A")'""" in resp.text
    assert """onclick='toggleSource("\\u6e90B")'""" in resp.text
    assert 'class="keyword-tag active"' in resp.text


def test_hot_news_toggle_onclick_escapes_quotes():
    """keyword/source 的 onclick 参数走 tojson：单引号转义为 \\u0027，不能逃逸字符串执行脚本。"""
    payload = "a');alert(1)//"
    with _make_client() as client:
        db = client.app.state.db
        db.get_keyword_counts.return_value = [{"tag": payload, "cnt": 3}]
        db.get_stats.return_value = {
            "total_count": 0, "today_count": 0,
            "t1_count": 0, "t2_count": 0, "t3_count": 0, "t4_count": 0,
            "by_source": [{"source_name": payload, "cnt": 1}],
        }
        resp = client.get("/hot-news")
    assert resp.status_code == 200
    # tojson：属性单引号包裹，参数是 JSON 字符串，单引号被转成 \u0027
    assert """onclick='toggleKeyword("a\\u0027);alert(1)//")'""" in resp.text
    assert """onclick='toggleSource("a\\u0027);alert(1)//")'""" in resp.text
    # 旧的裸单引号拼接形式不再出现，payload 无法逃逸字符串
    assert "toggleKeyword('" not in resp.text
    assert "toggleSource('" not in resp.text
    assert "a');alert(1)//" not in resp.text


def test_hot_news_filters_use_js_toggles():
    """筛选链接改用 JS toggle（URLSearchParams 保留全部参数），不再手拼 URL。"""
    with _make_client() as client:
        client.app.state.db.get_news_count.return_value = 45  # 渲染分页条
        resp = client.get("/hot-news", params=[("source", "源A"), ("page", "2")])
    assert resp.status_code == 200
    # 层级 / 情绪 / 分页 / 清除全部 均改为 JS 处理
    assert "toggleTier('" in resp.text
    assert "toggleSentiment('" in resp.text
    assert "goPage(" in resp.text
    assert "clearAllFilters()" in resp.text
    # 手拼 URL 已清零（不再出现 date_from=/&source= 拼接的 href）
    assert "date_from=" not in resp.text
    assert "&source=" not in resp.text
    assert "&amp;source=" not in resp.text


def test_hot_news_route_faceted_call_args():
    """向下级联：全局栏只按日期+搜索；tier 只影响 by_source 与情绪 filter 计数。"""
    with _make_client() as client:
        resp = client.get(
            "/hot-news",
            params={"tier": "2", "keyword": "AI", "search": "英伟达", "source": "源A"},
        )
    assert resp.status_code == 200
    db = client.app.state.db
    # get_stats 仍收 tier=2（供 by_source）+ 其余条件
    stats_kwargs = db.get_stats.call_args.kwargs
    assert stats_kwargs["tier"] == 2
    assert stats_kwargs["keywords"] == ["AI"]
    assert stats_kwargs["search"] == "英伟达"
    assert "source_names" not in stats_kwargs
    # 全局栏：今日热点 / 即时影响 只按日期+搜索
    assert db.get_today_count.call_args.kwargs["search"] == "英伟达"
    hi_kwargs = db.get_high_impact_count.call_args.kwargs
    assert hi_kwargs["search"] == "英伟达"
    assert hi_kwargs.get("tier") is None
    assert hi_kwargs.get("keywords") is None
    assert hi_kwargs.get("sentiment") is None
    assert "source_names" not in hi_kwargs
    # get_sentiment_counts 被调两次：一次带 tier（toggle），一次不带（global）
    sent_calls = db.get_sentiment_counts.call_args_list
    assert len(sent_calls) == 2
    toggles = [c for c in sent_calls if c.kwargs.get("tier") == 2]
    globals_ = [c for c in sent_calls if c.kwargs.get("tier") is None]
    assert len(toggles) == 1
    assert len(globals_) == 1
    assert toggles[0].kwargs["search"] == "英伟达"
    assert globals_[0].kwargs["search"] == "英伟达"
    # 关键字列表仍随 tier/sentiment/search 收窄
    assert db.get_keyword_counts.call_args.kwargs["search"] == "英伟达"
    assert db.get_keyword_counts.call_args.kwargs["tier"] == 2


def test_run_fetch_url_calls_fetch_without_image_kwargs():
    from web.news import _run_fetch_url
    from news.crawler import OutputStyle

    db = MagicMock()
    db.get_article_by_url.return_value = {"id": 3}
    crawler = MagicMock()
    notif = {}
    ns = MagicMock()
    _run_fetch_url("https://e/a", crawler, notif, db, ns)
    crawler.fetch.assert_called_once()
    args, kwargs = crawler.fetch.call_args
    assert args[0] == "https://e/a"
    assert args[1] == OutputStyle.POSTGRESQL and args[2] is True
    assert "with_image" not in kwargs and "target_storage" not in kwargs
    assert notif["status"] == "completed" and notif["article_id"] == 3


def test_run_refetch_calls_enrich_without_image_kwargs():
    from web.news import _run_refetch

    db = MagicMock()
    db.get_news_by_id.return_value = {
        "id": 1, "title": "t", "url": "https://e/a",
        "source_name": "s", "content": "",
    }
    crawler = MagicMock()

    def enrich(article, refetch_article_id=None):
        article["content"] = "new body"

    crawler.enrich_content.side_effect = enrich
    notif = {}
    ns = MagicMock()
    _run_refetch(1, crawler, notif, db, ns)
    crawler.enrich_content.assert_called_once()
    assert crawler.enrich_content.call_args.kwargs == {"refetch_article_id": 1}
    assert notif["status"] == "completed"


# ── _resolve_image_paths 单趟锚定解析 ──────────────────────────────


def test_resolve_image_paths_anchored_single_pass_idempotent():
    from web.news import _resolve_image_paths

    md = ("![a](news/2026-12-21/images/a.jpg) ![b](images/old.jpg) "
          "![c](https://cdn/x/images/y.jpg) ![d](/media/news/a.jpg)")
    out = _resolve_image_paths(md, "2026-12-20 10:00:00")
    assert "/media/news/2026-12-21/images/a.jpg" in out
    assert "/media/news/2026-12-20/images/old.jpg" in out
    assert "https://cdn/x/images/y.jpg" in out
    assert "![d](/media/news/a.jpg)" in out
    assert _resolve_image_paths(out, "2026-12-20 10:00:00") == out


def test_resolve_image_paths_html_src_and_fallback_today():
    from datetime import datetime
    from web.news import _resolve_image_paths

    md = ('<img src="news/2026-12-21/images/a.jpg">'
          '<img src="images/old.png">'
          '<img src="//cdn/x/images/y.jpg">')
    out = _resolve_image_paths(md, datetime(2026, 12, 20, 8, 0, 0))
    assert '/media/news/2026-12-21/images/a.jpg' in out
    assert '/media/news/2026-12-20/images/old.png' in out
    assert '//cdn/x/images/y.jpg' in out
    assert _resolve_image_paths(out, "2026-12-20") == out
