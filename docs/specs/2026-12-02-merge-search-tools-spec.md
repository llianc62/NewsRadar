# 技术设计文档：合并 MCP 搜索工具为单一 search_news

日期：2026-12-02 ｜ 状态：方案与 A/B 两点主人已定稿（本聊天）

## 1. 背景与痛点

MCP 对外有两个搜索工具：
- `search_news`（news_server.py:102）：关键词匹配 title+summary，全量历史、无时间窗，返回 list。
- `search_news_semantic`（news_server.py:270）：向量+词面双通道 RRF，词面通道匹配 title+summary+**content**，默认 7 天窗，返回 `{"mode", "items"}`。

问题：唯一消费者是自家 AI agent，而 agent 基础提示词（agent/Agent.md:11、20）**只教它用弱的 `search_news`**——语义检索造好了基本闲置，agent 的默认搜索路径没有享受到双通道能力。

## 2. 目标 / 非目标（主人已定）

**目标**
- 对外只留 `search_news`，签名 `search_news(query, days=0, event_type="", limit=10)`：
  - `days=0` → 不限时间（**主人定**：继承基础版全量语义，agent 提问通常不带时间感）；`days>0` → 近 N 天窗。
  - 内部引擎用现 `search_news_semantic` 的实现（postgres.py:1926）：词面通道是基础版的严格超集（多匹配 content），基础版 DB 方法（postgres.py:1715）整条删除。
  - `event_type` 过滤保留现状语义（**主人定**）：只返回有该类提炼行的文章（`d.event_type = %s` 排除 NULL 行）——传它等于"只搜被提炼过的高价值源"。
- `search_news_semantic` MCP 工具直接下线，不留兼容别名（无外部消费者）。
- agent/Agent.md 提示词更新：教参数用法（问近期行情传 days，要事件分类传 event_type）。
- 返回结构统一 `{"mode": "vector+keyword"|"keyword-only", "items": [...]}`。

**非目标**
- 不动 get_hot_topics / get_news_detail / get_entity_news 等其他工具。
- 不改 web 前端（已核实不调用这两个方法）。
- 不做 MCP 旧工具名兼容。

## 3. 备选与取舍

| 方案 | 结论 |
|---|---|
| 保持两个工具，改提示词引导 agent 用语义版 | 否——工具职责重叠，agent 认知负担大，主人已定合并 |
| 语义版改名 search_news，删基础版（选定） | 单一数据访问路径，agent 默认搜索自动升级 |
| 保留 search_news_semantic 作 deprecated 别名 | 否——唯一消费者是自家 agent，改提示词即可，无兼容负担 |

## 4. 技术上下文（衔接点）

- `agent/mcp/news_server.py:102-130`（search_news 工具重写）、`:270-304`（semantic 工具删除）。
- `storage/postgres.py:1715`（基础版 DB 方法，删）；`:1926-2030`（语义方法，成为唯一引擎，改名 search_news，days=0 表示不限时）。
- `agent/factory.py:41`（"search_news": 2 权重表；semantic 若有条目一并清理）。
- `agent/executor.py:82`（顶层 list 工具返回适配——search_news 改 dict 后，此处把 search_news 移出 list 适配名单；get_source_stats 仍走 list）。
- `agent/Agent.md:11、20`（提示词更新）。
- `cli/agent.py`（一处 search_news 引用，更新到新签名）。
- 测试：test_mcp_news_server.py、test_news_distill_db.py、test_news_distill_integration.py 等需跟随更新。

## 5. 边界与错误处理

- `days` 窗口条件用现语义版写法（`COALESCE(published_at, created_at) >= NOW() - make_interval(days => %s)`）；`days=0` 或负数 → 不加时间条件。
- limit 上限统一 50（基础版曾 50，语义版曾 20）。
- embedding 不可用 → mode=keyword-only 自动降级（现状逻辑不动）。
- days=0 全量时向量通道仍工作（news_embeddings 有史以来全部提炼行的向量），老文章无向量则词面通道覆盖。
- MCP 工具 schema 变更后 agent 侧 SSE 客户端重连即拿到新 schema（client.py 重连机制已有）。
- 删除基础版 DB 方法前 grep 全库调用点（web/ cli/ main.py 均已核实无调用，仅测试引用）。

## 6. 风险与遗留

- 若有未知的外部脚本直连 MCP（8001 端口 SSE）调 search_news_semantic 会断——当前未发现任何此类调用。
- 提示词改动影响 agent 行为（教它传 days/event_type 的时机写得太激进可能过度传参）——提示词措辞保守，只在明确需要时传。
- 与 item 11（提炼黑名单）同碰 storage/postgres.py 但不同函数、不同区域；同碰 agent/mcp/news_server.py 的只有本工单。PR 合并顺序无硬约束，若 git 冲突以后合并者 rebase 解决。
