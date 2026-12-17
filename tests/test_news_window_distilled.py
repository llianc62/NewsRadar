# coding=utf-8
import pytest
from unittest.mock import patch
from tests.conftest_db import capture_sql

class TestGetNewsInWindowDistilledOnly:
    def test_distilled_only_filters_out_undistilled_when_running(self, db, mock_cursor):
        with patch.object(type(db), "distill_stalled", return_value=False):
            db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00",
                                  distilled_only=True)
        sql, _ = capture_sql(mock_cursor)
        assert "d.url IS NOT NULL" in sql
        assert "_DISTILLED_FRESH_LEFT" not in sql  # SQL 里是展开后的 JOIN 文本
        assert "LEFT JOIN news_distilled" in sql

    def test_distilled_only_falls_back_to_title_only_when_stalled(self, db, mock_cursor):
        with patch.object(type(db), "distill_stalled", return_value=True):
            db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00",
                                  distilled_only=True, stall_threshold_hours=3.0)
        sql, _ = capture_sql(mock_cursor)
        assert "d.url IS NOT NULL" not in sql
        assert "LEFT JOIN news_distilled" in sql

    def test_default_behavior_unchanged(self, db, mock_cursor):
        db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00")
        sql, _ = capture_sql(mock_cursor)
        assert "d.url IS NOT NULL" not in sql and "LEFT JOIN news_distilled" in sql

    def test_distilled_only_filters_when_window_backlog_below_stall(self, db, mock_cursor):
        """stall 查询按滚动窗口收口（窗口外历史不触发）；无积压 → 过滤生效。"""
        mock_cursor.fetchone.return_value = (False,)
        db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00",
                              distilled_only=True)
        calls = mock_cursor.execute.call_args_list
        stall_sql, stall_params = calls[0][0][0], calls[0][0][1]
        assert "a.created_at >= NOW() - make_interval(days => %s)" in stall_sql
        assert 7 in stall_params
        sql, _ = capture_sql(mock_cursor)
        assert "d.url IS NOT NULL" in sql

    def test_distilled_only_falls_back_when_window_backlog_stalled(self, db, mock_cursor):
        """窗口内积压超阈值（真实 distill_stalled 返回 True）→ 回退 title-only。"""
        mock_cursor.fetchone.return_value = (True,)
        db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00",
                              distilled_only=True)
        sql, _ = capture_sql(mock_cursor)
        assert "d.url IS NOT NULL" not in sql
        assert "LEFT JOIN news_distilled" in sql

    def test_distilled_only_passes_skip_sources_to_stall_check(self, db, mock_cursor):
        with patch.object(type(db), "distill_stalled", return_value=False) as m:
            db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00",
                                  distilled_only=True, stall_skip_sources=["观察者网"])
        m.assert_called_once_with(3.0, skip_sources=["观察者网"])


class TestMcpIncrementalNewsDistilledOnly:
    def test_tool_passes_distilled_only_and_threshold_to_db(self, monkeypatch):
        from agent.mcp import news_server as ns
        captured = {}
        class FakeDB:
            is_connected = True
            def get_news_in_window(self, *a, **kw):
                captured.update(kw); return []
        monkeypatch.setattr(ns, "_db", FakeDB())
        monkeypatch.setattr(ns, "_stall_threshold_hours", 5.0, raising=False)
        monkeypatch.setattr(ns, "_stall_skip_sources", ["观察者网"], raising=False)
        ns.get_incremental_news("2026-12-16 09:00", "2026-12-16 12:00", distilled_only=True)
        assert captured["distilled_only"] is True
        assert captured["stall_threshold_hours"] == 5.0
        assert captured["stall_skip_sources"] == ["观察者网"]
