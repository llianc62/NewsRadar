# 源筛选去重（source_id → source_name）— 实施文档

**目标一句话**：hot-news 页「新闻源」筛选维度从 `source_id` 改为 `source_name`，同名子源合成一条、选中即筛中该名下全部子源。
**方案**：方案 A —— 全链路把筛选维度换成 `source_name`（6 个查询方法参数 `source_ids`→`source_names`、谓词 `source_id = ANY`→`source_name = ANY`、`get_stats` 的 by_source 按 name 分组），web 层 `source` 参数值从 id 变 name、删掉 `_source_name_map`，前端 toggle 键换成 `source_name`。不改 config 源定义、不改写入/去重唯一键、不改 settings 源管理页。
**设计依据**：`../specs/2026-12-03-source-filter-dedup-by-name.md`（两份一起读）。

## 实施任务

### 任务 1：存储层 6 方法改名 + 改谓词

文件 `storage/postgres.py`。每个方法的 `source_ids` 参数改名 `source_names`，过滤块 `if source_ids:` → `if source_names:`、`source_id = ANY(%s)` → `source_name = ANY(%s)`、`list(source_ids)` → `list(source_names)`：

- `get_recent_news`：参数 1596；过滤块 1655-1657。
- `get_news_count`：参数 2102；过滤块 2150-2152。
- `get_sentiment_counts`：参数 2173；过滤块 2210-2212。
- `get_keyword_counts`：参数 2236；过滤块 2271-2273。
- `get_high_impact_count`：参数 2295；过滤块 2345-2347。
- `get_stats`：参数 2393；过滤块 2443-2445（这里是 `stats_conditions`/`stats_params`）；by_source 子查询 2473 的 `GROUP BY source_id, source_name` → `GROUP BY source_name`，SELECT 里去掉 `source_id` 列，只留 `source_name` + `COUNT(*) AS cnt`。

验证：`grep -n "source_id = ANY\|source_ids" storage/postgres.py` 应只剩 `get_news_in_window` 的 `NOT (source_id = ANY(%s))`（黑名单，保留）。

### 任务 2：web 层 news.py 改名 + 删映射 + 改 options

文件 `web/news.py`：

1. 5 处 `source_ids=source or None` → `source_names=source or None`（行 260、266、281、288、293）。
2. 341-350 active_filters 的 source 分支改成直接 label=name，删掉 `_source_name_map`：

```python
if source:
    for name in source:
        active_filters.append({
            "label": name,
            "type": "source",
            "remove_url": _remove_filter(request, "source", name),
        })
```

3. 401-404 `source_options` 改成：

```python
source_options=[
    {"source_name": s["source_name"], "cnt": s["cnt"]}
    for s in stats_data["by_source"]
],
```

验证：`grep -n "source_ids\|_source_name_map" web/news.py` 在 hot_news 路由内无残留（news_detail 等其它路由的 source_name 展示不受影响）。

### 任务 3：前端模板改键

文件 `web/templates/components/control_deck.html`：

1. 行 81 `toggleSource({{ s.source_id|tojson }})` → `toggleSource({{ s.source_name|tojson }})`。
2. 行 82 `{% if s.source_id in current_sources %}` → `{% if s.source_name in current_sources %}`。
3. JS `toggleSource`（182-198）函数体逻辑不变，参数名 `sid` 可改 `name`（纯可读性，可选）。

验证：页面「新闻源」区按钮按 `source_name` 渲染，点中文名后 URL 带 `source=<urlencoded 名>`。

### 任务 4：改测试

- `tests/test_postgres_query_filters.py`：183-300 所有 `source_id = ANY(%s)` → `source_name = ANY(%s)`；`source_ids=` → `source_names=`；`test_stats_by_source_groups_by_id`(246) 的 `GROUP BY source_id, source_name` → `GROUP BY source_name`，by_source fixture 去掉 `source_id` 键。
- `tests/test_postgres_query_methods.py`：186 `"GROUP BY source_id, source_name"` → `"GROUP BY source_name"`；170 附近 by_source fixture 已是 `source_name` 结构，无需动；348-359 `source_id_blacklist` 测试**不动**。
- `tests/test_web_routes.py`：46-58 的 `source_ids` 断言 → `source_names`；20-22 / 90 的 by_source fixture 去掉 `source_id`；121-142 向下级联测试里的 `source_ids` 关键字 → `source_names`。
- `tests/test_mcp_news_server.py`：确认 get_source_stats 测试无 source_id 依赖（当前未见）；若有，按 source_name 调整。

验证：全量 pytest 通过，无 skip、无注释掉的用例；对本次改动的方法先跑单项确认红→绿。

### 任务 5：真库集成

沿用仓库既有模式：至少跑 SQL-capture mock 的针对性断言；若仓库支持（`tests/test_pg_smoke_integration.py`），跑一次真实 PG 集成，确认 `source_name = ANY` 在真实 SQL 上合法（列存在、无歧义）。顺带确认 `source_name` 列上是否有索引（无也无碍，量级小，只需在报告里说明）。
