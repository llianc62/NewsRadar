"""NewsRadarDaemon 结构级回归测试。

`run()` 是完整 daemon 生命周期(DB/信号/Web/worker/timer),无法纯单元测试。
此处用源码级断言守护关键不变量。
"""
import asyncio
import inspect
import threading
from unittest.mock import MagicMock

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


def test_uvicorn_lifespan_disabled():
    """回归:daemon 关闭时统一 cancel 任务,若 uvicorn 的 lifespan 任务被
    cancel,Starlette 会报 lifespan.shutdown.failed,uvicorn 打 ERROR traceback。
    DB 生命周期归 daemon,web lifespan 不需要。"""
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon._serve_web)
    assert 'lifespan="off"' in src, "uvicorn lifespan 必须关闭,否则关闭时报 CancelledError"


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
    src = (
        inspect.getsource(NewsRadarDaemon.run)
        + inspect.getsource(NewsRadarDaemon._build_agent_factory)
    )
    assert "setup_builtin_tools" not in src, "registry 应由 AgentFactory 自建,main 不再手工建"
    assert "await agent_factory.start()" in src, "共享 MCP 注册应由 start() 完成"
    assert "agent_factory.registry" in src, "registry 应经工厂 property 暴露给 app"


def _daemon_with_agent_config():
    from main import NewsRadarDaemon

    daemon = object.__new__(NewsRadarDaemon)
    daemon.db = MagicMock()
    daemon.config = {"agent": {
        "models": {"default": {}},
        "window_size": 20,
        "max_context_tokens": 128000,
        "compress_threshold": 0.7,
        "compress_target": 0.5,
        "min_window": 2,
        "recall_max_chars": 6000,
    }}
    return daemon


@pytest.mark.asyncio
async def test_factory_start_failure_stops_mcp_child(monkeypatch):
    """工厂 start() 失败(如工具注册重试耗尽)-> 必须回收已拉起的 MCP 子进程。"""
    daemon = _daemon_with_agent_config()
    stopped = []

    async def fake_stop():
        stopped.append(True)

    monkeypatch.setattr(daemon, "_stop_mcp_server", fake_stop)

    class _FailingFactory:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            raise RuntimeError("register failed")

    monkeypatch.setattr("main.AgentFactory", _FailingFactory)

    with pytest.raises(RuntimeError, match="register failed"):
        await daemon._build_agent_factory({"enabled": True}, "")

    assert stopped == [True], "start 失败必须回收已拉起的 MCP 子进程,不留孤儿"


def _bare_daemon():
    """object.__new__ 构造的 daemon:只填充 _shutdown 依赖的属性。"""
    from main import NewsRadarDaemon

    daemon = object.__new__(NewsRadarDaemon)
    daemon._uvicorn_server = None
    daemon._bg_tasks = []
    daemon._mcp_server_proc = None
    daemon._executor = MagicMock()
    daemon._agent_factory = None
    daemon.db = MagicMock()
    daemon._stop_event = threading.Event()
    daemon._job_done = threading.Event()
    daemon._job_done.set()          # 空闲 → 关闭时不等待
    daemon._jobs_lock = threading.Lock()
    daemon._jobs_running = 0
    daemon._active_crawlers = set()
    return daemon


@pytest.mark.asyncio
async def test_shutdown_closes_agent_factory(monkeypatch):
    """关闭时必须先关工厂的共享 MCP 连接,否则 owner 任务拖满 shutdown 超时。"""
    daemon = _bare_daemon()
    closed = []

    class _FakeFactory:
        async def close(self):
            closed.append(True)

    daemon._agent_factory = _FakeFactory()

    async def fake_stop():
        pass

    monkeypatch.setattr(daemon, "_stop_mcp_server", fake_stop)

    await daemon._shutdown()

    assert closed == [True], "shutdown 必须先 close() 工厂共享 MCP 连接"


@pytest.mark.asyncio
async def test_shutdown_order_stop_signal_then_crawler_then_db(monkeypatch):
    """关闭顺序:stop_event.set → crawler.stop → db.close（且 crawler.stop 前已置位）。"""
    daemon = _bare_daemon()
    order = []

    class _FakeCrawler:
        def stop(self):
            assert daemon._stop_event.is_set(), "crawler.stop 前必须已置位停止信号"
            order.append("crawler.stop")

    daemon._active_crawlers = {_FakeCrawler()}
    daemon._executor = MagicMock()
    daemon._executor.shutdown.side_effect = lambda **kw: order.append("executor.shutdown")

    class _FakeDB:
        def close(self):
            order.append("db.close")

    daemon.db = _FakeDB()

    async def fake_stop_mcp():
        order.append("mcp.stop")

    monkeypatch.setattr(daemon, "_stop_mcp_server", fake_stop_mcp)

    await daemon._shutdown()

    assert daemon._stop_event.is_set()
    assert order == ["crawler.stop", "executor.shutdown", "mcp.stop", "db.close"]


@pytest.mark.asyncio
async def test_shutdown_waits_for_running_job_before_db_close(monkeypatch):
    """job 在跑 → 关闭先等它收尾(persist 落完)再关 DB。"""
    daemon = _bare_daemon()
    daemon._job_done.clear()          # 有 job 在跑
    order = []

    def finish():
        order.append("job_done")
        daemon._job_done.set()

    threading.Timer(0.15, finish).start()

    class _DB:
        def close(self):
            order.append("db.close")

    daemon.db = _DB()

    async def fake_stop():
        pass

    monkeypatch.setattr(daemon, "_stop_mcp_server", fake_stop)

    await daemon._shutdown()

    assert order == ["job_done", "db.close"]


@pytest.mark.asyncio
async def test_shutdown_drain_is_bounded(monkeypatch, capsys):
    """job 永不收尾 → 等满 _DRAIN_TIMEOUT 后告警继续，不能无限阻塞。"""
    import main
    import time

    monkeypatch.setattr(main, "_DRAIN_TIMEOUT", 0.2)
    daemon = _bare_daemon()
    daemon._job_done.clear()

    async def fake_stop():
        pass

    monkeypatch.setattr(daemon, "_stop_mcp_server", fake_stop)

    started = time.monotonic()
    await daemon._shutdown()
    elapsed = time.monotonic() - started

    assert elapsed < 2, "drain 必须有上界"
    assert "Job still running" in capsys.readouterr().out
