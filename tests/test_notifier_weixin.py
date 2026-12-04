"""news/notifier.py 微信推送报告轮单元测试 — fake rt/agent/send/db。

报告轮 = 代码圈窗口/黑名单/特别关注词 + 主 agent 三段式成文；
executor 吞异常（[Executor 错误] 前缀）→ 降级纯标题列表直发。
"""
import asyncio
from datetime import datetime

import pytest

import news.notifier as notifier_mod
from agent.agent import REPORT_PREFIX
from news.notifier import WeixinNewsNotifier, notify_window

# 2026-11-30 周一；11-27 周五；11-28 周六；11-29 周日
MONDAY = datetime(2026, 11, 30)
TIMES = ["09:00", "12:00", "20:00"]


# ── notify_window（纯函数，自 news/weixin.py 迁移） ───────────────

def test_notify_window_noon():
    now = MONDAY.replace(hour=12, minute=0)
    start, end = notify_window(now, TIMES)
    assert (start, end) == (MONDAY.replace(hour=9), now)


def test_notify_window_monday_morning():
    now = MONDAY.replace(hour=9)
    start, end = notify_window(now, TIMES)
    assert start == datetime(2026, 11, 27, 20, 0)  # 跨周末回溯周五
    assert end == now


def test_notify_window_just_after_trigger_point():
    now = MONDAY.replace(hour=9, second=0, microsecond=172)
    start, end = notify_window(now, TIMES)
    assert start == datetime(2026, 11, 27, 20, 0)  # 跨周末回退周五，而非 09:00
    assert end == now


def test_notify_window_mid_morning():
    now = MONDAY.replace(hour=10, minute=30)
    start, _ = notify_window(now, TIMES)
    assert start == MONDAY.replace(hour=9)


def test_notify_window_before_first_point():
    start, _ = notify_window(MONDAY.replace(hour=8), TIMES)
    assert start == datetime(2026, 11, 27, 20, 0)


def test_notify_window_sorts_times():
    now = MONDAY.replace(hour=10, minute=30)
    assert notify_window(now, ["20:00", "09:00", "12:00"]) \
        == notify_window(now, TIMES)


def test_notify_window_weekdays_only_false_keeps_weekend():
    start, _ = notify_window(MONDAY.replace(hour=9), TIMES,
                            weekdays_only=False)
    assert start == datetime(2026, 11, 29, 20, 0)


# ── 报告轮（fake 依赖） ──────────────────────────────────────────

class FakeDB:
    def __init__(self, items):
        self.items = items
        self.calls = []
        self.saved = []

    def get_news_in_window(self, start, end, limit=30,
                           source_id_blacklist=None, include_distilled=True):
        self.calls.append((start, end, limit, list(source_id_blacklist or []),
                           include_distilled))
        return [it for it in self.items
                if it.get("source_id") not in (source_id_blacklist or [])]

    def save_agent_message(self, sid, role, content, agent_id="0",
                           model_version=""):
        self.saved.append((sid, role, content, agent_id))

    def get_main_session(self):
        return {"id": 7, "title": "主会话"}

    def create_agent_session(self, title="新会话"):
        return 99

    def set_main_session(self, sid):
        pass

    def get_first_user_message(self, sid, exclude_prefix=""):
        return None


class FakeSend:
    def __init__(self):
        self.sent = []
        self.error = None

    async def __call__(self, text):
        if self.error:
            raise self.error
        self.sent.append(text)


class FakeMainAgent:
    """主 agent 替身：chat_stream 可控（正常 / executor 错误 / 抛错）。"""

    def __init__(self, reply="报告正文", error_prefix=False):
        self.reply = reply
        self.error_prefix = error_prefix
        self.chat_calls = []
        self.activated = []
        self.running_mode = ""

    async def activate(self, session_id):
        self.activated.append(session_id)

    async def freeze(self):
        pass

    async def chat_stream(self, message, *, session_id, model_name):
        self.chat_calls.append((message, session_id, model_name))
        if self.error_prefix:
            yield "[Executor 错误] LLM 调用失败"
            return
        for token in self.reply:
            yield token


class FakeFactory:
    def __init__(self, agent):
        self.default_agent = agent
        self.default_session_id = 7
        self.default_lock = __import__("asyncio").Lock()
        self.memory_extractor = None

    def build(self, defn):
        return FakeMainAgent()


def _config(times=None, weekdays_only=True, black_list=(), max_items=30,
            freq_path=""):
    return {
        "app": {"timezone": "Asia/Shanghai"},
        "notification": {"black_list": list(black_list),
                         "frequency_words": freq_path},
        "weixin": {
            "max_message_chars": 3000,
            "notifier": {
                "enabled": True,
                "times": times if times is not None else list(TIMES),
                "weekdays_only": weekdays_only,
                "model": "distill",
                "max_items": max_items,
            },
        },
        "agent": {"models": {
            "distill": {"protocol": "openai", "model": "m", "api_key": "k"},
        }},
    }


def _item(i=1, source_id="cls", source_name="财联社", heat=80, **over):
    item = {
        "title": f"标题{i}", "source_id": source_id, "source_name": source_name,
        "tier": 1, "heat_score": heat, "distill_summary": None,
        "event_type": None, "key_facts": None,
    }
    item.update(over)
    return item


def _freeze_now(monkeypatch, dt):
    monkeypatch.setattr(notifier_mod, "get_configured_time", lambda tz: dt)


def _notifier(db, send, config=None, agent=None):
    factory = FakeFactory(agent or FakeMainAgent(reply="报告正文"))
    return WeixinNewsNotifier(config or _config(), db, send, factory), factory


@pytest.mark.asyncio
async def test_run_weekend_skips(monkeypatch):
    _freeze_now(monkeypatch, datetime(2026, 11, 28, 9, 0))  # 周六
    db, send = FakeDB([]), FakeSend()
    result = await _notifier(db, send)[0].run()
    assert result["success"] is True
    assert db.calls == []
    assert send.sent == []


@pytest.mark.asyncio
async def test_run_zero_items_silent(monkeypatch):
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([]), FakeSend()
    result = await _notifier(db, send)[0].run()
    assert result["success"] is True
    assert db.calls == [("2026-11-30 09:00:00", "2026-11-30 12:00:00",
                         30, [], True)]
    assert send.sent == []
    assert db.saved == [], "零条目不落会话"


@pytest.mark.asyncio
async def test_blacklist_pushed_down(monkeypatch):
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    items = [_item(1, source_id="people", source_name="人民日报"),
             _item(2, source_id="cls", source_name="财联社")]
    db, send = FakeDB(items), FakeSend()
    agent = FakeMainAgent(reply="正文")
    result = await _notifier(db, send, _config(black_list=["people"]),
                             agent=agent)[0].run()
    assert db.calls[0][3] == ["people"]
    prompt = agent.chat_calls[0][0]
    assert "人民日报" not in prompt and "标题2" in prompt
    assert result["success"] is True


@pytest.mark.asyncio
async def test_report_turn_saves_user_and_streams_agent(monkeypatch):
    """指令带 REPORT_PREFIX 落主会话，agent 用 notifier.model 收流成报告。"""
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item(1), _item(2)]), FakeSend()
    agent = FakeMainAgent(reply="报告正文")
    result = await _notifier(db, send, agent=agent)[0].run()
    assert result["success"] is True
    # user 指令落主会话（带前缀），assistant 归 agent _finalize（fake 无此步）
    from agent.factory import DEFAULT_ASSISTANT_ID
    assert db.saved == [(7, "user", agent.chat_calls[0][0],
                         DEFAULT_ASSISTANT_ID)]
    assert db.saved[0][2].startswith(REPORT_PREFIX)
    assert agent.chat_calls[0][1] == "7"
    assert agent.chat_calls[0][2] == "distill"
    assert agent.running_mode == "normal"
    # 报告头（代码生成）+ agent 正文一起发微信
    assert len(send.sent) == 1
    assert "报告正文" in send.sent[0]


@pytest.mark.asyncio
async def test_push_and_chat_serialize(monkeypatch):
    """web/推送并发：推送轮持锁排队，串行进主会话。"""
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item()]), FakeSend()
    notifier, factory = _notifier(db, send)
    async with factory.default_lock:
        t = asyncio.create_task(notifier.run())
        await asyncio.sleep(0.05)
        assert db.saved == [], "锁被占时推送轮必须排队"
    result = await t
    assert result["success"] is True
    assert len(send.sent) == 1


@pytest.mark.asyncio
async def test_executor_error_falls_back(monkeypatch):
    """executor 吞异常 → 降级代码渲染标题列表直发，错误文本不落会话。"""
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item(1, heat=87)]), FakeSend()
    agent = FakeMainAgent(error_prefix=True)
    result = await _notifier(db, send, agent=agent)[0].run()
    assert result["success"] is True
    assert "降级" in result["summary"]
    assert len(send.sent) == 1
    text = send.sent[0]
    assert "标题1" in text and "财联社" in text and "87" in text
    assert "[Executor 错误]" not in text
    # 会话只有 user 指令，无 assistant 错误文本
    assert [row[1] for row in db.saved] == ["user"]


@pytest.mark.asyncio
async def test_send_failure_returns_false(monkeypatch):
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item()]), FakeSend()
    send.error = RuntimeError("微信通道未就绪")
    result = await _notifier(db, send)[0].run()
    assert result["success"] is False
    assert "微信通道未就绪" in result["summary"]


# ── 报告指令（三段式 + 特别关注词） ─────────────────────────────

def _special_words_file(tmp_path, content):
    path = tmp_path / "words.txt"
    path.write_text(content, encoding="utf-8")
    return str(path)


@pytest.mark.asyncio
async def test_prompt_contains_sections_and_prefix(monkeypatch, tmp_path):
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    freq = _special_words_file(
        tmp_path,
        "[GLOBAL_FILTER]\n震惊\n\n[SPECIAL_GROUPS]\n[持仓]\n茅台\n\n"
        "[WORD_GROUPS]\n[科技]\n芯片\n")
    db, send = FakeDB([_item(1, distill_summary="一句话摘要",
                             key_facts=["事实A"])]), FakeSend()
    agent = FakeMainAgent(reply="x")
    await _notifier(db, send, _config(freq_path=freq), agent=agent)[0].run()
    prompt = agent.chat_calls[0][0]
    assert prompt.startswith(REPORT_PREFIX)
    for fragment in ("特别关注", "持仓", "茅台", "增量总览", "总结看法",
                     "标题1", "财联社", "一句话摘要", "事实A"):
        assert fragment in prompt, f"报告指令缺: {fragment}"


@pytest.mark.asyncio
async def test_push_without_special_words_omits_section(monkeypatch, tmp_path):
    freq = _special_words_file(tmp_path, "[WORD_GROUPS]\n[科技]\n芯片\n")
    db, send = FakeDB([_item()]), FakeSend()
    agent = FakeMainAgent(reply="x")
    await _notifier(db, send, _config(freq_path=freq), agent=agent)[0].run()
    assert "特别关注" not in agent.chat_calls[0][0]


@pytest.mark.asyncio
async def test_llm_long_output_truncated(monkeypatch):
    """agent 报告超长 → 截断到 max_message_chars*0.9 再发。"""
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item()]), FakeSend()
    agent = FakeMainAgent(reply="长" * 5000)
    await _notifier(db, send, agent=agent)[0].run()
    assert len(send.sent[0]) <= 2700
