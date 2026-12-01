# coding=utf-8
"""TaskScheduler — 周期后台任务的统一调度器。

Channel 模式（Go-style signal + data carrier）::

    Timer ──put(None)──▶ asyncio.Queue ◀──get── Worker ──job──▶

每个任务类型一条 channel（asyncio.Queue）：timer 每 N 分钟 put ``None``
（定时触发，无通知）；手动触发 put callback（完成后通知）。worker 取到
任务后在 lock 保护下执行，lock 持有期间 timer 跳过 put，防重入。

阻塞 job 经 ``run_blocking()`` 在私有 ThreadPoolExecutor 里跑，
``shutdown(wait=False)`` 不阻塞关闭；worker 线程在各安全边界检查
``stop_event`` 协作退出。
"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from typing import Any, Callable

_DRAIN_TIMEOUT = 5  # 关闭时等运行中 job 落完 persist 的上界（秒）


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


class TaskScheduler:
    """注册 → 定时/手动触发 → 执行的周期任务调度器。

    用法::

        scheduler = TaskScheduler()
        scheduler.register("crawl", job=crawl_job, interval_min=60)
        await scheduler.trigger("crawl", on_complete)   # 手动触发（web 用）
        await scheduler.start()
        ...
        await scheduler.shutdown()
    """

    def __init__(self, timezone: str | None = None):
        # 关闭信号（threading.Event 供线程侧检查；asyncio Event 唤醒
        # timer/worker 的 sleep）。signal_stop() 一并置位。
        self.stop_event = threading.Event()
        self._shutdown_event = asyncio.Event()

        # times 模式的定点时刻时区（None = 本机时区）
        self._timezone = timezone

        # Background executor — we control its lifecycle
        self._executor = ThreadPoolExecutor(max_workers=4)
        self._bg_tasks: list[asyncio.Task] = []

        # ── 关闭协作 ──────────────────────────────────────────────
        # worker 线程检查 stop_event 在安全边界退出；_job_done 表示
        # 没有 job 体在跑（persist 已落完），初始空闲。
        self._job_done = threading.Event()
        self._job_done.set()
        self._jobs_running = 0
        self._jobs_lock = threading.Lock()
        self._active_crawlers: set = set()

        # name -> {"queue", "lock", "job", "interval_min"}
        self._jobs: dict[str, dict] = {}

    # ── 注册与查询 ───────────────────────────────────────────────

    def register(self, name: str, job: Callable,
                 interval_min: int | None = None,
                 times: list[str] | None = None) -> None:
        """注册周期任务。*job* 为返回 dict 的 async callable，也可 trigger() 手动执行。

        ``interval_min``（每 N 分钟）与 ``times``（每日定点 HH:MM 列表）
        二选一，都传或都不传报 ValueError。times 模式只管时刻——工作日
        判断等业务语义由 job 自行处理。
        """
        if (interval_min is None) == (times is None):
            raise ValueError(
                f"register({name!r}): interval_min 与 times 必须二选一")
        if times is not None and not times:
            raise ValueError(
                f"register({name!r}): times 不能为空（不注册任务请直接不调）")
        self._jobs[name] = {
            "queue": asyncio.Queue(),
            "lock": asyncio.Lock(),
            "job": job,
            "interval_min": interval_min,
            "times": times,
        }

    def has(self, name: str) -> bool:
        return name in self._jobs

    @property
    def shutdown_event(self) -> asyncio.Event:
        """asyncio 关闭事件，供 main 的 shutdown watcher await。"""
        return self._shutdown_event

    def is_running(self, name: str) -> bool:
        entry = self._jobs.get(name)
        return bool(entry and entry["lock"].locked())

    async def trigger(self, name: str, callback=None) -> None:
        """手动触发任务。*callback* 为 ``(success: bool, summary: str) -> None``。"""
        await self._jobs[name]["queue"].put(callback)

    # ── 启停 ─────────────────────────────────────────────────────

    async def start(self) -> None:
        """为所有已注册任务启动 worker + timer。"""
        for name, entry in self._jobs.items():
            self._bg_tasks.append(asyncio.create_task(
                self._worker(name, entry), name=f"worker_{name}"))
            self._bg_tasks.append(asyncio.create_task(
                self._timer(name, entry), name=f"timer_{name}"))

    def signal_stop(self) -> None:
        """置位停止信号（幂等），timer/worker 的 sleep 立即醒来。"""
        self.stop_event.set()
        self._shutdown_event.set()

    async def shutdown(self) -> None:
        """关闭收尾：停运行中 crawler → 等 job 落完 → 关线程池。

        调用方负责在此之前 cancel 本调度器之外的 asyncio 任务。
        """
        self.signal_stop()

        # 停掉运行中 crawler 的线程池/浏览器（DB 归调用方管）
        for crawler in list(self._active_crawlers):
            try:
                crawler.stop()
            except Exception as e:
                print(f"[Scheduler] Crawler stop error (non-fatal): {e}")

        # 等本轮 job 收尾(persist 落完)，超时告警继续。
        # 轮询而非 to_thread(Event.wait)：后者超时后线程仍阻塞，
        # asyncio.run 收尾时会 join 它，进程反而不退出。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DRAIN_TIMEOUT
        while not self._job_done.is_set() and loop.time() < deadline:
            await asyncio.sleep(0.05)
        if not self._job_done.is_set():
            print(f"[Scheduler] Job still running after {_DRAIN_TIMEOUT}s "
                  f"— closing thread pool anyway (persist may race).")

        self._executor.shutdown(wait=False, cancel_futures=True)
        print("[Scheduler] Thread pool stopped.")

    # ── 阻塞 job 执行（登记活动 crawler + 收尾信号） ─────────────

    def _job_begin(self) -> None:
        with self._jobs_lock:
            self._jobs_running += 1
            self._job_done.clear()

    def _job_end(self) -> None:
        with self._jobs_lock:
            self._jobs_running -= 1
            if self._jobs_running == 0:
                self._job_done.set()

    def _job_thread(self, crawler, work) -> Any:
        """worker 线程体：跑完整 job（含 persist）后置位收尾信号。

        收尾必须在**线程侧**：asyncio 任务被 cancel 时协程立即退出，
        但本线程仍在跑，协程侧 finally 会让 ``job_done`` 提前置位。
        """
        self._active_crawlers.add(crawler)
        self._job_begin()
        try:
            return work()
        finally:
            self._active_crawlers.discard(crawler)
            self._job_end()

    async def run_blocking(self, crawler, work) -> Any:
        """在管线程池里跑一个完整 job 体（登记活动 crawler + 收尾信号）。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, self._job_thread, crawler, work
        )

    # ── Timer ────────────────────────────────────────────────────

    async def _timer(self, name: str, entry: dict) -> None:
        """按注册模式定时 put None 唤醒 Worker。

        interval 模式：每 N 分钟。times 模式：睡到列表中下一个定点
        时刻（时区 ``_SCHEDULER_TIMEZONE``，不跳周末——业务判断在 job）。
        lock 持有中（上一轮还没跑完）则跳过本次 put。
        """
        if entry.get("times") is not None:
            print(f"[Timer/{name}] daily at {', '.join(entry['times'])}")
            from utils import get_configured_time

            while not self._shutdown_event.is_set():
                if self._timezone:
                    now = get_configured_time(self._timezone)
                else:
                    now = datetime.now().astimezone()
                nxt = next_trigger(now, entry["times"])
                await self._sleep_or_shutdown((nxt - now).total_seconds())
                if not self._shutdown_event.is_set() \
                        and not entry["lock"].locked():
                    await entry["queue"].put(None)
            return

        print(f"[Timer/{name}] every {entry['interval_min']} min")
        while not self._shutdown_event.is_set():
            await self._sleep_or_shutdown(entry["interval_min"] * 60)
            if not self._shutdown_event.is_set() and not entry["lock"].locked():
                await entry["queue"].put(None)   # None = timer-triggered, no notification

    # ── Worker ───────────────────────────────────────────────────

    async def _worker(self, name: str, entry: dict) -> None:
        """Wait for an item from *queue*, then execute *job* under *lock*.

        queue item ``None`` → timer-triggered, skip notification.
        queue item ``Callable`` → manual trigger, call it on completion.

        The lock is held for the entire job duration, preventing duplicate
        triggers from queueing while the job is still running.
        """
        print(f"[Worker/{name}] ready")
        while not self._shutdown_event.is_set():
            callback = await self._wait_queue(entry["queue"])
            if callback is None and self._shutdown_event.is_set():
                break
            async with entry["lock"]:
                await self._try_run_job(name, entry["job"], callback)

    async def _wait_queue(self, queue: asyncio.Queue) -> Any:
        """Block until queue has data or shutdown is requested.

        Returns the queue item (None or callable), or None on shutdown.
        """
        get_task = asyncio.create_task(queue.get(), name="q_get")
        shut_task = asyncio.create_task(
            self._shutdown_event.wait(), name="q_shut")
        done, pending = await asyncio.wait(
            [get_task, shut_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
        if get_task in done:
            return get_task.result()  # consume item even if shutdown also fired
        return None  # shutdown fired, no queue item to consume

    async def _try_run_job(self, name: str, job, callback=None) -> None:
        """Execute *job*. If *callback* is not None, call it with the result.

        Args:
            name: Human-readable job name for logging.
            job: Async callable returning a dict.
            callback: ``(bool, str) -> None`` or ``None``.
                      ``None`` means timer-triggered — skip notification.
        """
        try:
            print(f"\n[{name}] Starting...")
            result = await job()
            print(f"[{name}] Complete.")
            if callback is not None:
                try:
                    if isinstance(result, dict) and "success" in result:
                        callback(result["success"], result.get("summary", f"{name} 完成"))
                    elif result:
                        callback(True, str(result)[:500])
                    else:
                        callback(True, f"{name} 完成")
                except Exception as cb_err:
                    print(f"[{name}] Callback failed (non-fatal): {cb_err}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[{name}] Failed (non-fatal): {e}")
            if callback is not None:
                callback(False, str(e)[:500])

    # ── Utilities ────────────────────────────────────────────────

    async def _sleep_or_shutdown(self, seconds: float) -> None:
        """Sleep that wakes early when shutdown is requested."""
        try:
            await asyncio.wait_for(
                self._shutdown_event.wait(), timeout=seconds
            )
        except asyncio.TimeoutError:
            pass
