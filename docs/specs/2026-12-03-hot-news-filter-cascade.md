# 热点新闻页筛选联动修复（faceted 口径统一）

日期：2026-12-03 · Item #25 · 状态：已与主人敲定（三个设计问题已拍板）

## 1. 背景与痛点

热点新闻页 `/hot-news` 有四级筛选：日期、层级（Tier）、情绪、新闻源，外加关键字（tag）多选和搜索词。主人反馈**选了 Tier 后新闻源列表不变**，关键字/Tag 联动也不对，需要重新设计修复。

只读调研结论（详见 item #25 评论）：不是前端没写联动，是**后端每个筛选区块的查询缺参数**：

| 区块 | 数据来源 | 现状 |
|---|---|---|
| Tier 标签计数 | `get_stats`（只收 source/日期） | ❌ 不随情绪/关键字收窄 |
| 新闻源列表 | `get_stats` 的 by_source（只收日期） | ❌ 不随 Tier/情绪/关键字/搜索变（主人反馈的核心问题） |
| 情绪计数 | `get_sentiment_counts`（收全部其余条件） | ✅ 基本正确 |
| 主题关键字 | `get_keyword_counts`（收 tier/情绪/日期/源） | ❌ 不随搜索词变 |

附带发现的真 bug：`control_deck.html` 里 Tier/情绪链接是手拼 URL——丢 `search` 参数；`?all=1` 模式下 `date_from=None` 渲染成字面 `None`，点击返回 400。同样手拼 URL 在分页处重复 3 次。

## 2. 目标与非目标

**目标**
1. 统一为标准 faceted 口径：**每一级选项/计数 = 其余所有已选条件（不含本维度）筛出的结果集**。
   - 选 Tier → 新闻源列表只显示该 Tier 下实际有新闻的源（0 条的源隐藏——主人已定）
   - Tier 计数随情绪/关键字/源/搜索收窄（主人已定：要）
   - 关键字列表随搜索词收窄
2. 新闻源保持多选（主人已定），源列表自身不随已选源收缩。
3. 消灭手拼 URL 的丢参/None 渲染 bug。

**非目标**
- 不改筛选 UI 的视觉/交互形态（仍是链接+tag 按钮跳转刷新，无 SPA/AJAX）。
- 不动 `/hot-news` 以外的页面（首页 market_overview、MCP news_server 共用 `get_stats` 但调用参数不变，行为不变）。
- 不加新筛选维度、不做 URL 规范化。

## 3. 总体技术结构

一次页面请求中，四个 facet 查询各自带"其余所有已选条件"：

```
请求 query: tier, sentiment, keyword[], source[], search, date_from/to
   ├─ get_stats(tier?, sentiment?, keywords?, search?, source_ids?, dates)
   │    ├─ 主统计（tier 计数+总数+今日）← 全部条件（tier 天然按行分组）
   │    └─ by_source ← 除 source_ids 外全部条件（多选，主人已定）
   ├─ get_sentiment_counts ← 除 sentiment 外全部（已正确，不动）
   ├─ get_keyword_counts ← 除 keyword 外全部（补 search 参数）
   └─ get_high_impact_count ← 补 sentiment 参数
```

前端：Tier/情绪/分页/清除全部改用 `URLSearchParams` JS toggle（与现有 `toggleKeyword`/`toggleSource` 同款），天然保留全部参数、不渲染 None。

## 4. 备选与取舍

- **A（选定）**：现有函数加可选参数，统一调用口径。改动集中在 `get_stats` + 路由传参，向后兼容（4 个外部调用方不受影响）。
- **B：新建通用 facet 查询函数**，所有计数走它。更"干净"但要同时改 5 个现有函数的调用方，diff 大、回归面广——本任务用不上这种抽象。
- **C：前端本地计算**（一次拉全量、JS 算各 facet 计数）。数据量大时分页就废了，且现在后端分页是对的，不走回头路。

## 5. 技术上下文

- `storage/postgres.py:2384` `get_stats` — 加 `tier/sentiment/keywords` 可选参数；主统计查询拼入全部条件；by_source 拼入除 source_ids 外的条件（sentiment/keywords 条件写法照抄 `get_sentiment_counts` 的现成块，postgres.py:2245-2250）。
- `storage/postgres.py:2228` `get_keyword_counts` — 加 `search` 可选参数，条件块照抄 `get_sentiment_counts` 的 CJK/非 CJK 分支。
- `storage/postgres.py:2287` `get_high_impact_count` — 加 `sentiment` 可选参数，阈值同上。
- `web/news.py:269-282` — 路由把 tier/sentiment/keywords/search 统一传给上述函数。
- `web/templates/components/control_deck.html:66,93,127` — Tier/情绪/清除全部改 JS toggle；`web/templates/pages/hot_news.html:248-266` — 分页 3 处手拼 URL 改 `goPage(n)`。
- 测试：`tests/test_postgres_query_filters.py`（SQL 条件拼装）、`tests/test_web_routes.py`（路由传参）。

## 6. 边界与错误处理

- `tier` 只接受 1-4（路由 Query 已校验 ge=0 le=4，0=全部不加条件）。
- `sentiment` 路由目前不校验取值；沿用现有函数的 elif 写法，非法值等于不加条件（与现状一致，不引入新校验）。
- `keywords`/`source_ids` 空列表不加条件。
- by_source 按条件 GROUP BY，0 条的源天然不出现在结果里——"隐藏"无需额外 HAVING。
- `?all=1` 模式（date_from=None）下，JS toggle 不写 date_from 即可，杜绝 None 渲染。
- 行为变化（我的建议，非主人明示）：`今日热点`/`即时影响` 两个统计卡数字会随筛选收窄——faceted 口径下这是自洽的；如主人希望它们恒为全量，加一个参数即可回退。

## 7. 风险与遗留

- `get_stats` 被 market_overview（web/news.py:193）、MCP news_server（agent/mcp/news_server.py:339）、两个测试文件调用：只加可选参数、默认 None，行为不变；测试里加回归用例盯住。
- sentiment 阈值（67/33）在多个函数间有重复，本次只对齐口径不做提取（实施时如顺手可提取为模块常量，不强制）。
- 遗留：路由对 sentiment 取值仍不校验（现状如此）；`?all=1` 是否保留入口不在本次范围。

## 8. 修正：向下级联（2026-12-03 晚，主人已定）

上一版 faceted 做过头，主人纠正为**向下级联**：选 tier 只影响层级以下的过滤（源/情绪/关键字/结果列表），不影响同级（层级 tab 自身计数）、不影响上级（全局状态栏 4 个统计）。

两处越界已定位：
1. **同级**：`get_stats` 主统计查询 WHERE 拼了 `tier=%s`，而该查询用 `FILTER(WHERE tier=N)` 算 t1–t4 档计数 → 选 tier=2 后 t1/t3/t4 归零。修：主统计查询不含 tier（tier 只进 by_source）。
2. **上级·全局栏**：今日热点（本次引入）、情绪分布/利好信号/即时影响（原本就有）随 tier 收窄。

**修正后口径（主人已定）**：
- 全局状态栏（今日热点/利好信号/即时影响/情绪分布）= **只按日期范围 + 搜索词**，不受任何 facet（tier/源/情绪/关键字）影响。
- 层级 tab 计数（t1–t4/全部）= 日期+搜索+情绪+关键字，不含 tier、不含源。
- 新闻源列表、关键字列表、情绪 filter 计数 = 层级之下，继续随 tier 收窄。
- 情绪分布全局栏 与 情绪 filter 计数 拆成两个 `get_sentiment_counts` 调用（前者无 tier、后者有 tier）。

实现见 `docs/plans/2026-12-03-hot-news-filter-hierarchy-fix.md`。
