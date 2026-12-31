# 本地批量提炼 + 实体事件关系图谱 设计文档

> **状态**: **已取代（2026-12-16）**——本组合稿经 CTO 四轮评审通过后，主人 12-16 决定拆分为两个功能分别实施；现由 `2026-12-16-local-batch-distill.md`（功能一：本地批量提炼，先做）与 `2026-12-16-event-graph-retrieval.md`（功能二：实体事件图谱+检索升级，后做）取代，本文件保留作历史与评审记录。讨论背景见 `2026-12-16-local-distill-event-graph-discussion.md`。
> **取代/扩展**: 扩展 `docs/agent/news-distillation.md`（已实施）——提炼执行者与写入时点变更，派生层架构继承；新增关系图谱与图扩展检索
> **item**: Orca item 39（与 item 52 合并为同一方案）
> **标注约定**: 「主人已定」= 讨论中主人明确拍板；「my call」= 作者建议、主人可否决；「实施时定」= spike/实施阶段定稿；「CTO」= CTO 评审意见编号

---

## 0. 新旧承诺对照表（对 `docs/agent/news-distillation.md`）

| # | 旧稿承诺 | 处置 | 说明 |
|---|---|---|---|
| 1 | 原始层永远和今天一样可独立工作（backend: jieba = 派生层空） | **继承，语义更新**（CTO5） | 爬取链路归 backend 管（jieba 档独立成立）；派生层（批量任务）改受**独立开关 `graph.enabled`** 控制——backend 不再是派生层停机开关，降级表见 §7 |
| 2 | 派生层是被动资产：写入时花一次钱，查询全部复用 | **变更**（主人已定） | 「写入时」从入库同步改为批量任务（白天每 2h + 凌晨兜底），「花钱」变本地零成本 |
| 3 | 聚合结果从不预存，查询时 SQL 现算 | **继承** | get_market_summary 零改动 |
| 4 | DISTILL_PROMPT 字段集合 | **继承**（主人已定） | 一个不砍；新增 relations + causal_claims（§4.2） |
| 5 | 副表设计：news_distilled / news_embeddings，url 键，content_hash 校验 | **继承** | 两表 schema 不动；stale 排除口径对图通道同样适用（§4.7） |
| 6 | summary/tags/sentiment 写主表原有列，jieba 兜底，主表永远有值 | **继承，写入方分两段** | jieba 先写，批量 LLM 成功后**字段级 COALESCE 覆盖**——LLM 坏值为 None 时**不覆盖** jieba 值（CTO7，主表永不为 NULL） |
| 7 | 整篇一条 embedding，不切片；embed 文本 = 标题+来源+日期+新摘要 | **继承** | 双向量为 spike 可选项，不改默认 |
| 8 | embedding 维度与 KNOWLEDGE_EMBEDDING_DIM 同源，换模型 DROP 重建副表 | **继承，范围扩至三表**（CTO16） | 该 DIM 同时定 knowledge_chunks、news_embeddings、**agent_memories** 三表；换 bge-m3（1024 维）须三表同 DROP 重建；维度一律读 env 不写死（`config.yaml:425` 与本机 env 768 不一致的现状如实记录，实施时以 env 为准并加启动一致性校验） |
| 9 | 三级漏斗 | **继承** | 图谱是新的一层「压缩视图」 |
| 10 | 降级三层 | **继承** | 批量任务沿用同一套失败语义，另加传输级熔断（§7）与 `graph.enabled` 独立开关（CTO5） |
| 11 | 工具降级：向量挂 → keyword-only；实体/汇总空 → 降级 | **继承，按现实现** | 实体通道现状已是 `entity-fallback-` 语义搜索回落（`news_server.py:142`，旧稿文字的 available:false 已被现实现取代）——本稿沿用现实现，图∪旧通道并集后回落链不变（§4.7） |
| 12 | 旧功能永远不被新功能拖累 | **继承，强化** | search_news / get_hot_topics / get_market_summary 输出契约零改动；图扩展走新工具 |
| 13 | 提炼模型：云 flash 起步，量级上涨时切 Ollama | **变更**（主人已定） | MODELS_DISTILL_* 指向本地 Ollama；**批量启动时校验 base_url 指向本地**，指云则拒启批量并告警（anti-goal 硬化；本机 .env 现仍指 deepseek 云端——切换本身是 Phase 1 的部署动作） |
| 14 | retry / failed_tasks / backfill 体系 | **继承，加传输级熔断** | 语义失败沿用重试预算；Ollama 整体不可达不烧单篇额度（§7）；**反连接捞取改 FOR UPDATE SKIP LOCKED**（CTO18，对齐 failed_tasks 现有模式，防 CLI 与 daemon 并发重复烧 LLM） |
| 15 | Cloud CI 路径不跑 LLM | **继承** | 云端 CI 走独立 SQLite，不受图谱 DDL 影响 |
| 16 | Phase 2 展望「实体聚合表，轻量 GraphRAG，不开 Neo4j」 | **本次兑现** | 仍不开 Neo4j |
| 17 | `is_analyzed` 语义 | **继承** | 两段式写入后语义更贴切 |
| 18 | Phase 2 展望「当日汇总报告」 | **已另行兑现** | 即现有微信定时推送，不在本设计范围 |
| 19 | heat_score 基类计算，LLM 不接管 | **继承** | 批量提炼不碰 heat |
| 20 | refetch 时同步重提炼 | **变更** | refetch 后重提炼随下个批量窗口；content_hash 校验保证过期自愈 |
| 21 | 派生层「AgentAnalyzer 独占写入、可删可重建」 | **继承，扩至图谱层**（CTO15） | 图谱层同承诺：**每条边带 evidence_url，图可按文章分区删除/重建**（删某 url 的全部边与孤立节点、重跑该篇即恢复）；批量任务为图谱层唯一写入方 |
| 22 | 检索侧 summary 水合：副表优先、摘要回退站点原文（`postgres.py:147`） | **继承，图通道同口径** | 图通道返回的新闻行同样经 distilled 水合，无提炼行回退原文摘要 |
| 23 | MODELS_DISTILL_* 缺失 fail fast（daemon 拒启） | **变更**（CTO3） | 提炼降级为可选任务后改「批量任务不注册 + 启动告警」（§7），daemon 照常跑 jieba 档 |
| 24 | KNOWLEDGE_EMBEDDING_* 缺失仅跳过向量写入 | **继承** | 批量任务同语义：embedding 服务缺失时提炼照跑、向量跳过、反连接补齐任务兜底（§7） |

---

## 1. 背景与痛点

**成本痛点**：提炼走云端 LLM API（每篇一次调用，现状约 ¥5/天、月 ¥150 左右），且随新闻源增加线性上涨。

**检索痛点**：实体通道建立在单篇 entities 字段上——搜「马云」出不了「阿里巴巴」的新闻；同一事件多篇报道无聚合视图；跨事件因果传导无历史链路可查。

**时机**：daemon 所在机器（Apple M6 / 16 GB）已跑本地 Ollama（embedding 免费）；提炼是「简单文字提炼」，本地小模型可承接的假设值得验证（item 52 评估内容，与 item 39 合并）。

---

## 2. 目标 / 非目标 / anti-goals

### 目标（主人已定）

1. **云成本归零**：云端逐篇提炼退役，换本地 Ollama 模型批量提炼。
2. **检索升级**：实体检索沿关系边扩展；同一事件多篇报道聚合为一个事件节点。
3. **关系图谱基座**：实体（别名/规范名）、事件（聚类去重）、因果（causes 边，可溯源）沉淀到 Postgres，增量更新；远期供「检索增强 + 事件联动/预测」（MiroFish 为对接候选）。
4. **原功能零改动**（推送一处过滤参数除外，§4.1）。

### 非目标（本次明确不做）

预测/推演、前端可视化、Neo4j、图片检索、推送重构（仅加 distilled_only 过滤）、全量历史回填（默认滚动 30 天，`published_at` 为窗口键——CTO建议⑧）。

### anti-goals（即使技术上也成立也算失败）

- **推送/汇总/前端行为回退**，分两层：① 材料层——推送只含已提炼行（主人 12-12 定，取代 12-07「带标题」规则）：未提炼篇**不进本期及后续任何推送窗口**（窗口回溯式覆盖、错过即永久缺席，库内可查）；**缓解**：批量触发对齐推送时刻前几分钟 + 批量停摆超阈值自动回退 title-only（my call，§4.1，进主人确认清单）；② 字段层——已提炼行被批量 LLM 字段级 COALESCE 覆盖，批量中部分行仍是 jieba 值，行级自洽混合视图是预期状态。
- **旧检索通道回退**：词面+向量双通道在图谱层为空/损坏时原样可用。
- **图里出现不可溯源的边**：evidence_url `NOT NULL CHECK <> ''`，且 evidence 原句须通过正文子串校验、subject/object 须属于本篇已校验实体（§4.2 校验硬化，CTO13）——「合法格式的虚假边」也拦。
- **云 API 成本未归零**：批量启动校验 base_url 指向本地（CTO建议⑦）。

---

## 3. 总体技术结构

```mermaid
flowchart LR
  subgraph 现有不动
    C[抓取 parser 清洗] --> A[(news_articles 主表)]
    A --> W[前端/推送/汇总]
  end
  subgraph 批量任务 新增核心 graph.enabled
    B1[get_missing_distilled_articles<br/>FOR UPDATE SKIP LOCKED] --> B2[NER 实体候选]
    B2 --> B3[本地 LLM 批量提炼<br/>DISTILL_PROMPT v2]
    B3 --> B7{提炼 dict}
    B7 -->|传输级异常| B8[整批中止 不记单篇失败]
    B7 -->|单篇事务| B4[distilled + 主表COALESCE覆盖<br/>+ graph 三表写入]
    B4 --> B9[embeddings 事务外补写<br/>+ 反连接兜底]
    B7 --> B5[实体对齐: 别名表/临时节点]
    B5 --> G[(graph_nodes /<br/>graph_alias /<br/>graph_edges)]
    B7 --> B6[事件聚类: 相似度+时间窗<br/>标题相似度兜底]
    B6 --> G
  end
  A --> B1
  subgraph 检索
    R1[search_news 双通道<br/>输出契约不动]
    R2[get_entity_news 实体通道<br/>图∪旧通道并集<br/>契约见 §4.7]
    R3[get_entity_profile 新工具<br/>限深限量]
    G --> R2 & R3
    R1 & R2 & R3 --> M[推送 agent / 大模型 context]
  end
```

三句话概括：**爬取链路回到纯 jieba**；定时批量任务（白天每 2h + 凌晨兜底，共享单飞锁，本地模型）一次调用产「旧字段+关系数据」，单篇事务写三处、embeddings 事务外补齐；检索实体通道升级为「图∪旧通道」并集、新增限深深量的图扩展工具，旧输出契约零变。

---

## 4. 设计细节

### 4.1 批量任务（提炼的新驱动方）

- **开关与调度**（CTO5）：新增独立配置 `graph.enabled`（默认 false），控制 `graph_batch` / `graph_nightly` 两个 daemon 任务（`daemon.py:28 TaskScheduler`，interval/times 两模式现成）的注册；`analyzer.backend` 只管爬取链路。**两任务共享一把 threading.Lock 单飞锁**（TaskScheduler 每任务自建锁不互斥，须显式共享——CTO8），`graph_batch: interval_min=120`（暂定，spike 定稿——my call）+ 触发相位对齐推送时刻前（如 11:50/17:45，零成本缓解）、`graph_nightly: times=["01:10"]`（times 模式错过不补跑，接受并写明——CTO建议⑤）。
- **执行者**：`MODELS_DISTILL_*` 指向本地 Ollama（base_url 启动校验指向本地）；模型 qwen3:8b 起步（spike 定档）；**批量并发覆盖为 1**（覆盖 `analyzer.distill.max_concurrency`=8——CTO8，本地推理与 daemon/PG/前端共享 16GB）；批量逐条检查 stop_event（daemon shutdown 只等 5 秒，Ctrl+C 不该等批完——CTO18）。
- **单篇提炼契约重构**（CTO4，阻塞项）：`_distill_article`（`crawler.py:1370`）现自带 `self._get_analyzer()`（backend jieba 时短路返回 False）+ 自带持久化（:1390 调 `_persist_distilled` + `_persist_embeddings`）+ 返回 bool。改造为三层拆分：①提炼——注入 analyzer 参数、**返回完整提炼 dict（含 relations/causal_claims）、不做任何持久化**；②持久化——移到批量任务的单篇事务组装处；③`_retry_one_distill`（`crawler.py:1406`）与 backfill 路径同步改为消费 dict 的新路径。
- **推送解耦**（主人已定 12-12）：推送材料**只含已提炼行**，未提炼篇**不进本期及后续任何推送窗口**（回溯窗口语义、错过即永久缺席，库内可查——这是 12-12 规则的真实代价）。落实：`get_incremental_news`（`postgres.py:1679`，现为 LEFT JOIN）加可选参数 `distilled_only`，微信推送路径传 true、其他调用方默认不变。**此条取代主人 12-07 的「没提炼的文章也带标题」规则，批准时确认**。**停摆缓解**（my call，CTO14）：批量停摆超过阈值（默认 3h，可配）时推送自动临时回退 title-only——避免 Ollama 长时间挂掉时最新新闻从报告里整个消失（旧规则至少有标题行）。
- 捞取加 **FOR UPDATE SKIP LOCKED**（CTO18）：`get_missing_distilled_articles`（`postgres.py:1857`）现为普通 SELECT，防 `cli distill --graph` 与 daemon 并发重复烧 LLM/重复写边。

### 4.2 DISTILL_PROMPT v2 与校验硬化（主人已定字段全保留；CTO12/13）

prompt 新增字段与约定：

```json
{"relations": [{"subject": "实体名", "predicate": "推荐词表内关系词",
                "object": "实体名"}],
 "causal_claims": [{"cause": "事件描述", "effect": "事件描述",
                     "evidence": "文中原句"}]}
```

- relations 只抽文中明确陈述的关系；causal_claims 只抽白纸黑字「导致/引发/因此」——宁缺勿滥。
- **predicate 限定推荐词表**（任职/持股/合作/竞争/隶属/供应等常用关系词），代码侧映射表归一到 5 个枚举 edge_type；映射不上的存 `props.relation_text`、**不强行建类型边**；**边方向固定**：participates/mentioned_in（实体→事件）、reported_by（事件→新闻）、affiliated_with（实体→实体）、causes（事件→事件）。
- **输出校验硬化**（拦「合法格式的虚假边」）：relations ≤10 条、causal_claims ≤5 条、各字段长度上限；subject/object **必须属于本篇已校验 entities**；evidence 必须是正文（归一空白后）的**子串**；evidence_url 非空。任一不过 → 该条弃置（不是整篇失败），弃置计数进日志。
- `_validate_distill` 白名单加入两字段；坏值置空不弃行（旧语义）。

### 4.3 爬取链路的变更（my call，结构性）

`_analyze_items`（`crawler.py:454`）爬取时走 **jieba**；批量提炼成功后覆盖写主表 summary/tags/sentiment——**字段级 COALESCE**：`UPDATE ... SET summary = COALESCE(%s, summary), tags = COALESCE(%s, tags), sentiment_score = COALESCE(%s, sentiment_score) WHERE url = %s AND sha256 公式与读取时一致`（**公式照抄 `postgres.py:141-142` 的 encode(sha256(convert_to(...))) 现有写法**——CTO建议④；守卫 0 行时该篇**中止 graph 写入**、走下批 content_hash 自愈重提炼——CTO10）。LLM 坏值为 None 时不覆盖，主表永远有值（承诺 #6）。

### 4.4 单篇事务边界（CTO4/10）

单篇成功 = 一个事务：`upsert_distilled` + 主表 COALESCE 覆盖（hash 守卫）+ graph 写入（节点/别名/边/causes）。**embeddings 不进事务**：提交后批量补写，失败由新增的 **news_embeddings 反连接补齐任务**兜底（现 `get_missing_distilled_articles` 只看 distilled 行，向量缺口永久不补——CTO9）；**向量为主的事件聚类因此有标题相似度兜底**（§4.6）。崩溃恢复：未提交无痕；已提交三处一致；向量迟到可补。**传输级熔断**（CTO6）：批量任务捕获连接类异常（Ollama 不可达/全批超时）→ **整批中止、不记单篇 failed**（避免 200 篇 ×max_retry=3 全部入 failed_tasks 排除 7 天），下个窗口整批重来；单篇 JSON 语义失败照旧走重试预算。

### 4.5 图谱 schema v2（修 CTO 阻塞项 1/2/3 与建议 ①②③）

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
-- 唯一约束强制合并——聚类判断才是唯一裁決者，CTO 阻塞项 1）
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
-- 实体节点创建时 canonical_name 自动写入 graph_alias 一行（CTO建议③），
-- 防止同名 canonical 无 alias 行而重复落临时节点。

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
-- 当前有效边幂等键：upsert 命中 → UPDATE count/last_seen（CTO 阻塞项 2，
-- now() 进唯一键会让 count 永远停在 1、边表随批无限涨）
CREATE UNIQUE INDEX IF NOT EXISTS uq_graph_edges_active
    ON graph_edges (src, dst, edge_type) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_graph_edges_src ON graph_edges (src);
CREATE INDEX IF NOT EXISTS idx_graph_edges_dst ON graph_edges (dst);
```

规则：

- **节点身份**（主人已定原则 + CTO1）：实体按 (node_type, canonical_name) 唯一；**event 身份 = node_id**（聚类创建，代表标题仅展示）；news 身份 = url。别名精确命中即合并；对不上落 `is_temp` 临时节点，凌晨复核后才合并——**宁可晚合不错合**（实体层铁律）。
- **事件身份与合并**（my call，CTO11）：白天增量聚类**仅高置信自动合并**（标题相似度 + 时间窗 + 共同实体三者同满足）；边缘案例凌晨 LLM 复核。合并 = 边重指 + count 求和 + **props.merged_from 记录被并节点**（合并可追溯、可退回，不承诺「无痕可逆」）。
- **causes 时序校验**（CTO3，阻塞项）：校验对象 = **两侧 event props 时间范围的下界**，且**同篇因果声明允许共享文章日期**（同篇 cause/effect 本就同日——严格比较会把因果层抽空）；跨篇因果要求 effect 下界 > cause 下界。**「事件描述 → event 节点」映射规则升格进设计**：同篇声明优先映射到本文所属 event（其一端通常是本文事件），另一端按共同实体 + 时间窗匹配既有 event；两端都解析不出 → 存入本文 event 的 `props.causal_claims` 暂存、凌晨任务解析，**不弃不强行建边**。
- **边有效期**：同一对关系可存多段（`valid_to` 关闭旧段、新段另起一行），「回放历史状态」是远期预测层地基。
- **多跳封顶 2-3 跳**（主人已定）；**不上 Neo4j**（主人已定）。

### 4.6 事件聚类（去重）

同一事件多篇报道 → 一个 event 节点（props 存成员标题与时间范围）。白天增量：向量相似度为主、**标题相似度兜底**（CTO9 联动：向量缺失时聚类不中断）；高置信自动合并、边缘凌晨复核；news 保留各自 url，全挂同一 event 的 reported_by。**事件聚合视图只出现在新工具**（§4.7）；现有工具逐篇契约不变。

### 4.7 检索层（CTO19/20 契约定义）

| 通道/工具 | 契约 |
|---|---|
| `search_news`（`news_server.py:107`） | 输出契约零改动 |
| `get_hot_topics` / `get_market_summary` | 零改动 |
| `get_entity_news`（`postgres.py:2048`） | **图∪旧通道并集**（my call，主人可否决）：并集键 = url 去重；排序 = published_at 旧→新（旧序不变）；total/next_offset 以并集全量计；图行经 distilled 水合补齐 significance 等（无提炼行字段回退，承诺 #22 口径）；**stale 过滤两通道同口径**（content_hash 校验，stale 行排除——承诺 #5 对图通道同样生效）；双零命中 → 沿用 `entity-fallback-` 语义回落（现实现，承诺 #11） |
| `get_entity_profile`（新工具，CTO20） | 入参实体名 + days；出实体卡 + 关联实体（1-2 跳，**limit 10**）+ 事件时间线（**limit 20**，含聚类去重视图）+ 报道列表（**limit 30**）；CTE 深度 ≤2、遍历节点上限 500——高频实体（美联储）不得撑爆 context |

### 4.8 回填

滚动 30 天（键 = `published_at`，CTO建议⑧）默认回填：`cli distill --graph`（`cli/distill.py` 扩展）；全量可选。存量 news_distilled 行不重烧：实体节点直接从 entities 建图（零 LLM）；relations/causal_claims 仅对回填窗口补跑。别名种子：从现有 entities 按频次生成**规范名种子**；**短名/高风险别名不自动入 alias 表**（只登 canonical），人工复核后入（CTO建议⑥——「阿里」这类短名自动归并正是「错合灾难」的高发区）。

---

## 5. 备选与取舍（均为对话中主人选定，记录不重开）

| 决策点 | 备选 | 选定 | 理由 |
|---|---|---|---|
| 提炼执行者 | 云 / 本地 | 本地批量（主人已定） | 云成本归零 |
| 提炼时点 | 入库同步 / 凌晨一次 / 2h+凌晨兜底 | 后者（主人已定） | 新文章至多滞后 2h；突发 200 篇可容纳 |
| 字段集合 | 砍字段 / 全保留 | 全保留+加（主人已定） | 推送消费这些字段 |
| 图存储 | Neo4j / Postgres | Postgres（主人已定） | 规模用不到 Neo4j 强项；16GB 挤不下 JVM；同库一致性；可导出不锁死 |
| 图谱一期形态 | **平表（news_relations 一张表 + 1 跳 join）→ 后图化** / 直接三表图 | **直接图**（主人已定方向） | 平表方案作为**备案记录**（CTO建议⑨）：能以更小改动覆盖近期两个目标（实体扩展检索 + 因果暂存），若实施中图部分受阻可降级到此形态，不推翻方向 |
| 因果抽取 | 模型自由推 / 明说+时序校验 | 后者（主人已定） | 边必须可溯源；宁缺勿滥 |
| 检索单位 | 切片 / 整篇 | 整篇（主人已定） | 新闻短文切片无收益 |
| 预测 | 本期做 / 后立项 | 后者（主人已定） | MiroFish 候选；无历史链路数据的预测是空转 |

---

## 6. 技术上下文（行号经 CTO 两轮核验校正）

| 模块 | 位置 | 衔接 |
|---|---|---|
| DISTILL_PROMPT / AgentAnalyzer | `news/analyzer/agent.py:27`；异常统一记单篇失败 `:165-176`；字段校验 `:243-250` | v2 加字段+校验硬化；传输熔断在批量任务层做 |
| analyzer 工厂 | `news/analyzer/__init__.py:20-30`（enabled/backend 门控） | backend 只管爬取；批量绕工厂直构造 + `graph.enabled` 新开关 |
| 反连接捞取 | `storage/postgres.py:1857`（普通 SELECT） | 加 FOR UPDATE SKIP LOCKED |
| 单篇提炼路径 | `news/crawler.py:1370-1392`（自取 analyzer+自带持久化+返回 bool）；retry `:1406` | 拆分重构（§4.1 契约） |
| embedding 写入 | `news/crawler.py:1336`（整批吞异常 `:1362-1366`） | 时点随批量；新增向量反连接补齐 |
| 推送材料 | `storage/postgres.py:1679-1707`（LEFT JOIN title-only 行） | distilled_only 参数 |
| 调度器 | `daemon.py:28`（每任务自建锁 `:83-89`；线程池 max_workers=4 `:51`） | 显式共享锁；并发覆盖 1；资源观察 §8 |
| MCP 工具 | `agent/mcp/news_server.py:107/167/350` | 实体通道并集升级，其余零改动 |
| 派生层 DDL | `storage/postgres.py:528 _init_agent_schema` | graph 三表挂同处，幂等 |
| summary 水合 | `storage/postgres.py:147` | 图通道同口径 |
| 推送链路 | `agent/tasks.py` + `news/notifier.py` + `get_incremental_news` | 仅 distilled_only 一处 |

---

## 7. 边界与错误处理（CTO6/8/10/14 等折入）

| 边界 | 行为 |
|---|---|
| `graph.enabled: false` | 批量任务不注册，系统=现状（新降级档，承诺 #1 更新后的语义） |
| Ollama 整体不可达/全批超时 | **传输级熔断**：整批中止、不记单篇 failed、下窗重来 |
| 单篇 JSON 语义失败 | 旧语义：重试 1 次 → failed_tasks → 打满转 failed 永久排除 |
| 字段级坏值 | 置 NULL 整行照存；主表覆盖侧 **COALESCE 不覆盖**（主表永有值） |
| relations/causal_claims 校验不过 | 单条弃置+日志计数，不弃整篇 |
| 幻觉实体（NER 未锚定/不属本篇 entities） | 不建图节点，仅 distilled.entities 原样存 |
| 实体合并 | 只认 alias 精确命中 + 凌晨复核；短名/高风险别名不自动归并 |
| 因果时序倒置（跨篇、果下界早于因下界） | 拒收；同篇声明允许共享日期；两端解析不出暂存 props 待凌晨 |
| refetch 竞态（守卫 0 行） | 该篇事务中止 graph 写入，下批 content_hash 自愈重提炼；**已提交旧边不回滚**——带 evidence_url 留存属历史共现，预期行为勿当 bug |
| embedding 服务挂/提交后崩溃 | 提炼照跑、向量跳过（承诺 #24）；新增 news_embeddings 反连接补齐任务兜底（CTO9） |
| 批量停摆 >3h | 推送临时回退 title-only（my call，阈值可配；Ollama 长挂时最新新闻不至从报告整个消失，CTO14） |
| MODELS_DISTILL_* 缺失 | 批量任务不注册 + 启动告警，daemon 照常 jieba（承诺 #23 变更后语义） |
| MODELS_DISTILL_BASE_URL 指向云 | 批量拒启 + 告警（anti-goal 硬化） |
| graph_batch × graph_nightly 撞车 | 显式共享 threading.Lock 单飞 |
| CLI × daemon 并发捞批 | FOR UPDATE SKIP LOCKED |
| 批量撞爬取窗口 | 无 LLM 冲突；线程池占用进观察清单（§8） |
| 16 GB 不足 | 并发 1、truncate 3000 不变；spike 不稳降 4B 或砍 truncate |

---

## 8. Phase 0 spike（通过门，CTO17 重写：库副本 + 基线对照 + 覆盖核心质量）

**运行环境**：**生产库的副本**上跑、独立输出目录、跑完回滚——**不覆盖生产 baseline**（直接在生产跑会用本地结果覆盖云提炼基线，对照就没了）。样本 = **100 篇已有云提炼行的存量文章**（基线现成、可对比），真实源分布、排除 skip_sources 黑名单。

1. **JSON 合规率 ≥95%**（含一次重试内）。
2. **核心字段质量盲评**：summary/keywords/sentiment 与该篇**云提炼基线**人工盲评对比——这三项覆盖主表进推送，质量回退即 anti-goal。
3. **entities 准确率 ≥80%** 且幻觉实体不高频化（对基线）。
4. **relations/causal_claims 抽检**：≥90% 为文中明说（无脑补）、subject/object 归属与 evidence 子串校验通过率。
5. **事件聚类冒烟**：回填窗口内人工抽检合并/漏合并。
6. **图检索冒烟**：「搜马云带出阿里新闻」类查询走通 get_entity_profile/get_entity_news 并集。
7. **单篇耗时** → 200 篇批窗 ≤90 分钟（定频次与相位；不达标升 qwen2.5:14b 凌晨档重测）。
8. **资源实测**：Ollama + daemon + Postgres + 前端同跑 90 分钟批量，观察 crawl/sync 周期延迟（线程池 max_workers=4，批量占 1/4——饿死早发现）。
9. **bge-m3 vs nomic** A/B（20 条历史查询，阈值与 ground truth 先定）：决定换不换；决策计入**三表重建成本**（承诺 #8：knowledge_chunks/news_embeddings/agent_memories 同 DROP 重建；维度不一致 upsert 会静默失败，必须启动校验）。
10. **双向量必要性**：摘要向量 vs 原文向量召回对比（默认不加）。

任一质量门不过 → 14B 重测；仍不过 → 回主人重议（含「仅高频源走云」降级路线）。

## 9. 实施分期（CTO2/⑩：补文档同步与测试任务）

- **Phase 0**：spike（上节，副本库）。
- **Phase 1**：图谱核心——DDL v2、批量任务（含 _distill_article 拆分重构、共享锁、熔断、SKIP LOCKED、COALESCE 覆盖、向量补齐）、实体对齐、事件聚类、prompt v2+校验；**测试任务**（沿用 MockClient/capture_sql/-m integration 约定）：单篇事务原子性、hash 守卫 0 行分支、边幂等（同批二跑 count=2）、熔断不记单篇失败、合并记录 merged_from；**文档同步**：旧稿变更承诺（#1/#2/#13/#20/#23）加标注+状态行、AGENTS.md 提炼链路段改写。
- **Phase 2**：检索接入——get_entity_news 并集（含 stale 口径）、get_entity_profile、回填 CLI（--graph）；**测试任务**：并集分页/排序契约、降级路径（图空/向量挂/双零命中回落）、图按文章分区删除重建。
- **Phase 3**（独立立项）：推送重构、可视化、预测/推演对接。

## 10. 风险与遗留

- 本地模型质量是地基，spike §8 把关；不过则回主人重议。
- 事件误合只影响新工具聚合视图，主表与旧通道不受影响；合并带 merged_from 可退回。
- 高频实体 get_entity_profile 撑爆 context：限深限量已定，spike 冒烟验证。
- MiroFish 对接为远期意向（AGPL、重 LLM 消耗），只保证 schema 可导出。
- 「实施时定」余项：NER 库选型（jieba 词典够用则不引 HanLP）、凌晨复核 prompt 细节、聚类阈值数值、停摆回退阈值 3h。

## 11. 备案记录

**平表降级路线**（CTO 独立评审提出，不采纳为方向、记录为图部分受阻时的退路）：一期只建 `news_relations`（url, subject, predicate, object, evidence）一张平表 + 1 跳 join，即可覆盖「实体扩展检索」与「因果暂存」两个近期目标；三表图推后。主人已定方向为直接建图，此备案仅在实施受阻时启用、须回主人确认。

## 12. 主人批准时的待确认清单

1. **推送规则 12-12 的两项真实代价**：① 窗口尾部未提炼篇**永久不进微信报告**（回溯窗口、非延迟，库内可查）；② Ollama 长时间挂掉时最新新闻从报告**整个消失**（缓解：停摆 >3h 自动回退 title-only——my call 待确认）。此规则取代 12-07「没提炼也带标题」。
2. **backend 开关语义变化**：`analyzer.backend` 不再是派生层停机开关，派生层受新开关 `graph.enabled` 控制（运维习惯需同步）。
3. **换 bge-m3 的三表重建成本**：knowledge_chunks / news_embeddings / agent_memories 同步 DROP 重建（spike 有数据后再决定，此为预告）。
