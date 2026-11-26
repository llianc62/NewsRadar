# coding=utf-8
"""MCPSupervisor — MCP Server 子进程生命周期（启动 / 看门狗 / 关停）。

只负责服务进程：崩溃自动重启、优雅/强制关闭。不碰 MCPClient ——
服务恢复后下一次工具调用由 client 的 L1 按需重连自愈。
"""

import asyncio

from agent.factory import start_mcp_server

_RESTART_DELAY = 2.0  # 崩溃后重启前的退避，防重启风暴
_IDLE_POLL = 1.0      # 未启动时空轮询间隔


class MCPSupervisor:
    """持有 MCP Server 子进程句柄，提供 start / watch / stop。"""

    def __init__(self, mcp_cfg: dict):
        self._cfg = mcp_cfg
        self._proc = None
        self._closed = False

    async def start(self) -> None:
        """启动 MCP Server 子进程（未启用时静默返回）。"""
        if not self._cfg.get("enabled"):
            return
        self._closed = False
        self._proc = await start_mcp_server(self._cfg)
        print(f"[MCP] Server started ({self._cfg['transport']} mode, "
              f"http://{self._cfg['host']}:{self._cfg['port']}).")

    async def watch(self) -> None:
        """看门狗：子进程退出且未关闭时延迟重启。

        重启失败显式打印并继续循环，既不让看门狗静默死掉，也不做
        无延迟的重启风暴。退出靠任务取消（daemon 关停统一 cancel）。
        """
        while True:
            proc = self._proc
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
                self._proc = await start_mcp_server(self._cfg)
            except Exception as exc:
                print(f"[MCP] Server restart failed (non-fatal): {exc}")

    async def stop(self) -> None:
        """关闭 MCP Server 子进程：先 terminate，超时或异常则 kill。"""
        if self._proc is None:
            return
        self._closed = True
        try:
            self._proc.terminate()
            await asyncio.wait_for(self._proc.wait(), timeout=5)
            print("[MCP] Server stopped.")
        except Exception:
            self._proc.kill()
            print("[MCP] Server killed.")
        finally:
            self._proc = None
