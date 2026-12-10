"""agent/tasks.py — AgentTaskRunner 主会话模式单元测试（fake factory）。

确定性逻辑全在代码：周末跳过、窗口计算、忙时跳过、主会话定位；
runner 渲染多行指令、锁内重置 running_mode、chat_stream 传 persist=False 零落库。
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

    async def chat_stream(self, message, *, session_id, model_name, persist=True):
        self.chat_calls.append((message, session_id, model_name, persist))
        for ch in self.reply:
            yield ch


class BoomAgent(FakeAgent):
    async def chat_stream(self, message, *, session_id, model_name, persist=True):
        raise RuntimeError("LLM down")
        yield  # pragma: no cover


class FakeFactory:
    def __init__(self, agent=None, session_id=101):
        self.default_agent = agent
        self.default_session_id = session_id
        self.default_lock = asyncio.Lock()


def _freeze_now(monkeypatch, dt):
    monkeypatch.setattr(tasks_mod, "get_configured_time", lambda tz: dt)


def _runner(monkeypatch, now, agent=None, spec=None, factory=None):
    agent = agent if agent is not None else FakeAgent()
    _freeze_now(monkeypatch, now)
    factory = factory or FakeFactory(agent)
    runner = AgentTaskRunner(spec or _spec(), factory, "Asia/Shanghai")
    return runner, agent, factory


def test_render_instruction_named_placeholders():
    tpl = "推送（{label}）窗口 {start} – {end}，示例 {\"k\": 1} 不动"
    out = _render_instruction(tpl, "早报", "2026-12-09 00:00",
                              "2026-12-09 09:00")
    assert out == ("推送（早报）窗口 2026-12-09 00:00 – 2026-12-09 09:00，"
                   "示例 {\"k\": 1} 不动")


@pytest.mark.asyncio
async def test_fire_renders_instruction_with_window(monkeypatch):
    """周一 9:00 触发：窗口回溯周五 20:00，label 早报，指令含起止字符串。"""
    runner, agent, factory = _runner(monkeypatch, MONDAY.replace(hour=9))
    await runner._fire()
    msg, sid, model, persist = agent.chat_calls[0]
    assert "早报" in msg
    assert "2026-11-27 20:00" in msg
    assert "2026-11-30 09:00" in msg
    assert sid == "101"
    assert model == "quick"
    assert persist is False


@pytest.mark.asyncio
async def test_fire_skips_when_main_session_not_activated(monkeypatch):
    """主会话未激活（sid=0 或 agent=None）：不调 LLM（runner 不持 DB，结构上零落库）。"""
    runner, agent, factory = _runner(
        monkeypatch, MONDAY.replace(hour=9), factory=FakeFactory(None, 0))
    await runner._fire()
    assert agent.chat_calls == []


@pytest.mark.asyncio
async def test_fire_resets_running_mode_and_persists_nothing(monkeypatch):
    """锁内重置 running_mode，指令原样进模型（无前缀），persist=False，零落库。"""
    runner, agent, factory = _runner(monkeypatch, MONDAY.replace(hour=9))
    assert not hasattr(runner, "_db")          # 不持 DB：零落库由结构保证
    agent.running_mode = "strict"

    await runner._fire()

    assert agent.running_mode == "normal"
    msg, sid, model, persist = agent.chat_calls[0]
    assert "早报" in msg and "2026-11-30 09:00" in msg
    assert not msg.startswith("【")            # 原指令，无任何前缀
    assert persist is False
    assert sid == "101" and model == "quick"


@pytest.mark.asyncio
async def test_fire_holds_default_lock(monkeypatch):
    """default_lock 被占用时 fire 等待，锁释放后才执行。"""
    runner, agent, factory = _runner(monkeypatch, MONDAY.replace(hour=9))

    await factory.default_lock.acquire()
    task = asyncio.create_task(runner._fire())
    await asyncio.sleep(0.02)
    assert agent.chat_calls == []
    factory.default_lock.release()

    await task
    assert len(agent.chat_calls) == 1


@pytest.mark.asyncio
async def test_fire_weekend_skips(monkeypatch):
    runner, agent, factory = _runner(monkeypatch, datetime(2026, 11, 28, 9))
    await runner._fire()
    assert agent.chat_calls == []


@pytest.mark.asyncio
async def test_fire_weekend_runs_when_weekdays_only_false(monkeypatch):
    runner, agent, factory = _runner(
        monkeypatch, datetime(2026, 11, 28, 9),
        spec=_spec(weekdays_only=False))
    await runner._fire()
    assert len(agent.chat_calls) == 1


@pytest.mark.asyncio
async def test_fire_busy_skips(monkeypatch):
    runner, agent, factory = _runner(monkeypatch, MONDAY.replace(hour=9))
    runner._busy = True
    await runner._fire()
    assert agent.chat_calls == []


@pytest.mark.asyncio
async def test_fire_swallows_agent_exception(monkeypatch):
    """LLM 异常轮：logger.exception 后吞掉、忙位复位；runner 不持 DB，失败轮零落库。"""
    runner, agent, factory = _runner(
        monkeypatch, MONDAY.replace(hour=12), agent=BoomAgent())
    assert not hasattr(runner, "_db")
    await runner._fire()  # 不抛
    assert runner._busy is False
