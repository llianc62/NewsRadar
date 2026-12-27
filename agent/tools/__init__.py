"""Tools subsystem — FunctionTool, Registry, @tool decorator, and tool abstractions.

MCP-related code (MCPClient, MCPTool, MCP Server) is in agent/mcp/.
"""

from .base import (
    BaseTool,
    ContextAwareTool,
    FunctionTool,
    ToolCallRecord,
    ToolContext,
    ToolDef,
    tool,
)
from .registry import Registry

__all__ = [
    "ToolDef",
    "ToolCallRecord",
    "ToolContext",
    "BaseTool",
    "ContextAwareTool",
    "FunctionTool",
    "Registry",
    "tool",
]
