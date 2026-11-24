"""NewsRadarDaemon 结构级回归测试。

`run()` 是完整 daemon 生命周期(DB/信号/Web/worker/timer),无法纯单元测试。
此处用源码级断言守护关键不变量。
"""
import asyncio
import inspect

import pytest


def test_run_starts_mcp_server():
    """回归:run() 必须启动 MCP Server。

    聊天室 per-session agent(_build_chat_agent) 经 AgentFactory.build 使用
    AgentFactory.start() 注册的 MCP 工具,故 daemon 启动时 MCP 必须已启动,
    否则首个聊天请求 MCP 连接失败。
    """
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run).splitlines()
    assert any("_start_mcp_server" in ln for ln in src), \
        "run() 必须调用 _start_mcp_server(聊天室 agent 依赖 MCP)"


def test_run_registers_mcp_watchdog():
    """回归:run() 必须注册 MCP 看门狗任务(子进程崩溃自动重启)。"""
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run)
    assert "_watch_mcp_server" in src, "run() 必须注册 MCP 看门狗任务"
    assert "mcp_watch" in src, "看门狗任务必须命名为 mcp_watch"


class _FakeMCPProc:
    """假子进程:exit() 后 wait() 返回一次,再次 wait 重新阻塞。"""

    def __init__(self):
        self._exit = asyncio.Event()

    def exit(self):
        self._exit.set()

    async def wait(self):
        await self._exit.wait()
        self._exit.clear()
        return 0


def _watch_daemon(proc):
    from main import NewsRadarDaemon
    daemon = object.__new__(NewsRadarDaemon)
    daemon.config = {"mcp_server": {"enabled": True}}
    daemon._shutdown_event = asyncio.Event()
    daemon._mcp_server_proc = proc
    return daemon


@pytest.mark.asyncio
async def test_watch_restarts_after_exit(monkeypatch):
    """子进程退出且未关闭 -> 延迟 2s 后重启一次。"""
    proc = _FakeMCPProc()
    daemon = _watch_daemon(proc)
    starts, sleeps = [], []

    async def fake_start(cfg):
        starts.append(cfg)

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(daemon, "_start_mcp_server", fake_start)
    monkeypatch.setattr(daemon, "_sleep_or_shutdown", fake_sleep)

    task = asyncio.create_task(daemon._watch_mcp_server())
    proc.exit()
    for _ in range(100):
        await asyncio.sleep(0)
        if starts:
            break
    assert len(starts) == 1 and starts[0] is daemon.config["mcp_server"]
    assert 2.0 in sleeps, "重启前必须有延迟,防重启风暴"
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_watch_does_not_restart_after_shutdown(monkeypatch):
    """关闭已置位 -> 不重启。"""
    proc = _FakeMCPProc()
    daemon = _watch_daemon(proc)
    daemon._shutdown_event.set()
    starts = []

    async def fake_start(cfg):
        starts.append(cfg)

    monkeypatch.setattr(daemon, "_start_mcp_server", fake_start)

    proc.exit()
    await asyncio.wait_for(daemon._watch_mcp_server(), timeout=1)
    assert starts == []


@pytest.mark.asyncio
async def test_watch_survives_restart_failure(monkeypatch, capsys):
    """重启抛错 -> 显式打印并继续循环,下一次退出仍会重启。"""
    proc = _FakeMCPProc()
    daemon = _watch_daemon(proc)
    first_attempt = asyncio.Event()
    second_attempt = asyncio.Event()

    async def fake_start(cfg):
        if not first_attempt.is_set():
            first_attempt.set()
            raise RuntimeError("port not ready")
        second_attempt.set()

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr(daemon, "_start_mcp_server", fake_start)
    monkeypatch.setattr(daemon, "_sleep_or_shutdown", fake_sleep)

    task = asyncio.create_task(daemon._watch_mcp_server())
    proc.exit()
    await asyncio.wait_for(first_attempt.wait(), timeout=1)
    proc.exit()
    await asyncio.wait_for(second_attempt.wait(), timeout=1)
    assert "MCP Server restart failed" in capsys.readouterr().out
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def test_daemon_registers_memory_extract_timer():
    """回归: run() 必须注册 MemoryExtract Timer/Worker。

    否则 memory_extract_interval_minutes 成为死配置,记忆提炼任务永不运行。
    """
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run)
    assert "MemoryExtract" in src, "run() 必须注册 MemoryExtract worker/timer"
    assert "memory_extract_interval_minutes" in src, \
        "run() 定时器必须使用 agent.memory_extract_interval_minutes"


def test_run_builds_factory_self_registry():
    """回归:main.py 不再手工建 registry,registry 由工厂自建并经 start() 注册 MCP 工具。"""
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run)
    assert "setup_builtin_tools" not in src, "registry 应由 AgentFactory 自建,main 不再手工建"
    assert "await agent_factory.start()" in src, "共享 MCP 注册应由 start() 完成"
    assert "agent_factory.registry" in src, "registry 应经工厂 property 暴露给 app"
