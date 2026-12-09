# coding=utf-8
"""Agent 内部定时任务 — 定点纯函数 + AgentTaskRunner。

``_parse_times``/``next_trigger`` 从 daemon.py 搬来（单一实现，
daemon 反向引用）。``AgentTaskRunner`` 把挂在 AgentDefinition 上的
单条 :class:`AgentTaskSpec` 变成定点循环：定点醒 → 代码算窗口渲染
一行指令 → agent 专属会话 chat_stream 全量消费。确定性逻辑（周末/
窗口/会话定位）全在代码，模型只做汇总成文；不持跨端锁、不触发
记忆提炼。
"""

import asyncio
import logging
from datetime import datetime, time, timedelta

from agent.data import AgentTaskSpec
from agent.factory import DEFAULT_ASSISTANT_ID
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


# 时段标签按触发点小时数取；非默认触发点回退 "HH:MM 推送"
_PERIOD_LABELS = {9: "早报", 12: "午报", 20: "晚报"}


def _period_label(now: datetime) -> str:
    return _PERIOD_LABELS.get(now.hour) or f"{now:%H:%M} 推送"


def _render_instruction(template: str, label: str, start: str,
                        end: str) -> str:
    """具名替换三个占位（不用 str.format，正文可含其他花括号）。"""
    return (template.replace("{label}", label)
            .replace("{start}", start).replace("{end}", end))


class AgentTaskRunner:
    """单条 AgentTaskSpec 的定点执行器（主会话模式）。

    与 TaskScheduler 的关系：scheduler 是 app 粘合剂（crawl/sync），
    本 runner 是 agent 功能——fire 出的报告轮跑在 default agent 主会话，
    持 ``factory.default_lock`` 与真人轮排队。错过不补跑，窗口按上一定点
    回溯天然不丢新闻；忙时跳过本次（与 scheduler 锁语义一致）；
    LLM/agent 异常 ``logger.exception`` 后吞掉，下一定点继续。
    """

    def __init__(self, spec: AgentTaskSpec, factory, db,
                 timezone: str | None = None):
        self.spec = spec
        self._factory = factory
        self._db = db
        self._timezone = timezone
        self._shutdown_event = asyncio.Event()
        self._busy = False
        self._fire_task: asyncio.Task | None = None

    async def start(self) -> None:
        """定点循环：睡到 *spec.times* 下一个点，fire 后继续。"""
        print(f"[TaskRunner/{self.spec.name}] daily at "
              f"{', '.join(self.spec.times)}")
        while not self._shutdown_event.is_set():
            if self._timezone:
                now = get_configured_time(self._timezone)
            else:
                now = datetime.now().astimezone()
            nxt = next_trigger(now, self.spec.times)
            await self._sleep_or_shutdown((nxt - now).total_seconds())
            if self._shutdown_event.is_set():
                break
            # fire 不阻塞定时循环：跑不完时下一定点由忙标志跳过
            self._fire_task = asyncio.create_task(self._fire())

    async def stop(self) -> None:
        """置位关闭事件并取消在跑的 fire（幂等）。"""
        self._shutdown_event.set()
        task, self._fire_task = self._fire_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _fire(self) -> None:
        if self._busy:
            logger.info("[%s] 上一轮仍在执行，跳过本次触发",
                        self.spec.name)
            return
        self._busy = True
        try:
            if self._timezone:
                now = get_configured_time(self._timezone)
            else:
                now = datetime.now().astimezone()
            if self.spec.weekdays_only and now.weekday() >= 5:
                return
            # notify_window 当前唯一消费者是报告任务，多任务时再抽公共层
            from news.notifier import notify_window

            start, end = notify_window(now, self.spec.times,
                                        self.spec.weekdays_only)
            instruction = _render_instruction(
                self.spec.instruction, _period_label(now),
                start.strftime("%Y-%m-%d %H:%M"),
                end.strftime("%Y-%m-%d %H:%M"))
            sid = self._factory.default_session_id
            agent = self._factory.default_agent
            if sid < 1 or agent is None:
                logger.info("[%s] 主会话未激活，跳过本次触发",
                            self.spec.name)
                return
            from .agent import REPORT_PREFIX

            parts: list[str] = []
            async with self._factory.default_lock:
                # 三端共享实例：web 每轮可能留下 strict 模式与审批回调，
                # 不重置会让报告轮等审批超时后被拒。
                agent.running_mode = "normal"
                await asyncio.to_thread(
                    self._db.save_agent_message, sid, "user",
                    f"{REPORT_PREFIX}{instruction}",
                    agent_id=DEFAULT_ASSISTANT_ID)
                async for token in agent.chat_stream(
                        instruction, session_id=str(sid),
                        model_name=self.spec.model):
                    parts.append(token)
            merged = "".join(parts)
            if "[Error]" in merged:
                # 推送失败不再静默：错误文本已轮内可见，这里留日志痕迹
                logger.warning("[%s] 推送失败: %s", self.spec.name,
                                merged[:200])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[%s] 定时任务执行失败（下一定点继续）",
                             self.spec.name)
        finally:
            self._busy = False

    async def _sleep_or_shutdown(self, seconds: float) -> None:
        """Sleep that wakes early when shutdown is requested."""
        try:
            await asyncio.wait_for(
                self._shutdown_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
