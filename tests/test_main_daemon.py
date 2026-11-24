"""NewsRadarDaemon 结构级回归测试。

`run()` 是完整 daemon 生命周期(DB/信号/Web/worker/timer),无法纯单元测试。
此处用源码级断言守护关键不变量。
"""
import inspect


def test_run_starts_mcp_server():
    """回归:run() 必须启动 MCP Server。

    聊天室 per-session agent(_build_chat_agent) 调 create_agent(register_mcp=True)
    会连接 MCP Server,故 daemon 启动时 MCP 必须已启动,否则首个聊天请求 MCP 连接失败。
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
