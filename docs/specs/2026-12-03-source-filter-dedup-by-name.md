# 源筛选去重：source_id → source_name

日期：2026-12-03
状态：方案 A 已获主人批准

## 背景与痛点

hot-news 页「新闻源」筛选下拉现在一行一个 `source_id`。同一家媒体在 config 里拆了多个子源、但显示名相同，导致下拉出现重复项，且选一个只能筛中该子源，漏掉同名的其它子源：

- 财联社：`cls-hot` + `cls-depth`
- 华尔街见闻：`wallstreetcn-hot` + `wallstreetcn-news`
- 东方财富：`eastmoney-stock` + `eastmoney-partener`

用户看到两条「财联社」，选 `cls-hot` 会漏掉 `cls-depth` 的文章。

## 目标

按 `source_name` 去重：同名子源在筛选下拉合成一条，选中即筛中该名下全部子源。

## 非目标

- 不改 config 源定义（子源仍各自抓取、各自入库）。
- 不改写入/去重唯一键（`source_id + url/guid` 保持不变）。
- 不改 settings 源管理页（那里一行一个真实源，按 id 管理是正确口径）。
- 不改 MCP `get_source_stats` 的既有过滤逻辑（它本就按 name 匹配，只是参数名误叫 `source_id`）。

## 方案（主人已定：A）

全链路把筛选维度从 `source_id` 换成 `source_name`，不做 name→id 展开：

- 6 个查询方法参数 `source_ids` → `source_names`，谓词 `source_id = ANY(%s)` → `source_name = ANY(%s)`。
- `get_stats` 的 `by_source` 子查询 `GROUP BY source_id, source_name` → `GROUP BY source_name`，结果不再带 `source_id`。
- web 层 `source` 查询参数值从 id 变 name，删掉 `_source_name_map` 映射。
- 前端 toggle 键从 `source_id` 换成 `source_name`。

## 备选与取舍

- **B. 保留 source_id 内部过滤，前端发 name、后端展开成 ids**：多一层 name→ids 映射（读 config 或查库），代码更多，且 name→ids 依赖配置一致性。放弃。
- **A. 直接按 name 过滤（选定）**：语义最直接、代码最少，还删掉 `_source_name_map`。代价是 `source_name` 非唯一键——当前三组同名项都是同一家的子源，合并正确；若将来两个真正不同的源撞名会误合并（当前不存在）。

## 技术上下文

- 存储层 `storage/postgres.py`：6 个方法带 `source_ids` 参数——`get_recent_news`(1596)、`get_news_count`(2102)、`get_sentiment_counts`(2173)、`get_keyword_counts`(2236)、`get_high_impact_count`(2295)、`get_stats`(2393)。
- 注意 `get_news_in_window`(1679) 的 `source_id_blacklist`(1681) 是另一件事（微信推送黑名单），**不要动**。
- web 层 `web/news.py` hot_news 路由：5 处 `source_ids=source` 透传；`_source_name_map`(342)；`source_options`(401)。
- 前端 `web/templates/components/control_deck.html`：toggleSource 按钮(80-83)、JS(182-198)。
- 连带消费方：`market_overview` 首页「热门来源 top-8」、MCP `get_source_stats` 都读 `by_source` 的 `source_name`+`cnt`（不读 source_id），随 by_source 去重后它们也按 name 合并（主人已接受）。

## 边界与错误处理

- 空/不存在的 `source_name`：SQL `source_name = ANY(...)` 匹配不到，返回空，与现在 source_id 语义一致，无需额外处理。
- 中文 `source_name` 走 URL 参数：与现有 keyword 中文 tag 同机制（`tojson` + `URLSearchParams`），已验证可用。
- 旧链接 `source=<id>`（如 `source=cls-hot`）切换后不再命中，需重选。属一次性、内部工具，影响可忽略。

## 风险与遗留

- `source_name` 上无索引（待 worker 确认）；量级小，基本无碍。
- `source_name` 非唯一键的远期风险见「备选」；当前无触发场景。
