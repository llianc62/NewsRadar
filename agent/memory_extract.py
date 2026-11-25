"""增量记忆提炼定时任务。

每轮扫描各角色 agent 的新消息（新于该 memory_id 的 agent_memories 水位），
按会话分组调 LLM 提炼值得长期记住的 fact，单事务批量追加到 ``agent_memories``。
daemon 接线见 Task 7。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from .executor import _chunk_text
from .memory import PgMemoryStorage
from .model_hub import ModelHub

logger = logging.getLogger("agent.memory_extract")

_EXTRACT_SYSTEM_PROMPT = (
    "你是记忆提炼助手。从这段对话中提取值得长期记住的用户事实与偏好,"
    "每条一行,不加序号或前缀;若没有值得记住的内容,返回空字符串。"
)


def _make_llm_chat(hub: ModelHub):
    """构造提炼用 chat 闭包（模型 ``default``，惰性构建）。"""

    async def chat(messages: list[dict]) -> str:
        ai = await hub.get("default").chat(messages=messages)
        return _chunk_text(ai)

    return chat


def _render_conversation(rows: list[dict]) -> str:
    return "\n".join(
        f"用户: {r.get('content') or ''}"
        if r.get("role") == "user"
        else f"助手: {r.get('content') or ''}"
        for r in rows
    )


def _parse_ts(value):
    """``get_messages_since`` 的 created_at 可能是 datetime 或 isoformat 字符串。"""
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


async def extract_new_memories(
    db, models_config: dict, llm_chat=None, stop_event=None,
) -> int:
    """扫描各角色的新消息,提炼为 ``agent_memories`` fact。返回写入行数。

    Args:
        db: 持有 ``get_distinct_agent_ids`` / ``get_memory_watermark`` /
            ``get_messages_since`` 的 PostgreSQL 实例。
        models_config: ``config["agent"]["models"]``,``llm_chat`` 为 None 时用于构建 ModelHub。
        llm_chat: ``async (messages: list[dict]) -> str`` 测试注入口;
            None 时内部用 ModelHub default。
        stop_event: daemon 关闭信号(``threading.Event``);置位后不再开始
            下一个 agent。已完成的 agent 按水位落库,下次续跑。
    """
    agent_ids = await asyncio.to_thread(db.get_distinct_agent_ids)
    if not agent_ids:
        return 0

    if llm_chat is None:
        llm_chat = _make_llm_chat(ModelHub(models_config))

    total = 0
    for agent_id in agent_ids:
        if stop_event is not None and stop_event.is_set():
            logger.info("memory extract stopped by shutdown signal")
            break
        try:
            # shortcut: 空提炼不推进水位，无新 fact 的会话每轮重发 LLM，
            # 升级=引入独立 extract 水位/时间戳表
            watermark = await asyncio.to_thread(db.get_memory_watermark, agent_id)
            since = watermark or datetime.min
            rows = await asyncio.to_thread(db.get_messages_since, agent_id, since)
            if not rows:
                continue
            # 水位以「批次内最新源消息时间」为准,而非 fact 的 INSERT 时间:
            # 提炼期间到达的新消息时间 > 该水位,下一轮仍会被扫到。
            batch_max = max(_parse_ts(r["created_at"]) for r in rows)

            grouped: dict[str, list[dict]] = {}
            for row in rows:
                grouped.setdefault(str(row["session_id"]), []).append(row)

            # Buffer the whole agent's facts, flush only after every session's
            # LLM call succeeded: a mid-run failure then writes nothing for this
            # agent, so the watermark stays put and it is retried next round.
            pending: list[tuple[str, str]] = []
            for session_id, session_rows in grouped.items():
                messages = [
                    {"role": "system", "content": _EXTRACT_SYSTEM_PROMPT},
                    {"role": "user", "content": _render_conversation(session_rows)},
                ]
                out = (await llm_chat(messages) or "").strip()
                for line in out.splitlines():
                    fact = line.strip()
                    if fact:
                        pending.append((session_id, fact))

            # 单条 execute_values = 单事务:整批 fact 全写或全不写,
            # 中途失败不会推进水位丢掉未写 fact 的源消息。
            records = [
                {"session_id": sid, "content": fact,
                 "memory_type": "fact", "created_at": batch_max}
                for sid, fact in pending
            ]
            await PgMemoryStorage(db, agent_id).batch_save(records)
            total += len(records)
        except Exception as e:
            logger.warning("memory extract failed for %s: %s", agent_id, e)
            continue

    return total
