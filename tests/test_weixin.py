"""Tests for the native WeChat iLink channel."""

import asyncio
import json
import os
import stat
from pathlib import Path

import httpx
import pytest

from agent.data import AgentDefinition
from agent.factory import DEFAULT_ASSISTANT_ID, default_assistant_definition
from agent.weixin import (
    IlinkClient,
    WeixinChannel,
    _client_version_header,
    _message_text,
    _parse_agent_command,
    _session_title,
    _split_message,
    load_account,
    login_weixin,
    save_account,
)


def test_iLink_client_version_header_uses_upstream_semver_prefix():
    assert _client_version_header() == str(3 << 16)


def test_account_file_is_atomic_json_and_loadable(tmp_path: Path):
    path = tmp_path / "state" / "account.json"
    account = {
        "token": "secret",
        "account_id": "bot-1",
        "owner_user_id": "owner@im.wechat",
        "agent_sessions": {},
    }

    save_account(path, account)

    assert load_account(path) == account
    assert not list(path.parent.glob("*.tmp"))
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_extract_text_and_split_long_responses():
    message = {
        "item_list": [
            {"type": 2, "image_item": {"media": {}}},
            {"type": 1, "text_item": {"text": "  第一段  "}},
            {"type": "1", "text_item": {"text": "第二段"}},
        ]
    }
    assert _message_text(message) == "第一段\n第二段"
    assert _split_message("abc\ndefgh", 5) == ["abc", "defgh"]


def test_iLink_send_uses_context_token_and_auth_headers():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = request.headers
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ret": 0})

    async def run():
        transport = httpx.MockTransport(handler)
        http_client = httpx.AsyncClient(transport=transport)
        client = IlinkClient(
            base_url="https://ilink.example/",
            token="test-token",
            http_client=http_client,
        )
        await client.send_text(
            recipient="owner@im.wechat",
            text="hello",
            context_token="context-1",
        )
        await http_client.aclose()

    asyncio.run(run())

    assert captured["url"] == "https://ilink.example/ilink/bot/sendmessage"
    assert captured["headers"]["Authorization"] == "Bearer test-token"
    assert captured["headers"]["AuthorizationType"] == "ilink_bot_token"
    assert captured["body"]["msg"]["to_user_id"] == "owner@im.wechat"
    assert captured["body"]["msg"]["context_token"] == "context-1"
    assert captured["body"]["msg"]["item_list"][0]["text_item"]["text"] == "hello"
    assert captured["body"]["base_info"]["bot_agent"] == "NewsRadar/2.0.0"


def test_qr_login_handles_pin_and_persists_credentials(tmp_path: Path):
    requests = []
    statuses = iter(
        [
            {"status": "need_verifycode"},
            {"status": "scaned"},
            {
                "status": "confirmed",
                "bot_token": "secret-token",
                "ilink_bot_id": "bot-1",
                "baseurl": "https://ilink.example",
                "ilink_user_id": "owner@im.wechat",
            },
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("get_bot_qrcode"):
            return httpx.Response(
                200,
                json={"qrcode": "qr-value", "qrcode_img_content": "https://qr.example"},
            )
        return httpx.Response(200, json=next(statuses))

    async def run():
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        prompts = []

        async def read_line(prompt):
            prompts.append(prompt)
            return "123456"

        account = await login_weixin(
            tmp_path / "account.json",
            read_line=read_line,
            display_qr=lambda _: None,
            http_client=http_client,
        )
        await http_client.aclose()
        return account, prompts

    account, prompts = asyncio.run(run())

    assert account["token"] == "secret-token"
    assert account["owner_user_id"] == "owner@im.wechat"
    assert load_account(tmp_path / "account.json") == account
    assert prompts == ["输入手机微信显示的 PIN 码后回车："]
    qr_status_requests = [request for request in requests if request.method == "GET"]
    assert "verify_code=123456" in str(qr_status_requests[1].url)


OWNER = "owner@im.wechat"


class FakeAgent:
    def __init__(self, reply: str):
        self.reply = reply
        self.activated: list[str] = []
        self.frozen = 0
        self.chat_calls: list[tuple] = []

    async def activate(self, session_id: str):
        self.activated.append(session_id)

    async def freeze(self):
        self.frozen += 1

    async def chat_stream(self, text: str, *, session_id: str, model_name: str):
        self.chat_calls.append((text, session_id, model_name))
        yield self.reply


class FakeFactory:
    """按 defn.id 复用 agent 实例(模拟 per-(sender,defn) 缓存语义)。"""

    def __init__(self, extractor=None):
        self.defns = []
        self.agents: dict[str, FakeAgent] = {}
        self.memory_extractor = extractor

    def build(self, defn):
        self.defns.append(defn)
        if defn.id not in self.agents:
            self.agents[defn.id] = FakeAgent(f"reply:{defn.name}")
        return self.agents[defn.id]


class FakeDB:
    def __init__(self, definitions=()):
        self.definitions = list(definitions)
        self.saved = []
        self.session_titles = []

    def create_agent_session(self, title):
        self.session_titles.append(title)
        return 17

    def save_agent_message(self, session_id, role, content, agent_id="0"):
        self.saved.append((session_id, role, content, agent_id))

    def get_agent_definition(self, id):
        return next((d for d in self.definitions if d.id == id), None)

    def list_agent_definitions(self):
        return list(self.definitions)


class FakeExtractor:
    def __init__(self):
        self.poked = []

    def poke(self, reason, session_id=None, wait_for=None):
        self.poked.append((reason, session_id))


class FakeClient:
    def __init__(self):
        self.sent = []

    async def send_text(self, **kwargs):
        self.sent.append(kwargs)


def _buffett() -> AgentDefinition:
    return AgentDefinition(
        id="11111111-1111-1111-1111-111111111111", name="巴菲特",
        system_prompt="你是巴菲特", tools=None, knowledge_id=None,
        memory_type="long",
    )


def _make_channel(tmp_path: Path, db, factory, *, config_extra=None):
    account_file = tmp_path / "account.json"
    account = {
        "token": "secret",
        "account_id": "bot-1",
        "owner_user_id": OWNER,
        "agent_sessions": {},
    }
    save_account(account_file, account)
    config = {
        "account_file": str(account_file),
        "allow_from": [],
        "agent_id": "",
        "model": "quick",
        "max_message_chars": 3000,
    }
    config.update(config_extra or {})
    channel = WeixinChannel(config, db, factory, {"models": {"quick": {}}})
    channel.account = account
    channel.allow_from = {OWNER}
    channel.client = FakeClient()
    return channel


def _msg(text: str) -> dict:
    return {
        "message_type": 1,
        "from_user_id": OWNER,
        "context_token": "ctx",
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


def test_session_title_from_first_message():
    """标题取首条消息截断;命令/空文本回退固定名,openid 不进标题。"""
    assert _session_title("最近有什么热点新闻呀") == "微信 · 最近有什么热点新闻呀"
    assert _session_title("x" * 50) == "微信 · " + "x" * 20
    assert _session_title("/agent 巴菲特") == "微信私聊"
    assert _session_title("  \n ") == "微信私聊"


def test_message_routes_to_newsradar_agent_and_sends_reply(tmp_path: Path):
    extractor = FakeExtractor()
    db = FakeDB()
    factory = FakeFactory(extractor)

    async def run():
        channel = _make_channel(tmp_path, db, factory)
        await channel._handle_message(_msg("最近有什么热点"))

        assert db.session_titles == ["微信 · 最近有什么热点"]
        assert channel.client.sent == [
            {"recipient": OWNER, "text": "reply:默认助手", "context_token": "ctx"}
        ]
        # 接口层不再直接落库 user；user 行由 executor/DialogHistory 按 turn 写入
        assert db.saved == []
        assert factory.agents[DEFAULT_ASSISTANT_ID].chat_calls == [
            ("最近有什么热点", "17", "quick")]
        assert channel.account["agent_sessions"][OWNER] == 17
        # 每轮回复后 fire-and-forget 提炼,微信会话才能沉淀长期记忆
        assert extractor.poked == [("weixin", 17)]

    asyncio.run(run())


def test_agent_command_prefix_parsing():
    assert _parse_agent_command("/agent 巴菲特") == "巴菲特"
    assert _parse_agent_command("  /agent  \n") == ""
    assert _parse_agent_command("今天有什么热点") is None
    assert _parse_agent_command("/agents 巴菲特") is None  # 前缀碰撞不算命令


def test_agent_command_switches_role_and_routes_messages(tmp_path: Path):
    buffett = _buffett()
    db = FakeDB([buffett])
    factory = FakeFactory()

    async def run():
        channel = _make_channel(tmp_path, db, factory)

        # 1) 先与默认助手对话,再切换
        await channel._handle_message(_msg("最近有什么热点"))
        await channel._handle_message(_msg("/agent 巴菲特"))
        assert channel.client.sent[-1] == {
            "recipient": OWNER, "text": "已切换到 巴菲特。", "context_token": "ctx"
        }
        # 旧 agent freeze;命令本身不进 LLM(无新增回复)
        assert factory.agents[DEFAULT_ASSISTANT_ID].frozen == 1
        assert len(factory.agents[DEFAULT_ASSISTANT_ID].chat_calls) == 1

        # 2) 后续消息走新角色(该角色实例收到本轮)
        await channel._handle_message(_msg("你怎么看宏观"))
        assert factory.agents[buffett.id].chat_calls == [
            ("你怎么看宏观", "17", "quick")]
        assert channel.client.sent[-1]["text"] == "reply:巴菲特"

        # 3) 切回默认助手:freeze 角色 agent,回复走缓存默认 agent
        await channel._handle_message(_msg("/agent 默认"))
        assert channel.client.sent[-1]["text"] == "已切换到默认助手。"
        assert factory.agents[buffett.id].frozen == 1
        await channel._handle_message(_msg("谢谢"))
        assert factory.agents[DEFAULT_ASSISTANT_ID].chat_calls[-1] == (
            "谢谢", "17", "quick")
        assert db.saved == []
        assert channel.client.sent[-1]["text"] == "reply:默认助手"
        # 切回缓存的默认 agent 会 activate 重载(缺角色期间的轮次)
        assert factory.agents[DEFAULT_ASSISTANT_ID].activated == ["17", "17"]

    asyncio.run(run())


def test_agent_command_unknown_and_listing(tmp_path: Path):
    buffett = _buffett()
    db = FakeDB([buffett, default_assistant_definition()])
    factory = FakeFactory()

    async def run():
        channel = _make_channel(tmp_path, db, factory)
        await channel._handle_message(_msg("/agent 不存在"))
        assert channel.client.sent[-1]["text"] == (
            "没有找到角色「不存在」。发送 /agent 查看可用角色。"
        )
        await channel._handle_message(_msg("/agent"))
        # 列表只列自定义角色;种子默认助手不占列表(用法行里另行说明)
        assert "可用角色：巴菲特" in channel.client.sent[-1]["text"]

    asyncio.run(run())


def test_configured_agent_id_sets_channel_default(tmp_path: Path):
    buffett = _buffett()
    db = FakeDB([buffett])
    factory = FakeFactory()

    async def run():
        channel = _make_channel(
            tmp_path, db, factory, config_extra={"agent_id": buffett.id})
        await channel._handle_message(_msg("你好"))
        # 配置的通道默认角色直接生效,无需 /agent 命令
        assert factory.agents[buffett.id].chat_calls == [("你好", "17", "quick")]
        assert channel.client.sent[-1]["text"] == "reply:巴菲特"
        # 配置角色被删 + 缓存冷启动(如重启):回退默认助手,
        # 且 _current 落定空串,后续轮次不再重复查库重复告警
        db.definitions = []
        channel._agents.pop(f"{OWNER}|{buffett.id}")
        await channel._handle_message(_msg("还在吗"))
        assert factory.agents[DEFAULT_ASSISTANT_ID].chat_calls[-1] == (
            "还在吗", "17", "quick")
        assert db.saved == []
        assert channel._current[OWNER] == ""
        assert channel.client.sent[-1]["text"] == "reply:默认助手"

    asyncio.run(run())


# ── notify_text（定时推送主动发送口） ─────────────────────────────

@pytest.mark.asyncio
async def test_notify_text_splits_long_messages(tmp_path: Path):
    """超长文本分片发送：7000 字 / 上限 3000 → 3 次 send_text。"""
    from agent.weixin import IlinkError  # noqa: F401 — 确认可导入

    channel = _make_channel(tmp_path, FakeDB(), FakeFactory())
    await channel.notify_text("行\n" * 3500)  # 7000 chars
    assert len(channel.client.sent) == 3
    assert all(len(c["text"]) <= 3000 for c in channel.client.sent)


@pytest.mark.asyncio
async def test_notify_text_sends_to_owner(tmp_path: Path):
    channel = _make_channel(tmp_path, FakeDB(), FakeFactory())
    await channel.notify_text("早报 · 3 条")
    assert len(channel.client.sent) == 1
    assert channel.client.sent[0]["recipient"] == OWNER
    assert channel.client.sent[0]["text"] == "早报 · 3 条"


@pytest.mark.asyncio
async def test_notify_text_no_client_raises(tmp_path: Path):
    """通道未就绪（未登录）必须抛 IlinkError，由 job 捕获记日志。"""
    from agent.weixin import IlinkError

    channel = _make_channel(tmp_path, FakeDB(), FakeFactory())
    channel.client = None
    with pytest.raises(IlinkError, match="未就绪"):
        await channel.notify_text("hi")


# ── 主会话接入（factory.default_agent 挂载） ─────────────────────

class FakeMainAgent:
    """常驻主 agent 替身：记录 chat_stream 调用与 activate。"""

    def __init__(self):
        self.activated = []
        self.frozen = 0
        self.chat_calls = []
        self.running_mode = "normal"
        self.executor = type("E", (), {"_approval_callback": None})()

    async def activate(self, session_id):
        self.activated.append(session_id)

    async def freeze(self):
        self.frozen += 1

    async def chat_stream(self, text, *, session_id, model_name):
        self.chat_calls.append((text, session_id, model_name))
        for token in "主回复":
            yield token


def _wire_default_agent(factory, agent=None):
    """把常驻默认助手挂到 factory（主会话 id=7）。"""
    import asyncio as _asyncio

    factory.default_agent = agent or FakeMainAgent()
    factory.default_session_id = 7
    factory.default_lock = _asyncio.Lock()
    return factory


def _make_default_channel(tmp_path, db, factory):
    return _make_channel(tmp_path, db, factory)


@pytest.mark.asyncio
async def test_default_turn_uses_main_session(tmp_path: Path):
    db, factory = FakeDB(), FakeFactory()
    _wire_default_agent(factory)
    channel = _make_default_channel(tmp_path, db, factory)
    await channel._handle_message(_msg("今天有什么热点"))
    # 常驻默认助手执行（session = 主会话 id）；接口层不直接写 user 行
    assert db.saved == []
    assert factory.default_agent.chat_calls == [("今天有什么热点", "7", "quick")]
    assert channel.client.sent[0]["recipient"] == OWNER


@pytest.mark.asyncio
async def test_default_turn_waits_for_main_lock(tmp_path: Path):
    db, factory = FakeDB(), FakeFactory()
    _wire_default_agent(factory)
    channel = _make_default_channel(tmp_path, db, factory)
    async with factory.default_lock:
        t = asyncio.create_task(
            channel._handle_message(_msg("排队消息")))
        await asyncio.sleep(0.05)
        assert factory.default_agent.chat_calls == [], "锁被占时微信轮必须排队"
        assert db.saved == []
    await t
    assert factory.default_agent.chat_calls == [("排队消息", "7", "quick")]
    assert db.saved == []


@pytest.mark.asyncio
async def test_role_turn_same_session(tmp_path: Path):
    """/agent 切角色后仍写主会话（角色轮用 per-role 缓存）。"""
    db, factory = FakeDB(), FakeFactory()
    _wire_default_agent(factory)
    channel = _make_default_channel(tmp_path, db, factory)
    db.definitions = [_buffett()]
    await channel._handle_message(_msg("/agent 巴菲特"))
    await channel._handle_message(_msg("你好"))
    role = factory.agents.get(_buffett().id)
    assert role is not None
    assert role.chat_calls == [("你好", "7", "quick")]
    assert role.activated == ["7"]
    assert db.saved == []


@pytest.mark.asyncio
async def test_switch_back_default_reactivates_main_agent(tmp_path: Path):
    db, factory = FakeDB(), FakeFactory()
    _wire_default_agent(factory)
    channel = _make_default_channel(tmp_path, db, factory)
    db.definitions = [_buffett()]
    await channel._handle_message(_msg("/agent 巴菲特"))
    assert channel._current.get(OWNER) == _buffett().id
    await channel._handle_message(_msg("/agent 默认"))
    assert channel._current.get(OWNER) == ""
    assert "7" in factory.default_agent.activated, \
        "切回默认必须 activate 同步常驻助手"


@pytest.mark.asyncio
async def test_switch_waits_for_running_main_turn(tmp_path: Path):
    """/agent 切换（含切回默认的 activate）必须在跨端锁内——推送/默认轮在跑时等锁。"""
    db, factory = FakeDB(), FakeFactory()
    _wire_default_agent(factory)
    channel = _make_default_channel(tmp_path, db, factory)
    db.definitions = [_buffett()]
    await channel._handle_message(_msg("/agent 巴菲特"))
    assert "7" not in factory.default_agent.activated  # 切到角色不碰常驻助手

    async with factory.default_lock:  # 模拟推送/默认轮在常驻助手上流式跑
        t = asyncio.create_task(channel._handle_message(_msg("/agent 默认")))
        await asyncio.sleep(0.05)
        assert not t.done(), "锁被占时切换必须等待"
        assert factory.default_agent.activated == [], "锁内不得 activate 重置水位"
    await t
    assert factory.default_agent.activated == ["7"], \
        "等锁完成后才 activate 同步常驻助手"
    assert channel._current.get(OWNER) == ""


@pytest.mark.asyncio
async def test_switch_to_deleted_role_routes_back_clean(tmp_path: Path):
    """角色已删回退后 _current 归空（不写回失效 defn_id），下一轮不再查库。"""
    db, factory = FakeDB(), FakeFactory()
    _wire_default_agent(factory)
    channel = _make_default_channel(tmp_path, db, factory)

    class _VanishedRoleDB(FakeDB):
        """list 能看到（名字可解析）但按 id 查不到（已删）。"""
        def __init__(self):
            super().__init__()
            self.defn_lookups = 0

        def get_agent_definition(self, defn_id):
            self.defn_lookups += 1
            return None

    db = _VanishedRoleDB()
    db.definitions = [_buffett()]
    channel.db = db
    await channel._handle_message(_msg("/agent 巴菲特"))
    assert channel._current.get(OWNER) == "", "回退后不得写回失效 defn_id"

    await channel._handle_message(_msg("你好"))
    assert db.defn_lookups == 1, "下一轮不得重复查失效角色"
    assert factory.default_agent.chat_calls[-1] == ("你好", "7", "quick")
    assert channel.client.sent[-1]["text"] == "主回复"


@pytest.mark.asyncio
async def test_main_turn_sends_outside_lock(tmp_path: Path):
    """锁内只收流；网络发送（每片 15s 超时）必须在锁外，不阻塞 web/推送轮。"""
    db, factory = FakeDB(), FakeFactory()
    _wire_default_agent(factory)
    channel = _make_default_channel(tmp_path, db, factory)

    lock_states: list[bool] = []
    orig_send = channel.client.send_text

    async def spy_send(**kwargs):
        lock_states.append(factory.default_lock.locked())
        await orig_send(**kwargs)

    channel.client.send_text = spy_send
    await channel._handle_message(_msg("你好"))
    assert channel.client.sent, "应有回复发送"
    assert not any(lock_states), "send_text 不得在跨端锁内执行"


# ── push_text_to_owner（Task 6） ────────────────────────────────


def test_push_text_to_owner_disabled_raises():
    from agent.weixin import IlinkError, push_text_to_owner

    with pytest.raises(IlinkError, match="停用"):
        asyncio.run(push_text_to_owner({"enabled": False}, "hi"))


def test_push_text_to_owner_no_account_raises(tmp_path: Path):
    from agent.weixin import IlinkError, push_text_to_owner

    with pytest.raises(IlinkError, match="未就绪"):
        asyncio.run(push_text_to_owner(
            {"enabled": True, "account_file": str(tmp_path / "none.json")},
            "hi"))


def test_push_text_to_owner_strips_markdown_and_chunks(
        monkeypatch, tmp_path: Path):
    import agent.weixin as weixin_mod
    from agent.weixin import push_text_to_owner

    account_file = tmp_path / "account.json"
    save_account(account_file, {
        "token": "secret", "account_id": "bot-1",
        "owner_user_id": OWNER, "agent_sessions": {},
    })
    sent = []

    class RecordingClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def send_text(self, **kwargs):
            sent.append(kwargs)

        async def close(self):
            pass

    monkeypatch.setattr(weixin_mod, "IlinkClient", RecordingClient)

    cfg = {"enabled": True, "account_file": str(account_file),
           "max_message_chars": 200}
    n = asyncio.run(push_text_to_owner(cfg, "**加粗**" + "长" * 500))

    assert n == len(sent) > 1
    assert all("**" not in c["text"] for c in sent)
    assert all(len(c["text"]) <= 200 for c in sent)
    assert all(c["recipient"] == OWNER for c in sent)


# ── P4 handover owner auto-routing ──────────────────────────────


def test_handover_owner_routes_non_main_weixin_session(tmp_path: Path):
    buffett = _buffett()

    class _HandoverDB(FakeDB):
        def get_session_acl_row(self, sid):
            return {"id": sid, "user_id": "owner",
                    "owner_agent_id": buffett.id, "is_main": False}

    db = _HandoverDB([buffett])
    factory = FakeFactory()

    async def run():
        channel = _make_channel(tmp_path, db, factory)
        await channel._handle_message(_msg("你好"))
        role = factory.agents[buffett.id]
        assert role.chat_calls == [("你好", "17", "quick")]
        assert DEFAULT_ASSISTANT_ID not in factory.agents
        assert channel._current[OWNER] == buffett.id
        await channel._handle_message(_msg("再聊"))
        assert len(role.chat_calls) == 2

    asyncio.run(run())


@pytest.mark.asyncio
async def test_main_weixin_session_ignores_owner_agent_id(tmp_path: Path):
    buffett = _buffett()

    class _HandoverDB(FakeDB):
        def get_session_acl_row(self, sid):
            return {"id": sid, "user_id": "owner",
                    "owner_agent_id": buffett.id, "is_main": True}

    db = _HandoverDB([buffett])
    factory = FakeFactory()
    _wire_default_agent(factory)
    channel = _make_default_channel(tmp_path, db, factory)
    await channel._handle_message(_msg("你好"))
    assert factory.default_agent.chat_calls == [("你好", "7", "quick")]
    assert buffett.id not in factory.agents
