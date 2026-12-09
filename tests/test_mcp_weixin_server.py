"""agent.mcp.weixin_server — weixin_notify MCP 工具测试。"""

import asyncio
import sys

import pytest

import agent.mcp.weixin_server as srv
from agent.weixin import IlinkError


def _set_cfg(cfg):
    saved = srv._weixin_cfg
    srv._weixin_cfg = cfg

    def restore():
        srv._weixin_cfg = saved

    return restore


def test_weixin_notify_pushes(monkeypatch):
    import agent.weixin as weixin_mod

    calls = []

    async def fake_push(cfg, text):
        calls.append((cfg, text))
        return 1

    monkeypatch.setattr(weixin_mod, "push_text_to_owner", fake_push)
    restore = _set_cfg({"enabled": True, "account_file": "x"})
    try:
        out = asyncio.run(srv.weixin_notify("报告全文"))
    finally:
        restore()

    assert out == "已推送（分片自动处理）"
    assert calls == [({"enabled": True, "account_file": "x"}, "报告全文")]


def test_weixin_notify_error_returns_error_text(monkeypatch):
    import agent.weixin as weixin_mod

    async def fake_push(cfg, text):
        raise IlinkError("微信通道已停用")

    monkeypatch.setattr(weixin_mod, "push_text_to_owner", fake_push)
    restore = _set_cfg({"enabled": True})
    try:
        out = asyncio.run(srv.weixin_notify("报告全文"))
    finally:
        restore()

    assert out.startswith("[Error]")
    assert "停用" in out


def test_weixin_notify_disabled_returns_error(monkeypatch):
    import agent.weixin as weixin_mod

    async def fake_push(cfg, text):
        raise AssertionError("停用时不触达推送")

    monkeypatch.setattr(weixin_mod, "push_text_to_owner", fake_push)
    restore = _set_cfg({"enabled": False})
    try:
        out = asyncio.run(srv.weixin_notify("报告全文"))
    finally:
        restore()

    assert out == "[Error] 微信通道已停用"


def test_main_overrides_host_and_port(monkeypatch):
    """CLI --host/--port 必须覆盖 FastMCP 构造默认值并打印实际绑定。"""
    monkeypatch.setattr(srv, "init_db", lambda path: None)
    monkeypatch.setattr(srv.mcp, "run", lambda transport: None)
    monkeypatch.setattr(sys, "argv", [
        "weixin_server", "--transport", "sse",
        "--host", "127.0.0.2", "--port", "9002",
    ])

    srv.main()

    assert srv.mcp.settings.host == "127.0.0.2"
    assert srv.mcp.settings.port == 9002
