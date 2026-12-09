"""NewsRadar 微信通道 MCP Server — 承载 ``weixin_notify`` 推送工具。

独立子进程（news server 保持只读）：stdio 调试 / SSE 服务。
使用方式::

    python -m agent.mcp.weixin_server --transport sse --port 8002
"""

from __future__ import annotations

import argparse
import sys

from mcp.server.fastmcp import FastMCP

# 全局状态 — 延迟初始化（FastMCP 启动后注入）
_weixin_cfg: dict = {}

mcp = FastMCP(
    "NewsRadar 微信通道",
    instructions="向主人微信推送文本消息（weixin_notify，超长自动分片）。",
    host="127.0.0.1",
    port=8002,
    sse_path="/sse",
)


def init_db(config_path: str = "config/config.yaml") -> None:
    """加载配置里的 ``weixin`` 通道段（沿用 news_server 的 init 入口）。"""
    global _weixin_cfg
    from config import load_config

    _weixin_cfg = load_config(config_path)["weixin"]


@mcp.tool()
async def weixin_notify(text: str) -> str:
    """把纯文本推送到主人微信（超长自动分片）。

    失败返回 ``[Error]`` 文本而不 raise，让 agent 轮内可见、可自行决策。

    Args:
        text: 要推送的完整报告文本（纯文本，无 markdown）
    """
    if not _weixin_cfg.get("enabled"):
        return "[Error] 微信通道已停用"
    from agent.weixin import push_text_to_owner

    try:
        await push_text_to_owner(_weixin_cfg, text)
    except Exception as exc:  # noqa: BLE001 - 错误文本轮内可见，不 raise
        return f"[Error] 发送失败: {exc}"
    return "已推送（分片自动处理）"


def main() -> None:
    """入口：支持 stdio 和 SSE 两种传输模式。"""
    parser = argparse.ArgumentParser(description="NewsRadar 微信通道 MCP Server")
    parser.add_argument(
        "--transport", choices=["stdio", "sse"], default="stdio",
        help="传输模式 (default: stdio)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="SSE 监听地址 (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8002,
                        help="SSE 监听端口 (default: 8002)")
    parser.add_argument(
        "--config", default="config/config.yaml",
        help="配置文件路径 (default: config/config.yaml)")
    args = parser.parse_args()

    init_db(args.config)

    if args.transport == "sse":
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        print(f"[MCP Weixin] Starting SSE on "
              f"http://{args.host}:{args.port}/sse")
        mcp.run(transport="sse")
    else:
        print("[MCP Weixin] Starting stdio mode", file=sys.stderr)
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
