# coding=utf-8
"""MCPSupervisor — MCP Server 子进程生命周期（启动 / 看门狗 / 关停）。

支持多个 server（news / weixin），每个 cfg 含 ``module`` + host/port 等。
只负责服务进程：崩溃自动重启、优雅/强制关闭。不碰 MCPClient ——
服务恢复后下一次工具调用由 client 的 L1 按需重连自愈。
"""

import asyncio

from agent.factory import start_mcp_server

_RESTART_DELAY = 2.0  # 崩溃后重启前的退避，防重启风暴
_IDLE_POLL = 1.0      # 未启动时空轮询间隔


class MCPSupervisor:
    """持有 MCP Server 子进程句柄，提供 start / watch / stop。"""

    def __init__(self, cfgs: list[dict]):
        self._cfgs = [cfg for cfg in cfgs if cfg.get("enabled", True)]
        self._procs: dict[str, object] = {}  # module -> 子进程
        self._closed = False

    async def start(self) -> None:
        """逐个启动 MCP Server 子进程。"""
        self._closed = False
        for cfg in self._cfgs:
            module = cfg["module"]
            self._procs[module] = await start_mcp_server(module, cfg)
            print(f"[MCP] {module} started ({cfg['transport']} mode, "
                  f"http://{cfg['host']}:{cfg['port']}).")

    async def watch(self) -> None:
        """看门狗：每个子进程独立监视，退出且未关闭时延迟重启。

        重启失败显式打印并继续循环，既不让看门狗静默死掉，也不做
        无延迟的重启风暴。退出靠任务取消（daemon 关停统一 cancel）。
        """
        await asyncio.gather(
            *(self._watch_one(cfg["module"], cfg) for cfg in self._cfgs))

    async def _watch_one(self, module: str, cfg: dict) -> None:
        while True:
            proc = self._procs.get(module)
            if proc is None:
                await asyncio.sleep(_IDLE_POLL)
                continue
            await proc.wait()
            if self._closed:
                return
            await asyncio.sleep(_RESTART_DELAY)
            if self._closed:
                return
            try:
                self._procs[module] = await start_mcp_server(module, cfg)
            except Exception as exc:
                print(f"[MCP] {module} restart failed (non-fatal): {exc}")

    async def stop(self) -> None:
        """关闭全部子进程：先 terminate，超时或异常则 kill。"""
        self._closed = True
        for module, proc in list(self._procs.items()):
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=5)
                print(f"[MCP] {module} stopped.")
            except Exception:
                proc.kill()
                print(f"[MCP] {module} killed.")
        self._procs.clear()
