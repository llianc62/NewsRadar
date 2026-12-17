# 新闻提炼与语义检索（News Distillation）设计稿

> **状态**: 已实施（5 项主人拍板修订已合入：① jieba 兜底组合不 super()；② news_distilled 增 summary 列且检索侧副表优先水合；③ MCP init_db 固定 JiebaAnalyzer；④ MODELS_DISTILL_* 缺失 fail fast、KNOWLEDGE_EMBEDDING_* 缺失仅跳过向量写入；⑤ 向量维度用 KNOWLEDGE_EMBEDDING_DIM 变量）
> **2026-12-16 变更（本地批量提炼迁移）**：提炼执行者改为本地 Ollama 定时批量（docs/specs/2026-12-16-local-batch-distill.md）；本稿 §2/§7/§8 相关承诺的处置见该 spec §0 对照表（#1 开关语义、#2 写入时点、#6 两段式覆盖、#8 三表维度、#10 降级三层/开关注释、#13 本地模型、#14 滚动窗口与熔断、#20 refetch 延迟、#23 配置缺失语义）；其余承诺继承不变。
> **前置依赖**: Phase 3 知识库（pgvector 基建、`EmbeddingClient`）、Phase 4 工具（MCP Server）
> **目标**: 让 Agent 具备"全局观"——语义检索、实体追踪、当日市场汇总，均长在现有爬取管线与 MCP 工具体系上，不引入任何新框架

---

## 0. 背景与痛点

现状：新闻只存全文本（`news_articles.content`），检索仅 GIN+trigram 词面（`search_news`）。Agent 只能精确/关键词查找，没有宏观认知。

典型失败样例——"昨天A股大涨是什么原因"：

1. **召回失败**：正文写的是"沪指涨2.1%""放量上攻""集体飘红"，字面没有"大涨"，trigram 检索找不到；
2. **装不下**：即使找到，原因散在 15 篇文章里 ≈ 3 万字，逐篇 `get_news_detail` 读爆 context；
3. **无从综合**：没有任何字段告诉 Agent "这些文章构成什么图景、哪几篇重要"。

方案：写入时 LLM 提炼一次（每篇一次调用），产出结构化摘要层；查询时 SQL 现算聚合（毫秒、零 token），Agent 拿压缩视图做一次综合。**三级漏斗：每篇压 10 倍 → 全库压 100 倍 → 模型综合。**

---

## 1. 总体架构：原始层 / 派生层

```
┌──────────────────────────────────────────────────────────┐
│ 原始层 news_articles（爬取管线独占写入，schema 零改动）      │
│   title / summary / tags / sentiment_score / content ...   │
│   summary/tags/sentiment 由 AgentAnalyzer 用 LLM 结果覆盖   │
├──────────────────────────────────────────────────────────┤
│ 派生层（AgentAnalyzer 独占写入，可删可重建、按 url 键）      │
│   news_distilled   ← LLM 提炼的结构化字段                   │
│   news_embeddings  ← 标题+来源+日期+新摘要 的整篇向量         │
└──────────────────────────────────────────────────────────┘
```

分工原则：

- **原始层永远和今天一样可独立工作**——`backend: jieba` 时派生层为空，系统行为与现状完全一致；
- **派生层是"被动资产"**——写入时花一次钱，之后所有查询（agent 问答、当日报告）复用；
- **聚合结果从不预存**——`get_market_summary` 每次查询时由 SQL 现算，毫秒级、零 LLM token。

---

## 2. 表设计

### 2.1 DDL（挂在 `_init_agent_schema()`，幂等）

```sql
CREATE TABLE IF NOT EXISTS news_distilled (
    url           TEXT PRIMARY KEY,     -- 与 news_articles.url 同键语义
    content_hash  TEXT NOT NULL,        -- sha256(content[:4000])，refetch 后校验是否需重提炼
    event_type    TEXT,                 -- market|policy|funding|product|person|tech|macro|other
    entities      JSONB DEFAULT '[]',   -- [{"name":"阿里巴巴","type":"company"}, ...]（LLM 已归一）
    key_facts     JSONB DEFAULT '[]',   -- 含精确数字的事实条目
    significance  SMALLINT CHECK (significance BETWEEN 0 AND 100),
    model         TEXT,                 -- 提炼所用模型（质量追踪）
    distilled_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_distilled_event_type ON news_distilled (event_type);
CREATE INDEX IF NOT EXISTS idx_distilled_entities  ON news_distilled USING GIN (entities jsonb_path_ops);

CREATE TABLE IF NOT EXISTS news_embeddings (
    url          TEXT PRIMARY KEY,
    embedding    vector(768),           -- 与 KNOWLEDGE_EMBEDDING_DIM 同源
    embedded_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_news_embeddings_hnsw
    ON news_embeddings USING hnsw (embedding vector_cosine_ops);
```

### 2.2 关键设计说明

| 决策点 | 结论 | 理由 |
|---|---|---|
| 提炼字段放哪 | **副表**，articles 零改动 | jieba 模式 = 副表为空，降级不需要任何特判；refetch 用 `content_hash` 校验新鲜度而不是靠 UPSERT 模板清列；与 embeddings 对称 |
| summary/tags/sentiment | **写主表原有列**（覆盖） | 行为兼容层：jieba/agent 双写，LLM 失败自动回退 jieba，主表永远有值 |
| 是否切片 | **整篇一条 embedding** | 新闻短文（500-3000字）无章节结构，切片无收益；embed 文本 = `标题\n来源\n日期\n新摘要`（contextual retrieval 技巧，显著改善语义对齐） |
| embedding 维度 | 固化 768 | 与 `knowledge_chunks` 同一坑：换 embedding 模型必须 DROP 重建本表（主表不受影响，这正是副表的价值） |
| `is_analyzed` | 语义不变 | 仍标记 jieba 级分析完成；"是否已提炼" 由副表行存在性表达，不复用不混用 |

---

## 3. AgentAnalyzer 设计

### 3.1 模块结构

```
news/analyzer/
├── analyzer.py     # 不动（基类：analyze_heat 具体实现 / analyze_keywords 默认 no-op / analyze_sentiment 抽象）
├── jieba.py        # 不动
└── agent.py        # AgentAnalyzer(Analyzer) — 替换现有 NotImplementedError 占位
                    #   ├─ DISTILL_PROMPT 模块常量（prompt 模板内联于此）
                    #   └─ 复用 agent/llm/openai_client.OpenAIClient（不新写客户端）
```

> 依赖方向说明：`news/`（管线层）→ `agent/llm`（客户端）的 import 由 embedding 复用（`agent/knowledge/embedding.py`）先例确立；`agent/` 包不反向依赖 `news/`，无循环。

### 3.2 继承关系与"一次调用三消费者"

`Analyzer` 基类的 `analyze_heat` 是**具体实现**（tier_base + rank_boost + time_decay，`analyzer.py:40`），AgentAnalyzer 直接继承、零改动——heat 依赖源站排名信号，LLM 看不到榜单，不接管。

`Crawler._analyze_items()`（`news/crawler.py:440`）的调用顺序天然形成"一次 LLM 调用、三个消费者"：

| 调用 | AgentAnalyzer 行为 | LLM 成本 |
|---|---|---|
| `analyze_sentiment(contentful)` | **触发批量提炼**，结果缓存到 `item['_distilled']`，本调用只回填 `item['sentiment_score']` | 每篇 1 次 |
| `analyze_keywords(contentful)` | 从 `item['_distilled']` 回填 `item['tags']` | 0 |
| `analyze_heat(items)` | 基类继承，同时把 `significance` 写入 `item['_distilled']` 落库前的最终字段 | 0 |

同时 AgentAnalyzer 在提炼成功时用 LLM 重写摘要回填 `item['summary']`（数据源自带摘要含平台废话，替换之）。

### 3.3 提炼 prompt（`agent.py` 内联 `DISTILL_PROMPT` 模块常量）

```text
你是财经科技新闻分析器。阅读以下新闻，输出严格 JSON（无其他文字）：

{"summary": "3-5句纯事实摘要，去除来源平台宣传语和无关内容",
 "event_type": "market|policy|funding|product|person|tech|macro|other",
 "entities": [{"name": "...", "type": "company|person|product|region|institution"}],
 "key_facts": ["含具体数字或可验证事实的条目，最多5条"],
 "keywords": ["3-8个规范化关键词，禁止平台名词(网易/腾讯网/澎湃等)"],
 "sentiment": 0-100,
 "significance": 0-100}

约定：sentiment 50 为中性，越高对相关主体越利好；
      significance 是对市场的全局重要性（央行降准 >> 明星八卦），与平台热度无关。
实体名输出规范名（"阿里/阿里巴巴" → "阿里巴巴"）。

标题：{title}
来源：{source_name} | 发布：{published_at}
正文（截断）：{content[:3000]}
```

### 3.4 LLM 客户端：复用 `agent/llm`，不新写

```python
from agent.llm.openai_client import OpenAIClient

client = OpenAIClient(
    api_key=..., base_url=..., model=...,
    model_kwargs={"response_format": {"type": "json_object"}},
    max_retries=2, request_timeout=60,
)
msg = asyncio.run(client.chat([{"role": "user", "content": prompt}]))
```

- **`BaseClient.chat()`（`agent/llm/base_client.py:31`）收 OpenAI 格式消息 dict、返回 `AIMessage`**——云 flash 与本地 Ollama `qwen3:4b` 同样接，切换只换 env；
- 配置对齐现有档位模式：`agent.models` 增 `distill` 档，`MODELS_DISTILL_*` env 覆盖机制与 DEFAULT/QUICK/DEEP 三档完全一致（`config.py` 现成逻辑）；
- `_analyze_items` 是同步管线：`_distill_batch` 内 `asyncio.run` + `asyncio.Semaphore(max_concurrency)` 桥接异步 `chat()`，单条异常隔离；
- 重试两层：LangChain 内建 `max_retries`（网络层）+ JSON 校验失败重试 1 次（语义层），仍失败记 `failed_tasks`；**个别字段缺失/非法置 NULL，整行照存**（部分成功好过反复重烧）。

---

## 4. 写入链路（完整调用链）

### 4.1 主链路：daemon 每轮抓取

```
daemon Timer → worker → Crawler.fetch_all(output_style=POSTGRESQL, with_content=True)
│  news/crawler.py:fetch_all
│
├─ fetch / dedup / filter_existing / enrich_content     ← 全部不变
│
├─ _analyze_items(*all_items)                           # crawler.py:440
│  ├─ contentful = [有正文项]                            ← 不变
│  ├─ analyzer.analyze_sentiment(contentful)             # ★ AgentAnalyzer 在此触发
│  │   └─ _distill_batch(items)
│  │       ├─ asyncio.run + Semaphore(max_concurrency) 并发
│  │       ├─ OpenAIClient.chat([{"role":"user","content":prompt}])  # 复用 agent/llm
  │       │    asyncio.run 桥接 + Semaphore(max_concurrency) 并发
  │       │    → JSON → 字段级校验 → 单次重试
│  │       ├─ 成功 → item['_distilled'] = result
│  │       │         item['summary']         = LLM 重写摘要
│  │       │         item['sentiment_score'] = LLM sentiment
│  │       └─ 失败 → record_failed_tasks(type='distill', context=error)
│  │                 super().analyze_sentiment([该条])   # jieba 兜底，主表仍有值
│  ├─ analyzer.analyze_keywords(contentful)
│  │   ├─ 有 _distilled → item['tags'] = LLM keywords     # 0 LLM 调用
│  │   └─ 无 _distilled → super().analyze_keywords          # jieba 兜底
│  └─ analyzer.analyze_heat(items)                        # 基类继承，零改动
│
├─ persist(*all_items, output_style)                     ← 不变（主表 UPSERT，新 summary/tags/sentiment 随行写入）
│
├─ _persist_distilled(all_items)                         # ★新增
│   └─ 仅 POSTGRESQL 模式 + item 有 _distilled
│      db.upsert_distilled(rows)                          # storage/postgres.py 新方法
│      rows: (url, sha256(content[:4000]), event_type, entities,
│             key_facts, significance, model, now())
│
└─ _persist_embeddings(all_items)                        # ★新增
    └─ 仅 POSTGRESQL 模式 + item 有 _distilled
       ├─ EmbeddingClient.embed([f"{title}\n{source}\n{date}\n{summary}"])
       │   # 复用 agent/knowledge/embedding.py（Ollama nomic-embed-text，本地免费）
       └─ db.upsert_news_embeddings(rows)
```

单条 refetch 路径（`web/news.py` 提交 → `BackgroundTaskRunner` → `_download_and_parse` → `_analyze_items(item)` → `persist`）同样受益：`persist` 之后挂接相同的两步（`crawler.py:346` 附近）。

### 4.2 Cloud CI 路径（不跑 LLM）

`python -m cli crawl`（SQLite 模式）**不做提炼**——云端不烧 LLM 额度。链路闭环靠 daemon 侧补齐：

```
sync_from_cloud()（现有）→ SQLite 增量 UPSERT 进 PG
  → 文章带正文入库，但 news_distilled 无行
  → 由 4.4 的 backfill job 自动补提炼（反连接模式，与 _backfill_missing_content_failures 同构）
```

### 4.3 失败重试链路（复用现有体系）

```
retry_failed_tasks()（现有循环，指数退避）
  ├─ 捞 task_type='distill' 的 pending 任务
  └─ _retry_one_distill(task)
      ├─ 按'url' 重读文章正文（get_news_content 新方法）
      ├─ _distill_one → upsert_distilled + upsert_news_embeddings
      └─ 成功 mark_failure_completed；重试打满转 failed 永久排除（对齐现有语义）
```

### 4.4 孤儿补齐（backfill）

```
_backfill_missing_distilled()（每轮重试后跑，对齐现有 backfill 模式）
  ├─ 查询：articles 有正文 AND NOT EXISTS news_distilled 同 url 行
  │        AND failed_tasks 无 pending/failed distill 记录
  ├─ 逐条 record_failure + 立即 _retry_one_distill
  └─ 覆盖：daemon 停机漏提炼 / cloud sync 合并的新行 / 提炼时 LLM 挂掉的历史孤儿
```

存量数据一次性回填走 CLI：`python -m cli distill --start "2026-11-01" --end "2026-11-30"`（复用 4.4 的反连接 + 分批，支持 `--dry-run` 先估 token）。

### 4.5 refetch 一致性（content_hash 语义）

```
refetch 覆盖正文 → articles 行更新，distilled 行存续
  → 检索侧水合时校验 sha256(articles.content[:4000]) == distilled.content_hash
  → 不匹配 = 提炼过期 → 聚合工具（get_entity_news / get_market_summary）
    排除该行并记 backfill 重提炼；search_news_semantic 仍返回该行
    （LEFT JOIN，提炼字段置空、摘要回退站点原文，绝不静默丢词面命中）
  → 匹配 → 正常返回
```

---

## 5. 降级设计（三层）

| 层 | 触发 | 行为 |
|---|---|---|
| **配置级** | `analyzer.backend: jieba` | `create_analyzer` 返回 JiebaAnalyzer（现有工厂路由 `__init__.py:25`），派生层无写入方，系统与今天完全一致 |
| **运行级** | backend: agent，单条 LLM 失败 | 正文照常落库；主表 sentiment/tags 走 `super()` jieba 兜底；记 `failed_tasks` 进重试循环 |
| **字段级** | LLM 返回但个别字段坏 | 坏字段置 NULL 整行照存，不重烧；仅整体解析失败才进重试 |

**工具降级**（`agent/mcp/news_server.py`）：

| 工具 | 派生层空时 |
|---|---|
| `search_news_semantic` | 向量通道无结果 → 退化纯词面单通道（复用 `search_news` 逻辑），返回带 `"mode": "keyword-only"` |
| `get_market_summary` / `get_entity_news` | 返回 `{"available": false, "reason": ..., "hint": "请改用 search_news"}` |

与 `search_memories_semantic` 降词面的现有哲学一致：**旧功能永远不被新功能拖累**——`search_news`、`get_hot_topics` 等现有工具只查 articles，完全不受派生层影响。

---

## 6. 检索链路

### 6.1 整体控制流（无新执行机制）

```
用户 WS chat → web/agent.py:_start_chat → agent.chat_stream → Executor._loop（ReAct，现有）
  → LLM 从工具表选择调用 → MCPTool → agent/mcp/news_server.py 工具函数 → 返回 → LLM 综合回答
  →（证据不足时自主再调 search_news_semantic / get_news_detail 读原文，多轮）
```

Agent 自己决定调哪个、调几轮——`get_market_summary` 不含"原因"，原因仍在各篇 summary 里；它给的是**无偏完整样本 + significance 必读清单**，Agent 拿 ~1500 字视图做一次综合，而不是 15 篇全文 3 万字。

### 6.2 `search_news_semantic(query, days=7, event_type="", limit=10)`

```python
# storage/postgres.py 新方法 db.search_news_semantic(...)
# ① 向量通道：EmbeddingClient.embed([query])（Ollama 本地）
#    SELECT url FROM news_embeddings
#    WHERE url IN (近days天文章) ORDER BY embedding <=> %s LIMIT 50
# ② 词面通道：现有 search_news 的 CJK OR-ILIKE 逻辑取 50
# ③ Python 侧 RRF 融合：score = Σ 1/(60+rank)；双通道命中显著加权
# ④ 过滤：event_type / entities @> '[{"name": entity}]'
# ⑤ 水合：INNER JOIN news_distilled（+content_hash 校验）
#    返回 [{title, summary(提炼版), event_type, entities, heat_score, url}]
```

RRF 放 Python 不放 SQL：可单测（`capture_sql` 风格）、可调权、向量服务挂了自动降级纯词面单通道。

### 6.3 `get_entity_news(entity, days=7, limit=20)`

```sql
SELECT a.title, a.summary, a.published_at, a.url
FROM news_articles a
JOIN news_distilled d ON d.url = a.url
WHERE a.published_at >= now() - make_interval(days => %s)
  AND d.entities @> %s        -- jsonb_path_ops GIN 点查
ORDER BY a.published_at;       -- 时间线输出（旧→新）
```

实体已由 LLM 归一（"阿里/阿里巴巴"→"阿里巴巴"），词面检索做不到。

### 6.4 `get_market_summary(topic="", days=1)`

**运行时 SQL 现算，零预存、零 LLM token：**

```sql
-- ① 分组统计
SELECT d.event_type, COUNT(*) AS n,
       ROUND(AVG(a.sentiment_score)) AS avg_sentiment,
       ROUND(AVG(d.significance))    AS avg_significance
FROM news_articles a JOIN news_distilled d ON d.url = a.url
WHERE a.published_at >= now() - make_interval(days => %s)
  AND ({topic 过滤：title ILIKE / entities @>})
GROUP BY d.event_type ORDER BY n DESC;

-- ② 必读清单
SELECT a.title, a.summary, d.key_facts
FROM news_articles a JOIN news_distilled d ON d.url = a.url
WHERE a.published_at >= now() - make_interval(days => %s) AND ({topic 过滤})
ORDER BY d.significance DESC NULLS LAST LIMIT 10;
```

分工原则：**SQL 管"是什么"**（确定性统计，永远精确），**LLM 管"意味着什么"**（综合因果）。LLM 数不准 500 篇，也不该数。

---

## 7. 配置

```yaml
# config.yaml
analyzer:
  enabled: true
  backend: agent            # jieba | agent（现有 factory 直接路由）
  distill:
    max_concurrency: 8      # asyncio Semaphore 并发
    timeout_seconds: 60
    retries: 1
    truncate_chars: 3000    # prompt 正文截断
```

```bash
# 提炼模型 = agent.models 第四档（MODELS_* env 覆盖机制与三档位完全一致）
MODELS_DISTILL_API_KEY=sk-...
MODELS_DISTILL_MODEL=deepseek-v4-flash              # 离线档换 qwen3:4b
MODELS_DISTILL_BASE_URL=https://api.deepseek.com     # 离线档换 http://localhost:11434/v1

# embedding 复用现有 KNOWLEDGE_EMBEDDING_*（Ollama nomic-embed-text 768 维）
```

离线切换零代码改动：`MODELS_DISTILL_*` 指向 Ollama 即切。原 CLAUDE.md 预留的 `AI_API_*` 变量族不再启用（实施时同步更新 CLAUDE.md 该行）。

---

## 8. 成本

| 项 | 量级 | 成本 |
|---|---|---|
| 增量提炼 | 500 篇/天 × ~2.5k token | 云 flash ≈ ¥10-60/月；本地 Qwen3-4B ≈ 0 + 夜间 2-3h 批处理 |
| embedding | 500 条/天 | Ollama 本地，0 |
| 检索（向量+SQL） | 每次查询 | 毫秒级，0 token |
| Agent 回答宏观问题 | 每次查询 ~3-5k token context | 对照无提炼层：15+ 轮工具调用、3 万+ token、且召回不全答错 |

对同一问题的开销对比是方案的本质收益：**贵的事（读全文提炼）写入时每篇做一次；便宜的事（SQL 聚合）查询时现算不预存；模型只对压缩视图综合。**

---

## 9. 实施顺序与测试

| 步骤 | 内容 | 验证 |
|---|---|---|
| 1 | DDL（`_init_agent_schema`）+ `upsert_distilled` / `search_news_semantic` 等存储方法 | `capture_sql` 断言 |
| 2 | `AgentAnalyzer`（`DISTILL_PROMPT` 内联 + 复用 `agent/llm` 客户端） | MockClient 模式 mock LLM；jieba 兜底路径 |
| 3 | `persist` 后挂接 + `_backfill_missing_distilled` + `cli distill` | 集成测试（PG） |
| 4 | MCP 三工具 + 工具降级 | `test_mcp_news_server.py` 风格 |
| 5 | 当日报告（Phase 2 见下） | — |

测试模式沿用现有约定：单测 mock（`MockClient`/`capture_sql`），集成测试 `-m integration`。

---

## 10. Phase 2 展望（本次不做，预留接口）

- **当日汇总报告**：daemon 新 Timer，`get_market_summary` 全量聚合 → 深模型一次生成 → `notifier.py` SMTP + 微信 iLink 推送。消费同一份派生层，边际成本≈0；
- **实体聚合页**：`entities` + `entity_mentions` 表，实体名 embedding 归并同义词 → "某公司近 N 天事件脉络"。轻量 GraphRAG，不开 Neo4j。

---

## 附录：设计决策记录

| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 检索框架 | PageIndex / LightRAG / CocoIndex / 自建 | 自建轻量层 | 三个框架均为"单文档知识库"形态；需求是语料级检索；pgvector/trigram/daemon 基建现成，增量管线已解决（CocoIndex 核心卖点重复建设）。取 PageIndex"提炼层"思想，弃其文档级树导航（新闻短文无章节收益） |
| 提炼字段存储 | articles 加列 / 副表 | **副表** | 降级即"表为空"零特判；refetch 用 content_hash 校验而非依赖 UPSERT 模板清列；与 embeddings 对称成派生层；articles UPSERT 模板零改动 |
| summary/tags/sentiment | 副表 / 主表原有列 | **主表原有列覆盖** | 行为兼容层，jieba/agent 双写，失败自动回退 jieba |
| heat_score | LLM / jieba | **基类继承不接管** | 依赖源站排名信号，LLM 不可见；`Analyzer.analyze_heat` 本就是基类具体实现 |
| 切片策略 | 细切块 / 整篇一条 | **整篇** | 新闻短文，切片无收益；contextual header（标题+来源+日期+摘要）改善语义对齐 |
| 聚合预存 | 预计算表 / 查询时现算 | **现算** | 读的是已提炼列，SQL 毫秒级零 token；预存反而引入刷新一致性问题 |
| RRF 位置 | SQL / Python | **Python** | 可单测、可调权、单通道可关可降级 |
| 提炼模型 | 云 flash / 本地小模型 | **云 flash 起步，backend 可切换** | ¥10-60/月不值得引入夜间运维点；量级上涨时切 Ollama qwen3:4b，env 换地址即切 |
| LLM 客户端 | 新写最小客户端 / 复用 `agent/llm` | **复用 `OpenAIClient`** | `BaseClient.chat()` 收 OpenAI dict 返回 `AIMessage`，重试/流式/协议适配现成；新写是重复建设。依赖方向 news→agent 由 embedding 复用先例确立，agent 包不反向依赖 news，无环 |
| prompt 存放 | 独立 `prompts.py` / 内联 `agent.py` | **内联模块常量** | 单模板不值得独立文件；prompt 调整与 Analyzer 行为本就同步演进 |
| 部分成功 | 整行重试 / 置 NULL 照存 | **置 NULL 照存** | 避免为个别字段反复烧钱；仅整体解析失败进重试 |
