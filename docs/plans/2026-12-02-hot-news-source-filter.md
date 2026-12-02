# hot-news 新闻源筛选 — 实施文档

**目标一句话**：hot-news 页 control deck 新增「新闻源」多选筛选（按 `source_id`），列表与全部统计联动。
**方案**：DB 六个查询函数加 `source_ids` 参数（`source_id = ANY(%s)`），`get_stats` 的 by_source 改为按 `(source_id, source_name)` 分组，路由加 `source` query 参数透传，模板新增一行 tag（复用 keyword-tag 样式与交互）。
**设计依据**：`docs/specs/2026-12-02-hot-news-source-filter.md`（两份一起读）。

## 全局约束

- URL 参数名 **`source`**（多值重复参数，同 `keyword` 模式）；DB 函数形参名 **`source_ids: Optional[List[str]] = None`**，条件统一 **`source_id = ANY(%s)`**，参数 `list(source_ids)`；空列表/None 不拼子句。
- **不新增任何 CSS**（`web/static/css/app.css` 零改动）；源 tag 复用 `.keyword-tag` 类，计数 span 复用 `.tier-seg-count` 类。
- 模板上下文字段名：`current_sources`（已选 source_id 列表，模板渲染用）、源列表沿用 `stats_data` 内的 `by_source`（渲染处由路由组装好 `source_options`：每项 `{source_id, source_name, cnt}`，cnt 降序）。
- 默认不改任何现有调用方行为：所有新参数默认 None；`web/news.py:204`（market_overview 的 `by_source[:8]`）继续只读 `source_name`/`cnt`，不改。
- 不碰日期筛选、搜索、分页、自动刷新逻辑本身，只补参数透传。
- 测试跑法：`python -m pytest tests/test_postgres_query_filters.py tests/test_web_routes.py -q`，收尾跑 `python -m pytest -q`（integration 默认排除）。每个任务结束 commit 一次。

## 任务 1：DB 层 + SQL-capture 测试

**1a. 先写失败测试**：`tests/test_postgres_query_filters.py` 新增测试类 `TestSourceIdsFilter`（用现有 `db` / `mock_cursor` / `capture_sql` fixtures，参照 `TestFilterDefaults` 写法）：

- `test_source_ids_in_get_recent_news`：`db.get_recent_news(source_ids=["s1", "s2"])` → sql 含 `"source_id = ANY(%s)"`，params 含 `["s1", "s2"]`。
- `test_source_ids_in_get_news_count` / `..._get_sentiment_counts` / `..._get_keyword_counts` / `..._get_high_impact_count` / `..._get_stats`：同上断言（get_stats 传 `source_ids=["s1"]`）。
- `test_no_source_ids_no_clause`：`db.get_recent_news()` → sql 不含 `"ANY(%s)"`。
- `test_stats_by_source_groups_by_id`：`db.get_stats()`（mock `fetchone` 返回含各计数的 dict、`fetchall` 返回 `[{"source_id": "s1", "source_name": "X", "cnt": 3}]`）→ `capture_sql` 取到的**最后一次** execute（即 by_source 查询）sql 含 `"GROUP BY source_id, source_name"`。

跑：`python -m pytest tests/test_postgres_query_filters.py -q` → 全部新测试失败（TypeError: unexpected keyword `source_ids`）。确认后提交测试（commit: `test: source_ids filter SQL-capture 用例（红）`）。

**1b. 最小实现**：`storage/postgres.py`：

- 六个函数签名末尾各加 `source_ids: Optional[List[str]] = None`：`get_recent_news`（:1574，加在 `order_by` 之后）、`get_news_count`（:2081）、`get_sentiment_counts`（:2153）、`get_keyword_counts`（:2211，加在 `date_to` 之后）、`get_high_impact_count`（:2266）、`get_stats`（:2359）。
- 每个函数在日期条件之后追加：`if source_ids: conditions.append("source_id = ANY(%s)"); params.append(list(source_ids))`。get_stats 例外：`source_ids` 只进主统计查询的 where（加在 search 分支后），**by_source 子查询沿用仅日期（+search）的 where，不含 source_ids**。
- `get_stats` 的 by_source 查询（:2403-2406）改为：`SELECT source_id, source_name, COUNT(*) AS cnt FROM news_articles{where_clause} GROUP BY source_id, source_name ORDER BY cnt DESC`（其余不动）。

跑 1a 测试 → 全绿。再跑 `python -m pytest tests/test_postgres_batch.py tests/test_postgres_query_methods.py -q` 确认无回归。提交（commit: `feat(db): 查询函数支持 source_ids 过滤，by_source 按 source_id 分组`）。

## 任务 2：路由层 + mock 路由测试

**2a. 先写失败测试**：`tests/test_web_routes.py`：

- `_make_client` 的 `db.get_stats.return_value` 补 `"by_source": [{"source_id": "s1", "source_name": "源A", "cnt": 5}, {"source_id": "s2", "source_name": "源B", "cnt": 3}]`。
- `test_hot_news_source_filter_passed_to_db`：`client.get("/hot-news", params=[("source", "s1"), ("source", "s2")])` → 200；断言 `db.get_recent_news.call_args.kwargs["source_ids"] == ["s1", "s2"]`，`db.get_stats.call_args.kwargs["source_ids"] == ["s1", "s2"]`，`db.get_news_count.call_args.kwargs["source_ids"] == ["s1", "s2"]`；响应 HTML 含 `>源A<` 与 active chip `源A`。
- `test_hot_news_no_source_passes_none`：`client.get("/hot-news")` → `db.get_recent_news.call_args.kwargs["source_ids"] is None`。

跑 → 新测试失败（路由不接受 source）。提交（commit: `test: hot-news source 参数路由用例（红）`）。

**2b. 最小实现**：`web/news.py` `hot_news` 路由（:222）：

- 签名加 `source: List[str] = Query(None)`（放 `keyword` 之后）；函数体 `source = source or []`；向六个 db 调用（get_recent_news / get_news_count / get_stats / get_sentiment_counts / get_keyword_counts / get_high_impact_count）统一传 `source_ids=source or None`。注意：`get_stats` 的 `source_ids` 只作用于主统计查询（tier 计数联动），**by_source 子查询只用日期条件、不带 source_ids**——源 tag 行不随已选源收缩，与关键词行行为一致（见 spec §3）。
- `active_filters`：`_source_name_map = {s["source_id"]: s["source_name"] for s in stats_data["by_source"]}`；`for sid in source:` append `{"label": _source_name_map.get(sid, sid), "type": "source", "remove_url": _remove_filter(request, "source", sid)}`（放 keyword 之后）。
- 渲染上下文加：`current_sources=source, source_options=[{"source_id": s["source_id"], "source_name": s["source_name"], "cnt": s["cnt"]} for s in stats_data["by_source"]]`。

跑 2a → 全绿；跑 `python -m pytest tests/test_web_routes.py -q` 全绿。提交（commit: `feat(web): /hot-news 接受 source 多选参数并透传`）。

## 任务 3：模板层

**3a. control_deck.html**：

- 层级 section（行 61-73 的 `</div>` 收口后）与情绪 section 之间插入：

```html
<!-- Sources -->
<div class="deck-filter-section">
  <span class="deck-filter-label">新闻源</span>
  <div class="keyword-scroll-wrap">
    <div class="keyword-scroll">
      {% for s in source_options %}
      <button onclick="toggleSource('{{ s.source_id }}')"
         class="keyword-tag{% if s.source_id in current_sources %} active{% endif %}">{{ s.source_name }} <span class="tier-seg-count">{{ s.cnt }}</span></button>
      {% endfor %}
    </div>
  </div>
</div>
```

- script 区克隆 `toggleKeyword`（149-166 行）为 `toggleSource`，逐字符相同但参数名 `source`。
- 层级链接 href（行 66）与情绪链接 href（行 80）末尾（keyword 循环之后）各追加 `{% for s in current_sources %}&source={{ s }}{% endfor %}`。
- 「清除全部」href（行 114）保持原样（它本来就重置全部筛选）。

**3b. hot_news.html**：三处分页链接（行 248 / 260 / 266）在 `date_from`/`date_to` 片段之后各追加 `{% for s in current_sources %}&source={{ s }}{% endfor %}`。

验证：`python -m pytest tests/test_web_routes.py -q`（2a 的 HTML 断言覆盖 tag 渲染）；肉眼检查两模板 `{% if %}` 与引号配对。提交（commit: `feat(web): control deck 新闻源多选筛选行`）。

## 任务 4：收尾

1. `python -m pytest -q` 全量（integration 默认排除），全绿才继续。
2. 自查设计文档 §2 目标逐条满足；§6 边界：source 传空串 → 路由 `source = source or []` 后 `or None` 仍为 None 语义（`[""]` 过滤后列表含空串的情形按现有 keyword 行为对齐，不特殊处理）。
3. 开 PR（feature 分支，标题 `feat: hot-news 新闻源多选筛选（source_id，统计联动）`），PR 描述附两份文档路径。**你拥有这个 PR 直到可合并：盯 checks 和 review，修完所有失败/意见后汇报。**
