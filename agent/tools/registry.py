"""Registry — 工具注册中心。

管理 Agent 的所有可用工具（FunctionTool + MCPTool），
对外输出统一的 OpenAI format tool schema。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .base import BaseTool, ContextAwareTool, ToolContext

if TYPE_CHECKING:
    from agent.mcp.client import MCPClient


class Registry:
    """工具注册中心——管理 Agent 的所有可用工具。

    同时持有 FunctionTool 和 MCPTool，对外输出统一的 schema。
    """

    def __init__(self):
        self._tools: dict[str, BaseTool] = {}

    def add_tool(self, tool: BaseTool) -> None:
        """注册一个工具（FunctionTool 或 MCPTool）。

        Args:
            tool: BaseTool 实例

        Raises:
            TypeError: tool 不是 BaseTool 实例
            ValueError: 工具名重复
        """
        if not isinstance(tool, BaseTool):
            raise TypeError(f"Expected BaseTool instance, got {type(tool)}")
        name = tool.get_def().name
        if name in self._tools:
            raise ValueError(f"Tool '{name}' is already registered")
        self._tools[name] = tool

    def add_mcp(self, session: MCPClient, level_map: dict[str, int] | None = None,
                exclude: set[str] | None = None) -> None:
        """将一个 MCPClient 的所有工具批量注册。

        Args:
            session: 已连接的 MCPClient 实例
            level_map: 可选，工具名到 level 的映射，未指定的工具默认 level=1
            exclude: 可选，不进共享表的工具名（报告 agent 专用工具，
                由 factory 按名单独挂到其子 registry）

        Raises:
            RuntimeError: MCPClient 未连接
        """
        from agent.mcp import MCPTool

        if not session.is_connected:
            raise RuntimeError(
                "MCPClient is not connected. "
                "Call connect_sse() or connect_stdio() first."
            )
        for t in session.get_tools():
            name = t["name"]
            if name in (exclude or ()):
                continue
            if name not in self._tools:
                level = (level_map or {}).get(name, 1)
                self._tools[name] = MCPTool(session, t, level=level)

    def get_schemas(self, persist: bool = True) -> list[dict]:
        """返回所有工具的 OpenAI format schema 列表。

        输出格式兼容 OpenAI / Anthropic function calling。
        ``persist=False``（报告/ephemeral 轮）过滤掉
        ``ephemeral_allowed=False`` 的工具。
        """
        return [
            self._to_openai_schema(tool) for tool in self._tools.values()
            if persist or getattr(tool, "ephemeral_allowed", True)
        ]

    async def execute(self, name: str, args: dict,
                      tool_context: ToolContext | None = None) -> str:
        """执行工具调用。

        Args:
            name: 工具名
            args: 参数字典
            tool_context: 可选运行时上下文（context-aware 工具使用）

        Returns:
            工具执行结果的文本

        Raises:
            KeyError: 工具不存在
        """
        tool = self._tools.get(name)
        if not tool:
            raise KeyError(f"Tool '{name}' not found in registry")
        if tool_context is not None:
            ephemeral = not getattr(tool_context.ctx, "persist", True)
            if ephemeral and not getattr(tool, "ephemeral_allowed", True):
                return f"[Policy] 工具 '{name}' 在临时/报告轮不可用"
            if isinstance(tool, ContextAwareTool):
                return await tool.execute_with_context(tool_context, **args)
        if isinstance(tool, ContextAwareTool):
            return "[Error] 该工具需要运行时上下文，不能直接调用"
        return await tool.execute(**args)

    def get_tool(self, name: str) -> BaseTool | None:
        """按名称获取工具实例。"""
        return self._tools.get(name)

    def get_tool_level(self, name: str) -> int:
        """按名称获取工具等级。

        Raises:
            KeyError: 工具不存在
        """
        tool = self._tools.get(name)
        if not tool:
            raise KeyError(f"Tool '{name}' not found in registry")
        return tool.level

    def list_tools(self) -> list[str]:
        """返回所有注册的工具名列表。"""
        return list(self._tools.keys())

    def list_tool_defs(self) -> list[dict]:
        """列出所有工具的名/描述/分类，供前端展示。"""
        return [
            {
                "name": t.get_def().name,
                "description": t.get_def().description,
                "category": t.category,
            }
            for t in self._tools.values()
        ]

    def remove_tool(self, name: str) -> None:
        """移除已注册的工具。

        Raises:
            KeyError: 工具不存在
        """
        if name not in self._tools:
            raise KeyError(f"Tool '{name}' not found in registry")
        del self._tools[name]

    @staticmethod
    def _to_openai_schema(tool: BaseTool) -> dict:
        d = tool.get_def()
        return {
            "type": "function",
            "function": {
                "name": d.name,
                "description": d.description,
                "parameters": d.input_schema,
            },
        }
