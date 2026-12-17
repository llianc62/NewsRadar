"""NewsRadar MCP Server — 基于 FastMCP 实现。

提供新闻查询能力，支持两种传输方式：
- stdio: 子进程管道（本地 Agent 调用）
- SSE:  HTTP 服务（外部 Agent / claude.ai 等调用）

使用方式:
    # stdio 模式（默认）
    python -m agent.mcp.news_server

    # SSE 模式（HTTP 服务）
    python -m agent.mcp.news_server --transport sse --port 8001

    # 外部 Agent 连接 SSE:
    client = await MCPClient.connect_sse("http://localhost:8001/sse")
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime

from mcp.server.fastmcp import FastMCP

from news.constants import SENTIMENT_NEGATIVE_THRESHOLD, SENTIMENT_POSITIVE_THRESHOLD
from storage.postgres import PostgreSQL
from utils import format_date_today


# ======================================================================
# 全局状态 — 延迟初始化（FastMCP 启动后注入）
# ======================================================================
_db: PostgreSQL | None = None
_analyzer = None  # JiebaAnalyzer | None，复用抓取管线的 jieba 分析器
_embedding = None  # EmbeddingClient | None，语义检索工具用
_blacklist: list = []  # notification.black_list，get_incremental_news 下推 SQL
_stall_threshold_hours: float = 3.0  # 停摆判定阈值（batch_distill 配置）
_stall_skip_sources: list = []  # 停摆判定排除的提炼黑名单源


def _sentiment_label(score: int) -> str:
    """0-100 情感分 -> 标签，与 constants.py 阈值口径一致。"""
    if score >= SENTIMENT_POSITIVE_THRESHOLD:
        return "正面"
    if score <= SENTIMENT_NEGATIVE_THRESHOLD:
        return "负面"
    return "中性"


def init_db(config_path: str = "config/config.yaml") -> None:
    """初始化数据库连接（FastMCP lifespan 中调用）。"""
    global _db, _analyzer, _embedding, _blacklist
    global _stall_threshold_hours, _stall_skip_sources
    from config import load_config

    cfg = load_config(config_path)
    _db = PostgreSQL(cfg["postgresql"])
    _db.connect()
    _blacklist = list(
        cfg.get("notification", {}).get("black_list", []) or [])
    _stall_threshold_hours = float(
        (cfg.get("batch_distill") or {}).get("stall_threshold_hours", 3.0))
    _stall_skip_sources = list(
        ((cfg.get("analyzer") or {}).get("distill") or {})
        .get("skip_sources") or [])
    # 固定用 JiebaAnalyzer，不随 analyzer.backend 走：backend=agent 时
    # analyze_sentiment MCP 工具对任意裸文本触发 LLM 提炼是不可接受的。
    try:
        from news.analyzer.jieba import JiebaAnalyzer
        _analyzer = JiebaAnalyzer(cfg, db=_db)
    except Exception as exc:  # 分析器初始化失败不应阻断 MCP 服务
        print(f"[MCP Server] analyzer init failed, fall back to mini dict: {exc}", file=sys.stderr)
        _analyzer = None

    # 语义检索的查询 embedding 客户端（复用 KNOWLEDGE_EMBEDDING_*）。
    # 缺配置只降级词面单通道，不阻断服务。
    _embedding = None
    kcfg = cfg.get("knowledge", {})
    if kcfg.get("embedding_api_key"):
        try:
            from agent.knowledge.embedding import EmbeddingClient
            _embedding = EmbeddingClient(
                kcfg["embedding_api_key"],
                kcfg.get("embedding_base_url", ""),
                kcfg.get("embedding_model", "text-embedding-3-small"),
            )
        except Exception as exc:
            print(f"[MCP Server] embedding init failed, "
                  f"semantic search degrades to keyword-only: {exc}",
                  file=sys.stderr)


# ======================================================================
# FastMCP Server
# ======================================================================

mcp = FastMCP(
    "NewsRadar MCP Server",
    instructions=(
        "NewsRadar 新闻数据查询服务。search_news 用语义+关键词双通道"
        "搜索新闻（向量服务不可用时自动降级纯词面），传 entity 规范"
        "实体名走实体索引通道，零命中自动降级语义搜索；也可以获取热门"
        "话题、查看新闻详情、分析情感倾向、获取来源统计，或走新闻提炼"
        "层做当日市场汇总（提炼层为空时返回 available=false）。"
    ),
    host="127.0.0.1",
    port=8001,
    sse_path="/sse",
    message_path="/messages/",
)


@mcp.tool()
def search_news(query: str, days: int = 0, event_type: str = "",
                 entity: str = "", start: str = "", end: str = "",
                 limit: int = 30, offset: int = 0) -> dict:
    """搜索新闻 —— 向量+词面双通道融合，语义+关键词都能命中。

    查询用自然语言即可（"大涨"能命中"放量上攻、集体飘红"）。问具体
    公司/人物/产品时传 ``entity`` 规范实体名走实体索引通道（精确召回，
    时间线旧→新）；实体零命中自动降级语义双通道，mode 前缀
    entity-fallback-。返回 ``{"mode": ..., "total": N, "next_offset": M,
    "items": [...]}``；向量服务不可用时自动降级纯词面（mode=keyword-only）。
    命中但尚无 LLM 提炼行的文章（提炼层为空 / 回填未补齐）同样返回——
    其 summary 为站点原文、event_type/entities/key_facts/significance 为空；
    带 event_type 过滤时只返回有该类提炼行的文章。

    Args:
        query: 查询语句（自然语言即可）
        days: 时间窗口（近 N 天；默认 0=不限时间，搜全量历史）
        event_type: 可选过滤（market|policy|funding|product|person|tech|macro|other）
        entity: 可选实体规范名（如 "阿里巴巴"、"美联储"），走实体索引通道；
            entity 模式仅支持 days/limit/offset，与 event_type/start/end
            同传会抛 ValueError（组合过滤请不传 entity）
        start: 窗口起点（YYYY-MM-DD HH:MM，默认空=不限）
        end: 窗口终点（YYYY-MM-DD HH:MM，不含；默认空=不限；与 days 并存取交集）
        limit: 返回条数上限（默认 30，最大 100）
        offset: 起始偏移量（翻页用，默认 0）
    """
    if _db is None or not _db.is_connected:
        raise RuntimeError("数据库未连接")

    limit = max(1, min(limit, 100))
    entity = entity.strip()
    if entity:
        if event_type or start or end:
            raise ValueError(
                "entity 模式仅支持 days/limit/offset，组合过滤请不传 entity")
        result = _db.get_entity_news(
            entity=entity, days=days, limit=limit, offset=offset)
        if result["items"]:
            return result
        prefix = "entity-fallback-"
    else:
        prefix = ""

    query_vec = None
    if _embedding is not None:
        try:
            query_vec = _embedding.embed([query])[0]
        except Exception as exc:
            print(f"[MCP Server] query embed failed, keyword-only: {exc}",
                  file=sys.stderr)
    result = _db.search_news(
        query=query, query_embedding=query_vec,
        days=days, event_type=event_type, start=start, end=end,
        limit=limit, offset=offset,
    )
    result["mode"] = prefix + result["mode"]
    return result


@mcp.tool()
def get_hot_topics(tier: str = "T1", sort_by: str = "heat", date: str = "",
                   limit: int = 30, offset: int = 0) -> dict:
    """获取指定日期的热点新闻，按热度或情绪排序，支持分页。

    返回 {"items": [...], "total": N, "next_offset": M}：items 是本批新闻，
    total 是当日该等级匹配总数，next_offset 是下一批起始偏移（没有更多时为 null）。

    Args:
        tier: 热度等级（T1=最高, T2=高, T3=中, T4=普通, all=全部等级，默认 T1）
        sort_by: 排序方式（heat=热度, sentiment=情绪利好在前, time=抓取时间，默认 heat）
        date: 日期（YYYY-MM-DD，默认今天）
        limit: 返回条数上限（默认 30，最大 50）
        offset: 起始偏移量（翻页用，默认 0）
    """
    if _db is None or not _db.is_connected:
        raise RuntimeError("数据库未连接")

    tier_map = {"T1": 1, "T2": 2, "T3": 3, "T4": 4, "all": None}
    try:
        tier_val = tier_map[tier]
    except KeyError:
        raise ValueError(f"Unsupported tier: {tier!r} (supported: {', '.join(tier_map)})")

    order_map = {"heat": "heat", "sentiment": "sentiment", "time": "created"}
    try:
        order_by = order_map[sort_by]
    except KeyError:
        raise ValueError(f"Unsupported sort_by: {sort_by!r} (supported: {', '.join(order_map)})")

    if not date:
        date = format_date_today()
    else:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"Invalid date: {date!r} (expected YYYY-MM-DD)")

    limit = max(1, min(limit, 50))
    offset = max(0, offset)
    articles = _db.get_recent_news(
        tier=tier_val, limit=limit, offset=offset,
        date_from=date, date_to=date,
        order_by=order_by,
    )
    # RealDictCursor 对 NULL 列返回 None（.get 默认值不生效），统一兜底为空值
    items = [
        {
            "id": a.get("id"),
            "title": a.get("title") or "",
            "summary": a.get("summary") or "",
            "source": a.get("source_name") or "",
            "tier": a.get("tier"),
            "tags": a.get("tags") or [],
            "heat_score": a.get("heat_score"),
            "sentiment_score": a.get("sentiment_score"),
            "url": a.get("url") or "",
            "published_at": str(a.get("published_at") or ""),
        }
        for a in articles
    ]
    # 分页元数据：total 用与 get_recent_news 相同的过滤口径统计，
    # next_offset 由代码计算，agent 只照抄、不自己算，避免漂移。
    total = _db.get_news_count(
        tier=tier_val, date_from=date, date_to=date,
    )
    next_offset = offset + limit if offset + limit < total else None
    # total/next_offset 前置：即使 items 超长被展平层截断，分页元数据也不丢
    return {"total": total, "next_offset": next_offset, "items": items}


@mcp.tool()
def get_news_detail(news_id: str) -> dict | None:
    """获取单条新闻的完整内容。

    Args:
        news_id: 新闻 ID（数字字符串）
    """
    if _db is None or not _db.is_connected:
        raise RuntimeError("数据库未连接")

    article = _db.get_news_by_id(int(news_id))
    if article is None:
        return None

    return {
        "id": article.get("id"),
        "title": article.get("title", ""),
        "source": article.get("source_name", ""),
        "tier": article.get("tier"),
        "heat_score": article.get("heat_score"),
        "sentiment_score": article.get("sentiment_score"),
        "summary": article.get("summary", ""),
        "content": article.get("content", ""),
        "url": article.get("url", ""),
        "author": article.get("author", ""),
        "published_at": str(article.get("published_at", "")),
        "created_at": str(article.get("created_at", "")),
    }


@mcp.tool()
def analyze_sentiment(text: str) -> dict:
    """分析文本的情感倾向，返回 0-100 分数和标签。

    Args:
        text: 待分析的文本
    """
    if not text or not text.strip():
        return {"score": 50, "label": "中性", "detail": "空文本"}

    # 优先复用抓取管线的 JiebaAnalyzer（jieba 分词 + 4 词典 + tanh 映射）
    if _analyzer is not None:
        item = {"title": "", "content": text, "sentiment_score": 50}
        try:
            _analyzer.analyze_sentiment([item])
        except Exception:
            pass
        score = int(item.get("sentiment_score", 50))
        return {
            "score": score,
            "label": _sentiment_label(score),
            "detail": "基于 jieba 词典 + tanh 映射（与抓取管线同口径）",
        }

    # 兜底：分析器未启用时的极简词典
    positive_words = {"好", "优秀", "成功", "增长", "创新", "突破", "利好", "赞"}
    negative_words = {"差", "失败", "下跌", "危机", "问题", "风险", "利空", "崩"}
    pos_count = sum(1 for w in positive_words if w in text)
    neg_count = sum(1 for w in negative_words if w in text)
    total = pos_count + neg_count
    score = int(pos_count / total * 100) if total else 50
    return {
        "score": score,
        "label": _sentiment_label(score),
        "detail": f"正面词{pos_count}个，负面词{neg_count}个（兜底词典）",
    }


# get_incremental_news 材料字符预算：超预算按 heat 序截断并注明覆盖度
_INCREMENTAL_BUDGET = 120_000


@mcp.tool()
def get_incremental_news(start: str, end: str, max_items: int = 500,
                         distilled_only: bool = False) -> str:
    """拉取时间窗 [start, end) 内的增量新闻原料（报告 agent 专用）。

    返回**预渲染纯文本**（非 JSON）：首行原料头（含总条数与覆盖度），
    逐条一行标题 + 摘要/关键事实（服务端 _render_item 同款格式，未提炼
    条目仅标题行）。黑名单下推 SQL、按热度倒序；材料超字符预算时按热度
    截断，覆盖度在首行（任何一层截断都不丢）。
    distilled_only=True 时只拉已提炼条目（未提炼的不进报告）；批量停摆
    时服务端自动回退全量（title-only）。

    Args:
        start: 窗口起点（YYYY-MM-DD HH:MM）
        end: 窗口终点（YYYY-MM-DD HH:MM，不含）
        max_items: 返回条数上限（默认 500，最大 500）
        distilled_only: True 时只拉已提炼条目；停摆时自动回退
    """
    if _db is None or not _db.is_connected:
        raise RuntimeError("数据库未连接")

    from news.notifier import _render_item

    max_items = max(1, min(max_items, 500))
    items = _db.get_news_in_window(
        start, end, max_items,
        source_id_blacklist=_blacklist, include_distilled=True,
        distilled_only=distilled_only,
        stall_threshold_hours=_stall_threshold_hours,
        stall_skip_sources=_stall_skip_sources,
    )
    rendered = [_render_item(i + 1, it) for i, it in enumerate(items)]
    # shortcut: 「今日」在跨天窗口（周一早轮、跨多日临时请求）下不准，主人已知；要准确时改含起点的区间式
    header = f"【今日汇总】原料 · 截止 {end} · 共 {len(items)} 条"
    kept_chars = len(header)
    kept = 0
    for i, line in enumerate(rendered):
        if kept_chars + len(line) + 1 > _INCREMENTAL_BUDGET:
            break
        kept_chars += len(line) + 1
        kept = i + 1
    if kept < len(items):
        # 覆盖度在首部：后续截断/压缩都不会把它挤出材料
        header += f"（已按热度取前 {kept} 条）"
    return "\n".join([header] + rendered[:kept])


@mcp.tool()
def get_market_summary(topic: str = "", days: int = 1) -> dict:
    """近 N 天市场汇总：按事件类型分组统计 + significance 必读清单。

    聚合由 SQL 现算（毫秒、零 token），给的是无偏完整样本 + 必读清单；
    "意味着什么/为什么"仍需你结合各篇 summary 自行综合。提炼层为空时
    返回 available=false。

    Args:
        topic: 可选主题过滤（匹配标题或实体名，如 "芯片"、"房地产"）
        days: 时间窗口（默认 1=当日）
    """
    if _db is None or not _db.is_connected:
        raise RuntimeError("数据库未连接")

    result = _db.get_market_summary(topic=topic.strip(), days=days)
    if not result["stats"]:
        return {
            "available": False,
            "reason": "新闻提炼层为空或该主题无记录",
            "hint": "请改用 search_news",
        }
    return {"available": True, **result}


@mcp.tool()
def get_source_stats(source_id: str = "") -> list[dict]:
    """获取新闻来源的统计数据。

    Args:
        source_id: 来源名称（可选，为空返回全部来源统计）
    """
    if _db is None or not _db.is_connected:
        raise RuntimeError("数据库未连接")

    all_stats = _db.get_stats()
    sources = all_stats.get("by_source", [])
    if source_id:
        sources = [s for s in sources if s.get("source_name") == source_id]
    return [
        {"source_name": s["source_name"], "count": s["cnt"]}
        for s in sources
    ]


# ======================================================================
# CLI 入口
# ======================================================================


def main() -> None:
    """入口：支持 stdio 和 SSE 两种传输模式。"""
    parser = argparse.ArgumentParser(description="NewsRadar MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse"],
        default="stdio",
        help="传输模式 (default: stdio)",
    )
    parser.add_argument("--host", default="127.0.0.1",
                        help="SSE 模式监听地址 (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8001, help="SSE 模式监听端口 (default: 8001)")
    parser.add_argument(
        "--config",
        default="config/config.yaml",
        help="配置文件路径 (default: config/config.yaml)",
    )
    args = parser.parse_args()

    # 延迟初始化 DB（SSE 模式需要在 FastMCP 启动前初始化）
    init_db(args.config)

    if args.transport == "sse":
        # 用 CLI 参数覆盖 FastMCP 构造时的默认值
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        print(f"[MCP Server] Starting SSE on "
              f"http://{args.host}:{args.port}/sse")
        mcp.run(transport="sse")
    else:
        # stdio 模式：标准输入输出
        print("[MCP Server] Starting stdio mode", file=sys.stderr)
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
