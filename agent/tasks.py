# coding=utf-8
"""Agent 内部定时任务 — 定点纯函数 + AgentTaskRunner。

``_parse_times``/``next_trigger`` 从 daemon.py 搬来（单一实现，
daemon 反向引用）；``AgentTaskRunner`` 见本模块 docstring 后半。
"""

import asyncio
import logging
from datetime import datetime, time, timedelta

from utils import get_configured_time

logger = logging.getLogger(__name__)


def _parse_times(times: list[str]) -> list[time]:
    """解析去重排序后的 HH:MM 列表（乱序/重复输入安全）。"""
    parsed = sorted({time.fromisoformat(t) for t in times})
    return parsed


def next_trigger(now: datetime, times: list[str]) -> datetime:
    """此刻之后 *times* 中最早的触发时刻；今天都过了取明天第一个。

    与 *now* 同 tzinfo 返回（naive 进 naive 出）。
    """
    points = _parse_times(times)
    naive = now.replace(tzinfo=None)
    for day in (naive.date(), naive.date() + timedelta(days=1)):
        for point in points:
            candidate = datetime.combine(day, point)
            if candidate > naive:
                return candidate.replace(tzinfo=now.tzinfo)
    raise ValueError("times 为空，无法计算下一触发时刻")
