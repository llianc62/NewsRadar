# hot-news 搜索覆盖提炼内容

日期：2026-12-02 · 状态：方案已与主人敲定，与「hot-news 新闻源筛选」（同日 spec）合并同一 item / 同一 worker 串行实施，待实施

## 1. 背景与痛点

hot-news 页搜索（`/hot-news?search=...`，路由 `web/news.py:222`）目前只匹配主表 `news_articles` 的 `title / summary / content` 三字段；AI 提炼产物在副表 `news_distilled`（LLM 重写的 summary、key_facts 等，`storage/postgres.py:607`），搜索覆盖不到。只出现在提炼摘要或关键事实里的词，搜不到对应文章。

同样条件在两处重复：`get_recent_news`（`storage/postgres.py:1628`）与 `get_news_count`（`storage/postgres.py:2122`），各自分中文 `ILIKE` / 非中文 `to_tsvector` 两条分支——共 4 个拼接点，已经存在两函数漂移的隐患。

## 2. 目标 / 非目标

**目标**
- search 命中文本扩展为：主表三字段 + **新鲜**提炼行的 `summary` + `key_facts`（主人已定）。
- 中文 `ILIKE` 与非中文 `to_tsvector` 两条分支都覆盖（主人已定）。
- `get_recent_news` 与 `get_news_count` 同步修改，列表与总数口径一致（主人已定）。
- 4 个拼接点抽成一个模块级 SQL 片段常量复用。

**非目标**
- `entities` 不纳入搜索（主人已定：专名基本都会出现在标题/正文，加了是噪音）。
- `event_type` / `significance` 不纳入。
- 页面展示不动：卡片摘要仍取主表 `summary`，**不**换成 `_SUMMARY_HYDRATE` 水合版（`storage/postgres.py:147`）。
- 其他读路径（`search_news` 等本就覆盖提炼）不动。

## 3. 总体技术结构

```
GET /hot-news?search=词
  └─ web/news.py hot_news（不动，已透传 search）
       ├─ db.get_recent_news(search=…)  ─┐
       └─ db.get_news_count(search=…)   ─┤ 两函数同改：
                                          │  FROM news_articles a
                                          │    + LEFT JOIN news_distilled d（仅 search 非空时）
                                          │  命中文本 = _SEARCH_TEXT_DISTILLED 片段常量
                                          ▼
            d 仅取新鲜行：d.content_hash =
            sha256(left(a.content, 4000))（复用 _DISTILLED_FRESH_LEFT，postgres.py:154）
```

- JOIN 条件复用现成常量 `_DISTILLED_FRESH_LEFT`：refetch 覆盖正文后旧提炼行 hash 失配自动排除，不给过期提炼出假命中（与检索侧 `search_news` 同一水合语义）。
- JOIN 只在 `search is not None` 时拼上：常规翻页（无搜索）不付 sha256 水合代价。

## 4. 备选与取舍

| 决策点 | 备选 | 取舍 |
|---|---|---|
| 覆盖字段 | + entities vs 只 summary + key_facts | **只后者（主人已定）** |
| 副表行新鲜度 | 不校验 hash vs 沿用 content_hash 水合条件 | **沿用（我的建议）**：过期提炼失配排除，语义与 search_news 一致，且复用现成常量 |
| JOIN 时机 | 常挂 vs 仅 search 时挂 | **仅 search（我的建议）**：无搜索的翻页零开销变化 |
| 4 个拼接点 | 各自拼串 vs 抽共享片段常量 | **抽常量（我的建议）**：两函数已重复，继续各自拼必漂移；keyword 分支的列引用同步加 `a.` 前缀，消除挂 JOIN 后 `summary`/`url` 的列名歧义 |

## 5. 技术上下文

| 文件 | 衔接点 |
|---|---|
| `storage/postgres.py:154` | `_DISTILLED_FRESH_LEFT` 复用，不新写 JOIN 常量 |
| `storage/postgres.py:1628-1641` | `get_recent_news` search 分支改用片段常量；FROM 加别名 `a` + 条件 JOIN |
| `storage/postgres.py:2122-2135` | `get_news_count` 同上 |
| `storage/postgres.py:1620-1627 / 2114-2121` | 两函数 keyword 分支列引用加 `a.` 前缀（JOIN 在场时 `summary` 歧义） |
| `storage/postgres.py:130-134` | `_RECENT_NEWS_ORDER_BY` **不动**：created_at/heat_score/sentiment_score 副表无同名列，不歧义，动了反而碰 `tests/test_postgres_query_methods.py` 的现有断言 |
| `tests/conftest_db.py` | `capture_sql` + `db`/`mock_cursor` fixtures，SQL 断言模式现成 |
| `tests/test_news_distill_integration.py` | 真库集成测试基建现成：`_insert_article` / `_insert_distilled` / URL 前缀清理 |

## 6. 边界与错误处理

- `news_distilled.url` 是主键 → LEFT JOIN 每主表行至多挂一行副表，`get_news_count` 的 COUNT 不会膨胀。
- 无提炼行的文章：`d.*` 为 NULL → `COALESCE` 取空串 → 等价旧行为，词面命中主表字段照常返回（旧功能不被拖累）。
- 主表 `content` 为 NULL：sha256 结果 NULL → 等值比较不成立 → 不挂副表，该行仅按主表字段匹配（`postgres.py:136-139` 既有语义）。
- `key_facts` 是 JSONB：`::text` 后参与 ILIKE / to_tsvector，JSON 引号不影响子串命中与分词。
- 列名歧义：挂 JOIN 后 `summary`、`url` 两表同名，主表引用一律加 `a.` 前缀。

## 7. 风险与遗留

- `to_tsvector('simple', …)` 对 JSONB 转文本的分词效果**未实测**：实施文档已落非中文只出现在 key_facts 的集成用例，实施时验证。
- 性能：JOIN 含 `left(a.content, 4000)` 的 sha256 逐行计算，与 `search_news` 现状同量级；hot-news 查询有日期窗 + LIMIT 且仅搜索请求触发，不加索引（主路径 ILIKE/tsvector 本就无索引，现状一致）。
- 与「按新闻源筛选」改动重叠在 `get_recent_news` / `get_news_count` 两个函数：**同一 worker 串行实施**（主人已定），后做的一方在先做的结果上 rebase，避免同函数并行冲突。
