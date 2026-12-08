"""agent/tasks.py — AgentTaskRunner 单元测试（fake agent/db）。

确定性逻辑全在代码：周末跳过、窗口计算、忙时跳过、会话复用；
runner 只渲染一行指令并全量消费 chat_stream。
"""
from datetime import datetime

import pytest

import agent.tasks as tasks_mod
from agent.data import AgentTaskSpec
from agent.tasks import AgentTaskRunner

# 2026-11-30 周一；11-27 周五；11-28 周六
MONDAY = datetime(2026, 11, 30)

INSTRUCTION = (
    "执行微信定时推送（{label}）：时间窗 {start} – {end}。\n"
    "调用 get_incremental_news 拉取该窗口增量原料，按你的系统提示词要求汇总成报告，\n"
    "再用 push_weixin_text 推送最终报告全文。窗口内无增量则简短说明后结束，不要推送。"
)


def _spec(**over):
    kw = dict(name="weixin-notify", times=["09:00", "12:00", "20:00"],
              instruction=INSTRUCTION, session_title="定时报告",
              model="quick")
    kw.update(over)
    return AgentTaskSpec(**kw)


class FakeAgent:
    def __init__(self, reply="报告"):
        self.reply = reply
        self.chat_calls = []

    async def chat_stream(self, message, *, session_id, model_name):
        self.chat_calls.append((message, session_id, model_name))
        for ch in self.reply:
            yield ch


class BoomAgent:
    async def chat_stream(self, message, *, session_id, model_name):
        raise RuntimeError("LLM down")
        yield  # pragma: no cover


class FakeDB:
    def __init__(self):
        self.created = []
        self._ids = {}

    def get_session_by_title(self, title):
        sid = self._ids.get(title)
        return {"id": sid} if sid else None

    def create_agent_session(self, title="新会话"):
        self.created.append(title)
        new_id = 100 + len(self.created)
        self._ids[title] = new_id
        return new_id


def _freeze_now(monkeypatch, dt):
    monkeypatch.setattr(tasks_mod, "get_configured_time", lambda tz: dt)


def _runner(monkeypatch, now, agent=None, db=None, spec=None):
    agent = agent or FakeAgent()
    db = db or FakeDB()
    _freeze_now(monkeypatch, now)
    runner = AgentTaskRunner(spec or _spec(), lambda: agent, db,
                             "Asia/Shanghai")
    return runner, agent, db


@pytest.mark.asyncio
async def test_fire_renders_instruction_with_window(monkeypatch):
    """周一 9:00 触发：窗口回溯周五 20:00，label 早报，指令含起止字符串。"""
    runner, agent, db = _runner(monkeypatch, MONDAY.replace(hour=9))
    await runner._fire()
    msg, sid, model = agent.chat_calls[0]
    assert "早报" in msg
    assert "2026-11-27 20:00" in msg
    assert "2026-11-30 09:00" in msg
    assert sid == "101"
    assert model == "quick"


@pytest.mark.asyncio
async def test_fire_weekend_skips(monkeypatch):
    runner, agent, db = _runner(monkeypatch, datetime(2026, 11, 28, 9))
    await runner._fire()
    assert agent.chat_calls == []
    assert db.created == []


@pytest.mark.asyncio
async def test_fire_weekend_runs_when_weekdays_only_false(monkeypatch):
    runner, agent, db = _runner(
        monkeypatch, datetime(2026, 11, 28, 9),
        spec=_spec(weekdays_only=False))
    await runner._fire()
    assert len(agent.chat_calls) == 1


@pytest.mark.asyncio
async def test_fire_busy_skips():
    runner = AgentTaskRunner(_spec(), lambda: FakeAgent(), FakeDB(), None)
    runner._busy = True
    await runner._fire()
    assert runner._agent_getter().chat_calls == []


@pytest.mark.asyncio
async def test_fire_session_reused_across_fires(monkeypatch):
    runner, agent, db = _runner(monkeypatch, MONDAY.replace(hour=12))
    await runner._fire()
    await runner._fire()
    assert db.created == ["定时报告"]
    assert {c[1] for c in agent.chat_calls} == {"101"}


@pytest.mark.asyncio
async def test_fire_swallows_agent_exception(monkeypatch):
    """LLM/agent 抛错：logger.exception 后吞掉，下一定点继续，忙位复位。"""
    runner, agent, db = _runner(monkeypatch, MONDAY.replace(hour=12),
                                agent=BoomAgent())
    await runner._fire()  # 不抛
    assert runner._busy is False
