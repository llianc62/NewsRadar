"""NewsRadarDaemon 结构级回归测试。

`run()` 是完整 daemon 生命周期(DB/信号/Web/worker/timer),无法纯单元测试。
此处用源码级断言守护关键不变量;关停顺序的可执行断言见
test_daemon_scheduler.py / test_mcp_supervisor.py。
"""
import asyncio
import inspect
import threading
from unittest.mock import MagicMock

import pytest


# ── 结构断言 ────────────────────────────────────────────────────

def test_run_starts_mcp_server():
    """回归:run() 必须启动 MCP Server。

    聊天室 per-session agent 经 AgentFactory.build 使用 AgentFactory.start()
    注册的 MCP 工具,故 daemon 启动时 MCP 必须已启动,否则首个聊天请求
    MCP 连接失败。
    """
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run).splitlines()
    assert any("_supervisor.start()" in ln for ln in src), \
        "run() 必须启动 MCP supervisor(聊天室 agent 依赖 MCP)"


def test_run_registers_mcp_watchdog():
    """回归:run() 必须注册 MCP 看门狗任务(子进程崩溃自动重启)。"""
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run)
    assert "_supervisor.watch" in src, "run() 必须注册 MCP 看门狗任务"
    assert "mcp_watch" in src, "看门狗任务必须命名为 mcp_watch"


def test_uvicorn_lifespan_disabled():
    """回归:daemon 关闭时统一 cancel 任务,若 uvicorn 的 lifespan 任务被
    cancel,Starlette 会报 lifespan.shutdown.failed,uvicorn 打 ERROR traceback。
    DB 生命周期归 daemon,web lifespan 不需要。"""
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon._serve_web)
    assert 'lifespan="off"' in src, "uvicorn lifespan 必须关闭,否则关闭时报 CancelledError"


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


# ── _build_agent_factory ────────────────────────────────────────

def _daemon_with_agent_config():
    from main import NewsRadarDaemon

    daemon = object.__new__(NewsRadarDaemon)
    daemon.db = MagicMock()
    daemon._supervisor = _FakeSupervisor()
    daemon.config = {"app": {"timezone": "Asia/Shanghai"},
                     "agent": {
        "models": {"default": {}},
        "window_size": 20,
        "max_context_tokens": 128000,
        "compress_threshold": 0.7,
        "compress_target": 0.5,
        "min_window": 2,
    }}
    return daemon


@pytest.mark.asyncio
async def test_factory_start_failure_stops_mcp_child(monkeypatch):
    """工厂 start() 失败(如工具注册重试耗尽)-> 必须回收已拉起的 MCP 子进程。"""
    daemon = _daemon_with_agent_config()
    stopped = []

    async def fake_stop():
        stopped.append(True)

    daemon._supervisor.stop = fake_stop

    class _FailingFactory:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            raise RuntimeError("register failed")

    monkeypatch.setattr("main.AgentFactory", _FailingFactory)

    with pytest.raises(RuntimeError, match="register failed"):
        await daemon._build_agent_factory({"enabled": True}, "")

    assert stopped == [True], "start 失败必须回收已拉起的 MCP 子进程,不留孤儿"


# ── _shutdown（main 层的关停顺序） ─────────────────────────────

class _FakeScheduler:
    """main._shutdown 只依赖这两个方法。"""

    def signal_stop(self):
        pass

    async def shutdown(self):
        pass


class _FakeSupervisor:
    async def stop(self):
        pass


class _FakeFactory:
    async def close(self):
        pass


def _bare_daemon():
    from main import NewsRadarDaemon

    daemon = object.__new__(NewsRadarDaemon)
    daemon._uvicorn_server = None
    daemon._agent_factory = None
    daemon._scheduler = _FakeScheduler()
    daemon._supervisor = _FakeSupervisor()
    daemon.db = MagicMock()
    return daemon


@pytest.mark.asyncio
async def test_shutdown_closes_agent_factory(monkeypatch):
    """关闭时必须先关工厂的共享 MCP 连接,否则 owner 任务拖满 shutdown 超时。"""
    daemon = _bare_daemon()
    closed = []

    class _FakeFactoryClose:
        async def close(self):
            closed.append(True)

    daemon._agent_factory = _FakeFactoryClose()
    await daemon._shutdown()

    assert closed == [True], "shutdown 必须先 close() 工厂共享 MCP 连接"


@pytest.mark.asyncio
async def test_shutdown_order_scheduler_then_mcp_then_db(monkeypatch):
    """关闭顺序:scheduler.shutdown → supervisor.stop → db.close。"""
    daemon = _bare_daemon()
    order = []

    daemon._scheduler.shutdown = _OrderedShutdown(order)
    daemon._supervisor.stop = _append_order(order, "mcp.stop")

    class _DB:
        def close(self):
            order.append("db.close")

    daemon.db = _DB()

    await daemon._shutdown()

    assert order == ["scheduler.shutdown", "mcp.stop", "db.close"]


def _OrderedShutdown(order):
    async def shutdown():
        order.append("scheduler.shutdown")
    return shutdown


def _append_order(order, label):
    async def _fn():
        order.append(label)
    return _fn

# ── 微信定时推送（agent 内部定时任务接线） ─────────────────────

def test_weixin_notify_old_path_removed():
    """旧链路（scheduler 注册 + WeixinNewsNotifier）必须整体删除。"""
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon)
    assert "_register_weixin_notify" not in src
    assert "WeixinNewsNotifier" not in src


def test_run_starts_task_runners():
    """run() 必须拉起 spec 定时任务循环。"""
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run)
    assert "start_task_runners" in src, "spec 定时任务循环必须拉起"


def test_shutdown_stops_task_runners():
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon._shutdown)
    assert "stop_task_runners" in src, "关闭时必须停定时任务循环"


def _mcp_configs(news_enabled: bool, weixin_enabled: bool) -> dict:
    return {
        "mcp_server": {"enabled": news_enabled, "transport": "sse",
                       "host": "127.0.0.1", "port": 8001},
        "mcp_weixin": {"enabled": weixin_enabled, "transport": "sse",
                       "host": "127.0.0.1", "port": 8002},
    }


def test_supervisor_gets_both_server_cfgs():
    """两段都开 -> news + weixin 两个子进程。"""
    from main import _mcp_server_cfgs

    cfgs = _mcp_server_cfgs(_mcp_configs(True, True))
    assert [c["module"] for c in cfgs] == [
        "agent.mcp.news_server", "agent.mcp.weixin_server"]
    assert [c["port"] for c in cfgs] == [8001, 8002]


def test_weixin_disabled_skips_weixin_server_cfg():
    """微信关 -> 只拉 news（weixin_notify 不注册）。"""
    from main import _mcp_server_cfgs

    cfgs = _mcp_server_cfgs(_mcp_configs(True, False))
    assert [c["module"] for c in cfgs] == ["agent.mcp.news_server"]


def test_news_mcp_disabled_keeps_weixin_server_cfg():
    """MCP 层关而微信开 -> weixin server 照常跑。"""
    from main import _mcp_server_cfgs

    cfgs = _mcp_server_cfgs(_mcp_configs(False, True))
    assert [c["module"] for c in cfgs] == ["agent.mcp.weixin_server"]


class _RunNowScheduler:
    """最小 scheduler：run_blocking 用 to_thread 真在 worker 线程里执行 work。"""

    def __init__(self):
        self.stop_event = threading.Event()
        self.seen = []

    async def run_blocking(self, crawler, work):
        self.seen.append(crawler)
        return await asyncio.to_thread(work)


def _job_daemon():
    from main import NewsRadarDaemon
    from news.downloader import HostChannelPolicy

    daemon = object.__new__(NewsRadarDaemon)
    daemon.config = {}
    daemon.db = MagicMock()
    daemon._scheduler = _RunNowScheduler()
    daemon._host_channel_policy = HostChannelPolicy()
    return daemon


@pytest.mark.asyncio
async def test_crawl_job_stops_fresh_crawler_each_run(monkeypatch):
    events = []
    created = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)
            self.cycle_tid = None
            self.stop_tid = None
            events.append("init")

        def crawl_cycle(self):
            events.append("cycle")
            self.cycle_tid = threading.get_ident()
            return {"success": True, "summary": "ok", "count": 1}

        def stop(self):
            events.append("stop")
            self.stop_tid = threading.get_ident()

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    loop_tid = threading.get_ident()

    first = await daemon._crawl_job()
    second = await daemon._crawl_job()

    assert first == second == {"success": True, "summary": "ok", "count": 1}
    assert events == ["init", "cycle", "stop", "init", "cycle", "stop"]
    assert len(created) == 2 and created[0] is not created[1]
    assert daemon._scheduler.seen == created
    for cr in created:
        assert cr.stop_tid == cr.cycle_tid, "stop() 必须在 worker 线程执行"
        assert cr.stop_tid != loop_tid, "stop() 不得在 event loop 线程执行"


@pytest.mark.asyncio
async def test_sync_job_stops_fresh_crawler_each_run(monkeypatch):
    events = []
    created = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)
            self.cycle_tid = None
            self.stop_tid = None
            events.append("init")

        def sync_cycle(self):
            events.append("cycle")
            self.cycle_tid = threading.get_ident()
            return {"success": True, "summary": "ok", "count": 0}

        def stop(self):
            events.append("stop")
            self.stop_tid = threading.get_ident()

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    loop_tid = threading.get_ident()

    await daemon._sync_job()

    assert events == ["init", "cycle", "stop"]
    assert daemon._scheduler.seen == created
    assert created[0].stop_tid == created[0].cycle_tid
    assert created[0].stop_tid != loop_tid


@pytest.mark.asyncio
async def test_crawl_job_stops_crawler_when_cycle_raises(monkeypatch):
    stopped = []
    created = []
    cycle_tid = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)

        def crawl_cycle(self):
            cycle_tid.append(threading.get_ident())
            raise RuntimeError("boom")

        def stop(self):
            stopped.append(threading.get_ident())

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    loop_tid = threading.get_ident()

    with pytest.raises(RuntimeError, match="boom"):
        await daemon._crawl_job()

    assert daemon._scheduler.seen == created
    assert stopped == cycle_tid
    assert stopped != [loop_tid]


@pytest.mark.asyncio
async def test_sync_job_stops_crawler_when_cycle_raises(monkeypatch):
    stopped = []
    created = []
    cycle_tid = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)

        def sync_cycle(self):
            cycle_tid.append(threading.get_ident())
            raise RuntimeError("boom")

        def stop(self):
            stopped.append(threading.get_ident())

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    loop_tid = threading.get_ident()

    with pytest.raises(RuntimeError, match="boom"):
        await daemon._sync_job()

    assert daemon._scheduler.seen == created
    assert stopped == cycle_tid
    assert stopped != [loop_tid]


# ── ImageUpdate job（lazy 图片更新） ────────────────────────────

def test_image_update_interval():
    from main import _image_update_interval

    assert _image_update_interval({"crawler": {
        "download_images": False, "image_update_circle": 60}}) is None
    assert _image_update_interval({"crawler": {
        "download_images": True, "image_update_circle": 20}}) == 20
    assert _image_update_interval({"crawler": {}}) == 60
    assert _image_update_interval({"crawler": {
        "download_images": "false", "image_update_circle": 60}}) is None


def test_run_registers_image_update_only_when_enabled():
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run)
    assert '_image_update_interval(self.config)' in src
    assert '"ImageUpdate"' in src
    nested = src.split('"ImageUpdate"', 1)[1]
    before = src.split('"ImageUpdate"', 1)[0]
    assert "is not None" in before[-200:]


@pytest.mark.asyncio
async def test_image_update_job_runs_and_stops_fresh_crawler(monkeypatch):
    events = []
    created = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)
            self.update_tid = None
            self.stop_tid = None
            events.append("init")

        def update_images(self):
            events.append("update")
            self.update_tid = threading.get_ident()
            return {"scanned": 1}

        def stop(self):
            events.append("stop")
            self.stop_tid = threading.get_ident()

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    loop_tid = threading.get_ident()

    first = await daemon._image_update_job()
    second = await daemon._image_update_job()

    assert first == second == {"scanned": 1}
    assert events == ["init", "update", "stop", "init", "update", "stop"]
    assert len(created) == 2 and created[0] is not created[1]
    assert daemon._scheduler.seen == created
    for cr in created:
        assert cr.stop_tid == cr.update_tid
        assert cr.stop_tid != loop_tid


@pytest.mark.asyncio
async def test_image_update_job_stops_crawler_when_update_raises(monkeypatch):
    stopped = []
    created = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)

        def update_images(self):
            raise RuntimeError("boom")

        def stop(self):
            stopped.append(threading.get_ident())

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()

    with pytest.raises(RuntimeError, match="boom"):
        await daemon._image_update_job()

    assert daemon._scheduler.seen == created
    assert len(stopped) == 1 and stopped[0] != threading.get_ident()


# ── grab-one --images ───────────────────────────────────────────

def test_grab_one_keeps_with_image_flag_and_immediate_call(monkeypatch):
    from typer.testing import CliRunner
    from cli import app
    from cli.grab import grab_one
    from news.crawler import OutputStyle

    assert "with_image" in inspect.signature(grab_one).parameters

    calls = {}

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            pass

        def fetch(self, url, output_style, with_content=True):
            calls["fetch"] = (url, output_style, with_content)

        def update_images(self, article_urls=None, force=False,
                          image_storage=None):
            calls["update"] = (
                list(article_urls or []), force, image_storage)
            return {"scanned": 1, "downloaded": 1}

        def close(self):
            calls["close"] = True

    monkeypatch.setattr("cli.grab.Crawler", _FakeCrawler)
    monkeypatch.setattr(
        "cli.grab.load_config",
        lambda path: {"storage": {
            "local": {"data_path": "output"},
            "resource": {
                "endpoint_url": "http://localhost:9000",
                "bucket_name": "newsradar",
                "access_key_id": "ak",
                "secret_access_key": "sk",
            },
        }})

    result = CliRunner().invoke(app, [
        "grab-one", "https://e.com/a?utm_source=x",
        "-o", "postgresql", "--images",
    ])
    assert result.exit_code == 0, result.output
    assert calls["fetch"] == (
        "https://e.com/a?utm_source=x", OutputStyle.POSTGRESQL, True)
    assert calls["update"][0] == ["https://e.com/a"]
    assert calls["update"][1] is True
    assert calls["update"][2] is None
    from storage.files import LocalStorage
    assert not isinstance(calls["update"][2], LocalStorage)
    assert calls["close"] is True


@pytest.mark.asyncio
async def test_daemon_rounds_do_not_poison_shared_stop_event(monkeypatch):
    """Crawler.stop() in one round must not set scheduler.stop_event."""
    from news.crawler import Crawler

    class _RoundCrawler(Crawler):
        def crawl_cycle(self):
            self._get_main_downloader()
            return {"success": True, "summary": "ok", "count": 0}

        def update_images(self):
            self._get_image_downloader()
            return {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}

    monkeypatch.setattr("main.Crawler", _RoundCrawler)
    daemon = _job_daemon()
    daemon.config = {
        "app": {"timezone": "Asia/Shanghai"},
        "crawler": {"max_workers": 1, "image_max_workers": 1},
        "storage": {"local": {"data_path": "output"}},
    }
    await daemon._crawl_job()
    await daemon._image_update_job()
    await daemon._crawl_job()
    await daemon._image_update_job()
    assert daemon._scheduler.stop_event.is_set() is False
    assert len(daemon._scheduler.seen) == 4
    assert all(c._main_downloader is None and c._image_downloader is None
               for c in daemon._scheduler.seen)


@pytest.mark.asyncio
async def test_daemon_shares_host_policy_across_jobs(monkeypatch):
    from news.downloader import HostChannelPolicy
    captured = []

    class _FakeCrawler:
        def __init__(self, *a, **kw):
            captured.append(kw.get("host_policy"))

        def crawl_cycle(self):
            return {"success": True, "summary": "ok", "count": 0}

        def sync_cycle(self):
            return {"success": True, "summary": "ok", "count": 0}

        def update_images(self):
            return {"scanned": 0}

        def stop(self):
            pass

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    await daemon._crawl_job()
    await daemon._sync_job()
    await daemon._image_update_job()
    assert len(captured) == 3
    assert captured[0] is daemon._host_channel_policy
    assert captured[1] is captured[0] and captured[2] is captured[0]


def test_run_wires_web_and_batch_crawlers_to_shared_policy():
    from main import NewsRadarDaemon
    init_src = inspect.getsource(NewsRadarDaemon.__init__)
    assert "HostChannelPolicy()" in init_src
    run_src = inspect.getsource(NewsRadarDaemon.run)
    assert run_src.count("host_policy=self._host_channel_policy") >= 2
    assert "crawler = Crawler(" in run_src and "batch_crawler = Crawler(" in run_src
