# 技术设计文档：提炼黑名单——低价值源分流到 jieba

日期：2026-12-02 ｜ 状态：主人已批准方案（本聊天定稿）

## 1. 背景与痛点

`analyzer.backend: agent`（LLM 提炼）12/1 上线后，每篇有正文的新闻都调用一次 DeepSeek（deepseek-v4-flash，均 ~2500 token/篇），日常约 700 篇/天 ≈ 180 万 token/天；上线首两天的 7 天存量回填另烧掉约 3000 万 token（news_distilled 两天写入 4846 行）。

按源统计（近 7 天数据，significance 为 LLM 打的重要性分 0-100）：

| 源 | 提炼篇数(近2天) | 平均分 | significance<20 占比 |
|---|---|---|---|
| 中国新闻网 | 1296 | 32 | 459/1296 |
| 稀土掘金 | 173 | 24（中位 18） | 87/173 |
| 观察者网 | 32 | 10.5（中位 0） | 26/32 |
| 少数派 | 17 | 19（中位 12） | 11/17 |

四个源合计约占总提炼量 **30%**，与财经科技主线弱相关（大量时政社会通稿、社区转载摘要）。

**主人拍板**：不关抓取，改按源分流——这四个源照常抓取入库（主表情感/关键词/热度字段齐全），但不再走 LLM 提炼，改走本地 jieba，省下这 30% 的 token。

## 2. 目标 / 非目标

**目标**
- 黑名单源的文章：有正文也不调 DeepSeek；sentiment/keywords 由 jieba 生成；不写 news_distilled / news_embeddings。
- 白名单源行为完全不变。
- 日提炼量 ~700 → ~480 篇，日 token 消耗降约 30%。

**非目标（这次不做）**
- 不做跨源内容去重。
- 不清理/迁移已提炼的历史行。
- 不改 web 前端展示。
- 不合并 search_news 与 search_news_semantic 两个 MCP 工具（另立待办 item）。
- 不动无正文 hotlist 源（联合早报/靠谱新闻本来就不提炼，不烧 token）。

## 3. 总体技术结构

数据流（改造点只有两处入口 + 一处堵口）：

```
fetch_all → _analyze_items → AgentAnalyzer.analyze_sentiment(items)
                                ├─ 黑名单源组 → self._jieba.analyze_sentiment(...)   ← 新增分流
                                └─ 其余 → distill_batch → item["_distilled"]
persist → _persist_distilled（只写带 _distilled 的条目——现状逻辑天然跳过黑名单）
        → _persist_embeddings（同上）

daemon 每小时 retry_failed_tasks → backfill_distilled(days=7)
                                → get_missing_distilled_articles   ← 新增排除黑名单源（堵口）

检索侧（MCP search_news / search_news_semantic）：零改动
```

检索侧零改动的依据：`search_news_semantic` 词面通道查全量 news_articles（title+summary+content，postgres.py:1963-1992），水合 LEFT JOIN 天然返回无提炼行命中（postgres.py:2009，docstring 已写明该降级行为）。

## 4. 备选与取舍

| 方案 | 代价 | 结论 |
|---|---|---|
| a. 直接关源（enabled: false） | 最省但不保留数据 | 主人选择保留抓取，否 |
| b. 按 significance 阈值过滤 | 必须先提炼才知道分数，省不了钱 | 否 |
| c. 按源分流到 jieba（选定） | 黑名单源失去向量通道 | AgentAnalyzer 已内置单条失败 jieba 兜底（agent.py:113-122），分流复用同一路径，改动最小 |

## 5. 技术上下文（衔接点）

- `config.py:212-226` — analyzer.distill 配置归一化处，新增 skip_sources 键。
- `config/config.yaml:341-346` — analyzer.distill 段，写入四个源名。
- `news/analyzer/agent.py:110-125` — `AgentAnalyzer.analyze_sentiment`，分流入口。
- `news/analyzer/agent.py:74-97` — `__init__(self, config, db=None)`，从 `config["analyzer"]["distill"]` 读参数，skip 集合同处读取。
- `storage/postgres.py:1859-1933` — `get_missing_distilled_articles` 反连接查询，加 source 排除。
- `news/crawler.py:1441-1530` — `backfill_distilled`，读取同一配置键传入查询；CLI `cli/distill.py` 经由此方法，自动继承，无需改动。
- `agent/mcp/news_server.py:102-130 / 270-304` — 两个搜索工具，不动。

## 6. 边界与错误处理

- **堵口（本设计的关键坑）**：不排除 backfill 候选的话，黑名单源文章"永远没有提炼行"，每小时都会被反连接查询捡起，用 agent 提炼一遍——fetch 路径省的钱在 backfill 路径原样烧回，黑名单形同虚设。
- **存量 failed_tasks 残留**：改造上线时可能已有少量黑名单 URL 的 pending distill 失败任务（当前全库仅 1 条 pending），重试一次属一次性成本，不做迁移清理。
- **匹配方式**：`source_name` 精确匹配（配置里写中文名，与库中 source_name 一致）。未命中任何文章的黑名单项静默无效（不告警——源名拼错时该源仍会被提炼，排查时可从"该源为何还有提炼行"发现）。
- **event_type 过滤**：带 event_type 的语义检索会滤掉无提炼行文章（`d.event_type = %s` 排除 NULL 行）——现状行为，黑名单源本就无事件分类，符合预期。
- **失败兜底不变**：白名单源单条提炼失败仍走 jieba（现状），主表字段永远有值。

## 7. 风险与遗留

- 黑名单源失去语义检索向量通道："意思相近但字面不同"的查询命中不了它们，只能词面匹配。低价值源，已知情接受。
- 源价值判断基于近 7 天 significance 快照，是 LLM 主观量度；后续可按月复盘调整名单。
- 主人后续要求：search_news 与 search_news_semantic 合并（另立 item），本次不做。
