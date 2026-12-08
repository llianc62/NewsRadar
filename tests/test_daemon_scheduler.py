"""daemon.TaskScheduler 单元测试。

覆盖注册/触发/运行态查询、并发辅助（sleep 唤醒、queue 关停）、
以及 shutdown 的关停顺序与 drain 上界。
"""
import asyncio
import threading
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from agent.tasks import next_trigger
from daemon import TaskScheduler


async def _noop_job():
    return {"success": True, "summary": "ok"}


def test_register_has_is_running():
    s = TaskScheduler()
    assert not s.has("Crawl")
    s.register("Crawl", _noop_job, 60)
    assert s.has("Crawl")
    assert not s.is_running("Crawl")


@pytest.mark.asyncio
async def test_is_running_reflects_lock():
    s = TaskScheduler()
    s.register("Crawl", _noop_job, 60)
    assert not s.is_running("Crawl")
    async with s._jobs["Crawl"]["lock"]:
        assert s.is_running("Crawl")


@pytest.mark.asyncio
async def test_trigger_enqueues_callback():
    s = TaskScheduler()
    s.register("Crawl", _noop_job, 60)
    cb = object()
    await s.trigger("Crawl", cb)
    assert s._jobs["Crawl"]["queue"].get_nowait() is cb


@pytest.mark.asyncio
async def test_trigger_none_is_timer_semantics():
    s = TaskScheduler()
    s.register("Crawl", _noop_job, 60)
    await s.trigger("Crawl")  # None = timer 触发
    assert s._jobs["Crawl"]["queue"].get_nowait() is None


@pytest.mark.asyncio
async def test_sleep_or_shutdown_wakes_on_signal():
    s = TaskScheduler()
    t = asyncio.create_task(s._sleep_or_shutdown(3600))
    await asyncio.sleep(0.01)
    s.signal_stop()
    await asyncio.wait_for(t, timeout=1)  # 立即返回而非睡满


@pytest.mark.asyncio
async def test_run_blocking_calls_bound_work():
    """回归:job 体是绑定方法(零参),run_blocking 不得再传 crawler 给它。

    session 事故 —— Crawler.crawl_cycle() 改成方法后,旧 work(crawler)
    调用多传一个参数。
    """
    s = TaskScheduler()

    class _FakeCrawler:
        def work(self):
            return "done"

    c = _FakeCrawler()
    assert await s.run_blocking(c, c.work) == "done"
    assert c not in s._active_crawlers, "job 结束应把 crawler 从活动集合摘除"


@pytest.mark.asyncio
async def test_wait_queue_returns_none_on_shutdown():
    s = TaskScheduler()
    q = asyncio.Queue()
    s._shutdown_event.set()
    assert await s._wait_queue(q) is None


@pytest.mark.asyncio
async def test_timer_skips_put_when_lock_held():
    s = TaskScheduler()
    entry = {"queue": asyncio.Queue(), "lock": asyncio.Lock(),
             "job": _noop_job, "interval_min": 60}
    async with entry["lock"]:
        s._shutdown_event.set()  # 让 _timer 只跑一轮就退出
        await s._timer("Crawl", entry)
    assert entry["queue"].empty(), "lock 持有中 timer 不得再 put"


# ── times 定点模式 ──────────────────────────────────────────────

def test_register_rejects_both_interval_and_times():
    s = TaskScheduler()
    with pytest.raises(ValueError):
        s.register("x", _noop_job, interval_min=60, times=["09:00"])


def test_register_rejects_neither_interval_nor_times():
    s = TaskScheduler()
    with pytest.raises(ValueError):
        s.register("x", _noop_job)


def test_register_rejects_empty_times():
    """空 times 会让 timer 任务在 next_trigger 里炸掉，注册期拒绝。"""
    s = TaskScheduler()
    with pytest.raises(ValueError, match="times"):
        s.register("x", _noop_job, times=[])


def test_next_trigger_today_later():
    now = datetime(2026, 12, 1, 8, 0)
    assert next_trigger(now, ["09:00", "12:00", "20:00"]) \
        == datetime(2026, 12, 1, 9, 0)


def test_next_trigger_today_all_passed():
    now = datetime(2026, 12, 1, 21, 0)
    assert next_trigger(now, ["09:00", "12:00", "20:00"]) \
        == datetime(2026, 12, 2, 9, 0)


def test_next_trigger_sorts_times():
    """乱序/重复输入与有序去重结果一致。"""
    now = datetime(2026, 12, 1, 10, 0)
    assert next_trigger(now, ["20:00", "09:00", "12:00", "12:00"]) \
        == next_trigger(now, ["09:00", "12:00", "20:00"]) \
        == datetime(2026, 12, 1, 12, 0)


def test_next_trigger_exact_now_moves_on():
    """恰在触发时刻醒来时应取下一个点，不得同点重复触发。"""
    now = datetime(2026, 12, 1, 9, 0)
    assert next_trigger(now, ["09:00", "12:00", "20:00"]) \
        == datetime(2026, 12, 1, 12, 0)


def test_next_trigger_keeps_tzinfo():
    """传入 tz-aware now 时返回同 tzinfo 的时刻（delta 计算不炸）。"""
    from utils import get_configured_time

    now = get_configured_time("Asia/Shanghai").replace(hour=8, minute=0,
                                                       second=0, microsecond=0)
    nxt = next_trigger(now, ["09:00"])
    assert nxt.tzinfo == now.tzinfo
    assert (nxt - now).total_seconds() == 3600


# ── shutdown ────────────────────────────────────────────────────

def _bare_busy_scheduler():
    """真实 scheduler,替换 executor 避免真实线程,并模拟一个在跑 job。"""
    s = TaskScheduler()
    s._executor = MagicMock()
    s._job_done.clear()
    return s


@pytest.mark.asyncio
async def test_shutdown_stops_crawler_before_executor():
    s = TaskScheduler()
    order = []

    class _FakeCrawler:
        def stop(self):
            assert s.stop_event.is_set(), "crawler.stop 前必须已置位停止信号"
            order.append("crawler.stop")

    s._active_crawlers = {_FakeCrawler()}
    s._executor = MagicMock()
    s._executor.shutdown.side_effect = lambda **kw: order.append("executor.shutdown")

    await s.shutdown()

    assert s.stop_event.is_set()
    assert order == ["crawler.stop", "executor.shutdown"]


@pytest.mark.asyncio
async def test_shutdown_drains_running_job(monkeypatch):
    s = _bare_busy_scheduler()
    order = []

    def finish():
        order.append("job_done")
        s._job_done.set()

    threading.Timer(0.15, finish).start()

    s._executor.shutdown.side_effect = lambda **kw: order.append("executor.shutdown")

    await s.shutdown()

    assert order == ["job_done", "executor.shutdown"]


@pytest.mark.asyncio
async def test_shutdown_drain_is_bounded(monkeypatch, capsys):
    import time

    monkeypatch.setattr("daemon._DRAIN_TIMEOUT", 0.2)
    s = _bare_busy_scheduler()  # _job_done 永不置位
    s._executor = MagicMock()

    started = time.monotonic()
    await s.shutdown()
    elapsed = time.monotonic() - started

    assert elapsed < 2, "drain 必须有上界"
    assert "Job still running" in capsys.readouterr().out