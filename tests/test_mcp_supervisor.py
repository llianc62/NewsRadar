"""agent.mcp.supervisor.MCPSupervisor 单元测试。

覆盖多进程启动、看门狗行为（崩溃重启 / 关停不重启 / 重启失败继续循环）与 stop。
"""
import asyncio

import pytest

import agent.mcp.supervisor as sup
from agent.mcp.supervisor import MCPSupervisor

NEWS_MODULE = "agent.mcp.news_server"
WEIXIN_MODULE = "agent.mcp.weixin_server"


class _FakeMCPProc:
    """假子进程:exit() 后 wait() 返回一次,再次 wait 重新阻塞。"""

    def __init__(self):
        self._exit = asyncio.Event()
        self._terminated = False
        self._killed = False

    def exit(self):
        self._exit.set()

    async def wait(self):
        await self._exit.wait()
        self._exit.clear()
        return 0

    def terminate(self):
        self._terminated = True

    def kill(self):
        self._killed = True


def _cfg(module=NEWS_MODULE, port=8001):
    return {"module": module, "enabled": True, "transport": "sse",
            "host": "127.0.0.1", "port": port}


def _mk_supervisor(proc, cfg=None):
    cfg = cfg or _cfg()
    s = MCPSupervisor([cfg])
    s._procs[cfg["module"]] = proc
    return s


@pytest.mark.asyncio
async def test_watch_restarts_after_exit(monkeypatch):
    """子进程退出且未关闭 -> 延迟后重启一次。"""
    proc = _FakeMCPProc()
    s = _mk_supervisor(proc)
    starts = []

    async def fake_start(module, cfg):
        starts.append((module, cfg))
        return _FakeMCPProc()

    monkeypatch.setattr(sup, "start_mcp_server", fake_start)
    monkeypatch.setattr(sup, "_RESTART_DELAY", 0.01)

    task = asyncio.create_task(s.watch())
    proc.exit()
    for _ in range(200):
        await asyncio.sleep(0.005)
        if starts:
            break
    assert len(starts) == 1
    assert starts[0] == (NEWS_MODULE, s._cfgs[0])
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_watch_does_not_restart_after_close(monkeypatch):
    """已关闭 -> 不重启。"""
    proc = _FakeMCPProc()
    s = _mk_supervisor(proc)
    s._closed = True
    starts = []

    async def fake_start(module, cfg):
        starts.append(module)

    monkeypatch.setattr(sup, "start_mcp_server", fake_start)

    proc.exit()
    await asyncio.wait_for(s.watch(), timeout=1)
    assert starts == []


@pytest.mark.asyncio
async def test_watch_survives_restart_failure(monkeypatch, capsys):
    """重启抛错 -> 显式打印并继续循环,下一次退出仍会重启。"""
    proc = _FakeMCPProc()
    s = _mk_supervisor(proc)
    first_attempt = asyncio.Event()
    second_attempt = asyncio.Event()

    async def fake_start(module, cfg):
        if not first_attempt.is_set():
            first_attempt.set()
            raise RuntimeError("port not ready")
        second_attempt.set()
        return _FakeMCPProc()

    monkeypatch.setattr(sup, "start_mcp_server", fake_start)
    monkeypatch.setattr(sup, "_RESTART_DELAY", 0.01)

    task = asyncio.create_task(s.watch())
    proc.exit()
    await asyncio.wait_for(first_attempt.wait(), timeout=1)
    proc.exit()
    await asyncio.wait_for(second_attempt.wait(), timeout=1)
    assert "restart failed" in capsys.readouterr().out
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_start_disabled_is_noop():
    s = MCPSupervisor([{"module": NEWS_MODULE, "enabled": False}])
    await s.start()
    assert s._procs == {}


@pytest.mark.asyncio
async def test_stop_terminates_proc():
    proc = _FakeMCPProc()
    s = _mk_supervisor(proc)
    await s.stop()
    assert proc._terminated
    assert s._procs == {}
    assert s._closed


@pytest.mark.asyncio
async def test_start_launches_each_enabled_server(monkeypatch):
    """多 server：按 cfgs 逐个拉起，stop 逐个关停。"""
    procs = {NEWS_MODULE: _FakeMCPProc(), WEIXIN_MODULE: _FakeMCPProc()}
    calls = []

    async def fake_start(module, cfg):
        calls.append((module, cfg))
        return procs[module]

    monkeypatch.setattr(sup, "start_mcp_server", fake_start)
    cfgs = [_cfg(NEWS_MODULE, 8001), _cfg(WEIXIN_MODULE, 8002)]
    s = MCPSupervisor(cfgs)

    await s.start()
    assert calls == [(NEWS_MODULE, cfgs[0]), (WEIXIN_MODULE, cfgs[1])]
    assert s._procs == procs

    await s.stop()
    assert procs[NEWS_MODULE]._terminated
    assert procs[WEIXIN_MODULE]._terminated
