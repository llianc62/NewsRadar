"""MCP Client — 基于官方 mcp SDK 的 ClientSession 封装。

使用 ``mcp.ClientSession`` + ``mcp.client.sse.sse_client`` 代替自实现 JSON-RPC 2.0 协议层。

用法:
    from agent.mcp.client import MCPClient

    # SSE 模式
    session = await MCPClient.connect_sse("http://localhost:8001")
    tools = await session.list_tools()
    result = await session.call_tool("search_news", {"query": "AI"})
    await session.close()

    # stdio 模式
    session = await MCPClient.connect_stdio("python", "-m", "agent.mcp.news_server")
    result = await session.call_tool("search_news", {"query": "AI"})
    await session.close()
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client

logger = logging.getLogger(__name__)


def _local_http_client_factory(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
) -> httpx.AsyncClient:
    """MCP Server 是本机子进程：忽略 shell 的 HTTP(S)_PROXY。

    httpx 默认 trust_env=True，代理变量存在时连 loopback 也会被代理拦走
    （NO_PROXY 为空时尤其常见），表现为 /sse 返回 500。
    """
    return httpx.AsyncClient(
        headers=headers, auth=auth, timeout=timeout,
        follow_redirects=True, trust_env=False,
    )


class MCPClient:
    """MCP 会话——封装 ``ClientSession`` + 传输层生命周期。

    提供 ``connect_sse`` / ``connect_stdio`` 工厂方法，
    自动建立传输连接、初始化会话、加载工具列表。
    兼容 ``MCPTool`` 和 ``Registry.add_mcp()`` 的接口约定。

    注意:
        ``sse_client`` / ``stdio_client`` 内部都使用 ``anyio`` cancel scopes，
        跨 asyncio 任务退出会抛 ``RuntimeError: Attempted to exit cancel scope
        in a different task``。因此 SSE 连接的 enter/exit 全部交给一个长期
        owner 任务（``_owner``）执行；stdio 沿用"同一任务内 connect/close"约束。
    """

    #: 关闭时等待 owner 完成 teardown 的上限;超时即取消 owner。
    _CLOSE_TIMEOUT = 5.0

    def __init__(self) -> None:
        self._session: ClientSession | None = None
        self._tools: list[dict] = []
        self._streams_ctx = None  # 传输层上下文管理器
        self._session_ctx = None  # ClientSession 上下文管理器
        self._connected = False
        self._base_url: str | None = None  # 仅 SSE 连接有，用于断线自愈
        self._closed = False  # 永久关闭标记：关闭后拒绝重连，防止连接复活
        self._reconnect_lock = asyncio.Lock()  # 串行化 close / 单飞重连
        self._owner_task: asyncio.Task | None = None  # 传输层唯一归属任务
        self._commands: asyncio.Queue = asyncio.Queue()  # 生命周期命令队列

    # ── 工厂方法 ────────────────────────────────────────────────

    @classmethod
    async def connect_sse(cls, base_url: str) -> MCPClient:
        """通过 SSE 连接到 MCP Server。

        Args:
            base_url: HTTP 基础地址，如 ``"http://localhost:8001"``

        Returns:
            已初始化并加载好工具列表的 ``MCPClient`` 实例。
        """
        self = cls()
        self._base_url = base_url.rstrip("/") + "/sse"
        self._owner_task = asyncio.create_task(
            self._owner(), name="MCPClient-owner"
        )
        try:
            await self._submit("connect")
        except BaseException:
            # 初次建连失败：停掉 owner，客户端不可再用
            self._owner_task.cancel()
            self._owner_task = None
            self._closed = True
            raise
        return self

    @classmethod
    async def connect_stdio(cls, command: str, *args: str) -> MCPClient:
        """通过子进程 stdio 连接到 MCP Server。

        注意: stdio 无 URL 可重建，不支持断线自愈；connect/close 必须在
        同一 asyncio 任务中执行（anyio cancel scope 约束）。

        Args:
            command: 可执行文件路径
            *args: 命令行参数
        """
        self = cls()
        params = StdioServerParameters(command=command, args=list(args))
        stdio_ctx = stdio_client(params)
        streams = await stdio_ctx.__aenter__()
        self._streams_ctx = stdio_ctx
        read, write = streams
        session_ctx = ClientSession(read, write)
        session = await session_ctx.__aenter__()
        self._session_ctx = session_ctx
        self._session = session
        await session.initialize()
        self._connected = True
        await self._load_tools()
        return self

    # ── 传输层 owner 任务 ───────────────────────────────────────

    async def _owner(self) -> None:
        """传输层唯一归属任务：所有 SSE 上下文 enter/exit 都在本任务内执行。

        其他任务通过 ``_commands`` 请求建连/重连/关闭，并等待各自 Future；
        跨任务的 cancel scope 退出因此不会再发生。
        """
        while True:
            op, fut = await self._commands.get()
            try:
                if op == "reconnect":
                    await self._disconnect()
                    await self._connect()
                elif op == "close":
                    await self._disconnect()
                else:  # "connect"
                    await self._connect()
                if not fut.cancelled():
                    fut.set_result(None)
            except Exception as exc:
                if not fut.cancelled():
                    fut.set_exception(exc)
            if op == "close":
                return

    async def _submit(self, op: str) -> None:
        """把生命周期操作投递给 owner 任务并等待其完成。"""
        if self._owner_task is None or self._owner_task.done():
            raise RuntimeError("MCPClient owner task is not running")
        fut = asyncio.get_running_loop().create_future()
        await self._commands.put((op, fut))
        await fut

    async def _connect(self) -> None:
        """建立 SSE 连接 + 初始化会话 + 加载工具列表（仅 owner 任务内调用）。"""
        if self._base_url is None:
            raise RuntimeError("MCPClient 无 base_url，无法建立 SSE 连接")
        sse_ctx = sse_client(
            self._base_url, httpx_client_factory=_local_http_client_factory)
        streams = await sse_ctx.__aenter__()
        self._streams_ctx = sse_ctx
        read, write = streams
        session_ctx = ClientSession(read, write)
        self._session_ctx = session_ctx
        try:
            session = await session_ctx.__aenter__()
            self._session = session
            await session.initialize()
            self._connected = True
            await self._load_tools()
        except Exception:
            # 进入/初始化任一失败都就地回滚，避免上下文泄漏
            await self._disconnect()
            raise

    async def _disconnect(self) -> None:
        """逆序退出会话与传输层上下文（仅 owner 任务内调用）。

        退出失败不静默：记录日志后继续退出其余上下文。
        """
        self._connected = False
        self._session = None
        self._tools = []
        for attr in ("_session_ctx", "_streams_ctx"):
            ctx = getattr(self, attr)
            setattr(self, attr, None)
            if ctx is not None:
                try:
                    await ctx.__aexit__(None, None, None)
                except Exception:
                    logger.exception("MCPClient 退出上下文失败: %s", attr)

    async def _reconnect(self, stale_session: ClientSession | None = None) -> None:
        """重建 SSE 连接（单飞：并发时只真正重连一次）。

        退出/进入上下文由 owner 任务执行，本方法只负责请求与等待。

        Args:
            stale_session: 触发重连的旧 session。持锁后若发现 session 已被
                别的任务换成新对象，说明重连已完成，直接返回。

        Raises:
            RuntimeError: 客户端已 ``close()``，拒绝重连（防止关闭后复活连接）。
        """
        async with self._reconnect_lock:
            if self._closed:
                raise RuntimeError("MCPClient is closed")
            if (
                self._connected
                and self._session is not None
                and self._session is not stale_session
            ):
                return
            await self._submit("reconnect")

    async def _load_tools(self) -> None:
        """从 MCP Server 加载工具列表。"""
        if self._session is None:
            return
        result = await self._session.list_tools()
        self._tools = [
            {
                "name": t.name,
                "description": t.description or "",
                "inputSchema": t.inputSchema,
            }
            for t in result.tools
        ]

    # ── 公开 API ────────────────────────────────────────────────

    async def call_tool(self, name: str, args: dict[str, Any] | None = None) -> str:
        """调用 MCP 工具。

        连接级失败（session 缺失或 ``call_tool`` 抛异常）时重连并重试一次；
        工具级错误（``result.isError``）直接抛 ``RuntimeError``，不重连。
        客户端已关闭时拒绝重连，原始错误向上抛。

        Args:
            name: 工具名
            args: 工具参数字典

        Returns:
            工具执行结果的文本内容
        """
        stale = self._session
        if stale is None:
            if self._base_url is None:  # stdio 连接无 URL 无法自愈
                raise RuntimeError("MCPClient not connected")
            if self._closed:
                raise RuntimeError("MCPClient is closed")
            await self._reconnect()
        else:
            try:
                result = await stale.call_tool(name, arguments=args or {})
            except Exception:
                if self._base_url is None or self._closed:
                    raise
                await self._reconnect(stale)
            else:
                return self._render_result(result, name)

        if self._session is None:
            raise RuntimeError("MCPClient not connected")
        # 第二次失败照常抛给调用方，不做无限重试
        result = await self._session.call_tool(name, arguments=args or {})
        return self._render_result(result, name)

    @staticmethod
    def _render_result(result: Any, name: str) -> str:
        """把 CallToolResult 渲染成文本；``isError`` 转 ``RuntimeError``。"""
        if result.isError:
            error_text = ""
            for item in result.content:
                if hasattr(item, "text") and item.text:
                    error_text += item.text + "\n"
            raise RuntimeError(error_text.strip() or f"Tool '{name}' execution failed")
        parts = [
            item.text
            for item in result.content
            if hasattr(item, "type") and item.type == "text" and item.text
        ]
        return "\n".join(parts)

    async def list_tools(self) -> list[dict]:
        """返回工具列表（每个工具含 name/description/inputSchema）。"""
        return list(self._tools)

    def get_tools(self) -> list[dict]:
        """返回工具列表快照，兼容 ``Registry.add_mcp()`` 接口。"""
        return list(self._tools)

    def get_schemas(self) -> list[dict]:
        """返回 OpenAI format 工具 schema 列表。"""
        schemas = []
        for t in self._tools:
            schemas.append({
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("inputSchema", {}),
                },
            })
        return schemas

    def has_tool(self, name: str) -> bool:
        """检查工具是否存在。"""
        return any(t["name"] == name for t in self._tools)

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def close(self) -> None:
        """关闭连接并进入永久 closed 状态(幂等,失败只记录,不抛)。

        SSE 的传输层由 owner 任务退出(同一任务内 enter/exit);stdio 连接在
        调用任务内直接退出(保持原有约束)。

        owner 可能卡在正在进行的 reconnect(队列里的 close 永远轮不到),
        因此 close 不参与 ``_reconnect_lock``(否则会连带卡死),而是设超时、
        超时直接取消 owner——取消发生在 owner 任务内,anyio 上下文仍能正确
        退出。``_closed`` 已先行置位,故取消后不会再复活连接。
        """
        self._closed = True
        task = self._owner_task
        if task is None or task.done():
            await self._disconnect()
            return
        try:
            await asyncio.wait_for(self._submit("close"), timeout=self._CLOSE_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("MCPClient close 超时,取消 owner 任务")
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        except Exception:
            logger.exception("MCPClient close 失败")
        finally:
            self._owner_task = None
