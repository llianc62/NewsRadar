# coding=utf-8
"""主会话运行时 — daemon 启动即存在、三端（web/微信/推送）共享的常驻会话。

主会话标记存 PG（``agent_sessions.is_main``）；本模块持有常驻主 agent
（默认助手实例）与跨端轮次锁，由 daemon 装配后注入 web/bridge/notifier。

- ``ensure_main``：兜底语义统一——任何需要主会话的时刻发现没有就建一个。
- ``rebuild_agent``：主会话行变化（归档升主/删除重建）时换新实例，
  不改 :meth:`DefaultAgent.activate` 语义（新实例摘要水位天然归零）。
- ``archive_main``：web 新建会话时旧主归档（title 按最早真人消息）→ 新会话升主。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from agent.factory import default_assistant_definition

# 推送报告指令落库的固定前缀：归档 title 生成时排除带前缀消息，
# 报告轮与真人消息靠它区分。
REPORT_PREFIX = "【定时报告】"

_ARCHIVE_TITLE_LEN = 30


@dataclass
class MainSessionRuntime:
    """主会话运行时：会话 id + 常驻主 agent + 跨端轮次锁。"""

    db: Any
    agent_factory: Any
    session_id: int = 0
    agent: Any = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


async def ensure_main(rt: MainSessionRuntime) -> int:
    """定位或创建主会话，必要时重建主 agent。返回主会话 id。

    psycopg2 阻塞调用走 ``to_thread``（对齐代码库其他 DB 调用，
    连接池紧张时不卡事件循环）。
    """
    main = await asyncio.to_thread(rt.db.get_main_session)
    if main is None:
        session_id = await asyncio.to_thread(
            rt.db.create_agent_session, "主会话")
        await asyncio.to_thread(rt.db.set_main_session, session_id)
    else:
        session_id = int(main["id"])
    changed = session_id != rt.session_id
    rt.session_id = session_id
    if rt.agent is None or changed:
        await rebuild_agent(rt)
    return session_id


async def rebuild_agent(rt: MainSessionRuntime) -> None:
    """重建主 agent：freeze 旧实例（容错）→ build 默认助手 → activate(主会话)。"""
    if rt.agent is not None:
        try:
            await rt.agent.freeze()
        except Exception:
            pass  # freeze 只是兜底保存,失败不阻断重建
    agent = rt.agent_factory.build(default_assistant_definition())
    await agent.activate(str(rt.session_id))
    rt.agent = agent


async def archive_main(rt: MainSessionRuntime, new_session_id: int) -> None:
    """旧主会话归档（title 按最早真人消息）→ 新会话升主 → 主 agent 重建绑定。"""
    old_id = rt.session_id
    if old_id:
        rt.db.update_session_title(old_id, archive_title(rt.db, old_id))
    rt.db.set_main_session(new_session_id)
    rt.session_id = new_session_id
    await rebuild_agent(rt)


def archive_title(db, session_id: int) -> str:
    """归档 title：最早一条非报告 user 消息截 30 字；全报告退化为首条
    报告截断；无消息 → ``"已归档"``。代码生成，不调 LLM。"""
    first = db.get_first_user_message(session_id,
                                      exclude_prefix=REPORT_PREFIX)
    if not first:
        first = db.get_first_user_message(session_id)
    if not first:
        return "已归档"
    return first[:_ARCHIVE_TITLE_LEN]
