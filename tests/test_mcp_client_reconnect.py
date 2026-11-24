"""Tests for MCPClient 自愈重连（连接级失败重连 + 重试一次）。

不联网：全部用可编程 FakeSession + monkeypatch ``MCPClient._connect``。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent.mcp.client import MCPClient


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
