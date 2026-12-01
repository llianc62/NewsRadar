"""news/weixin.py 单元测试 — 微信定时推送流水线。

fake db / fake send / mock ModelHub，不起真库真模型。
"""
import asyncio
from datetime import datetime

import pytest

import news.weixin as weixin_news
from news.weixin import WeixinNewsNotifier, notify_window

# 2026-11-30 周一；11-27 周五；11-28 周六；11-29 周日
MONDAY = datetime(2026, 11, 30)
TIMES = ["09:00", "12:00", "20:00"]


# ── notify_window（纯函数） ──────────────────────────────────────

def test_notify_window_noon():
    now = MONDAY.replace(hour=12, minute=0)
    start, end = notify_window(now, TIMES)
    assert (start, end) == (MONDAY.replace(hour=9), now)


def test_notify_window_monday_morning():
    """周一 9:00 → 回溯跳过周末，起点为周五 20:00（周末新闻不丢）。"""
    now = MONDAY.replace(hour=9)
    start, end = notify_window(now, TIMES)
    assert start == datetime(2026, 11, 27, 20, 0)
    assert end == now


def test_notify_window_mid_morning():
    """手动触发落在非触发时刻（10:30）→ [09:00, 10:30)。"""
    now = MONDAY.replace(hour=10, minute=30)
    start, end = notify_window(now, TIMES)
    assert start == MONDAY.replace(hour=9)


def test_notify_window_before_first_point():
    now = MONDAY.replace(hour=8)
    start, end = notify_window(now, TIMES)
    assert start == datetime(2026, 11, 27, 20, 0)


def test_notify_window_sorts_times():
    now = MONDAY.replace(hour=10, minute=30)
    assert notify_window(now, ["20:00", "09:00", "12:00"]) \
        == notify_window(now, TIMES)


def test_notify_window_weekdays_only_false_keeps_weekend():
    """weekdays_only=False：周一 9:00 照日历回溯到周日 20:00。"""
    now = MONDAY.replace(hour=9)
    start, _ = notify_window(now, TIMES, weekdays_only=False)
    assert start == datetime(2026, 11, 29, 20, 0)


# ── 流水线（fake 依赖） ──────────────────────────────────────────

class FakeDB:
    def __init__(self, items):
        self.items = items
        self.calls = []

    def get_news_in_window(self, start, end, limit=30,
                           source_id_blacklist=None):
        self.calls.append((start, end, limit, list(source_id_blacklist or [])))
        # 与 SQL 同语义：黑名单在截断之前过滤
        return [it for it in self.items
                if it.get("source_id") not in (source_id_blacklist or [])]


class FakeSend:
    def __init__(self):
        self.sent = []
        self.error = None

    async def __call__(self, text):
        if self.error:
            raise self.error
        self.sent.append(text)


class FakeClient:
    def __init__(self, reply=None, error=None):
        self.reply = reply or ""
        self.error = error
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append(messages)
        if self.error:
            raise self.error

        class _Msg:
            content = self.reply

        return _Msg()


class FakeHub:
    def __init__(self, client):
        self.client = client

    def get(self, name):
        return self.client


def _config(times=None, weekdays_only=True, black_list=(), max_items=30):
    return {
        "app": {"timezone": "Asia/Shanghai"},
        "notification": {"black_list": list(black_list)},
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


def _notifier(db, send, config=None, client=None):
    n = WeixinNewsNotifier(config or _config(), db, send)
    if client is not None:
        n._hub_factory = lambda cfg: FakeHub(client)
    return n


def _freeze_now(monkeypatch, dt):
    monkeypatch.setattr(weixin_news, "get_configured_time", lambda tz: dt)


@pytest.mark.asyncio
async def test_run_weekend_skips(monkeypatch):
    """周六触发：不查库、不 send（调度器不跳周末，判断在 job）。"""
    _freeze_now(monkeypatch, datetime(2026, 11, 28, 9, 0))  # 周六
    db, send = FakeDB([_item()]), FakeSend()
    result = await _notifier(db, send).run()
    assert result["success"] is True
    assert db.calls == []
    assert send.sent == []


@pytest.mark.asyncio
async def test_run_zero_items_silent(monkeypatch):
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([]), FakeSend()
    result = await _notifier(db, send).run()
    assert result["success"] is True
    assert db.calls == [("2026-11-30 09:00:00", "2026-11-30 12:00:00",
                         30, [])]
    assert send.sent == []


@pytest.mark.asyncio
async def test_run_weekdays_only_false_pushes_weekend(monkeypatch):
    _freeze_now(monkeypatch, datetime(2026, 11, 28, 9, 0))
    db, send = FakeDB([_item()]), FakeSend()
    await _notifier(db, send, _config(weekdays_only=False),
                    client=FakeClient(reply="汇总正文")).run()
    assert len(send.sent) == 1


@pytest.mark.asyncio
async def test_run_llm_success(monkeypatch):
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item(1), _item(2)]), FakeSend()
    await _notifier(db, send,
                    client=FakeClient(reply="汇总正文")).run()
    assert len(send.sent) == 1
    text = send.sent[0]
    assert "汇总正文" in text
    # 报告头由代码生成（含时段与条数），不依赖 LLM 输出
    assert "午报" in text
    assert "11-30 09:00" in text and "11-30 12:00" in text
    assert "2 条" in text


@pytest.mark.asyncio
async def test_run_llm_failure_falls_back(monkeypatch):
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item(1, heat=87)]), FakeSend()
    await _notifier(db, send,
                    client=FakeClient(error=RuntimeError("boom"))).run()
    assert len(send.sent) == 1
    text = send.sent[0]
    assert "标题1" in text and "财联社" in text and "87" in text


@pytest.mark.asyncio
async def test_run_blacklist_pushed_down_to_db(monkeypatch):
    """黑名单经 get_news_in_window 下推：people 不进原料，db 收到名单。"""
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    items = [_item(1, source_id="people", source_name="人民日报"),
             _item(2, source_id="cls", source_name="财联社")]
    db, send = FakeDB(items), FakeSend()
    client = FakeClient(reply="x")
    await _notifier(db, send, _config(black_list=["people"]),
                    client=client).run()
    assert len(send.sent) == 1
    assert db.calls[0][3] == ["people"]
    prompt = client.calls[0][0]["content"]
    assert "人民日报" not in prompt
    assert "标题2" in prompt


@pytest.mark.asyncio
async def test_llm_output_truncated(monkeypatch):
    """LLM 返回超长 → 截断到 max_message_chars*0.9 再 send，不炸 send。"""
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item()]), FakeSend()
    await _notifier(db, send,
                    client=FakeClient(reply="长" * 5000)).run()
    assert len(send.sent) == 1
    assert len(send.sent[0]) == 2700  # 3000 * 0.9


@pytest.mark.asyncio
async def test_send_failure_returns_false(monkeypatch):
    """send 抛错（含未登录）→ success=False，不冒泡。"""
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item()]), FakeSend()
    send.error = RuntimeError("微信通道未就绪")
    result = await _notifier(db, send,
                             client=FakeClient(reply="x")).run()
    assert result["success"] is False
    assert "微信通道未就绪" in result["summary"]


@pytest.mark.asyncio
async def test_llm_prompt_contains_item_fields(monkeypatch):
    """送入 LLM 的原料含 标题/来源/tier/热度/摘要/关键事实。"""
    _freeze_now(monkeypatch, MONDAY.replace(hour=12))
    db, send = FakeDB([_item(1, distill_summary="一句话摘要",
                             key_facts=["事实A", "事实B"])]), FakeSend()
    client = FakeClient(reply="x")
    await _notifier(db, send, client=client).run()
    prompt = client.calls[0][0]["content"]
    for fragment in ("标题1", "财联社", "T1", "热度80", "一句话摘要", "事实A"):
        assert fragment in prompt, f"prompt 缺原料: {fragment}"
