# coding=utf-8
"""URL 归一化管线(审计 #19 方案 A):抓取/同步/重试入口 + 存量迁移规划。"""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

from news.crawler import Crawler


def _load_migration_module():
    path = Path(__file__).parent.parent / "scripts" / "migrate_normalize_urls.py"
    spec = importlib.util.spec_from_file_location("migrate_normalize_urls", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── Fetcher 产出前清洗 URL（normalize_item_urls 已删除） ──────────


def test_fetcher_output_is_cleaned(monkeypatch):
    import json
    from news.fetcher.newsnow import NewsFetcher, NewsnowFetcher

    payload = {"status": "success", "updatedTime": 1766376000000,
               "items": [{"title": "A",
                          "url": "https://x.com/a?utm_source=rss&utm_medium=feed&id=1"}]}
    monkeypatch.setattr(
        NewsFetcher, "fetch_data",
        lambda self, id_info, **kw: (json.dumps(payload), "s", "S"),
    )
    cfg = {"crawler": {"newsnow": {
        "enabled": True, "sources": [{"id": "s", "name": "S"}],
    }}}
    items = NewsnowFetcher(cfg, cfg["crawler"]["newsnow"]["sources"][0]).fetch_items()
    assert items[0].url == "https://x.com/a?id=1"


# ── 同步分片行 → NewsData ──────────────────────────────────────────


def test_rows_to_newsdata_normalizes_urls():
    config = {
        "crawler": {
            "max_workers": 1, "timeout": 5, "max_retry": 1,
            "newsnow": {"enabled": False, "sources": []},
            "rss": {"enabled": False, "sources": []},
        },
        "storage": {"cloud": {}}, "app": {"timezone": "UTC"},
    }
    c = Crawler(config)
    rows = [{"url": "https://x.com/a?utm_source=rss", "source_id": "s"}]
    data = c._rows_to_newsdata(rows, "2026-11-30")
    assert data.items["s"][0].url == "https://x.com/a"


# ── 重试路径:旧 context 里的脏 URL ─────────────────────────────────


def test_retry_content_fetch_normalizes_context_url(monkeypatch):
    from news.models import NewsItem

    config = {
        "crawler": {
            "max_workers": 1, "timeout": 5, "max_retry": 1,
            "newsnow": {"enabled": False, "sources": []},
            "rss": {"enabled": False, "sources": []},
        },
        "storage": {"cloud": {}}, "app": {"timezone": "UTC"},
    }
    c = Crawler(config)
    pg = MagicMock()
    pg.get_pending_failures.return_value = [{
        "id": 1,
        "context": {"url": "https://x.com/a?utm_source=rss", "source_id": "s"},
    }]
    pg.article_has_content.return_value = False
    monkeypatch.setattr(c, "_get_pg_db", lambda: pg)

    candidates = c._retry_content_fetch_failures()

    assert len(candidates) == 1
    item, task_id = candidates[0]
    assert isinstance(item, NewsItem)
    assert item.url == "https://x.com/a" and task_id == 1


# ── 存量迁移规划 ────────────────────────────────────────────────────


def _row(id_, sid, url, has_content, created_at):
    return {"id": id_, "source_id": sid, "url": url,
            "has_content": has_content, "created_at": created_at}


T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
T1 = datetime(2026, 11, 2, tzinfo=timezone.utc)


def test_plan_url_merge_keeps_content_row_and_dedups():
    mod = _load_migration_module()
    rows = [
        _row(1, "s", "https://x.com/a", False, T0),            # 干净但无正文
        _row(2, "s", "https://x.com/a?utm_source=rss", True, T0),  # 有正文,脏 URL
        _row(3, "s", "https://x.com/a?utm_source=rss", False, T1),  # 重复,删
    ]
    updates, deletes = mod.plan_url_merge(rows)
    # 有正文的行 2 胜出(即使不是最新且 URL 脏),干净无正文的行 1 同为
    # 重复行也要让位
    assert sorted(d["id"] for d in deletes) == [1, 3]
    assert len(updates) == 1
    assert updates[0][0]["id"] == 2
    assert updates[0][1] == "https://x.com/a"


def test_plan_url_merge_tie_breaks_on_newest():
    mod = _load_migration_module()
    rows = [
        _row(1, "s", "https://x.com/a?utm_medium=feed", True, T0),
        _row(2, "s", "https://x.com/a", True, T1),
    ]
    updates, deletes = mod.plan_url_merge(rows)
    assert [d["id"] for d in deletes] == [1]   # 都有正文 → 保留最新
    assert updates == []                       # keeper 已在归一 URL,无需更新


def test_plan_url_merge_idempotent_for_clean_singles():
    mod = _load_migration_module()
    rows = [_row(1, "s", "https://x.com/a", True, T0)]
    updates, deletes = mod.plan_url_merge(rows)
    assert updates == []
    assert deletes == []
