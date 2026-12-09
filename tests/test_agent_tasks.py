"""agent/tasks.py — AgentTaskRunner 主会话模式单元测试（fake factory/db）。

确定性逻辑全在代码：周末跳过、窗口计算、忙时跳过、主会话定位；
runner 渲染多行指令、锁内重置 running_mode、预存指令行后全量消费 chat_stream。
"""
import asyncio
from datetime import datetime

import pytest

import agent.tasks as tasks_mod
from agent.data import AgentTaskSpec
from agent.tasks import AgentTaskRunner, _render_instruction

# 2026-11-30 周一；11-27 周五；11-28 周六
MONDAY = datetime(2026, 11, 30)

INSTRUCTION = (
    "执行微信定时推送（{label}）：时间窗 {start} – {end}。\n"
    "调用 get_incremental_news 拉取该窗口增量原料，按你的系统提示词要求汇总成报告，\n"
    "再用 weixin_notify 推送最终报告全文。窗口内无增量则简短说明后结束，不要推送。"
)


def _spec(**over):
    kw = dict(name="weixin-notify", times=["09:00", "12:00", "20:00"],
              instruction=INSTRUCTION, model="quick")
    kw.update(over)
    return AgentTaskSpec(**kw)


class FakeAgent:
    def __init__(self, reply="报告"):
        self.reply = reply
        self.chat_calls = []
        self.running_mode = "normal"

    async def chat_stream(self, message, *, session_id, model_name):
        self.chat_calls.append((message, session_id, model_name))
        for ch in self.reply:
            yield ch


class BoomAgent(FakeAgent):
    async def chat_stream(self, message, *, session_id, model_name):
        raise RuntimeError("LLM down")
        yield  # pragma: no cover


class FakeDB:
    def __init__(self):
        self.saved = []  # (session_id, role, content, agent_id)

    def save_agent_message(self, session_id, role, content, agent_id="0"):
        self.saved.append((session_id, role, content, agent_id))
        return len(self.saved)


class FakeFactory:
    def __init__(self, agent=None, session_id=101):
        self.default_agent = agent
        self.default_session_id = session_id
        self.default_lock = asyncio.Lock()


def _freeze_now(monkeypatch, dt):
    monkeypatch.setattr(tasks_mod, "get_configured_time", lambda tz: dt)


def _runner(monkeypatch, now, agent=None, db=None, spec=None, factory=None):
    agent = agent if agent is not None else FakeAgent()
    db = db or FakeDB()
    _freeze_now(monkeypatch, now)
    factory = factory or FakeFactory(agent)
    runner = AgentTaskRunner(spec or _spec(), factory, db, "Asia/Shanghai")
    return runner, agent, db, factory


def test_render_instruction_named_placeholders():
    tpl = "推送（{label}）窗口 {start} – {end}，示例 {\"k\": 1} 不动"
    out = _render_instruction(tpl, "早报", "2026-12-09 00:00",
                              "2026-12-09 09:00")
    assert out == ("推送（早报）窗口 2026-12-09 00:00 – 2026-12-09 09:00，"
                   "示例 {\"k\": 1} 不动")


@pytest.mark.asyncio
async def test_fire_renders_instruction_with_window(monkeypatch):
    """周一 9:00 触发：窗口回溯周五 20:00，label 早报，指令含起止字符串。"""
    runner, agent, db, factory = _runner(monkeypatch, MONDAY.replace(hour=9))
    await runner._fire()
    msg, sid, model = agent.chat_calls[0]
    assert "早报" in msg
    assert "2026-11-27 20:00" in msg
    assert "2026-11-30 09:00" in msg
    assert sid == "101"
    assert model == "quick"


@pytest.mark.asyncio
async def test_fire_skips_when_main_session_not_activated(monkeypatch):
    """主会话未激活（sid=0 或 agent=None）：不落库、不调 LLM。"""
    runner, agent, db, factory = _runner(
        monkeypatch, MONDAY.replace(hour=9), factory=FakeFactory(None, 0))
    await runner._fire()
    assert db.saved == []
    assert agent.chat_calls == []


@pytest.mark.asyncio
async def test_fire_resets_running_mode_and_presaves_with_prefix(monkeypatch):
    """锁内重置 running_mode，指令以 REPORT_PREFIX 前缀落库，再跑主会话。"""
    from agent.factory import DEFAULT_ASSISTANT_ID
    from agent.agent import REPORT_PREFIX

    runner, agent, db, factory = _runner(monkeypatch, MONDAY.replace(hour=9))
    agent.running_mode = "strict"

    await runner._fire()

    assert agent.running_mode == "normal"
    assert len(db.saved) == 1
    sid, role, content, agent_id = db.saved[0]
    assert sid == 101 and role == "user"
    assert content.startswith(REPORT_PREFIX)
    assert "早报" in content
    assert agent_id == DEFAULT_ASSISTANT_ID
    assert agent.chat_calls[0][0] == content[len(REPORT_PREFIX):]
    assert agent.chat_calls[0][1] == "101"
    assert agent.chat_calls[0][2] == "quick"


@pytest.mark.asyncio
async def test_fire_holds_default_lock(monkeypatch):
    """default_lock 被占用时 fire 等待，锁释放后才执行。"""
    runner, agent, db, factory = _runner(monkeypatch, MONDAY.replace(hour=9))

    await factory.default_lock.acquire()
    task = asyncio.create_task(runner._fire())
    await asyncio.sleep(0.02)
    assert agent.chat_calls == []
    factory.default_lock.release()

    await task
    assert len(agent.chat_calls) == 1


@pytest.mark.asyncio
async def test_fire_weekend_skips(monkeypatch):
    runner, agent, db, factory = _runner(monkeypatch, datetime(2026, 11, 28, 9))
    await runner._fire()
    assert agent.chat_calls == []
    assert db.saved == []


@pytest.mark.asyncio
async def test_fire_weekend_runs_when_weekdays_only_false(monkeypatch):
    runner, agent, db, factory = _runner(
        monkeypatch, datetime(2026, 11, 28, 9),
        spec=_spec(weekdays_only=False))
    await runner._fire()
    assert len(agent.chat_calls) == 1


@pytest.mark.asyncio
async def test_fire_busy_skips(monkeypatch):
    runner, agent, db, factory = _runner(monkeypatch, MONDAY.replace(hour=9))
    runner._busy = True
    await runner._fire()
    assert agent.chat_calls == []


@pytest.mark.asyncio
async def test_fire_swallows_agent_exception(monkeypatch):
    """LLM/agent 抛错：logger.exception 后吞掉，下一定点继续，忙位复位。"""
    runner, agent, db, factory = _runner(
        monkeypatch, MONDAY.replace(hour=12), agent=BoomAgent())
    await runner._fire()  # 不抛
    assert runner._busy is False
