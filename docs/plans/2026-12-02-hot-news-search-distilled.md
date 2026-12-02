# 实施计划：hot-news 搜索覆盖提炼内容

一句话目标：`/hot-news` 的 search 参数命中文本从主表三字段扩展到新鲜提炼行的 `summary + key_facts`。方案：在 `storage/postgres.py` 抽一个共享 SQL 片段常量，`get_recent_news` / `get_news_count` 两函数的 search 分支改用它，并在 search 非空时给查询挂 `_DISTILLED_FRESH_LEFT`。技术设计文档：`docs/specs/2026-12-02-hot-news-search-distilled.md`（两份一起读）。

## 全局约束（原样照做）

- 只改 `storage/postgres.py` 与两个测试文件；**不动** `web/news.py`、模板、schema、`_RECENT_NEWS_ORDER_BY`。
- 挂 JOIN 的时机：仅 `search is not None`；无搜索请求的 SQL 与现状逐字节等价（除了 `FROM news_articles` → `FROM news_articles a` 别名与列前缀）。
- 覆盖字段只有 `d.summary`、`d.key_facts::text`；不加 `entities`。
- 副表行只认新鲜 hash（复用 `_DISTILLED_FRESH_LEFT`），不自己新写 JOIN 常量。
- 提交信息与 PR 描述按仓库惯例；PR 描述末尾带 Claude Code 署名行。

## 任务 1：先写失败的 SQL 断言单测

文件：`tests/test_postgres_query_methods.py`（`db` / `mock_cursor` / `capture_sql` 来自 `tests/conftest_db.py`，同类测试已在文件里）。新增一个测试类，6 个用例：

1. `get_recent_news(search="量子")` → SQL 含 `"LEFT JOIN news_distilled"`、`"COALESCE(d.summary, '')"`、`"COALESCE(d.key_facts::text, '')"`；`"ILIKE"` 在 SQL 中（中文走 ILIKE 分支）；`params[0] == "量子"`。
2. `get_recent_news(search="rally")` → SQL 含 `"plainto_tsquery"`（非中文走 tsvector 分支），同样含 LEFT JOIN 片段。
3. `get_recent_news()`（无 search）→ SQL 不含 `"news_distilled"`。
4. `get_recent_news(keywords=["稀土"])`（无 search）→ SQL 不含 `"news_distilled"`；含 `"array_to_string(a.tags, ' ')) ILIKE"`（keyword 分支已带 `a.` 前缀）。
5. `get_news_count(search="量子")` → 同用例 1 的三个断言（对 count 查询）。
6. `get_news_count()`（无 search）→ SQL 不含 `"news_distilled"`。

跑 `pytest tests/test_postgres_query_methods.py -q`，确认新用例全部失败、旧用例全绿。

## 任务 2：实现（storage/postgres.py）

**2a. 模块级片段常量**，加在 `_DISTILLED_FRESH_LEFT` 定义之后（约 157 行）：

```python
# hot-news 搜索命中文本：主表三字段 + 新鲜提炼行 summary/key_facts。
# 仅在 search 非空时与 _DISTILLED_FRESH_LEFT 一起拼进查询。
_SEARCH_TEXT_DISTILLED = (
    "(a.title || ' ' || COALESCE(a.summary, '')"
    " || ' ' || COALESCE(a.content, '')"
    " || ' ' || COALESCE(d.summary, '')"
    " || ' ' || COALESCE(d.key_facts::text, ''))"
)
```

**2b. `get_recent_news`**（`postgres.py:1574`）：

- keyword 分支条件改为（列加 `a.` 前缀，防 JOIN 在场时 `summary` 歧义）：
  `"(a.title || ' ' || COALESCE(a.summary, '') || ' ' || COALESCE(a.content, '') || ' ' || array_to_string(a.tags, ' ')) ILIKE %s"`
- search 分支：中文用 `f"{_SEARCH_TEXT_DISTILLED} ILIKE %s"`，非中文用 `f"to_tsvector('simple', {_SEARCH_TEXT_DISTILLED}) @@ plainto_tsquery('simple', %s)"`，参数拼法不变。
- 函数内新变量 `distill_join = _DISTILLED_FRESH_LEFT if search is not None else ""`。
- SELECT 列表全部加 `a.` 前缀（`summary` / `url` 两列与副表同名，必须限定；其余一并加保持统一）。
- FROM 子句改为 `FROM news_articles a {distill_join} WHERE {where}`。
- tier / category / confidence / sentiment / 日期条件与 `_RECENT_NEWS_ORDER_BY` **保持原样**（副表无同名列，不歧义）。

**2c. `get_news_count`**（`postgres.py:2081`）：与 2b 完全同构——keyword 分支加 `a.` 前缀、search 分支用片段常量、`FROM news_articles a {distill_join}`（该查询无 SELECT 列表要改）。

跑 `pytest tests/test_postgres_query_methods.py -q` → 任务 1 的 6 个用例全绿、旧用例全绿。

## 任务 3：先写失败的集成用例（真库）

文件：`tests/test_news_distill_integration.py`，新测试类 `TestHotNewsSearchCoversDistilled`，复用文件内现成的 `pg_db` / `_cleanup` / `_insert_article` / `_insert_distilled`（URL 一律 `URL_PREFIX + "search-…"`）。搜索词都带唯一尾标（如 `X7q`）防库内其他数据串扰。5 个用例：

1. 中文词只在提炼 summary：article 的 title/summary/content 都不含该词，`_insert_distilled(summary="某团队实现量子纠错突破X7q")` → `get_recent_news(search="量子纠错突破X7q")` 返回该行，`get_news_count(search=同词) == 1`。
2. 中文词只在 key_facts：`_insert_distilled(key_facts=["深海锂矿储量X7q创新高"])`，主表与提炼 summary 都不含 → search 命中该行。
3. 失配 hash 被排除：`_insert_distilled(..., content="完全不同的正文")`（与主表 content 不符，hash 失配），提炼 summary 含 "哈希失配X7q" → `get_news_count(search="哈希失配X7q") == 0`。
4. 非中文词只在提炼 summary：主表三字段纯中文，`_insert_distilled(summary="supply chain disruption reported")` → `get_recent_news(search="disruption")` 命中（tsvector 分支）。
5. 回归——无提炼行、词只在主表标题：`_insert_article(title="独家财报解读X7q")`，不插提炼行 → search 命中（LEFT JOIN 不破坏主路径）。

按文件头部注释方式运行：`docker compose up -d` 后 `pytest -m integration tests/test_news_distill_integration.py -v`，确认新用例失败、旧的集成用例全绿。若实现（任务 2）已先落地则直接确认通过，顺序不做强制，但两边都必须跑。

## 任务 4：全量回归

- `pytest tests/test_postgres_query_methods.py tests/test_news_distill_db.py -q`（无需真库）
- `pytest -m integration tests/test_news_distill_integration.py -v`
- `pytest tests/test_web_routes.py -q`（路由零改动，防意外）

三条全绿才许报完成；有 skip / 注释掉的断言要如实报告。

## 任务 5：提交与 PR

- 按仓库惯例开 feature 分支提交；PR 描述末尾带 Claude Code 署名行。
- **PR 由你负责到可合并为止**：盯 checks 与 review，失败或被要求修改就修，然后报告。
- 报告里写清：改了什么、三条验证命令的实际输出结论、未验证项（如有）。

## 与「hot-news 新闻源筛选」的串行约束（主人已定）

两件事共用 `get_recent_news` / `get_news_count`，**同一 worker 串行**：先落地的一方直接开工；后落地的一方在先落地结果之上继续（同 worktree），不许另起炉灶重写对方已改的分支结构。若本计划先做，源筛选 plan 落地后作为新工作发回同一 worker；反之亦然。
