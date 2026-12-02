# hot-news 新闻源筛选

日期：2026-12-02 · 状态：主人已批准方案（含 mockup），待实施

## 1. 背景与痛点

hot-news 页（`web/templates/pages/hot_news.html`）的筛选组件（control deck）目前支持三个维度：层级（tier）、情绪（sentiment）、主题关键词（keyword）。用户经常想"只看某几家源的新闻"（比如只看财新 + 华尔街见闻），现在只能靠搜索标题绕着做，做不到。新闻表 `news_articles` 本身已有 `source_id` / `source_name` 列，数据侧无障碍。

## 2. 目标 / 非目标

**目标**
- control deck 筛选区新增「新闻源」多选筛选，按 `source_id` 过滤（主人已定）。
- 选中源后，新闻列表、总数与现有统计（层级计数、情绪分布、主题词、即时影响）联动（主人已定）。
- 交互与视觉复用现有关键词行语言，零新样式。

**非目标**
- 不做源的全选/反选、搜索源名。
- 不改日期筛选、搜索、分页逻辑本身（只补参数透传）。
- 不动 market_overview 等其他页面的 by_source 展示（`web/news.py:204` 那处继续用 source_name，取前 8 条）。

## 3. 总体技术结构

```
浏览器 ──GET /hot-news?source=sid1&source=sid2&...──▶ web/news.py hot_news 路由
                                                        │
                                                        ├─ storage/postgres.py 六个查询函数
                                                        │   各加 source_ids: Optional[List[str]]
                                                        │   条件统一：source_id = ANY(%s)
                                                        │   （get_stats 的 by_source 查询改为
                                                        │     GROUP BY source_id, source_name）
                                                        ▼
                                        模板：control_deck.html 渲染源 tag 列表
                                        （来自 get_stats().by_source，按 cnt 降序）
```

- URL 参数名 `source`，多值重复参数，与 `keyword` 同一模式（主人已定多选）。
- 源 tag 列表 = 当前日期范围内有新闻的源，按条数降序；列表本身不随层级/情绪等筛选收缩（与层级计数现状一致，`get_stats` 只按日期过滤）。
- 选中源出现在「当前筛选」chip 栏，`×` 单移除（复用 `_remove_filter`，`web/news.py:70`，多值参数模式已支持）。

## 4. 备选与取舍

| 决策点 | 备选 | 取舍 |
|---|---|---|
| 过滤键 | `source_id` vs `source_name` | **source_id（主人已定）**。源改名不受影响；先例：黑名单即按 source_id（`news/keywords.py`） |
| 单/多选 | 单选 vs 多选 | **多选（主人已定）**，和主题关键词一致 |
| 统计联动 | 只过滤列表 vs 全联动 | **全联动（主人已定）**，与层级/情绪筛选行为一致 |
| 前端形态 | control deck 行内 tag vs 下拉面板（popover） | 行内 tag（主人已看 mockup 认可）。与关键词行同一语言；源数几十个、wrap 后可接受，无需多一层弹层 |
| 行位置 | 层级后 vs 主题后 | 层级后（mockup 已认可）：来源维度（层级→具体源）归一起，再排内容维度（情绪、主题） |

## 5. 技术上下文

| 文件 | 衔接点 |
|---|---|
| `web/news.py:222` | `hot_news` 路由：新增 `source: List[str] = Query(None)`；透传到全部六个 db 调用；`active_filters` 加源 chip |
| `storage/postgres.py:1574` | `get_recent_news` 加 `source_ids` 参数 |
| `storage/postgres.py:2081` | `get_news_count` 同上 |
| `storage/postgres.py:2153` | `get_sentiment_counts` 同上 |
| `storage/postgres.py:2211` | `get_keyword_counts` 同上 |
| `storage/postgres.py:2266` | `get_high_impact_count` 同上 |
| `storage/postgres.py:2403` | `get_stats` 的 by_source 查询：`SELECT source_id, source_name, COUNT(*) ... GROUP BY source_id, source_name ORDER BY cnt DESC` |
| `web/templates/components/control_deck.html` | 层级行后插「新闻源」section；`toggleSource()` 克隆 `toggleKeyword()`（149-166 行）；层级/情绪链接 href 手工拼接处必须补 `source` 参数，否则点层级会丢掉已选源 |
| `web/templates/pages/hot_news.html:248-267` | 分页链接 href 补 `{% for s in current_sources %}&source={{ s }}{% endfor %}` |
| `web/static/css/app.css` | 零新增（复用 `.keyword-tag` 系列） |
| `tests/test_web_routes.py` | mock db（`MagicMock`）模式已就绪，断言 source_ids 透传 |

## 6. 边界与错误处理

- `source` 传空串/空列表 → 视为未筛选（`source = None`），与 `keyword` 现状一致。
- `source_id` 无对应源（用户手改 URL）→ SQL 过滤自然得 0 条，走现有空态展示，不报错。
- `_remove_filter` 对多值参数按值精确移除，已选多个源时移除一个不影响其余——机制现成。
- get_stats 的 by_source 改为按 `source_id` 分组后，`market_overview` 处（`web/news.py:204`）仍取 `source_name`/`cnt` 字段，不受影响（SELECT 列是超集）。
- 自动刷新（hot_news.html 5 分钟 reload）原样保留 URL query，source 参数自然不丢。

## 7. 风险与遗留

- 六个 db 函数加参数是纯增量（默认 None 不改行为），调用方除 hot_news 路由外不感知，风险低。
- 源 tag 数量上限：范围内源可能有几十个，wrap 排版可容纳；如日后嫌长，再考虑"仅显示有新闻的前 N 个 + 展开其余"——**本次不做**。
- 实施时定：`current_sources` 在模板上下文中的字段名与 `active_filters` 里源 chip 的 label 用 `source_name`（对应 mockup）。
- 测试粒度：路由层用 mock db 断言参数透传；postgres 层 SQL 若现有 `conftest_db.py` 集成测试模式便于扩展则补一条 `source_ids` 用例，否则以路由测试为准——实施文档落定。
