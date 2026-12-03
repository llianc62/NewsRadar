# 实施计划：热点新闻页筛选联动修复（faceted 口径统一）

**目标一句话**：`/hot-news` 四级筛选按 faceted 口径联动——每级选项/计数 = 其余所有已选条件（不含本维度）筛出的结果集；0 条新闻源隐藏；源保持多选。

**方案两三句**：`get_stats`/`get_keyword_counts`/`get_high_impact_count` 加可选参数并统一路由传参；模板里手拼 URL 的 Tier/情绪/分页/清除全部改 `URLSearchParams` JS toggle，与现有 `toggleKeyword`/`toggleSource` 同款。

**设计文档**：`docs/specs/2026-12-03-hot-news-filter-cascade.md`（与本计划同仓库，两份都要看）。

## 全局约束（主人已定 / 设计文档逐条抄录）

- faceted 口径：Tier 计数随情绪/关键字/源/搜索收窄（主人已定：要）。
- 某条件下 0 条的新闻源：隐藏（主人已定；GROUP BY 天然满足，不需要 HAVING）。
- 新闻源保持多选，源列表不随已选源收缩（主人已定）。
- `get_stats` 有 4 个外部调用方（web/news.py:193 首页、agent/mcp/news_server.py:339、两个测试文件）→ 只加**可选参数、默认 None**，默认行为不变。
- 情绪阈值沿用现有常量值：positive `sentiment_score >= 67`、negative `<= 33`、neutral `> 33 AND < 67`。
- 关键字条件写法照抄 `get_sentiment_counts` 现有块（postgres.py:2245-2250）：`(title || ' ' || COALESCE(summary, '') || ' ' || COALESCE(content, '') || ' ' || array_to_string(tags, ' ')) ILIKE %s`，参数 `%{kw}%`。
- 搜索条件写法照抄现有 CJK/非 CJK 分支（postgres.py:2396-2409）。
- 不改 UI 形态（仍是跳转刷新）；不动 `/hot-news` 以外页面。
- 未经协调者（阿梁）验收，不得合并进 master。
- 测试禁 skip、禁恒真断言；断言必须验证"条件真的拼进了 SQL/传参"。

## 任务 1：`get_stats` 加可选参数

文件 `storage/postgres.py:2384`。新签名（追加在尾部，保持向后兼容）：

```python
def get_stats(self, date_from: Optional[str] = None, date_to: Optional[str] = None,
              search: Optional[str] = None,
              source_ids: Optional[List[str]] = None,
              tier: Optional[int] = None,
              sentiment: Optional[str] = None,
              keywords: Optional[List[str]] = None) -> Dict[str, Any]:
```

条件拼装重排为：

1. `conditions` 初始 = `["(confidence IS NULL OR confidence >= 20)"]` + 日期 + search + tier + sentiment + keywords（五种条件块的写法照抄全局约束里的现成块；tier 用 `tier = %s`）。
2. **by_source 查询**用上面这份 conditions（不含 source_ids——主人已定多选不收缩），参数为对应 params。
3. **主统计查询**（tier 计数/总数/今日）= 上面 conditions **再加** `source_id = ANY(%s)`（当 source_ids 非空）。
4. 删除旧注释"by_source 只用日期(+搜索)条件…"，改为说明 faceted 口径：by_source = 除 source_ids 外全部条件；主统计 = 全部条件。

注意：现有代码先拼 `source_where_clause` 再 append source_ids 到 `conditions`（有副作用式的复用），重构后两条分支的 conditions/params 各自独立、顺序固定（先主统计后 by_source 或反之均可，保持单连接两次 execute 的结构不变）。

验证：`python -m pytest tests/test_postgres_query_filters.py -x -q`（旧用例全绿，含 `test_cjk_search_in_get_stats`、`test_get_stats_with_source_ids`）。

## 任务 2：`get_keyword_counts` 加 search 参数

文件 `storage/postgres.py:2228`。签名加 `search: Optional[str] = None`（放在 sentiment 之后、limit 之前；现有调用方全是关键字传参，不受位置影响）。条件块照抄 `get_sentiment_counts` 的 CJK/非 CJK 分支（postgres.py:2190-2203）。

验证：旧用例 `python -m pytest tests/test_postgres_query_filters.py -x -q` 全绿。

## 任务 3：`get_high_impact_count` 加 sentiment 参数

文件 `storage/postgres.py:2287`。签名加 `sentiment: Optional[str] = None`（放 keywords 之后）。条件块同全局约束阈值。

验证：同上，旧用例全绿。

## 任务 4：路由统一传参

文件 `web/news.py:269-282`（`hot_news` 路由内）。四处调用改为：

```python
stats_data = db.get_stats(
    date_from=date_from, date_to=date_to, search=search,
    source_ids=source or None,
    tier=tier_filter, sentiment=sentiment, keywords=keyword or None,
)
```

`get_keyword_counts(...)` 追加 `search=search`；`get_high_impact_count(...)` 追加 `sentiment=sentiment`；`get_sentiment_counts` 调用不动。

验证：`python -m pytest tests/test_web_routes.py -x -q`（旧用例全绿）。

## 任务 5：control_deck.html 改 JS toggle

文件 `web/templates/components/control_deck.html`。

1. 底部 `<script>` 追加三个函数（风格同现有 `toggleKeyword`，`web/templates/components/control_deck.html:163`）：

```js
function toggleTier(tierValue) {
  var params = new URLSearchParams(window.location.search);
  if (!tierValue || String(tierValue) === '0') params.delete('tier');
  else params.set('tier', tierValue);
  params.set('page', '1');
  window.location.search = params.toString();
}
function toggleSentiment(value) {
  var params = new URLSearchParams(window.location.search);
  if (params.get('sentiment') === value) params.delete('sentiment');
  else params.set('sentiment', value);
  params.set('page', '1');
  window.location.search = params.toString();
}
function clearAllFilters() {
  var params = new URLSearchParams(window.location.search);
  ['tier', 'sentiment', 'keyword', 'source', 'search'].forEach(function(k) {
    params.delete(k);
  });
  params.set('page', '1');
  window.location.search = params.toString();
}
```

2. Tier 链接（`:66`）：`<a href="?page=1&date_from=...">` 整个 href 换成 `href="javascript:void(0)" onclick="toggleTier('{{ t.tier }}')"`；active 判断不动。
3. 情绪链接（`:93`）：换成 `onclick="toggleSentiment('{{ s.value }}')"`（toggle 自带"点已选=取消"，模板里的 `{% if s.value != current_sentiment %}` 判断随 href 一起删）。
4. "清除全部"（`:127`）：换成 `onclick="clearAllFilters()"`（日期 date_from/date_to 保留，与现状一致）。

注意 `javascript:void(0)` 在 Jinja 里不会触发任何转义问题；若模板 lint 有更惯用的 `#` 用法，用 `#` 亦可，行为等价。

## 任务 6：hot_news.html 分页改 goPage

文件 `web/templates/pages/hot_news.html`。

1. `{% block scripts %}` 顶部追加：

```js
function goPage(n) {
  var params = new URLSearchParams(window.location.search);
  params.set('page', n);
  window.location.search = params.toString();
}
```

2. 三处手拼分页 href（`:248`、`:260`、`:266`）替换为 `href="javascript:void(0)" onclick="goPage({{ ... }})"`，其中页码表达式分别为 `{{ current_page - 1 }}`、`{{ pn }}`、`{{ current_page + 1 }}`。active/ellipsis 的 span 不动。

验证：`python -m pytest tests/test_web_routes.py -x -q`；再 `grep -n "date_from=" web/templates/pages/hot_news.html web/templates/components/control_deck.html` 确认手拼参数 URL 已清零（date 触发按钮自身的 `value="{{ current_date_from or '' }}"` 输入框除外）。

## 任务 7：补测试（先写失败 → 实现 → 绿）

文件 `tests/test_postgres_query_filters.py`，仿照 `test_cjk_search_in_get_stats` 的 mock_cursor 捕获方式：

1. `test_get_stats_faceted_conditions`：`db.get_stats(tier=2, sentiment='positive', keywords=['AI'], source_ids=['s1'])` → 捕获两条 execute 的 SQL 与 params，断言：
   - 主统计（第一条）含 `tier = 2`、`sentiment_score >= 67`、`ILIKE`、`source_id = ANY`，params 含 2/'AI'；
   - by_source（第二条）含 `tier = 2`、`sentiment_score >= 67`、`ILIKE`，**不含** `source_id = ANY`。
2. `test_get_stats_by_source_excludes_tier_zero`（边界）：`db.get_stats(tier=None, sentiment='neutral', keywords=None)` → by_source 含 `sentiment_score > 33 AND sentiment_score < 67`，不含 `tier = %s`。
3. `test_get_keyword_counts_with_search`：`db.get_keyword_counts(search='英伟达')` → SQL 含 ILIKE。
4. `test_get_high_impact_count_with_sentiment`：`db.get_high_impact_count(sentiment='negative')` → SQL 含 `sentiment_score <= 33`。

文件 `tests/test_web_routes.py`（读现有 hot-news 用例的 mock db 写法后照做）：

5. `test_hot_news_route_faceted_call_args`：GET `/hot-news?tier=2&keyword=AI&search=英伟达&source=s1` → 断言 mock db 的 `get_stats` 收到 `tier=2, keywords=['AI'], search='英伟达', source_ids=['s1']`；`get_keyword_counts` 收到 `search='英伟达'`；`get_high_impact_count` 收到 `sentiment=None`（未选情绪时不传值）。

## 任务 8：全量回归与提交

1. `python -m pytest tests/ -q` 全绿（无 skip）。
2. 把本计划与设计文档两份 md 一并提交。提交信息：`fix(web): hot-news 筛选 faceted 联动统一（get_stats 补参 + 模板 URL 改 JS toggle）`，按仓库署名规范加 Co-Authored-By 行。
3. **不合并 master、不开 PR**，报告以下内容回协调者（阿梁）：
   - 分支名、commit hash、测试命令与输出摘要
   - `git diff master...HEAD --stat`
   - 本地起服务（`uvicorn` 或仓库现有启动方式）后 `/hot-news?tier=2` 页面新闻源区块截图一张，证明源列表已收窄

## 执行时问协调者的情况

- 任务 5/6 中若发现模板里还有其他引用这些手拼 URL 的地方（grep 确认），先问再改。
- `test_web_routes.py` 现有 hot-news mock 结构与任务 7.5 的断言写法冲突时，以"断言真实传参"为准调整 mock，改法先报协调者。
