"""Tests for MCPClient 自愈重连（连接级失败重连 + 重试一次）。

不联网：全部用可编程 FakeSession + monkeypatch ``MCPClient._connect``。
"""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace

import pytest

from agent.mcp.client import MCPClient

client_module = importlib.import_module("agent.mcp.client")


class FakeResult:
    """最小化的 CallToolResult——只带 ``call_tool`` 渲染需要的字段。"""

    def __init__(self, text: str = "ok", is_error: bool = False):
        self.content = [SimpleNamespace(type="text", text=text)]
        self.isError = is_error


class FakeSession:
    """可编程 session：``call_tool`` 依次吐出 outcomes 元素，异常元素直接抛。

    最后一个 outcome 会被重复使用，便于表达"每次都失败"的 session。
    """

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.call_count = 0

    async def call_tool(self, name, arguments=None):
        self.call_count += 1
        outcome = (
            self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        )
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def initialize(self):
        pass

    async def list_tools(self):
        return SimpleNamespace(tools=[])


def _install_fake_connect(monkeypatch, session_factories, delay: float = 0.0):
    """替换 ``_connect``：第 N 次调用用 ``session_factories[N]`` 建 FakeSession。

    返回调用计数，用于断言重连次数。
    """
    calls = {"n": 0}

    async def fake_connect(self):
        index = min(calls["n"], len(session_factories) - 1)
        calls["n"] += 1
        if delay:
            await asyncio.sleep(delay)
        self._connected = True
        self._session = session_factories[index]()

    monkeypatch.setattr(MCPClient, "_connect", fake_connect)
    return calls


@pytest.mark.asyncio
async def test_call_tool_reconnects_then_retries(monkeypatch):
    """连接级异常 → 重连一次 → 重试成功。"""
    calls = _install_fake_connect(
        monkeypatch,
        [
            lambda: FakeSession([ConnectionError("sse dropped")]),
            lambda: FakeSession([FakeResult("ok")]),
        ],
    )
    client = await MCPClient.connect_sse("http://fake")

    result = await client.call_tool("search_news", {"q": "x"})

    assert result == "ok"
    assert calls["n"] == 2  # 初次建连 + 一次重连
    await client.close()


@pytest.mark.asyncio
async def test_call_tool_tool_error_does_not_reconnect(monkeypatch):
    """工具级 isError → RuntimeError，且不触发重连。"""
    calls = _install_fake_connect(
        monkeypatch,
        [lambda: FakeSession([FakeResult("boom", is_error=True)])],
    )
    client = await MCPClient.connect_sse("http://fake")

    with pytest.raises(RuntimeError, match="boom"):
        await client.call_tool("search_news", {"q": "x"})

    assert calls["n"] == 1  # 工具级错误不重连
    await client.close()


@pytest.mark.asyncio
async def test_call_tool_retry_failure_propagates(monkeypatch):
    """重试仍失败 → 异常向上抛，不得静默返回。"""
    calls = _install_fake_connect(
        monkeypatch,
        [
            lambda: FakeSession([ConnectionError("first")]),
            lambda: FakeSession([ConnectionError("second")]),
        ],
    )
    client = await MCPClient.connect_sse("http://fake")

    with pytest.raises(ConnectionError, match="second"):
        await client.call_tool("search_news", {"q": "x"})

    assert calls["n"] == 2  # 只重连/重试一次，不无限重试
    await client.close()


@pytest.mark.asyncio
async def test_concurrent_disconnect_triggers_single_reconnect(monkeypatch):
    """两个并发 call_tool 同时断连时，只真正重连一次（单飞）。"""
    calls = _install_fake_connect(
        monkeypatch,
        [
            lambda: FakeSession([ConnectionError("sse dropped")]),
            lambda: FakeSession([FakeResult("ok")]),
        ],
        delay=0.01,  # 让重连挂起，第二个调用必然撞锁
    )
    client = await MCPClient.connect_sse("http://fake")

    results = await asyncio.gather(
        client.call_tool("search_news", {"q": "a"}),
        client.call_tool("search_news", {"q": "b"}),
    )

    assert results == ["ok", "ok"]
    assert calls["n"] == 2  # 初次建连 + 一次重连
    await client.close()


# ── 传输层 owner 任务（跨任务退出会失败的假传输层） ───────────────


class FakeTransport:
    """模拟 ``sse_client``：跨任务退出像 anyio 一样抛错，退出成功才置标志。"""

    def __init__(self, url: str):
        self.url = url
        self.enter_task = None
        self.exit_task = None
        self.exited_ok = False

    async def __aenter__(self):
        self.enter_task = asyncio.current_task()
        return (object(), object())

    async def __aexit__(self, *exc_info):
        self.exit_task = asyncio.current_task()
        if self.exit_task is not self.enter_task:
            raise RuntimeError(
                "Attempted to exit cancel scope in a different task"
            )
        self.exited_ok = True
        return False


class FakeSdkSession:
    """模拟 ``mcp.ClientSession``：上下文 + initialize/list_tools/call_tool。"""

    def __init__(self, read, write):
        self.enter_task = None
        self.exit_task = None
        self.exited_ok = False

    async def __aenter__(self):
        self.enter_task = asyncio.current_task()
        return self

    async def __aexit__(self, *exc_info):
        self.exit_task = asyncio.current_task()
        if self.exit_task is not self.enter_task:
            raise RuntimeError(
                "Attempted to exit cancel scope in a different task"
            )
        self.exited_ok = True
        return False

    async def initialize(self):
        pass

    async def list_tools(self):
        return SimpleNamespace(tools=[])

    async def call_tool(self, name, arguments=None):
        return FakeResult("ok")


def _install_fake_transport(monkeypatch):
    """把 sse_client / ClientSession 换成会校验任务归属的假实现。"""
    transports: list[FakeTransport] = []
    sessions: list[FakeSdkSession] = []

    def fake_sse_client(url, **kwargs):
        transport = FakeTransport(url)
        transports.append(transport)
        return transport

    def fake_client_session(read, write):
        session = FakeSdkSession(read, write)
        sessions.append(session)
        return session

    monkeypatch.setattr(client_module, "sse_client", fake_sse_client)
    monkeypatch.setattr(client_module, "ClientSession", fake_client_session)
    return transports, sessions


@pytest.mark.asyncio
async def test_transport_teardown_runs_in_owner_task(monkeypatch):
    """enter/exit 必须发生在同一个（owner）任务里，不能跨任务退出 cancel scope。"""
    transports, sessions = _install_fake_transport(monkeypatch)
    client = await MCPClient.connect_sse("http://fake")
    first_transport, first_session = transports[0], sessions[0]

    # 从另一个任务触发重连：旧设计会在该任务里 exit，跨任务失败
    await asyncio.create_task(client._reconnect(client._session))

    assert first_transport.exited_ok, "传输层退出被静默吞掉/跨任务失败"
    assert first_transport.exit_task is first_transport.enter_task
    assert first_session.exited_ok
    assert first_session.exit_task is first_session.enter_task
    assert len(transports) == 2  # 已重建
    assert client.is_connected

    await client.close()
    assert transports[1].exited_ok
    assert transports[1].exit_task is transports[1].enter_task


@pytest.mark.asyncio
async def test_reconnect_with_no_stale_session(monkeypatch):
    """``stale is None`` 路径：session 已丢失（非旧对象）时也必须真正重连。"""
    transports, _ = _install_fake_transport(monkeypatch)
    client = await MCPClient.connect_sse("http://fake")
    client._session = None  # 模拟 session 已丢失，且无旧对象可比较

    await asyncio.create_task(client._reconnect())

    assert len(transports) == 2
    assert client.is_connected
    await client.close()


@pytest.mark.asyncio
async def test_connect_rolls_back_transport_when_session_enter_fails(monkeypatch):
    """ClientSession.__aenter__ 失败时也必须回滚已进入的传输层上下文。"""
    transports, _ = _install_fake_transport(monkeypatch)

    class _BoomSession:
        def __init__(self, read, write):
            pass

        async def __aenter__(self):
            raise RuntimeError("session enter boom")

        async def __aexit__(self, *exc_info):
            return False

    monkeypatch.setattr(client_module, "ClientSession", _BoomSession)

    with pytest.raises(RuntimeError, match="session enter boom"):
        await MCPClient.connect_sse("http://fake")

    assert transports[0].exited_ok, "session enter 失败仍必须退出传输层上下文"


@pytest.mark.asyncio
async def test_call_tool_after_close_does_not_reconnect(monkeypatch):
    """close() 之后 call_tool 不得重连/新建连接。"""
    transports, sessions = _install_fake_transport(monkeypatch)
    client = await MCPClient.connect_sse("http://fake")
    await client.close()

    with pytest.raises(RuntimeError, match="closed"):
        await client.call_tool("search_news", {"q": "x"})

    assert len(transports) == 1  # 没有复活新连接
    assert sessions[0].exited_ok
    assert client._session is None


@pytest.mark.asyncio
async def test_close_during_failed_call_does_not_reconnect(monkeypatch):
    """关闭恰好发生在 call_tool 失败处理之前：不得复活连接，原始错误上抛。"""
    transports, sessions = _install_fake_transport(monkeypatch)
    client = await MCPClient.connect_sse("http://fake")

    async def call_tool_then_raise(name, arguments=None):
        await client.close()
        raise ConnectionError("sse dropped")

    sessions[0].call_tool = call_tool_then_raise

    with pytest.raises(ConnectionError, match="sse dropped"):
        await client.call_tool("search_news", {"q": "x"})

    assert len(transports) == 1  # close 后不重连


@pytest.mark.asyncio
async def test_close_times_out_and_cancels_stalled_owner(monkeypatch):
    """owner 卡死(如正在重连)时,close 必须超时取消它,而不是拖住关闭流程。"""
    import contextlib

    _install_fake_transport(monkeypatch)
    client = await MCPClient.connect_sse("http://fake")

    client._owner_task.cancel()
    with contextlib.suppress(BaseException):
        await client._owner_task
    stalled = asyncio.create_task(asyncio.sleep(3600))
    client._owner_task = stalled
    monkeypatch.setattr(MCPClient, "_CLOSE_TIMEOUT", 0.05)

    await asyncio.wait_for(client.close(), timeout=1)

    assert stalled.cancelled()
    assert client._closed is True
