"""news/notifier.py 微信定时推送保留纯函数测试。

定时推送已重构为 agent 内部自动化任务（agent/tasks.py AgentTaskRunner +
报告 agent），旧 WeixinNewsNotifier 报告轮删除；本文件守护仍被复用的
窗口计算（notify_window）与原料渲染（_render_item，MCP
get_incremental_news 同款格式）。
"""
from datetime import datetime

from news.notifier import _report_header, _render_item, notify_window

# 2026-11-30 周一；11-27 周五；11-28 周六；11-29 周日
MONDAY = datetime(2026, 11, 30)
TIMES = ["09:00", "12:00", "20:00"]


# ── notify_window（runner _fire 圈增量窗口） ──────────────────────

def test_notify_window_noon():
    now = MONDAY.replace(hour=12, minute=0)
    start, end = notify_window(now, TIMES)
    assert (start, end) == (MONDAY.replace(hour=9), now)


def test_notify_window_monday_morning():
    now = MONDAY.replace(hour=9)
    start, end = notify_window(now, TIMES)
    assert start == datetime(2026, 11, 27, 20, 0)  # 跨周末回溯周五
    assert end == now


def test_notify_window_mid_morning():
    now = MONDAY.replace(hour=10, minute=30)
    start, _ = notify_window(now, TIMES)
    assert start == MONDAY.replace(hour=9)


def test_notify_window_before_first_point():
    start, _ = notify_window(MONDAY.replace(hour=8), TIMES)
    assert start == datetime(2026, 11, 27, 20, 0)


def test_notify_window_sorts_times():
    now = MONDAY.replace(hour=10, minute=30)
    assert notify_window(now, ["20:00", "09:00", "12:00"]) \
        == notify_window(now, TIMES)


def test_notify_window_weekdays_only_false_keeps_weekend():
    start, _ = notify_window(MONDAY.replace(hour=9), TIMES,
                            weekdays_only=False)
    assert start == datetime(2026, 11, 29, 20, 0)


# ── _render_item / _report_header（MCP get_incremental_news 渲染） ─

def _item(**over):
    item = {
        "title": "标题1", "source_name": "财联社", "tier": 1,
        "heat_score": 80, "distill_summary": None, "key_facts": None,
    }
    item.update(over)
    return item


def test_render_item_full_format():
    out = _render_item(1, _item(distill_summary="一句话摘要",
                                key_facts=["事实A", "事实B"]))
    assert out == ("1. 标题1（财联社 · T1 · 热度80）\n"
                   "摘要：一句话摘要\n"
                   "关键事实：事实A；事实B")


def test_render_item_without_distill_fields_is_title_line_only():
    out = _render_item(2, _item(heat_score=None))
    assert out == "2. 标题1（财联社 · T1 · 热度-）"


def test_report_header_label_by_hour():
    header = _report_header(datetime(2026, 11, 30, 9),
                            datetime(2026, 11, 30, 12), 42)
    assert header == "午报 · 11-30 09:00 – 11-30 12:00 · 42 条"


def test_report_header_fallback_label():
    header = _report_header(datetime(2026, 11, 29, 15),
                            datetime(2026, 11, 29, 16), 0)
    assert header.startswith("新闻速递 · ")
