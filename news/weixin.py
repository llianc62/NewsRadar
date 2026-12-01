# coding=utf-8
"""news 模块的微信对接统一入口 — 以后所有微信侧功能都在这里实现。

当前承载定时新闻推送流水线：代码管窗口/过滤/排序/截断（黑名单与
max_items 已下推 SQL），LLM 经 :class:`agent.model_hub.ModelHub` 协议
分派构建、只做汇总，失败/超时回退纯标题列表，保证按时推送。
失败不重试、停机不补推、零增量静默跳过。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta
from typing import Any, Awaitable, Callable, List

from agent.model_hub import ModelHub
from utils import get_configured_time

_LLM_TIMEOUT_SECONDS = 60  # 对齐 distill 超时

# 报告头时段标签按窗口起点的小时数取；非默认触发点回退通用名
_PERIOD_LABELS = {9: "早报", 12: "午报", 20: "晚报"}

_SUMMARIZE_PROMPT = """你是新闻编辑。把下面 {count} 条新闻（按热度降序）汇总成一份在单条微信消息里阅读的纯文本简报。

要求：
- 直接输出正文，不要 markdown 格式，不要自拟标题行（报告头由系统生成）
- 按重要性组织，同主题条目合并，突出关键数字与可验证事实
- 总长度不超过 {max_chars} 字
- 不编造原料之外的信息

新闻列表：
{items}"""


def _parse_times(times: List[str]) -> List[time]:
    return sorted({time.fromisoformat(t) for t in times})


def notify_window(now: datetime, times: List[str],
                  weekdays_only: bool = True) -> tuple[datetime, datetime]:
    """增量窗口 = [起点, now)。

    起点 = 日历上早于 *now* 的最近触发点（不关心该点是否真的推送过）。
    当日无更早点时逐日回溯末点；*weekdays_only* 时跳过周六/日——
    周一 9:00 的窗口是 [周五 20:00, 周一 9:00)，周末新闻不丢。
    手动触发或 timer 晚醒只是窗口自然延到 now，语义一致。
    """
    points = _parse_times(times)
    today = now.replace(tzinfo=None)
    for point in reversed(points):
        candidate = datetime.combine(today.date(), point)
        if candidate < today:
            return candidate.replace(tzinfo=now.tzinfo), now
    day = today.date() - timedelta(days=1)
    if weekdays_only:
        while day.weekday() >= 5:
            day -= timedelta(days=1)
    start = datetime.combine(day, points[-1])
    return start.replace(tzinfo=now.tzinfo), now


def _report_header(start: datetime, end: datetime, count: int) -> str:
    # 时段标签按窗口终点（触发点）取：终点 09:00 的窗口覆盖昨夜 → 早报
    label = _PERIOD_LABELS.get(end.hour, "新闻速递")
    return (f"{label} · {start:%m-%d %H:%M} – {end:%m-%d %H:%M} · {count} 条")


def _render_item(index: int, item: dict) -> str:
    parts = [f"{index}. {item.get('title') or ''}"
             f"（{item.get('source_name') or ''} · T{item.get('tier') or '?'}"
             f" · 热度{item.get('heat_score') if item.get('heat_score') is not None else '-'}）"]
    if item.get("distill_summary"):
        parts.append(f"摘要：{item['distill_summary']}")
    if item.get("key_facts"):
        parts.append("关键事实：" + "；".join(str(f) for f in item["key_facts"]))
    return "\n".join(parts)


def _fallback_list(items: List[dict], header: str) -> str:
    """LLM 失败时的纯标题列表（标题 · 来源 · 热度）。"""
    lines = [header]
    lines.extend(_render_item(i + 1, it) for i, it in enumerate(items))
    return "\n".join(lines)


def _content_text(content: Any) -> str:
    """LLM content 兼容 str 与 block 列表（同 analyzer 的形态约定）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b.get("text", "") if isinstance(b, dict) else str(b)
            for b in content
        )
    return str(content)


class WeixinNewsNotifier:
    """微信定时推送 job 体（scheduler 契约：零参 async，返回 success/summary）。

    Args:
        config: 完整 daemon config（读 weixin.notifier / app.timezone /
            notification.black_list / agent.models / weixin.max_message_chars）。
        db: PostgreSQL 实例（daemon 已持有）。
        send: ``async (text: str) -> None``，由 main 用 WeixinBridge 提供，
            分片在 bridge 侧处理；模块不依赖 iLink 细节。
    """

    def __init__(self, config: dict, db, send: Callable[[str], Awaitable[None]]):
        self._config = config
        self._db = db
        self._send = send
        # 测试注入点：按 models 配置构建 ModelHub
        self._hub_factory = ModelHub

    async def run(self) -> dict:
        notifier = self._config["weixin"]["notifier"]
        now = get_configured_time(self._config["app"]["timezone"])

        if notifier["weekdays_only"] and now.weekday() >= 5:
            return {"success": True, "summary": "周末跳过推送"}

        start, end = notify_window(now, notifier["times"],
                                   notifier["weekdays_only"])
        # 黑名单与 max_items 截断都下推 SQL：LIMIT 之后过滤会缺额不回填
        items = await asyncio.to_thread(
            self._db.get_news_in_window,
            start.strftime("%Y-%m-%d %H:%M:%S"),
            end.strftime("%Y-%m-%d %H:%M:%S"),
            notifier["max_items"],
            source_id_blacklist=self._config["notification"].get(
                "black_list", []),
        )
        if not items:
            return {"success": True, "summary": "窗口内无新增新闻"}

        header = _report_header(start, end, len(items))
        max_chars = int(self._config["weixin"].get("max_message_chars", 3000)
                        * 0.9)  # 预留分片余量
        try:
            body = await self._summarize(items, notifier["model"], max_chars)
            text = f"{header}\n{body}"
        except Exception as exc:  # noqa: BLE001 - LLM 失败必须按时推送
            print(f"[WeixinNotify] LLM 汇总失败，回退纯列表: {exc}")
            text = _fallback_list(items, header)
        if len(text) > max_chars:
            text = text[:max_chars]

        try:
            await self._send(text)
        except Exception as exc:  # noqa: BLE001 - 发送失败不重试不冒泡
            print(f"[WeixinNotify] 发送失败（不重试）: {exc}")
            return {"success": False, "summary": f"发送失败: {exc}"[:200]}
        return {"success": True,
                "summary": f"已推送 {len(items)} 条（{header}）"}

    async def _summarize(self, items: List[dict], model: str,
                         max_chars: int) -> str:
        client = self._hub_factory(
            self._config["agent"]["models"]).get(model)
        prompt = _SUMMARIZE_PROMPT.format(
            count=len(items), max_chars=max_chars,
            items="\n".join(_render_item(i + 1, it)
                            for i, it in enumerate(items)))
        msg = await asyncio.wait_for(
            client.chat([{"role": "user", "content": prompt}]),
            _LLM_TIMEOUT_SECONDS)
        return _content_text(msg.content).strip()
