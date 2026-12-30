# coding=utf-8
"""NewsRadar Daemon — local server entry point (粘合层).

只负责组装：加载配置、连库、拉起各子系统对象、注册周期任务、编排启停
顺序。调度机制在 :mod:`daemon`，MCP 生命周期在 :mod:`agent.mcp.supervisor`，
抓取/同步 job 体在 :class:`news.crawler.Crawler`。

Usage::

    python main.py

The daemon runs until interrupted (SIGINT / SIGTERM).
"""

import sys
import signal
import asyncio
import logging
import threading
import uvicorn

from config import load_config
from storage.postgres import PostgreSQL
from web.app import create_app
from news.crawler import Crawler
from news.downloader import HostChannelPolicy
from agent.agent import ensure_default_agent
from agent.dialog_history import DialogHistory
from agent.factory import AgentFactory, load_base_prompt
from agent.mcp.supervisor import MCPSupervisor
from agent.redaction import Redactor
from storage.files import LocalStorage, S3Storage
from daemon import TaskScheduler
from news.distill_batch import load_batch_config, register_batch_job

_SHUTDOWN_TIMEOUT = 10  # seconds to wait for async tasks to finish


def _image_update_interval(config: dict) -> int | None:
    """ImageUpdate job interval in minutes (None when download_images=false)."""
    crawler_cfg = config.get("crawler", {})
    raw = crawler_cfg.get("download_images", True)
    if isinstance(raw, str):
        enabled = raw.strip().lower() in ("true", "1", "yes")
    else:
        enabled = bool(raw)
    if not enabled:
        return None
    return int(crawler_cfg.get("image_update_circle", 60))


def _mcp_server_cfgs(config: dict) -> list[dict]:
    """按两段 enabled 过滤出 supervisor 的子进程配置（news 与 weixin 独立）。"""
    cfgs = []
    news = config.get("mcp_server", {})
    if news.get("enabled"):
        cfgs.append({**news, "module": "agent.mcp.news_server"})
    weixin = config.get("mcp_weixin", {})
    if weixin.get("enabled"):
        cfgs.append({**weixin, "module": "agent.mcp.weixin_server"})
    return cfgs


class NewsRadarDaemon:
    """Orchestrates the local NewsRadar service."""

    def __init__(self, config_path: str = "config/config.yaml"):
        self.config = load_config(config_path)
        self.db = PostgreSQL(self.config["postgresql"])
        # times 模式定点时刻按 app.timezone 计（interval 模式不涉及时区）
        self._scheduler = TaskScheduler(
            timezone=self.config["app"]["timezone"])
        self._uvicorn_server = None
        self._agent_factory = None
        self._weixin_task = None
        self._supervisor = MCPSupervisor(_mcp_server_cfgs(self.config))
        self._host_channel_policy = HostChannelPolicy()

    # ── Database init (fast, synchronous) ────────────────────────

    def _init_database(self) -> None:
        """Connect to PostgreSQL and initialise schema."""
        print("[Startup] Connecting to PostgreSQL...")
        self.db.connect()
        self.db.init_schema()
        print("[Startup] PostgreSQL connected and schema ready.")

    # ── Jobs（业务逻辑在 Crawler / agent，这里只做接线） ─────────

    async def _crawl_job(self) -> dict:
        """Fetch news (with content) → save to PostgreSQL → retry failures."""
        crawler = Crawler(self.config, pg_db=self.db,
                          stop_event=self._scheduler.stop_event,
                          host_policy=self._host_channel_policy)

        def run():
            try:
                return crawler.crawl_cycle()
            finally:
                crawler.stop()

        return await self._scheduler.run_blocking(crawler, run)

    async def _sync_job(self) -> dict:
        """Sync cloud SQLite data into PostgreSQL."""
        crawler = Crawler(self.config, pg_db=self.db,
                          stop_event=self._scheduler.stop_event,
                          host_policy=self._host_channel_policy)

        def run():
            try:
                return crawler.sync_cycle()
            finally:
                crawler.stop()

        return await self._scheduler.run_blocking(crawler, run)

    async def _image_update_job(self) -> dict:
        """Lazy image update pipeline — fresh Crawler per round, always stopped."""
        crawler = Crawler(self.config, pg_db=self.db,
                          stop_event=self._scheduler.stop_event,
                          host_policy=self._host_channel_policy)

        def run():
            try:
                return crawler.update_images()
            finally:
                crawler.stop()

        return await self._scheduler.run_blocking(crawler, run)

    # ── Agent factory ────────────────────────────────────────────

    def _build_dialog_history(self) -> DialogHistory:
        storage_cfg = self.config.get("storage") or {}
        resources = storage_cfg.get("resource") or {}
        required = ("endpoint_url", "bucket_name",
                    "access_key_id", "secret_access_key")
        if all(resources.get(k) for k in required):
            blob_storage = S3Storage(resources)
        else:
            local = storage_cfg.get("local") or {}
            blob_storage = LocalStorage(local.get("data_path", "output"))
        agent_cfg = self.config.get("agent") or {}
        redaction_cfg = self.config.get("redaction") or {}
        blob_cfg = self.config.get("blob") or {}
        retention_cfg = self.config.get("retention") or {}
        redactor = Redactor(
            enabled=bool(redaction_cfg.get("enabled", True)),
            extra_patterns=redaction_cfg.get("patterns") or [],
        )
        return DialogHistory(
            self.db, redactor, blob_storage,
            outbox_dir=str(agent_cfg.get("dialog_history_outbox_dir")
                           or "data/dialog_history_outbox"),
            blob_threshold_tokens=int(
                blob_cfg.get("threshold_tokens", 8000)),
            user_id=str(agent_cfg.get("user_id") or "owner"),
            retention_message_days=int(
                retention_cfg.get("message_days", 365)),
            retention_tool_days=int(
                retention_cfg.get("tool_reasoning_days", 90)),
        )

    async def _agent_cleanup_job(self) -> dict:
        factory = getattr(self, "_agent_factory", None)
        dialog_history = getattr(factory, "dialog_history", None)
        if dialog_history is None:
            return {"skipped": True}
        return await dialog_history.cleanup_expired()

    async def _build_agent_factory(self, mcp_cfg: dict, base_prompt: str) -> AgentFactory:
        """构建 AgentFactory 并注册 MCP 工具。

        MCP 子进程已由 ``supervisor`` 拉起;工厂启动失败(如工具注册
        重试耗尽)时先回收子进程再抛出,避免留下占住端口的孤儿。
        """
        agent_cfg = self.config["agent"]
        deprecated = [k for k in (
            "window_size", "compress_threshold", "compress_target",
            "min_window", "compression_strategy") if k in agent_cfg]
        if deprecated:
            print("[Config] deprecated agent compression keys ignored by "
                  f"P2 context: {', '.join(deprecated)}")
        dialog_history = self._build_dialog_history()
        try:
            agent_factory = AgentFactory(
                agent_cfg["models"],
                self.db,
                mcp_cfg=mcp_cfg,
                mcp_weixin_cfg=self.config.get("mcp_weixin", {}),
                base_prompt=base_prompt,
                window_size=agent_cfg.get("window_size", 20),
                max_context_tokens=agent_cfg.get("max_context_tokens", 128000),
                compress_threshold=agent_cfg.get("compress_threshold", 0.7),
                compress_target=agent_cfg.get("compress_target", 0.5),
                min_window=agent_cfg.get("min_window", 2),
                timezone=self.config["app"]["timezone"],
                dialog_history=dialog_history,
                user_id=str(agent_cfg.get("user_id") or "owner"),
                facts_config=self.config.get("facts", {}),
                retrieval_config=self.config.get("retrieval", {}),
                session_handover_config=self.config.get("session_handover", {}),
                extraction_config=self.config.get("extraction", {}),
                context_config=self.config.get("context", {}),
            )
            await agent_factory.start()
            retrieval_embedding = getattr(
                getattr(agent_factory, "retrieval_service", None),
                "_embedding", None)
            print("[Agent] retrieval embedding: "
                  + ("enabled" if retrieval_embedding is not None
                     else "disabled (keyword-only)"))
        except BaseException:
            await self._supervisor.stop()
            raise
        return agent_factory

    # ── Run ──────────────────────────────────────────────────────

    async def run(self) -> None:
        """Main entry point.  Web starts first; data work is background."""
        print("\n" + "=" * 60)
        print("  NewsRadar Daemon — starting up")
        print("=" * 60 + "\n")

        # 1. Database init (fast, synchronous — must finish before web)
        self._init_database()

        # 2. Install signal handlers (set event, do NOT cancel tasks)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._handle_signal)

        base_prompt = load_base_prompt()
        mcp_cfg = self.config.get("mcp_server", {})

        # 3. 启动 MCP Server（SSE 模式）+ 构建 AgentFactory
        await self._supervisor.start()
        agent_factory = await self._build_agent_factory(mcp_cfg, base_prompt)
        self._agent_factory = agent_factory

        # 默认助手常驻包活：factory.default_agent/default_session_id/
        # default_lock 三端共享（web/微信/推送都持有 factory，单一事实源）
        await ensure_default_agent(agent_factory, self.db)
        print(f"[Startup] Default agent ready "
              f"(session={agent_factory.default_session_id})")

        # Optional personal WeChat channel. It uses the same AgentFactory and
        # PostgreSQL-backed sessions as the web chat.
        weixin_cfg = self.config.get("weixin", {})
        channel = None
        if weixin_cfg.get("enabled"):
            from agent.weixin import WeixinChannel

            channel = WeixinChannel(
                weixin_cfg,
                self.db,
                agent_factory,
                self.config["agent"],
            )
            self._weixin_task = asyncio.create_task(channel.run(), name="weixin")

        # 微信定时推送：agent 内部定时任务（spec 装配在 factory.start，
        # weixin_notify 走独立 MCP 子进程，不依赖 channel 引用）
        await agent_factory.start_task_runners()

        # 4. 创建 Web 应用（注册 Agent 路由）
        s3_config = self.config.get("storage", {}).get("resource", {})
        # web refetch 共享该 crawler:同样注入停止信号,关闭时批次不再开始
        crawler = Crawler(self.config, pg_db=self.db,
                          stop_event=self._scheduler.stop_event,
                          host_policy=self._host_channel_policy)
        app = create_app(self.db, s3_config, scheduler=self._scheduler,
                         crawler=crawler,
                         agent_config=self.config,
                         tool_registry=agent_factory.registry,
                         agent_factory=agent_factory,
                         base_prompt=base_prompt)
        web_task = asyncio.create_task(self._serve_web(app), name="web")

        # 5. 注册周期任务 + 起 worker/timer
        crawl_interval = self.config.get("crawler", {}).get("crawl_circle", 60)
        sync_interval = self.config.get("crawler", {}).get("sync_circle", 60)

        self._scheduler.register("Crawl", self._crawl_job, crawl_interval)
        self._scheduler.register("Sync", self._sync_job, sync_interval)
        self._scheduler.register("AgentCleanup", self._agent_cleanup_job, 1440)
        image_interval = _image_update_interval(self.config)
        if image_interval is not None:
            self._scheduler.register(
                "ImageUpdate", self._image_update_job, image_interval)
        batch_cfg = load_batch_config(self.config)
        if batch_cfg["enabled"]:
            batch_crawler = Crawler(self.config, pg_db=self.db,
                                    stop_event=self._scheduler.stop_event,
                                    host_policy=self._host_channel_policy)
            self._distill_lock = threading.Lock()
            register_batch_job(self._scheduler, self.config, self.db,
                               batch_crawler, lock=self._distill_lock,
                               stop_event=self._scheduler.stop_event)
        await self._scheduler.start()

        # 6. MCP 子进程看门狗(崩溃自动重启;两段都关时不注册)
        if _mcp_server_cfgs(self.config):
            asyncio.create_task(self._supervisor.watch(), name="mcp_watch")

        # 7. 启动即触发抓取和同步任务
        # await self._scheduler.trigger("Crawl")
        # await self._scheduler.trigger("Sync")

        # 8. Wait for shutdown signal
        shutdown_task = asyncio.create_task(
            self._scheduler.shutdown_event.wait(), name="shutdown_watcher"
        )

        print("[Daemon] Web server ready — background tasks running.")
        print("[Daemon] Press Ctrl+C to stop.\n")

        # 9. Wait for web failure or shutdown signal
        try:
            done, pending = await asyncio.wait(
                [web_task, shutdown_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if web_task in done and not self._scheduler.stop_event.is_set():
                exc = web_task.exception()
                if exc:
                    print(f"[Daemon] Web server failed: {exc}")
        except asyncio.CancelledError:
            pass

        # 10. Graceful shutdown
        await self._shutdown()

    def _handle_signal(self) -> None:
        """Signal handler — set the shutdown event."""
        if not self._scheduler.stop_event.is_set():
            self._scheduler.signal_stop()
            print("\n[Daemon] Shutdown signal received. Stopping...")

    # ── Shutdown ─────────────────────────────────────────────────

    async def _shutdown(self) -> None:
        """Graceful shutdown — stops uvicorn, cancels tasks, frees resources."""
        print("[Daemon] Shutting down...")

        # 1. Tell uvicorn to exit gracefully
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True

        # 2. 置位协作停止信号:worker 线程在安全边界退出,排队任务不再开始
        self._scheduler.signal_stop()

        # 3. Stop the WeChat long-poll before closing the AgentFactory or DB.
        weixin_task = getattr(self, "_weixin_task", None)
        if weixin_task is not None and not weixin_task.done():
            weixin_task.cancel()
            try:
                await weixin_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[Daemon] Weixin channel stop error (non-fatal): {e}")

        # 4. 停 agent 内部定时任务（报告 agent runner），再关工厂的共享
        # MCP 连接:其 owner 任务是长驻的,不先关会让下面的 gather 等满超时。
        if self._agent_factory is not None:
            try:
                await self._agent_factory.stop_task_runners()
            except Exception as e:
                print(f"[Daemon] Stop task runners error (non-fatal): {e}")
            try:
                await asyncio.wait_for(self._agent_factory.close(), timeout=5)
            except asyncio.TimeoutError:
                print("[Daemon] Agent factory close timed out.")

        # 5. 取消所有仍在运行的任务再等它们退出。uvicorn 的连接处理任务
        # (浏览器 WS / SSE 长连接)不归任何调度器管,只设 should_exit 不会被
        # 取消,会让关闭卡到超时——必须显式取消。
        all_tasks = [t for t in asyncio.all_tasks()
                     if t is not asyncio.current_task()]
        for task in all_tasks:
            if not task.done():
                task.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(*all_tasks, return_exceptions=True),
                timeout=_SHUTDOWN_TIMEOUT,
            )
        except asyncio.TimeoutError:
            stuck = [t.get_name() for t in all_tasks if not t.done()]
            print(f"[Daemon] Some async tasks did not stop in time: {stuck}")

        # 6. 停运行中 crawler → 等 job 落完 → 关线程池（不碰 DB）
        await self._scheduler.shutdown()

        # 7. Close MCP Server subprocess
        await self._supervisor.stop()

        # 8. Close database
        self.db.close()
        print("[Daemon] Shutdown complete.")

    # ── Web server ───────────────────────────────────────────────

    async def _serve_web(self, app) -> None:
        """Run the FastAPI application via uvicorn."""

        web_cfg = self.config.get("web", {})
        host = web_cfg.get("host", "0.0.0.0")
        port = web_cfg.get("port", 8000)

        config = uvicorn.Config(
            app, host=host, port=port, log_level="info",
            # 浏览器/SSE 长连接会让 uvicorn 无限期等下去,卡住整个关闭序列;
            # 3s 后强制断开,残留连接由下面的 _SHUTDOWN_TIMEOUT 兜底。
            timeout_graceful_shutdown=3,
            # DB 生命周期归 daemon(见 _init_database / _shutdown),不靠 web
            # lifespan。关闭时 _shutdown 会统一 cancel 所有任务,若 uvicorn 的
            # lifespan 任务被取消,Starlette 会上报 lifespan.shutdown.failed,
            # uvicorn 以 ERROR 打出一整段 CancelledError traceback。
            lifespan="off",
        )
        server = uvicorn.Server(config)
        self._uvicorn_server = server
        print(f"[Daemon] Web server starting on {host}:{port}")
        await server.serve()


# =========================================================================
# Entry point
# =========================================================================

if __name__ == "__main__":
    # 默认 WARNING(与 print 为主的 daemon 输出一致);各子系统日志按需
    # 单独开到 INFO,否则通道启动/轮询日志被 root 级别吞掉。
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("agent.weixin").setLevel(logging.INFO)
    try:
        daemon = NewsRadarDaemon()
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        print("\n[Daemon] Interrupted. Goodbye.")
        sys.exit(0)
    except Exception as e:
        print(f"\n[Daemon] Fatal error: {e}")
        sys.exit(1)
