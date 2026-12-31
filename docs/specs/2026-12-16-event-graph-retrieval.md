# 实体事件关系图谱与检索升级 设计文档（功能二）

> **状态**: **CTO 评审通过、设计定稿存档；主人 2026-12-17 决定暂不实施**（先落地功能一——item 52 本地批量提炼；本设计需要时再启动）
> **item**: Orca item 39
> **来源**: 自 2026-12-12 组合设计稿 `2026-12-12-local-distill-event-graph.md`（CTO 四轮评审通过版）按主人 2026-12-16 拆分决定独立成稿；讨论背景见 `2026-12-16-local-distill-event-graph-discussion.md`
> **前置依赖（功能一）**: `2026-12-16-local-batch-distill.md` —— 本功能消费其**提炼 dict 完整返回契约**、**单篇事务组装点**、**批量调度**（`batch_distill.enabled` 注册的 `distill_batch`）作为接入缝；功能一已落地的传输熔断/COALESCE/守卫/SKIP LOCKED/向量补齐本功能继承不重复
> **标注约定**: 「主人已定」= 讨论中主人明确拍板；「my call」= 作者建议、主人可否决；「CTO」= 2026-12-12 组合稿评审意见编号（阻塞项 1-5 与重要项 6-20 的图相关部分，已在 v3 修正，本稿原样继承）

---

## 0. 新旧承诺对照表（本功能新增涉及的旧稿承诺）

功能一已覆盖其变更清单；本功能额外触及的旧稿 `docs/agent/news-distillation.md` 承诺：

| # | 旧稿承诺 | 处置 | 说明 |
|---|---|---|---|
| 16 | Phase 2 展望「entities + 实体聚合表，轻量 GraphRAG，不开 Neo4j」 | **本次兑现** | 关系图谱即此展望落地，仍不开 Neo4j |
| 21 | 派生层「AgentAnalyzer 独占写入、可删可重建」 | **继承，扩至图谱层**（CTO15） | 图谱层同承诺：**每条边带 evidence_url，图可按文章分区删除/重建**（删某 url 的全部边与孤立节点、重跑该篇即恢复）；批量任务为图谱层唯一写入方 |
| 22 | 检索侧 summary 水合：副表优先、摘要回退站点原文（`postgres.py:147`） | **继承，图通道同口径** | 图通道返回的新闻行同样经 distilled 水合，无提炼行回退原文摘要 |
| 5 | 聚合/检索的 stale 排除口径（content_hash 校验） | **继承，图通道同口径** | 并集升级后 stale 行两通道同口径排除 |
| 11 | 工具降级 | **继承，按现实现** | 实体通道现状 `entity-fallback-` 语义回落（`news_server.py:142`）；并集后回落链不变 |
| 12 | 旧功能永远不被新功能拖累 | **继承，强化** | search_news / get_hot_topics / get_market_summary 输出契约零改动；图扩展走新工具 |

---

## 1. 背景与痛点

功能一之后检索仍有三块空缺（读代码与讨论确认）：

- **实体通道只能字面匹配单篇 entities**：搜「马云」出不了「阿里巴巴」的新闻（实体间关系未建）。
- **同事件多篇报道无聚合视图**：十几篇转载各占一行，读者/大模型得自己拼。
- **跨事件因果传导无历史链路可查**：加息→黄金下跌这类传导全靠大模型临场空推，不可溯源。

本功能建一张**新闻驱动的「当前状态」图谱**（实体+事件+因果，带别名、有效期、强制溯源）并升级检索，既是当前消费方（检索/大模型 context），也是远期预测/推演的供数基座（MiroFish 式推演为对接候选）。

## 2. 目标 / 非目标 / anti-goals

### 目标

1. **检索升级**（主人已定）：实体检索沿关系边扩展（搜「马云」带出「阿里巴巴」的新闻）；同事件多篇报道聚合为一个事件节点。
2. **图谱基座**（主人已定）：实体（规范名+别名）、事件（聚类去重）、因果（causes 边，可溯源）沉淀到 Postgres，随批量增量更新；schema 可导出（远期对接不锁死）。
3. **可溯源**：每条边带 evidence 原句与 evidence_url，且 evidence 须过正文子串校验、实体须属本篇已校验 entities——「合法格式的虚假边」也拦（CTO13）。
4. **原功能零改动**：search_news / get_hot_topics / get_market_summary 输出契约不动；新能力走并集升级与新增工具。

### 非目标（本功能明确不做）

- 预测/推演（远期消费层，MiroFish 为对接候选）
- 前端关系网可视化（独立立项）
- Neo4j / 任何图数据库（Postgres 邻接表 + recursive CTE，§5）
- 图片检索（图片仅原文展示）
- 推送重构
- 全量历史回填（默认滚动 30 天，`published_at` 为窗口键，全量 CLI 可选——my call）

### anti-goals（即使技术上也成立也算失败）

- **图里出现不可溯源的边**：evidence_url `NOT NULL CHECK <> ''` + evidence 子串校验 + 实体归属校验；无 evidence 的边禁止入库。
- **旧检索通道回退**：词面+向量双通道在图谱层为空/损坏时原样可用；并集升级不使旧通道召回变差。
- **实体错合**（如马云↔马化腾）：宁可晚合不错合，无证据不合并；错合即失败。
- **因果幻觉边**：模型脑补传导链进图即失败（只抽明说+时序校验+可溯源）。

---

## 3. 总体技术结构

```mermaid
flowchart LR
  subgraph 功能一既有
    B1[distill_batch 2h<br/>本地 Ollama 提炼] --> D[提炼 dict<br/>功能一返回契约]
    C[抓取 parser 清洗] --> A[(news_articles)]
  end
  subgraph 功能二新增
    D --> P[prompt v2 增 relations/<br/>causal_claims + 校验硬化]
    P --> B4[单篇事务追加 graph 写入<br/>节点/别名/边/causes]
    P --> B5[实体对齐: 别名表/临时节点]
    B5 --> G[(graph_nodes /<br/>graph_alias / graph_edges)]
    B4 --> G
    P --> B6[事件聚类: 相似度+时间窗<br/>标题相似度兜底]
    B6 --> G
    G --> NG[graph_nightly 01:10<br/>聚类复核+临时节点复核+因果解析]
    NG --> G
  end
  subgraph 检索
    R1[search_news 双通道 契约不动]
    R2[get_entity_news 实体通道<br/>图∪旧通道并集 契约§4.8]
    R3[get_entity_profile 新工具<br/>限深限量]
    G --> R2 & R3
    R1 & R2 & R3 --> M[推送 agent / 大模型 context]
  end
```

## 4. 设计细节

### 4.1 在功能一批量任务上的接入（接缝）

- **prompt v2**（§4.2）在功能一 `DISTILL_PROMPT` 基础上**只加两个字段**；提炼 dict 契约扩展（功能一返回的是完整 dict，本功能增消费 relations/causal_claims）。
- **单篇事务扩展**：在功能一的具名事务组装入口 `apply_distill_result(pg, url, content_hash, result_dict)`（功能一 §4.3/§4.5）同一事务内**追加 graph 写入**（节点 upsert、别名、边、causes）——单篇一事务、失败回滚整篇、embeddings 仍在事务外（功能一逻辑不变）。
- **调度扩展**：新增 `graph.enabled` 开关（默认 false，独立于功能一的 `batch_distill.enabled`）；新增 `graph_nightly` 任务（`times=["01:10"]`，times 模式错过不补跑——接受并写明，CTO建议⑤）做事件聚类复核 + 临时节点合并复核 + 因果暂存解析。
- **`graph.enabled` 门控范围与开关组合语义**（CTO 功能二初核① + 最终评审重要项 1）：`graph.enabled` **同时门控** ① `distill_batch` 单篇事务内的 **graph 写入段** ② **prompt v2 的两字段索取**（`graph.enabled=false` 时批量任务走功能一原 prompt、事务不含图写入、无 nightly 复核——「即关图」回滚承诺由此成立）③ 聚类复核任务 ④ 检索图通道 ⑤ `cli distill --graph` 同受门控（关闭时拒绝执行并提示先启用）。反向组合 `batch_distill.enabled=true + graph.enabled=false` = 正常提炼但不写图不跑夜间任务（即功能一原状）。`graph=true + batch_distill=false` 组合：图通道启用但**无新增写入**，检索读存量（库空则自然退化为旧通道），`graph_nightly` 照常复核存量——写清为预期行为，不是故障。
- **互斥**：功能一的 `distill_batch` 与本功能 `graph_nightly` **共享同一把显式 threading.Lock**（TaskScheduler 每任务自建锁不互斥——CTO8）——单飞，Ollama 同一时刻只有一个驱动方。**锁归属与接线写死**（CTO 功能二初核② + 功能一最终建议②）：`distill_lock = threading.Lock()` 由 daemon 装配层（`main.py` 的 `NewsRadarDaemon`；`TaskScheduler.register`（`daemon.py:68`）无 lock 参数）创建，**以闭包/参数注入工作函数、在 `run_blocking` 的工作函数内获取**（外层获取会阻塞事件循环）——功能一注册 `distill_batch` 时传入，本功能注册 `graph_nightly` 时注入**同一对象**（不是各 job 内自建）；`graph_nightly` 撞上在跑的 `distill_batch` 时**非阻塞 try-acquire、失败记日志跳过本夜**（不阻塞等待以免占线程池 1/4；times 错过不补跑已接受）。CLI 进程不共享该锁，跨进程互斥靠领取机制（功能一 §4.1）。
- **图校验失败不影响提炼**：relations/causal_claims 校验不过单条弃置+日志计数，不弃整篇（§4.2 校验硬化）。

### 4.2 DISTILL_PROMPT v2 字段与校验硬化（CTO12/13）

```json
{"relations": [{"subject": "实体名", "predicate": "推荐词表内关系词",
                "object": "实体名"}],
 "causal_claims": [{"cause": "事件描述", "effect": "事件描述",
                     "evidence": "文中原句"}]}
```

- 约定：relations 只抽文中明确陈述的关系；causal_claims 只抽白纸黑字「导致/引发/因此」的因果，模型不得自行脑补传导链——**宁缺勿滥**。
- **predicate 限定推荐词表**（任职/持股/合作/竞争/隶属/供应等常用关系词），代码侧映射表归一到 5 个枚举 edge_type；映射不上的存 `props.relation_text`、**不强行建类型边**；**边方向固定**：participates/mentioned_in（实体→事件）、reported_by（事件→新闻）、affiliated_with（实体→实体）、causes（事件→事件）。
- **输出校验硬化**：relations ≤10 条、causal_claims ≤5 条、各字段长度上限；subject/object **必须属于本篇已校验 entities**；evidence 必须是正文（归一空白后）的**子串**；evidence_url 非空。任一不过 → 该条弃置（不是整篇失败），弃置计数进日志。
- `_validate_distill` 白名单加入两字段；坏值置空不弃行（旧语义）。
- **校验执行位置**（CTO 建议①）：`_validate_distill(data)`（`agent.py:207`）现只收 JSON、没有正文与 entities 上下文，而 evidence 子串校验、subject/object 归属需要正文——在批量任务层**新增带上下文的图字段校验函数**（如 `_validate_graph_fields(result_dict, content, validated_entities)`，在事务图写入前调用；不改 `_validate_distill` 现有签名，避免波及旧调用方）。优先级：提炼字段坏值仍按旧语义置空照存；图字段单条不过 → 该条弃置+日志计数，不弃整篇、不动提炼字段。

### 4.3 图谱 schema v3（CTO 阻塞项 1/2/3 + 建议 ①②③ 修正版）

挂在 `_init_agent_schema()`（`postgres.py:528`），幂等：

```sql
CREATE TABLE IF NOT EXISTS graph_nodes (
    node_id        BIGSERIAL PRIMARY KEY,
    node_type      TEXT NOT NULL CHECK (node_type IN
                    ('person','organization','region','product',
                     'concept','event','news')),
    canonical_name TEXT NOT NULL,  -- 实体=规范名；event=聚类代表标题(仅展示，
                                   -- 不作身份键)；news=url
    props          JSONB DEFAULT '{}',  -- subtype / 事件时间范围 / merged_from /
                                       -- causal_claims 暂存 等
    is_temp        BOOLEAN NOT NULL DEFAULT FALSE,
    first_seen     TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen      TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 身份唯一性只约束实体与 news；event 不受约束（周期性同名标题不得被
-- 唯一约束强制合并——聚类判断才是唯一裁决者，CTO 阻塞项 1）
CREATE UNIQUE INDEX IF NOT EXISTS uq_graph_nodes_entity
    ON graph_nodes (node_type, canonical_name)
    WHERE node_type IN ('person','organization','region','product','concept');
CREATE UNIQUE INDEX IF NOT EXISTS uq_graph_nodes_news
    ON graph_nodes (canonical_name) WHERE node_type = 'news';

CREATE TABLE IF NOT EXISTS graph_alias (
    alias     TEXT NOT NULL,
    node_type TEXT NOT NULL,   -- 「苹果」公司/产品不撞车
    node_id   BIGINT NOT NULL REFERENCES graph_nodes,
    PRIMARY KEY (alias, node_type)
);
-- 实体节点创建时 canonical_name 自动写入 graph_alias 一行（CTO建议③）。

CREATE TABLE IF NOT EXISTS graph_edges (
    edge_id       BIGSERIAL PRIMARY KEY,
    src           BIGINT NOT NULL REFERENCES graph_nodes,
    dst           BIGINT NOT NULL REFERENCES graph_nodes,
    edge_type     TEXT NOT NULL CHECK (edge_type IN
                    ('affiliated_with','participates','mentioned_in',
                     'reported_by','causes')),
    count         INT NOT NULL DEFAULT 1,      -- 共现证据加强
    props         JSONB DEFAULT '{}',           -- role / evidence 原句 / merged_from
    evidence_url  TEXT NOT NULL CHECK (evidence_url <> ''),
    valid_from    TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_to      TIMESTAMPTZ,
    first_seen    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen     TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 当前有效边幂等键：upsert 命中 → UPDATE count/last_seen（CTO 阻塞项 2）
CREATE UNIQUE INDEX IF NOT EXISTS uq_graph_edges_active
    ON graph_edges (src, dst, edge_type) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_graph_edges_src ON graph_edges (src);
CREATE INDEX IF NOT EXISTS idx_graph_edges_dst ON graph_edges (dst);
```

### 4.4 实体对齐与别名

- **身份**：实体按 (node_type, canonical_name) 唯一；news 身份 = url；event 身份 = node_id（代表标题仅展示，聚类创建）。
- **对齐**（主人已定原则）：graph_alias 精确命中即合并；对不上先落 `is_temp=true` 临时节点，凌晨复核后才合并——**宁可晚合不错合**（实体层铁律；错合如「马云→马化腾」是灾难，晚合只是暂时的检索不全）。
- **别名种子**：从存量 `news_distilled.entities` 按频次代码生成**规范名种子**；**短名/高风险别名不自动入 alias 表**（只登 canonical），人工复核后入（CTO建议⑥）。
- **合并记痕**（CTO11）：合并 = 边重指 + count 求和 + **props.merged_from 记录被并节点**——可追溯退回，不承诺「无痕可逆」。

### 4.5 事件聚类与合并

- 同一事件多篇报道 → 一个 event 节点（props 存成员标题与时间范围）。白天增量：向量相似度为主、**标题相似度兜底**（向量缺失/未生成时聚类不中断，CTO9 联动）；高置信阈值内自动合并（标题相似度 + 时间窗 + 共同实体三者同满足），边缘案例凌晨 `graph_nightly` 用一次 LLM 复核；news 保留各自 url，全挂同一 event 的 reported_by。
- 合并可逆性靠「边重指 + merged_from 记录」兜底；事件聚合视图**只出现在新工具**（§4.8），现有工具逐篇契约不变。

### 4.6 causes 因果边与解析（CTO3，阻塞项）

- 只收明说因果（§4.2）；边带 props.evidence 原句与 evidence_url。
- **时序校验对象 = 两侧 event props 时间范围的下界**，且**同篇因果声明允许共享文章日期**（同篇 cause/effect 本就同日——严格比较会把因果层抽空）；跨篇因果要求 effect 下界 > cause 下界。
- **「事件描述 → event 节点」映射规则**：同篇声明优先映射到本文所属 event（其一端通常是本文事件），另一端按共同实体 + 时间窗匹配既有 event；两端都解析不出 → 存入本文 event 的 `props.causal_claims` 暂存、凌晨任务解析，**不弃不强行建边**。
- **边有效期**（借 Graphiti 设计自研）：同一对关系可存多段（`valid_to` 关闭旧段、新段另起一行）——回放历史状态是远期预测层地基。

### 4.7 图分区重建（承诺 #21）

每条边带 evidence_url：删某 url 的全部边与孤立节点、重跑该篇即恢复——图谱层同旧稿「可删可重建」承诺；批量任务为唯一写入方。

### 4.8 检索层（CTO19/20 契约定义）

| 通道/工具 | 契约 |
|---|---|
| `search_news`（`news_server.py:107`） | **输出契约零改动** |
| `get_hot_topics` / `get_market_summary` | 零改动 |
| `get_entity_news`（`postgres.py:2048`，即 `search_news(entity=)` 内部实现） | **升级为「图∪旧通道」并集**（my call，主人可否决）：并集键 = url 去重；排序 = published_at 旧→新（旧序不变）；total/next_offset 以并集全量计；图行经 distilled 水合补齐 significance 等（无提炼行字段回退，承诺 #22 口径）；**stale 过滤两通道同口径**（content_hash 校验，stale 行排除）；双零命中 → 沿用 `entity-fallback-` 语义回落（现实现，承诺 #11） |
| `get_entity_profile`（新工具） | 入参实体名 + days；出实体卡（规范名/别名/type/subtype）+ 关联实体（1-2 跳，**limit 10**）+ 事件时间线（**limit 20**，含聚类去重视图）+ 报道列表（**limit 30**）；CTE 深度 ≤2、遍历节点上限 500——高频实体（美联储）不得撑爆 context |

- 多跳/扩展**封顶 2-3 跳**（主人已定）。
- `graph.enabled: false` 时：图通道不启用，检索即功能一现状（图∪旧通道退化为旧通道）。

### 4.9 回填

- **滚动 30 天默认回填**（my call，键 = `published_at`）：`cli distill --graph`（`cli/distill.py` 扩展）；全量可选。
- 存量 `news_distilled` 行（功能一本地提炼产物/历史云行）**不重烧**：实体节点直接从现有 entities 建图（零 LLM）；relations/causal_claims 仅对回填窗口内文章补跑（走 prompt v2 批量）。
- **CLI 防线与候选口径**（CTO 建议③）：现有 CLI 防线沿用（无 `--start/--end` 且无 `--all` 抛错、默认 limit 5000）；「存量行不重烧直接建图」的候选**不是** `get_missing_distilled_articles`（它只返回无新鲜 distilled 行的文章）——而是「**已有新鲜 distilled 行的文章**」：按 `published_at` 窗口扫描 JOIN 新鲜 distilled 行，从现有 entities 建实体节点与边（零 LLM）；窗口内要补 relations/causal_claims 的走 prompt v2 补跑；`--graph` 受 `graph.enabled` 门控（§4.1）。

---

## 5. 备选与取舍（均为对话中主人选定，记录不重开）

| 决策点 | 备选 | 选定 | 理由 |
|---|---|---|---|
| 图存储 | Neo4j / Postgres | **Postgres**（主人已定） | 规模用不到 Neo4j 强项（几万~几十万节点 2-3 跳 CTE 毫秒级）；16GB 挤不下 JVM；同库事务/备份/迁移；schema 可导出不锁死 |
| 因果抽取 | 模型自由推 / 明说+时序校验 | **后者**（主人已定） | 媒体归因本身会错，边必须可溯源；宁缺勿滥 |
| 图扩展跳数 | 无限跳 / 封顶 | **2-3 跳**（主人已定） | 「万物皆相关等于没检索」 |
| 图谱一期形态 | 平表（news_relations + 1 跳）→ 后图化 / 直接三表图 | **直接图**（主人已定方向） | 平表作为**备案记录**（§11，CTO建议⑨）：图部分受阻时的降级退路，须回主人确认 |
| 开源车轮 | GraphRAG / LightRAG / Graphiti / GDELT / 自建 | **借设计不借底盘** | 无「中文财经+现有 Postgres+低成本」组合整车；借 LightRAG prompt 与合并思路、GraphRAG Fast 的 NLP 预抽取思路、Wikidata 别名范式、Graphiti 边有效期设计 |
| 预测/MiroFish | 本期做 / 后立项 | **后立项**（主人已定） | 图攒链路数据后再谈；MiroFish AGPL、重 LLM 消耗，只留 schema 可导出 |

## 6. 技术上下文（衔接点，行号经 CTO 评审核验）

| 模块 | 位置 | 本方案怎么用 |
|---|---|---|
| DISTILL_PROMPT / AgentAnalyzer | `news/analyzer/agent.py:27`；字段校验 `:243-250` | v2 加两字段 + 校验硬化 |
| 提炼 dict 契约（功能一） | `news/crawler.py:1370-1392` 重构后返回 dict | 图写入消费 dict 的 relations/causal_claims |
| 派生层 DDL | `storage/postgres.py:528 _init_agent_schema` | graph 三表挂同处，幂等 |
| MCP 工具 | `agent/mcp/news_server.py:107/167/350`；实体回落 `:142` | 实体通道并集升级，其余零改动 |
| summary 水合 / stale 口径 | `storage/postgres.py:147`；content_hash 公式 `:141-142` | 图通道同口径 |
| 调度器 | `daemon.py:28`（每任务自建锁 `:83-89`） | `graph_nightly` + 显式共享 threading.Lock |
| get_entity_news | `storage/postgres.py:2048` | 并集升级 |
| 推送链路 | `agent/tasks.py` + `news/notifier.py` | 零改动（本功能不改推送） |

---

## 7. 边界与错误处理（图相关；通用边界继承功能一）

| 边界 | 行为 |
|---|---|
| LLM 幻觉实体（NER 未锚定/不属本篇 entities） | 不建图节点，仅 distilled.entities 原样存（图宁缺勿滥） |
| relations/causal_claims 校验不过 | 单条弃置+日志计数，不弃整篇 |
| 实体合并 | 只认 alias 精确命中 + 凌晨复核；短名/高风险别名不自动归并 |
| 因果时序倒置（跨篇、果下界早于因下界） | 拒收；同篇声明允许共享日期；两端解析不出暂存 props 待凌晨 |
| 聚类无向量（embedding 挂/未生成） | 标题相似度兜底，聚类不中断 |
| refetch 旧边残留 | 已提交旧边带 evidence_url 留存属历史共现、不回滚（预期行为勿当 bug）；图分区重建可按 url 清除（§4.7） |
| `graph.enabled: false` | 门控批内图写入 + prompt v2 两字段 + 聚类复核 + 检索图通道 + `cli distill --graph`（§4.1：批量走功能一原 prompt、事务不含图写入）；检索=功能一现状 |
| graph_nightly 错过不补跑 | times 模式语义，接受写明（CTO建议⑤） |
| graph_nightly × distill_batch 撞车 | 共享 threading.Lock 单飞 |
| 高频实体撑爆 context | get_entity_profile 限深限量（§4.8） |
| 回填窗口边界 | 按 published_at（CTO建议⑧） |

---

## 8. 功能二 spike 补充（在功能一 spike 之外的图相关门）

**运行环境**（CTO 建议④）：完全继承功能一 §8 约束——**生产库副本**上跑、独立输出、不覆盖生产 baseline（聚类冒烟等图侧实验同样不得在共享/生产库上跑）。样本复用功能一 100 篇（含云基线）：

1. **relations/causal_claims 抽检 ≥90%** 为文中明说（无脑补）、subject/object 归属与 evidence 子串校验通过率。
2. **事件聚类冒烟**：回填窗口内人工抽检合并/漏合并。
3. **图检索冒烟**：「搜马云带出阿里新闻」类查询走通 get_entity_profile / get_entity_news 并集。
4. **因果边时序校验冒烟**：同篇声明不误杀、跨篇倒置拒收。
5. 事件聚类阈值数值（实施时定→冒烟后定稿）。

## 9. 实施分期与测试（功能一落地后启动）

- **Phase G1 图谱核心**：DDL v3、prompt v2 字段+校验硬化、单篇事务追加 graph 写入（扩展功能一组装点）、实体对齐/别名/临时节点、事件聚类（增量+标题兜底）、causes 解析与暂存、共享锁/`graph_nightly`、图分区重建；**测试**：边幂等（同批二跑 count=2、valid_to 分段）、实体唯一索引 vs event 无约束、别名 (alias,node_type) 不撞车、校验硬化（归属/子串/上限）、时序校验（同篇放行/跨篇倒置拒收）、merged_from 合并退回、按 url 分区删除重建、共享锁互斥。
- **Phase G2 检索接入**：`get_entity_news` 并集（含 stale 口径）、`get_entity_profile`、`cli distill --graph` 回填；**测试**：并集分页/排序契约、降级路径（图空/双零命中回落/向量挂）、profile 限深限量、`graph.enabled=false` 时退化为旧通道。
- **文档同步**：旧稿相关变更承诺标注 + AGENTS.md 工具清单段（新工具/图通道）。
- 本功能实施顺序在功能一之后；两功能可各自独立回滚（`graph.enabled: false` 即关图）。

## 10. 风险与遗留

- 事件误合只影响新工具聚合视图，主表与旧通道不受影响；合并带 merged_from 可退回。
- 高频实体 get_entity_profile 撑爆 context：限深限量已定，spike 冒烟验证。
- MiroFish 对接为远期意向（AGPL、重 LLM 消耗），只保证 schema 可导出。
- 「实施时定」余项：NER 库选型（jieba 词典够用则不引 HanLP）、凌晨复核 prompt 细节、聚类阈值数值。
- qwen4 / 模型档位等归功能一；本功能不重复。

## 11. 备案与远期

- **平表降级路线**（CTO 独立评审提出，不采纳方向、记录为退路）：一期只建 `news_relations`（url, subject, predicate, object, evidence）平表 + 1 跳 join 覆盖「实体扩展检索」「因果暂存」两个近期目标；图部分受阻时可降级到此形态、须回主人确认。
- **MiroFish 式推演**：远期消费层对接候选（NewsRadar 基座持久记忆 + MiroFish 沙盘推演）；本设计只保证 schema 可导出。

## 12. 批准时待确认清单（功能二）

1. 图相关新增开关 `graph.enabled`（与功能一 `batch_distill.enabled` 相互独立）。
2. `get_entity_news` 升级为「图∪旧通道」并集的 my call（流式/逐篇输出格式不变、旧通道结果不丢）。
3. 回填默认滚动 30 天（my call）。
