# 实施计划：热点新闻筛选向下级联修正（全局栏不随 tier 收窄）

**目标一句话**：修正 faceted 越界——选 tier 只影响层级以下，不影响层级 tab 自身、不影响全局状态栏；全局栏只按日期+搜索词算。

**方案两三句**：`get_stats` 主统计查询去掉 tier 条件（tier 只进 by_source）；新增 `get_today_count` 供全局栏用；路由拆成「全局栏（日期+搜索）」「层级/源/情绪 filter 计数（向下级联）」「关键字列表」三组数据源。

**设计文档**：`docs/specs/2026-12-03-hot-news-filter-cascade.md` 第 8 节「修正：向下级联」（本计划与之配套，两份都看）。

## 全局约束（主人已定）

- 全局状态栏 4 个数（今日热点 / 利好信号 / 即时影响 / 情绪分布）= **只按日期范围 + 搜索词**，不含任何 facet（tier/源/情绪/关键字）。
- 层级 tab 计数（t1–t4 与「全部」）= 日期+搜索+源+情绪+关键字，**不含 tier**。
- 新闻源列表、关键字列表、情绪 filter 计数 = 层级之下，**继续随 tier 收窄**（现状正确，不动其口径）。
- `get_stats` 外部调用方（market_overview、MCP news_server、两个测试文件）向后兼容：只加/改可选参数，默认行为不变。
- 情绪阈值沿用 67/33；搜索 CJK/非 CJK 分支照抄现有写法。
- 未经协调者验收不得合并；合并前必走 PR 评审。
- 测试禁 skip、禁恒真断言。

## 任务 1：get_stats 主统计去掉 tier

文件 `storage/postgres.py:2390`（当前 `get_stats`）。

重构条件拼装为「共享条件不含 tier」：

1. `conditions` 初始 = `["(confidence IS NULL OR confidence >= 20)"]` + 日期 + search + sentiment + keywords（**不再包含 tier**）。
2. by_source：`source_where_clause` = `conditions` + 若 tier 非空追加 `tier = %s`（源列表是层级之下，仍随 tier 收窄）。参数 = 对应 params + tier 值。
3. 主统计：`where_clause` = `conditions` + 若 source_ids 非空追加 `source_id = ANY(%s)`（**不含 tier**）。参数 = 对应 params + source_ids 列表。

即把「tier」从共享 conditions 挪到 by_source 分支。两条查询的 conditions/params 各自独立构建、顺序固定；单连接两次 execute 结构不变。tier 分组仍由主查询内的 `FILTER (WHERE tier = N)` 完成。

更新函数 docstring 与注释：主统计 = 除 tier 外全部已选条件；by_source = 除 source_ids 外全部已选条件（含 tier）。

验证：`uv run pytest tests/test_postgres_query_filters.py -x -q`（含任务 6 改写的断言）。

## 任务 2：新增 get_today_count

文件 `storage/postgres.py`，加在 `get_stats` 之后。签名与逻辑：

```python
def get_today_count(self, date_from: Optional[str] = None,
                    date_to: Optional[str] = None,
                    search: Optional[str] = None) -> int:
    """今日新增文章数（只按日期范围+搜索词，不含任何 facet）。"""
    conditions = ["(confidence IS NULL OR confidence >= 20)",
                  "COALESCE(crawled_at, created_at) >= CURRENT_DATE",
                  "COALESCE(crawled_at, created_at) < CURRENT_DATE + interval '1 day'"]
    params: List[Any] = []
    # date_from / date_to / search 三个条件块照抄 get_stats 现有写法（postgres.py 内搜索的 CJK/非 CJK 分支）
    ...
    with self.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM news_articles WHERE {' AND '.join(conditions)}", params)
            return cur.fetchone()[0]
```

日期/搜索条件块从 get_stats 原样抄（`COALESCE(crawled_at, created_at) >= %s::date` 等）。

验证：见任务 6 新用例。

## 任务 3：路由拆分数据源

文件 `web/news.py`，`hot_news` 路由内（当前 `:269-287` 一带）。

改动为：

```python
# —— 全局状态栏（日期+搜索，不含 facet）——
global_today = db.get_today_count(date_from=date_from, date_to=date_to, search=search)
global_sentiment = db.get_sentiment_counts(
    search=search, date_from=date_from, date_to=date_to,
)   # 不传 tier/keywords/source_ids → 全局情绪分布
global_high_impact = db.get_high_impact_count(
    search=search, date_from=date_from, date_to=date_to,
)   # 不传 tier/keywords/sentiment/source_ids → 全局即时影响

# —— 层级 tab 计数 + 源列表（get_stats，主统计已不含 tier）——
stats_data = db.get_stats(
    date_from=date_from, date_to=date_to, search=search,
    source_ids=source or None,
    tier=tier_filter, sentiment=sentiment, keywords=keyword or None,
)   # tier 只作用于 by_source

# —— 情绪 filter 计数（层级之下，随 tier）——
toggle_sentiment = db.get_sentiment_counts(
    tier=tier_filter, keywords=keyword, search=search,
    date_from=date_from, date_to=date_to, source_ids=source or None,
)

keyword_list = db.get_keyword_counts(
    tier=tier_filter, sentiment=sentiment, search=search,
    date_from=date_from, date_to=date_to, source_ids=source or None,
)
```

模板变量映射替换：
- `today_hot=stats_data["today_count"]` → `today_hot=global_today`
- `positive_signal=sentiment_counts["positive"]` → `positive_signal=global_sentiment["positive"]`
- `sentiment_counts=sentiment_counts` / `sentiment_pct=...` → 用 `global_sentiment`
- `high_impact=high_impact` → `high_impact=global_high_impact`
- `sentiment_toggles` 列表的 `count` 字段 → 用 `toggle_sentiment`（原从 `sentiment_counts` 取，现从 `toggle_sentiment` 取）

其余（tier_labels_with_counts、source_options、masonry_cards、分页等）不变。`get_news_count`/`get_recent_news` 的结果列表仍走全条件（含 tier），不动。

验证：`uv run pytest tests/test_web_routes.py -x -q`。

## 任务 4：模板无改动

`web/templates/components/control_deck.html` 的变量名（today_hot / positive_signal / sentiment_counts / sentiment_pct / high_impact / sentiment_toggles）不变，任务 3 只改路由传入的值，模板无需改。仅确认一遍这些变量名在路由里都还有赋值（不残留旧变量名导致的 Undefined 渲染）。

## 任务 5：更新既有测试断言

文件 `tests/test_postgres_query_filters.py`，`TestFacetedCascade`：

- `test_get_stats_faceted_conditions`（当前断言主统计含 `tier = %s`）：**反转**——`main_sql` 不得含 `"tier = %s"` 且 main_params 不得含 `2`；`source_sql`（by_source）必须含 `"tier = %s"` 且 source_params 含 `2`。其余断言（sentiment/keywords/source_id ANY 在主统计、by_source 不含 source ANY）保留。
- `test_get_stats_by_source_excludes_tier_zero`：保留（tier=None 时 by_source 无 tier）。

文件 `tests/test_web_routes.py`，`test_hot_news_route_faceted_call_args`：按任务 3 的真实调用更新：
- `db.get_stats` 仍收到 `tier=2`（供 by_source），不变。
- `db.get_sentiment_counts` 被调两次：断言 `call_args_list` 里一次 kwargs 含 `tier=2`（toggle）、一次不含 tier 键或 tier=None（global），两者都含 `search='英伟达'`。
- `db.get_high_impact_count` 收到 `search='英伟达'` 且不含 tier/keywords/sentiment 键（或为 None）。
- `db.get_today_count` 收到 `search='英伟达'`。
- 断言全局栏与 tier 无关：global 那次 `get_sentiment_counts` 的 kwargs 里没有 tier 参数（或用 None 表达均可，以 mock 调用时实际传入为准）。

## 任务 6：补测试（先写失败 → 实现 → 绿）

文件 `tests/test_postgres_query_filters.py`：

1. `test_get_today_count_scope`：`db.get_today_count(date_from='2026-12-03', search='英伟达')` → 捕获 SQL，断言含 `>= CURRENT_DATE`、`< CURRENT_DATE + interval`、`ILIKE`、日期条件；**不含** `tier = %s`。
2. `test_get_stats_main_query_ignores_tier`（如任务 5 的用例已覆盖可省，不重复造同义用例）：`db.get_stats(tier=2)` → 主统计 SQL 不含 `tier = %s`，by_source SQL 含。

验证命令（任务 6 写完、任务 5 改完后一起跑）：
```
uv run pytest tests/test_postgres_query_filters.py tests/test_web_routes.py -q
```

## 任务 7：全量回归与提交

1. `uv run pytest tests/ -q` 全绿（`test_agent_tools.py` 那 2 个 PATH 环境失败在 uv 下应全绿；若仍出现且 master 上同现则注明）。
2. 把本计划与 spec（第 8 节）一并提交。提交信息：`fix(web): 筛选向下级联——tier 不影响层级 tab 计数与全局状态栏`，按仓库署名规范加 Co-Authored-By 行。
3. 不合并不开 PR，报告：分支名、commit hash、测试输出摘要、`git diff master...HEAD --stat`。全局栏与 tier 解耦用一个 live-DB 或模板渲染证据说明（如 `/hot-news?tier=2` 下全局栏数值与无 tier 时一致）。

## 执行时问协调者的情况

- 若 `sentiment_toggles` 与 `global_sentiment` 在模板里还有别的引用（grep 确认变量名），先报再改。
- 若 `get_today_count` 的搜索条件块与 get_stats 现有写法有出入导致重复代码，先报协调者确认照抄范围。
