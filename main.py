# coding=utf-8
"""
NewsRadar Daemon — local server entry point.

Startup sequence:
    1. Load configuration
    2. Connect to PostgreSQL, initialise schema (fast, sub-second)
    3. Start FastAPI web server (immediately, non-blocking)
    4. Launch background workers + timers (semaphore pattern)
    5. Manually trigger sync on startup

Usage::

    python main.py

The daemon runs until interrupted (SIGINT / SIGTERM).
"""

import sys
import signal
import asyncio
import threading
import uvicorn

from pathlib import Path
from typing import Any
from concurrent.futures import ThreadPoolExecutor

from config import load_config
from storage.postgres import PostgreSQL
from web.app import create_app
from news.crawler import Crawler, OutputStyle
from agent.factory import AgentFactory, start_mcp_server


_SHUTDOWN_TIMEOUT = 10  # seconds to wait for async tasks to finish
_DRAIN_TIMEOUT = 5      # seconds to wait for the running job to persist


class NewsRadarDaemon:
    """Orchestrates the local NewsRadar service.

    Uses a private ``ThreadPoolExecutor`` for all blocking I/O so that
    shutdown can call ``executor.shutdown(wait=False)`` and avoid
    blocking on long-running threads.

    Background tasks use an **asyncio.Queue channel pattern**::

        Timer ──put(None)──▶ asyncio.Queue ◀──get── Worker ──job──▶

    Each task type gets one ``asyncio.Queue``.  A *timer* puts
    ``None`` every N minutes (wake without notification); a manual
    *trigger* puts a callback closure (wake with notification).
    The *worker* takes items from the queue and executes the *job*.
    """

    def __init__(self, config_path: str = "config/config.yaml"):
        self.config = load_config(config_path)
        self.db = PostgreSQL(self.config["postgresql"])
        self._shutdown_event = asyncio.Event()
        self._bg_tasks: list[asyncio.Task] = []
        self._uvicorn_server = None
        self._mcp_server_proc = None
        self._agent_factory = None
        # Background executor — we control its lifecycle
        self._executor = ThreadPoolExecutor(max_workers=4)

        # ── 关闭协作 ──────────────────────────────────────────────
        # worker 线程检查 _stop_event 在安全边界退出；_job_done 表示
        # 没有 job 体在跑（persist 已落完），初始空闲。
        self._stop_event = threading.Event()
        self._job_done = threading.Event()
        self._job_done.set()
        self._jobs_running = 0
        self._jobs_lock = threading.Lock()
        self._active_crawlers: set[Crawler] = set()

        # ── Channels (asyncio.Queue — Go-style signal + data carrier) ──
        self._crawl_queue: asyncio.Queue = asyncio.Queue()
        self._sync_queue: asyncio.Queue = asyncio.Queue()
        self._mem_extract_queue: asyncio.Queue = asyncio.Queue()

        # ── Locks (prevent duplicate trigger while job is running) ──
        self._crawl_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._mem_extract_lock = asyncio.Lock()

    # ── Helpers ──────────────────────────────────────────────────

    def _job_begin(self) -> None:
        with self._jobs_lock:
            self._jobs_running += 1
            self._job_done.clear()

    def _job_end(self) -> None:
        with self._jobs_lock:
            self._jobs_running -= 1
            if self._jobs_running == 0:
                self._job_done.set()

    def _job_thread(self, crawler: Crawler, work) -> Any:
        """worker 线程体：跑完整 job（含 persist）后置位收尾信号。

        收尾必须在**线程侧**：asyncio 任务被 cancel 时协程立即退出，
        但本线程仍在跑，协程侧 finally 会让 ``job_done`` 提前置位。
        """
        self._active_crawlers.add(crawler)
        self._job_begin()
        try:
            return work(crawler)
        finally:
            self._active_crawlers.discard(crawler)
            self._job_end()

    async def _run_job(self, crawler: Crawler, work) -> Any:
        """在管线程池里跑一个完整 job 体（登记活动 crawler + 收尾信号）。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, self._job_thread, crawler, work
        )

    # ── Database init (fast, synchronous) ────────────────────────

    def _init_database(self) -> None:
        """Connect to PostgreSQL and initialise schema."""
        print("[Startup] Connecting to PostgreSQL...")
        self.db.connect()
        self.db.init_schema()
        print("[Startup] PostgreSQL connected and schema ready.")

    # ── Timer ────────────────────────────────────────────────────

    async def _timer(self, queue: asyncio.Queue, interval_min: int,
                     name: str, lock: asyncio.Lock) -> None:
        """Put None into *queue* every *interval_min* minutes to wake the Worker.

        Skips the put if *lock* is held, meaning the Worker is still running
        the previous job.
        """
        print(f"[Timer/{name}] every {interval_min} min")
        while not self._shutdown_event.is_set():
            await self._sleep_or_shutdown(interval_min * 60)
            if not self._shutdown_event.is_set() and not lock.locked():
                await queue.put(None)   # None = timer-triggered, no notification

    # ── Worker ───────────────────────────────────────────────────

    async def _worker(self, name: str, queue: asyncio.Queue, job,
                      lock: asyncio.Lock) -> None:
        """Wait for an item from *queue*, then execute *job* under *lock*.

        queue item ``None`` → timer-triggered, skip notification.
        queue item ``Callable`` → manual trigger, call it on completion.

        The lock is held for the entire job duration, preventing duplicate
        triggers from queueing while the job is still running.
        """
        print(f"[Worker/{name}] ready")
        while not self._shutdown_event.is_set():
            callback = await self._wait_queue(queue)
            if callback is None and self._shutdown_event.is_set():
                break
            async with lock:
                await self._try_run_job(name, job, callback)

    async def _wait_queue(self, queue: asyncio.Queue) -> Any:
        """Block until queue has data or shutdown is requested.

        Returns the queue item (None or callable), or None on shutdown.
        """
        get_task = asyncio.create_task(queue.get(), name="q_get")
        shut_task = asyncio.create_task(self._shutdown_event.wait(), name="q_shut")
        done, pending = await asyncio.wait(
            [get_task, shut_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()
        if get_task in done:
            return get_task.result()  # consume item even if shutdown also fired
        return None  # shutdown fired, no queue item to consume

    async def _try_run_job(self, name: str, job, callback=None) -> None:
        """Execute *job*. If *callback* is not None, call it with the result.

        Args:
            name: Human-readable job name for logging.
            job: Async callable returning a dict.
            callback: ``(bool, str) -> None`` or ``None``.
                      ``None`` means timer-triggered — skip notification.
        """
        try:
            print(f"\n[{name}] Starting...")
            result = await job()
            print(f"[{name}] Complete.")
            if callback is not None:
                try:
                    if isinstance(result, dict) and "success" in result:
                        callback(result["success"], result.get("summary", f"{name} 完成"))
                    elif result:
                        callback(True, str(result)[:500])
                    else:
                        callback(True, f"{name} 完成")
                except Exception as cb_err:
                    print(f"[{name}] Callback failed (non-fatal): {cb_err}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[{name}] Failed (non-fatal): {e}")
            if callback is not None:
                callback(False, str(e)[:500])

    # ── Jobs (the actual work — no duplication) ──────────────────

    async def _crawl_job(self) -> dict:
        """Fetch news (with content) → save to PostgreSQL → retry failures."""
        crawler = Crawler(self.config, pg_db=self.db,
                          stop_event=self._stop_event)
        return await self._run_job(crawler, self._crawl_work)

    def _crawl_work(self, crawler: Crawler) -> dict:
        """``_crawl_job`` 的阻塞体，整段在 worker 线程里跑完再收尾。"""
        # 1. Normal fetch
        result = crawler.fetch_all(OutputStyle.POSTGRESQL, True, True)
        total = result.get("total", 0) if result else 0

        # 2. Retry previously failed tasks (separate from fetch_all)
        retry_result = crawler.retry_failed_tasks()

        # Merge summaries
        parts = []
        if total > 0:
            parts.append(f"抓取 {total} 条")
        else:
            parts.append("抓取完成，无新新闻")
        if retry_result:
            cs = retry_result.get("content_success", 0)
            iss = retry_result.get("image_success", 0)
            if cs or iss:
                parts.append(f"重试成功 content={cs} image={iss}")
        summary = "，".join(parts)

        return {"success": True, "summary": summary, "count": total}

    async def _mem_extract_job(self) -> dict:
        """Extract new long-term memories from recent role-agent messages."""
        from agent.memory_extract import extract_new_memories
        self._job_begin()
        try:
            n = await extract_new_memories(
                self.db, self.config["agent"]["models"],
                stop_event=self._stop_event,
            )
        finally:
            self._job_end()
        return {"success": True, "summary": f"记忆提炼完成，新增 {n} 条", "count": n}

    async def _sync_job(self) -> dict:
        """Sync cloud SQLite data into PostgreSQL."""
        cloud_config = self.config["storage"]["cloud"]
        if not (cloud_config.get("bucket_name") and cloud_config.get("endpoint_url")):
            return {"success": True, "summary": "云端未配置 — 已跳过同步", "count": 0}
        crawler = Crawler(self.config, pg_db=self.db,
                          stop_event=self._stop_event)
        return await self._run_job(crawler, self._sync_work)

    def _sync_work(self, crawler: Crawler) -> dict:
        result = crawler.sync_from_cloud()
        total = result.get("upserted", 0) if result else 0
        return {
            "success": True,
            "summary": f"同步完成，新增 {total} 条" if total > 0 else "同步完成，无新数据",
            "count": total,
        }

    async def _build_agent_factory(self, mcp_cfg: dict, base_prompt: str) -> AgentFactory:
        """构建 AgentFactory 并注册 MCP 工具。

        MCP 子进程已由 ``_start_mcp_server`` 拉起;工厂启动失败(如工具注册
        重试耗尽)时先回收子进程再抛出,避免留下占住端口的孤儿。
        """
        agent_cfg = self.config["agent"]
        try:
            agent_factory = AgentFactory(
                agent_cfg["models"],
                self.db,
                mcp_cfg=mcp_cfg,
                base_prompt=base_prompt,
                window_size=agent_cfg["window_size"],
                max_context_tokens=agent_cfg["max_context_tokens"],
                compress_threshold=agent_cfg["compress_threshold"],
                compress_target=agent_cfg["compress_target"],
                min_window=agent_cfg["min_window"],
                recall_max_chars=agent_cfg["recall_max_chars"],
            )
            await agent_factory.start()
        except BaseException:
            await self._stop_mcp_server()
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

        # 读取系统级基座提示词 agent/Agent.md
        base_prompt_path = Path(__file__).parent / "agent" / "Agent.md"
        base_prompt = ""
        if base_prompt_path.exists():
            base_prompt = base_prompt_path.read_text(encoding="utf-8").strip()
            print("[Daemon] Base prompt loaded from agent/Agent.md.")

        # 启动 MCP Server（SSE 模式）- 聊天室 per-session agent 连接它
        mcp_cfg = self.config.get("mcp_server", {})
        await self._start_mcp_server(mcp_cfg)

        # 创建 Web 应用（注册 Agent 路由）
        agent_cfg = self.config["agent"]
        # 工厂自建内置工具 registry；start() 在 MCP Server 就绪后把 MCP 新闻工具
        # 注册进同一 registry（角色 agent 的 tools=None 共享此引用，MCP 工具才可解析）。
        agent_factory = await self._build_agent_factory(mcp_cfg, base_prompt)
        self._agent_factory = agent_factory

        # 3. Start web server first — non-blocking
        queues = {
            "crawl": self._crawl_queue,
            "sync": self._sync_queue,
            "crawl_lock": self._crawl_lock,
            "sync_lock": self._sync_lock,
        }
        s3_config = self.config.get("storage", {}).get("resource", {})
        # web refetch 共享该 crawler:同样注入停止信号,关闭时批次不再开始
        crawler = Crawler(self.config, pg_db=self.db,
                          stop_event=self._stop_event)
        app = create_app(self.db, s3_config, queues=queues, crawler=crawler,
                          agent_config=self.config,
                          tool_registry=agent_factory.registry,
                          agent_factory=agent_factory,
                          base_prompt=base_prompt)

        web_task = asyncio.create_task(self._serve_web(app), name="web")

        # 4. Launch Workers (wait for signal → execute job → loop)
        for coro, lock in [
            (lambda: self._worker("Crawl", self._crawl_queue, self._crawl_job, self._crawl_lock), self._crawl_lock),
            (lambda: self._worker("Sync", self._sync_queue, self._sync_job, self._sync_lock), self._sync_lock),
            (lambda: self._worker("MemoryExtract", self._mem_extract_queue, self._mem_extract_job, self._mem_extract_lock), self._mem_extract_lock),
        ]:
            worker = asyncio.create_task(coro(), name=coro.__name__)
            self._bg_tasks.append(worker)

        # 4b. MCP 子进程看门狗(崩溃自动重启;未启用时不注册)
        if mcp_cfg.get("enabled"):
            self._bg_tasks.append(
                asyncio.create_task(self._watch_mcp_server(), name="mcp_watch")
            )

        # 5. Launch Timers (put None into queue every N minutes)
        crawl_interval = self.config.get("crawler", {}).get("crawl_circle", 60)
        sync_interval = self.config.get("crawler", {}).get("sync_circle", 60)

        for queue, interval, name, lock in [
            (self._crawl_queue, crawl_interval, "Crawl", self._crawl_lock),
            (self._sync_queue, sync_interval, "Sync", self._sync_lock),
            (self._mem_extract_queue, agent_cfg["memory_extract_interval_minutes"], "MemoryExtract", self._mem_extract_lock),
        ]:
            timer = asyncio.create_task(self._timer(queue, interval, name, lock), name=f"timer_{name}")
            self._bg_tasks.append(timer)

        # 6. Manually trigger both on startup (fire immediately)
        await self._sync_queue.put(None)
        # await self._crawl_queue.put(None)

        # 7. Create shutdown watcher
        shutdown_task = asyncio.create_task(
            self._shutdown_event.wait(), name="shutdown_watcher"
        )

        print("[Daemon] Web server ready — background tasks running.")
        print("[Daemon] Press Ctrl+C to stop.\n")

        # 8. Wait for web failure or shutdown signal
        try:
            done, pending = await asyncio.wait(
                [web_task, shutdown_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if web_task in done and not self._shutdown_event.is_set():
                exc = web_task.exception()
                if exc:
                    print(f"[Daemon] Web server failed: {exc}")
        except asyncio.CancelledError:
            pass

        # 9. Graceful shutdown
        await self._shutdown()

    def _handle_signal(self) -> None:
        """Signal handler — set the shutdown event."""
        if not self._shutdown_event.is_set():
            self._shutdown_event.set()
            print("\n[Daemon] Shutdown signal received. Stopping...")

    async def _shutdown(self) -> None:
        """Graceful shutdown — stops uvicorn, cancels tasks, frees executor."""
        print("[Daemon] Shutting down...")

        # 1. Tell uvicorn to exit gracefully
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True

        # 1b. 置位协作停止信号:worker 线程在安全边界退出,排队任务不再开始
        self._stop_event.set()

        # 2. 关掉工厂的共享 MCP 连接:其 owner 任务是长驻的,
        # 不先关会让下面的 gather 等满超时。
        if self._agent_factory is not None:
            try:
                await asyncio.wait_for(self._agent_factory.close(), timeout=5)
            except asyncio.TimeoutError:
                print("[Daemon] Agent factory close timed out.")

        # 3. 取消所有仍在运行的任务再等它们退出。uvicorn 的连接处理任务
        # (浏览器 WS / SSE 长连接)不属于 _bg_tasks,只设 should_exit 它们不会被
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

        # 4. 停掉运行中的 crawler 的线程池/浏览器（不碰 DB — 归 daemon）
        for crawler in list(self._active_crawlers):
            try:
                crawler.stop()
            except Exception as e:
                print(f"[Daemon] Crawler stop error (non-fatal): {e}")

        # 5. 等本轮 job 收尾(persist 落完)再关 DB,超时告警继续。
        # 轮询而非 to_thread(Event.wait)：后者超时后线程仍阻塞，
        # asyncio.run 收尾时会 join 它，进程反而不退出。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DRAIN_TIMEOUT
        while not self._job_done.is_set() and loop.time() < deadline:
            await asyncio.sleep(0.05)
        if not self._job_done.is_set():
            print(f"[Daemon] Job still running after {_DRAIN_TIMEOUT}s "
                  f"— closing DB anyway (persist may race).")

        # 6. Shut down the thread pool — cancel pending, don't wait for running
        self._executor.shutdown(wait=False, cancel_futures=True)
        print("[Daemon] Thread pool stopped.")

        # 7. Close MCP Server subprocess
        await self._stop_mcp_server()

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

    # ── MCP Server ───────────────────────────────────────────────

    async def _start_mcp_server(self, mcp_cfg: dict) -> None:
        """启动 MCP Server（SSE 模式）子进程，句柄存入 ``self._mcp_server_proc``。

        未启用（``mcp_cfg["enabled"]`` 为假）时直接返回。

        Args:
            mcp_cfg: ``config["mcp_server"]``，含 enabled/host/port/transport。
        """
        if not mcp_cfg.get("enabled"):
            return
        self._mcp_server_proc = await start_mcp_server(mcp_cfg)
        print(f"[Daemon] MCP Server started ({mcp_cfg['transport']} mode, "
              f"http://{mcp_cfg['host']}:{mcp_cfg['port']}).")

    async def _watch_mcp_server(self) -> None:
        """监控 MCP 子进程,退出且未关闭时重启。

        只重启服务进程,不碰 MCPClient —— 服务恢复后下一次工具调用
        由 client 的 L1 按需重连自愈。重启失败显式打印并继续循环,
        既不让看门狗静默死掉,也不做无延迟的重启风暴。
        """
        while not self._shutdown_event.is_set():
            proc = self._mcp_server_proc
            if proc is None:
                await self._sleep_or_shutdown(1.0)
                continue
            await proc.wait()
            if self._shutdown_event.is_set():
                return
            await self._sleep_or_shutdown(2.0)
            if self._shutdown_event.is_set():
                return
            try:
                await self._start_mcp_server(self.config.get("mcp_server", {}))
            except Exception as exc:
                print(f"[Daemon] MCP Server restart failed (non-fatal): {exc}")

    async def _stop_mcp_server(self) -> None:
        """关闭 MCP Server 子进程：先 terminate，超时或异常则 kill。"""
        if self._mcp_server_proc is None:
            return
        try:
            self._mcp_server_proc.terminate()
            await asyncio.wait_for(self._mcp_server_proc.wait(), timeout=5)
            print("[Daemon] MCP Server stopped.")
        except Exception:
            self._mcp_server_proc.kill()
            print("[Daemon] MCP Server killed.")
        finally:
            self._mcp_server_proc = None

    # ── Utilities ────────────────────────────────────────────────

    async def _sleep_or_shutdown(self, seconds: float) -> None:
        """Sleep that wakes early when shutdown is requested."""
        try:
            await asyncio.wait_for(
                self._shutdown_event.wait(), timeout=seconds
            )
        except asyncio.TimeoutError:
            pass


# =========================================================================
# Entry point
# =========================================================================

if __name__ == "__main__":
    try:
        daemon = NewsRadarDaemon()
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        print("\n[Daemon] Interrupted. Goodbye.")
        sys.exit(0)
    except Exception as e:
        print(f"\n[Daemon] Fatal error: {e}")
        sys.exit(1)
