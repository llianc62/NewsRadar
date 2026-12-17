# 本地批量提炼迁移 设计文档（功能一）

> **状态**: 待 CTO 评审
> **item**: Orca item 52（承接；与 item 39 同源拆分——39 为功能二图谱）
> **来源**: 自 2026-12-12 组合设计稿 `2026-12-12-local-distill-event-graph.md`（CTO 四轮评审通过版）按主人 2026-12-16「拆两个功能、先做提炼迁移」决定切分为两稿；讨论背景见 `2026-12-16-local-distill-event-graph-discussion.md`
> **后续依赖**: 功能二 `2026-12-16-event-graph-retrieval.md` 消费本稿的提炼 dict 返回契约与单篇事务缝（§4.3 / §4.5），本稿为其留好接缝但本期不实现图相关任何东西
> **标注约定**: 「主人已定」= 讨论中主人明确拍板；「my call」= 作者建议、主人可否决；「实施时定」= spike/实施阶段定稿；「CTO」= 2026-12-12 组合稿评审时 CTO 意见编号，本稿已继承其修正

---

## 0. 新旧承诺对照表（对 `docs/agent/news-distillation.md`）

本功能改变旧稿承诺的逐条列出（硬规则：未列出的旧稿承诺默认继承不动）：

| # | 旧稿承诺 | 处置 | 说明 |
|---|---|---|---|
| 1 | 原始层永远和今天一样可独立工作（backend: jieba = 派生层空） | **继承，语义更新**（CTO5） | 爬取链路归 `analyzer.backend`（jieba 档）独立成立；派生层批量任务改受**独立开关 `batch_distill.enabled`** 控制（v3 稿的 graph.enabled 在拆分后由本开关承接）——backend 不再是派生层停机开关 |
| 2 | 派生层是被动资产：写入时花一次钱，查询全部复用 | **变更**（主人已定） | 「写入时」从入库同步改为定时批量（全天每 2 小时，含夜间）；「花钱」变本地零成本 |
| 4 | DISTILL_PROMPT 字段集合（summary/event_type/entities/key_facts/keywords/sentiment/significance） | **继承**（主人已定） | 本功能字段一个不砍、prompt 基本原样；relations/causal_claims 两字段属功能二，不在本稿 |
| 5 | 副表设计：news_distilled / news_embeddings，url 键，content_hash 校验 | **继承** | 两表 schema 不动；不新增领取/状态表（主人 12-17 简化：无 claim/lease/since，只读候选查询 + 逐篇单行事务幂等覆盖，见 §4.1；图谱表属功能二） |
| 6 | summary/tags/sentiment 写主表原有列，jieba 兜底，主表永远有值 | **继承，写入方分两段** | 爬取时 jieba 先写；批量 LLM 成功后**字段级 COALESCE 覆盖**——LLM 坏值为 None 时不覆盖 jieba 值（CTO7，主表永不为 NULL） |
| 7 | 整篇一条 embedding，不切片；embed 文本 = 标题+来源+日期+新摘要 | **继承** | 双向量为 spike 可选项，不改默认 |
| 8 | embedding 维度与 KNOWLEDGE_EMBEDDING_DIM 同源，换模型 DROP 重建副表 | **继承，范围扩至三表**（CTO16） | 该 DIM 同时定 knowledge_chunks、news_embeddings、**agent_memories** 三表；换 bge-m3（1024 维）须三表同 DROP 重建；维度一律读 env 不写死（`config.yaml:425` 与本机 env 768 不一致的现状如实记录，实施以 env 为准并加启动一致性校验） |
| 10 | 降级三层（配置级 jieba / 运行级单条兜底 / 字段级 NULL 照存） | **继承** | 另加传输级熔断与 `batch_distill.enabled` 开关（§7） |
| 11 | 工具降级：向量挂 → keyword-only；实体/汇总空 → 降级 | **继承，按现实现** | 实体通道现状为 `entity-fallback-` 语义搜索回落（`news_server.py:142`）；本功能不改检索工具 |
| 12 | 旧功能永远不被新功能拖累 | **继承** | search_news / get_hot_topics / get_market_summary / 前端零改动；推送仅加 distilled_only 过滤（§4.6） |
| 13 | 提炼模型：云 flash 起步，量级上涨时切 Ollama | **变更**（主人已定） | MODELS_DISTILL_* 指向本地 Ollama；**批量启动校验 base_url 指向本地**，指云则拒启批量并告警（anti-goal 硬化；本机 .env 现仍指 deepseek 云端——切换是实施部署动作） |
| 14 | retry / failed_tasks / backfill 体系 | **继承，加传输级熔断与滚动窗口** | 语义失败沿用重试预算；Ollama 整体不可达不烧单篇额度（§7）；候选按滚动窗口（`failure_retention_days` 默认 7 天）只读查询挡掉历史积压；CLI × daemon 并发最坏重复调用一次本地 LLM，写库逐篇事务幂等可接受（§4.1/§4.7） |
| 15 | Cloud CI 路径不跑 LLM | **继承** | 云端 CI 走独立 SQLite，不受影响 |
| 17 | `is_analyzed` 语义 | **继承** | 两段式写入后语义更贴切 |
| 18 | Phase 2 展望「当日汇总报告」 | **已另行兑现** | 即现有微信定时推送，不在本设计范围 |
| 19 | heat_score 基类计算，LLM 不接管 | **继承** | 批量提炼不碰 heat |
| 20 | refetch 时同步重提炼 | **变更** | refetch 后重提炼随下个批量窗口；content_hash 校验保证过期自愈 |
| 22 | 检索侧 summary 水合：副表优先、摘要回退站点原文（`postgres.py:147`） | **继承** | 本功能不动检索代码，水合逻辑天然成立 |
| 23 | MODELS_DISTILL_* 缺失 fail fast（daemon 拒启） | **变更**（CTO3） | 提炼降级为可选任务后改「批量任务不注册 + 启动告警」（§7），daemon 照常 jieba |
| 24 | KNOWLEDGE_EMBEDDING_* 缺失仅跳过向量写入 | **继承** | 批量任务同语义：向量服务缺失时提炼照跑、向量跳过、反连接补齐任务兜底（§7） |

---

## 1. 背景与痛点

**成本痛点**：提炼走云端 LLM API（每篇一次调用，现状约 ¥5/天、月 ¥150 左右，随新闻源增多线性上涨）。提炼只是「简单的文字提炼」，daemon 所在机器（Apple M6 / 16 GB）已有本地 Ollama（embedding 免费在跑）——换本地模型批量跑可把云成本打到零。

**现状约束**（读代码确认）：提炼是入库同步每篇一调（`news/analyzer/agent.py`）；**字段集合被下游强依赖**——推送 agent 吃展平的 key_facts/event_type/significance、`get_market_summary` 按 event_type/significance 聚合、前端列表显示 summary，所以字段一个都不能砍。

## 2. 目标 / 非目标 / anti-goals

### 目标（主人已定）

1. **云成本归零**：云端逐篇提炼退役，换本地 Ollama 模型定时批量提炼。
2. **字段与质量不降**：DISTILL 旧字段集合原样；核心字段对云基线质量由 spike 把关。
3. **原功能零行为改动**（唯一例外：推送按主人 12-12 规则加 `distilled_only` 过滤，§4.6）。
4. **为功能二留缝**：提炼 dict 返回契约与单篇事务缝（§4.3/§4.5）供图谱功能后续接入，本期不建任何图相关东西。

### 非目标（本功能明确不做）

- 实体事件关系图谱、relations/causal_claims 字段、图扩展检索（功能二 `2026-12-16-event-graph-retrieval.md`）
- 推送重构（微信推送形态不变）、前端、预测/推演
- 双向量默认启用 / bge-m3 换型（spike 可选项，有数据后再定）
- 凌晨之外的额外夜间任务（2h 间隔连续跑天然覆盖夜间）

### anti-goals（即使技术上也成立也算失败）

- **推送/汇总/前端内容质量回退**：已提炼篇的核心字段（summary/keywords/sentiment）对云基线明显变差——推送直接消费它们，质量掉即失败。分两层说清：① 材料层——推送只含已提炼行（主人 12-12 定「未提炼篇忽略」，取代 12-07「带标题」规则）：未提炼篇**不进本期及后续任何推送窗口**（窗口回溯式覆盖、错过即永久缺席，库内可查），这是解耦设计的预期代价，不算回退；② 字段层——已提炼行由批量 LLM 字段级 COALESCE 覆盖，批量中部分行仍是 jieba 值，行级自洽混合视图是预期状态，不算回退。
- **旧检索通道回退**：词面+向量双通道在批量层故障时必须原样可用。
- **主表出现 NULL**：批量覆盖把 jieba 已有值写成 NULL（COALESCE 守卫失败）即失败。
- **云 API 成本未归零**：MODELS_DISTILL_* 若仍指云，本方案失败（启动校验强制）。

---

## 3. 总体技术结构

```mermaid
flowchart LR
  subgraph 爬取 现有不动
    C[抓取 parser 清洗] --> A[(news_articles 主表<br/>jieba 先写 sentiment/tags)]
  end
  subgraph 批量任务 distill_batch 新增核心 batch_distill.enabled
    B1[get_missing_distilled_articles<br/>滚动窗口只读查询] --> B2[本地 Ollama 提炼<br/>DISTILL_PROMPT 原字段<br/>并发=1]
    B2 -->|传输级异常| B8[整批中止 不记单篇失败]
    B2 -->|成功 dict| B4[单篇事务:<br/>upsert_distilled +<br/>主表字段级COALESCE覆盖<br/>+ hash守卫]
    B4 --> B9[embeddings 事务外补写<br/>+ 反连接补齐任务]
    B2 -->|语义失败| B10[failed_tasks 旧重试预算]
  end
  A --> B1
  subgraph 消费 现有不动
    R1[search_news 双通道] & R2[汇总/前端]
    R3[微信推送<br/>仅加 distilled_only 过滤]
  end
  A --> R1 & R2
  B4 --> R1 & R2
  R3 -->|停摆>3h 回退 title-only<br/>my call| R3
```

一句话：**爬取链路走纯 jieba（不烧 LLM）；一个定时批量任务（全天每 2 小时、本地模型、并发 1）反连接捞未提炼篇，单篇事务写 `news_distilled` + 主表覆盖，embeddings 事务外补写；推送只消费已提炼行（`distilled_only`），其余消费方零改动。**

---

## 4. 设计细节

### 4.1 批量任务与调度

- **开关**：新增配置块 `batch_distill.enabled`（默认 `false`）控制 daemon 批量任务注册；`analyzer.backend` 只管爬取链路（jieba 档）。**部署切换**（按 12-16 已合并的 CI 修复现状，分支 `ci-analyzer-backend-env`）：`config.yaml` 的 `analyzer.backend` 默认已是 `jieba`，本地之前靠 `.env` 的 `ANALYZER_BACKEND=agent` 覆盖激活云提炼——所以部署动作是**删除本地 `.env` 的 `ANALYZER_BACKEND=agent` 行** + `batch_distill.enabled: true` + `MODELS_DISTILL_*` 指向本地，不需要去改 config 默认值。**防呆告警**（CTO 建议⑤）：`batch_distill.enabled=true` 且 `analyzer.backend=agent` 仍生效（含 .env 覆盖未删）时启动告警——防遗漏覆盖导致爬取链路仍烧 LLM、破坏并发 1。**部署步骤**：① `ollama pull qwen3:8b`（Ollama 已在本机运行，当前仅装 nomic-embed-text）；② `.env`：删除 `ANALYZER_BACKEND=agent` 行，设 `MODELS_DISTILL_BASE_URL=http://localhost:11434/v1`、`MODELS_DISTILL_MODEL=qwen3:8b`（`MODELS_DISTILL_API_KEY` 任意占位）；③ config：`batch_distill.enabled: true`；④ 重启 daemon，任务注册后每轮按滚动窗口（`crawler.failure_retention_days`，默认 7 天）补齐窗口内缺失（更早历史积压默认不回填，§4.7）；回滚 = `batch_distill.enabled: false`（+恢复 .env 覆盖）。
- **调度**：daemon `TaskScheduler`（`daemon.py:28`，`interval_min` 模式现成）注册 `distill_batch`：`interval_min=120`（暂定值，spike 实测定稿——my call），**全天连续跑**（含夜间，即原「凌晨兜底」语义）。触发相位对齐到各推送时刻前作为零成本缓解**列为需扩展项**（CTO 建议③：现有 `interval_min` 模式 `_timer` 注册起睡满整周期、无相位参数、重启重置）——若给调度器增加初始 offset 参数（实施时定）则对齐到各推送前几分钟；否则不做本缓解、推送忽略尾巴按最坏 2h 计。
- **共享锁归属与接线**（CTO 功能二初核② + 建议②）：`distill_lock = threading.Lock()` 由 daemon 装配层（`main.py` 的 `NewsRadarDaemon`，`register` 调用处 `main.py:177-178`；`TaskScheduler.register`（`daemon.py:68`）没有 lock 参数）创建并注入工作函数——**锁在 `run_blocking` 的工作函数内获取**（外层获取会阻塞事件循环）；功能一的 `distill_batch` 与功能二的 `graph_nightly` 注入**同一对象**实现两任务互斥（不是各 job 自建）；`graph_nightly` 撞上在跑的 `distill_batch` 时**非阻塞 try-acquire、失败记日志跳过本夜**（不阻塞等待以免占线程池 1/4；nightly 为 best-effort，times 错过不补跑已接受）。CLI（独立进程）不共享该锁；跨进程并发最坏重复调用一次本地 LLM（无领取表，写库逐篇事务幂等，见下）。
- 功能二开关 `graph.enabled` 与本开关的组合语义见功能二设计稿 §4.1（graph.enabled=true 且 batch_distill.enabled=false 时图无新增写入、读存量）。
- **执行者**：批量任务**直接构造 AgentAnalyzer**（与 `analyzer.backend` 解耦——否则 backend jieba 时 `_get_analyzer()` 拿到 JiebaAnalyzer 会短路，CTO1）；`MODELS_DISTILL_*`（`config.py` 现成机制）指向本地 Ollama `http://localhost:11434/v1`；**启动校验 base_url 指向本地（localhost/127.0.0.1）**，指云拒启批量并告警；**并发覆盖为 1**（不读 `analyzer.distill.max_concurrency`=8 的默认——本地推理与 daemon/PG/前端共享 16GB，CTO8）；批量逐条检查 stop_event（daemon shutdown 只等 5 秒，Ctrl+C 不该等批完，CTO18）。
- **候选读取与并发幂等（主人 12-17 裁定简化：删掉 claims/state 两表，不加 advisory lock）**：候选改用只读查询 `get_missing_distilled_articles(days=..., date_from=..., date_to=..., limit=..., skip_sources=...)`——滚动窗口 `days=crawler.failure_retention_days`（默认 7 天），条件含正文非空/url 非空/skip_sources 排除/无新鲜 `news_distilled` 行/无 pending/failed `failed_tasks`，`ORDER BY created_at DESC LIMIT claim_limit`。CLI 与 daemon 并发**最多重复调用一次本地 LLM**；写库是逐篇单行事务（`apply_distill_result` 同一事务先 UPDATE 主表再 upsert `news_distilled`），Postgres 行锁天然串行、覆盖写幂等，可接受（最坏浪费一次本地 LLM）。`DistillBatchJob` 本轮内存维护已尝试 url 集合，页面无新 url 即退出，防同轮重复领同一批（语义失败未落 failed_tasks / hash 守卫返回 False 等）。
- **配置缺失语义**（CTO3）：`MODELS_DISTILL_*` 缺失 → 批量任务不注册 + 启动告警，daemon 照常跑 jieba 档（不再 fail fast——提炼已降级为可选任务）。

### 4.2 模型选型（spike 实测定档）

- **候选**（12-17 按主人追问补全）：`qwen3:8b` 起步（16GB 机器 q4 ~5GB，质量/速度锚点）；`qwen3:4b`（~2.5-3GB、速度约 2 倍——提速/准实时候选，须过同一质量门）；`qwen2.5:14b` q4 / `qwen3:14b` q4（~9GB 上限档，8b 质量不够时重测档）；`glm4:9b` 中文备选。Ollama 库现成（12-17 实测）：qwen3 0.6b/1.7b/4b/8b/14b/32b、glm4:9b、qwen2.5 全系。≤1.7b 超小档不列入（significance/sentiment/实体规范化质量下限以下）。**spike 把 4b/8b 两档都过同一套七道门**——数据出来后按「过门的最快档」定模型与批量间隔（`interval_min` 本就是配置项：120 默认，可调 60 做小时级准实时，见 §4.1）。
- **qwen4 调研结论（12-16 抓 ollama.com 库页）**：`qwen4:35b-a3b` 存在（Apache 2.0，MoE 35B 总参/3B 激活，1M context，Text+Image），量化档体积**远超 16 GB 内存**——Ollama 库页 tag 标注 37 GB（nvfp4 36 GB，bf16 114 GB），公开量化资料普遍报约 20-22 GB（口径未核实）；**无论按哪个口径 16 GB 机器都装不下，本期不采用**。「更省资源」指每 token 计算量（3B 激活），内存并未变省。配置保持 `MODELS_DISTILL_MODEL` 一行 env 切换：未来换机或出现能装进 16GB 的 qwen4 档即可切换。
- 具体 tag 与实测耗时/内存以 spike 实拉实测为准。**调用须关闭 qwen3 的 thinking 模式**（否则 thinking token 把输出撑大数倍、拖慢批量）：spike 实测 `/no_think` 文本提示与顶层 `think:false` 均无效，唯一有效方式是向 Ollama OpenAI 兼容端点传 `reasoning_effort="none"`。生产落地为 `batch_distill.reasoning_effort`（默认 `"none"`）；`build_batch_analyzer` 把它写入 batch 用的 `analyzer.distill.reasoning_effort`，`AgentAnalyzer` 构造 `OpenAIClient` 时非空才作为 `reasoning_effort` 参数传入（空串 `""` 表示不传，换非 thinking 模型/云端回滚路径不受影响）。

### 4.3 提炼契约重构（CTO4，阻塞项——功能二接入缝）

现状 `_distill_article`（`crawler.py:1370-1392`）自取 analyzer（`self._get_analyzer()`，backend jieba 时短路返回 False）、自带持久化（调 `_persist_distilled` + `_persist_embeddings`）、返回 bool。**改造为三层拆分**：

1. **提炼**：`_distill_article(pg, row, analyzer) -> dict | None` —— 注入 analyzer 参数、**原样透传 analyzer 返回的 dict、不裁剪字段**（CTO 建议①；该完整 dict 是功能二消费 relations 等扩展字段的接入缝）、**不做任何持久化**；**`None` 语义 = 语义失败**（JSON 校验不过/重试打满；与传输级异常区分，见 §7 熔断）。
2. **持久化**：移到批量任务的单篇事务组装处，具名入口 `apply_distill_result(pg, url, content_hash, result_dict) -> bool`（单篇事务：upsert_distilled + 主表 COALESCE 覆盖，见 §4.5）——功能二在此函数事务内追加 graph 写入，不用二次拆代码。
3. **analyzer 注入方案**（CTO 重要 2）：三个既有入口 `_retry_one_distill`（`crawler.py:1394`）、`_retry_distill_failures`（`:1414`）、`backfill_distilled`（`:1443`）现状都走 `self._get_analyzer()` + hasattr 门控（`crawler.py:1376-1378` 同款，`:1416`/`:1466`）——删掉 .env 的 `ANALYZER_BACKEND=agent` 后 `_get_analyzer()` 返回 JiebaAnalyzer，CLI 回填整条**静默空转（return 0）**。改造：三入口与批量任务**统一注入 AgentAnalyzer**（显式构造后传入，不再经 `_get_analyzer()` 门控）；refetch 重提炼同走该路径（延迟到批）。
4. **驱动关系**：`distill_batch` 每轮顺序执行 ①读取滚动窗口内未提炼候选 ②`_retry_distill_failures()`（消化 failed_tasks 的 distill 重试）③`backfill_distilled()`（兜底补齐，传 `skip_sources`）；`cli distill` 是同一批函数的独立进程入口；与 daemon 并发靠逐篇事务幂等兜底（最坏重复调用一次本地 LLM，§4.1）。

### 4.4 爬取链路

`_analyze_items`（`crawler.py:454`）在爬取时走 **jieba**（主表 sentiment/tags 立刻有值，行为同旧稿 jieba 降级档）；批量提炼成功后覆盖主表（§4.5）。原稿「一次 LLM 调用三消费者」（`agent.py` 3.2 节）拆成两段：jieba 先写、LLM 后覆盖，降级语义不变（LLM 挂了 jieba 值仍在）。爬取走 jieba 的生效方式见 §4.1 部署切换（`config.yaml` 默认 `jieba` 已生效，删除本地 `.env` 的 `ANALYZER_BACKEND=agent` 覆盖即可）。

### 4.5 写入事务边界与覆盖守卫（CTO4/7/9/10）

- **单篇成功 = 一个事务**（具名入口 `apply_distill_result(pg, url, content_hash, result_dict)`，§4.3）：`upsert_distilled` + 主表覆盖。主表覆盖**字段级 COALESCE**：`UPDATE ... SET summary = COALESCE(%s, summary), tags = COALESCE(%s, tags), sentiment_score = COALESCE(%s, sentiment_score) WHERE url = %s AND <hash 公式与读取时一致>`——LLM 坏值为 None 时不覆盖 jieba 值（CTO7，主表永不为 NULL）；**hash 公式照抄 `postgres.py:141-142` 的 `encode(sha256(convert_to(...)))` 现有写法**（CTO建议④）；**守卫 0 行**（批读文到写入之间 refetch 新正文）→ 不覆盖、该篇放弃本次写入、下批 content_hash 自愈重提炼（CTO10）。
- **embeddings 不进事务**：提交后批量补写；失败由新增的 **news_embeddings 反连接补齐任务**兜底（现 `get_missing_distilled_articles` 只看 distilled 行，提交后崩溃的文章向量永久缺口——CTO9）；向量服务缺失仅跳过向量写入（承诺 #24），提炼照跑。
- **崩溃恢复与重复写**：无领取表/租约；同一篇可能被并发进程各提炼一次，单篇事务覆盖写幂等（行锁串行），最坏浪费一次本地 LLM。未提交无痕；已提交 distilled 与主表一致；向量迟到由补齐/反连接任务追平。

### 4.6 推送解耦（主人已定 12-12）

- 推送材料**只含已提炼行**；未提炼篇不进推送、**且不补**——推送窗口按上一定点回溯（如 12:00 窗口覆盖 [09:00,12:00)），窗口尾部未提炼篇两头不沾，**不进本期及后续任何推送窗口**（库内可查，仅报告不出现）。**此条变更主人 12-07「没提炼的文章也带标题」规则——批准时向主人确认此点**。
- **落点（CTO 重要 1，按真实代码）**：`postgres.py:1679` 是 **`get_news_in_window`**（已有 `include_distilled` 参数——LEFT JOIN 新鲜提炼行、无提炼行照常返回字段 NULL）；`get_incremental_news` 是 **MCP 工具**（`news_server.py:310`，报告 agent 专用预渲染文本），内部调 `get_news_in_window`。**推送链路没有 Python 调用点——是报告模型按 `agent/weixin_report.md` 指令调 MCP 工具**（`weixin_report.md:12`「调用 get_incremental_news(start, end)」）。落实：① `get_news_in_window` 新增 `distilled_only: bool = False` 参数（仅返回有新鲜 distilled 行的条目；默认 False、不改 `include_distilled` 现有语义，其他调用方不受影响）；② MCP 工具 `get_incremental_news` 加同名参数并透传；③ `weixin_report.md` 指令改为 `get_incremental_news(start, end, distilled_only=true)`。
- **停摆判定与回退**（CTO 建议④，my call，待主人确认）：不采用「最近 distilled_at 超 3h」（新闻淡时段会误触发），也不加心跳表——用**积压信号**：反连接口径（有正文、无新鲜 distilled 行、**按滚动窗口 `window_days=7` 收口**）且 `published_at` 早于 now()-阈值的文章存在 → 判定停摆（窗口外历史存量不计入，避免 12.97 万历史积压让停摆恒真）；`get_news_in_window(distilled_only=True)` 服务端在停摆时**自动忽略过滤回退 title-only**（模型指令不变）。阈值默认 3h，可配——避免 Ollama 长时间挂掉时最新新闻从报告整个消失。
- **不存在批量先于推送的时序约束**（解耦）；相位对齐（§4.1）只是损失最小化，不是硬依赖。

### 4.7 回填

- **回填范围默认收口（滚动窗口）**（主人 12-17 裁定简化）：生产库现有 172k 篇文章、带正文 143k，已有 distilled 行 14.1k（11-30 上线起），**未提炼积压 129.7k**（7 月 47k、8 月 39k 为主）——若批量反连接不限范围，首轮起 13 万篇 × ~20s ≈ 30 天纯算力会被老历史塞满、新文章被挤。默认口径：`distill_batch` 只读取 `crawler.failure_retention_days`（默认 7 天）滚动窗口内创建的文章（与每轮尾部 `backfill_distilled(days=...)` 同口径，`skip_sources` 黑名单照旧排除）；窗口内因 daemon 停机/提炼失败遗漏的文章由候选查询/backfill 自动补齐；更早历史（>7 天）默认不回填。
- 历史 129k 默认**不回填**；要补用 CLI `python -m cli distill --start ... --end ...` 分批（`cli/distill.py` 现有路径，按需手动）。

---

## 5. 备选与取舍（均为对话中主人选定，记录不重开）

| 决策点 | 备选 | 选定 | 理由 |
|---|---|---|---|
| 提炼执行者 | 云 API / 本地模型 | **本地批量**（主人已定） | 云成本归零；闲时慢点无所谓 |
| 提炼时点 | 入库同步 / 凌晨一次 / 白天每 2h+凌晨兜底 | **2h 连续覆盖**（主人已定） | 新文章至多滞后 2h；突发 200 篇可容纳（spike 复核） |
| 字段集合 | 砍 key_facts/significance / 全保留 | **全保留**（主人已定） | 推送与汇总消费这些字段，砍=改原功能 |
| 推送未提炼篇 | 带标题（12-07）/ 忽略（12-12） | **忽略**（主人已定 12-12） | 解耦；真实代价列入批准确认清单 |
| 本地模型 | qwen4 / qwen3 档 | **qwen3:8b 起步实测**（qwen4 37GB 装不下） | 16GB 机器约束；模型可配置一行切换 |

---

## 6. 技术上下文（与现有代码的衔接点，行号经 CTO 评审核验）

| 模块 | 位置 | 本方案怎么用 |
|---|---|---|
| DISTILL_PROMPT / AgentAnalyzer | `news/analyzer/agent.py:27`；异常记单篇失败 `:165-176`；字段校验 `:243-250` | prompt 原样；传输熔断在批量任务层做；坏值置空不弃行 |
| analyzer 工厂 | `news/analyzer/__init__.py:20-30`（enabled/backend 门控） | backend 只管爬取；批量绕工厂直构造 + `batch_distill.enabled` 新开关 |
| 反连接捞取 | `storage/postgres.py:1857`（普通 SELECT） | 沿用只读候选查询 + 滚动窗口（默认 7 天）；无 claim/lease（逐篇事务幂等，见 §4.1） |
| 单篇提炼路径 | `news/crawler.py:1370-1392`（自取 analyzer+自带持久化+返回 bool）；retry `:1394/:1414`、backfill `:1443`；异常吞没 `news/analyzer/agent.py:165-176/253-267` | 拆分重构（§4.3 契约）；三入口注入 analyzer；异常分类上抛 |
| embedding 写入 | `news/crawler.py:1336`（整批吞异常 `:1362-1366`）；embed 文本公式 | 时点随批量；新增向量反连接补齐 |
| 推送材料 | `storage/postgres.py:1679-1707 get_news_in_window`（LEFT JOIN title-only）；MCP 工具 `news_server.py:310`；推送指令 `agent/weixin_report.md:12` | `get_news_in_window` 加 `distilled_only`、MCP 工具透传、指令传 true（§4.6） |
| 调度器 | `daemon.py:28`（`register` `:68` 无 lock 参数；每任务自建锁 `:83-89`；线程池 max_workers=4 `:51`）；装配 `main.py:177-178` | interval 模式注册 `distill_batch`；锁由装配层注入、工作函数内获取；并发 1；资源观察 §8 |
| 状态哈希公式 | `storage/postgres.py:141-142` | 守卫 UPDATE 照抄 |
| 派生层 DDL | `storage/postgres.py:528 _init_agent_schema` | 本功能无新表 |
| 推送链路 | `agent/tasks.py` + `news/notifier.py` + `get_incremental_news` | 仅 distilled_only 一处 |
| 存量回填 CLI | `cli/distill.py` | 沿用 |

---

## 7. 边界与错误处理

| 边界 | 行为 |
|---|---|
| `batch_distill.enabled: false` | 批量任务不注册，系统=纯 jieba 现状 |
| Ollama 整体不可达 / 全批超时 | **传输级熔断**（CTO6）：本批中止、不记单篇 failed（避免 200 篇×max_retry=3 全入 failed_tasks 排除 7 天）、下窗重来。**实现点（CTO 重要 4）**：`_distill_async`（`agent.py:165-176`）现兜底 catch 一切 Exception → `_record_distill_failure`（`:253-267`）写 failed_tasks 返回 None，连接类异常在 analyzer 内部被吞成逐篇 failed、批量层看不到——改造为**异常分类**：连接类（Ollama 不可达/连接超时/全批网络错误）**上抛**给批量任务层（批量层捕获→整批中止不记单篇），语义类（JSON 解析/内容校验）照旧记失败返回 None |
| 单篇 JSON 语义失败 | 旧语义：重试 1 次 → failed_tasks → 打满转 failed 永久排除 |
| 停摆判定 | 积压信号定义（§4.6）：反连接口径（有正文、无新鲜 distilled 行）且 `published_at < now()-阈值`（默认 3h，可配）→ `get_news_in_window(distilled_only=True)` 服务端自动回退 title-only；淡时段无积压不误触发 |
| `batch_distill.enabled=true` 且 `analyzer.backend=agent` 仍生效 | 启动告警（防漏删 .env `ANALYZER_BACKEND=agent` 覆盖，§4.1） |
| 字段级坏值 | 置 NULL 整行照存；主表覆盖侧 **COALESCE 不覆盖**（主表永有值） |
| refetch 竞态（守卫 0 行） | 跳过该篇写入，下批 content_hash 自愈重提炼 |
| embedding 服务挂/提交后崩溃 | 提炼照跑、向量跳过（承诺 #24）；反连接补齐任务兜底（CTO9） |
| MODELS_DISTILL_* 缺失 | 批量任务不注册 + 启动告警，daemon 照常 jieba（承诺 #23 变更后语义） |
| MODELS_DISTILL_BASE_URL 指向云 | 批量拒启 + 告警（anti-goal 硬化） |
| CLI × daemon 并发捞批 | 无领取表；并发最多重复调用一次本地 LLM，写库逐篇单行事务（行锁串行 + 覆盖写幂等）可接受；`DistillBatchJob` 本轮内存去重防同轮重复 |
| 批量撞爬取窗口 | 无 LLM 冲突；线程池占用进观察清单（§8） |
| drift 维度不一致 | 启动校验 `KNOWLEDGE_EMBEDDING_DIM` 与表列一致（env 不写死，承诺 #8） |
| 16 GB 内存不足 | 并发 1、truncate 3000 不变；spike 不稳降更小档或砍 truncate |

---

## 8. Phase 0 spike（通过门；副本库 + 基线对照）

**运行环境**：**生产库的副本**上跑、独立输出目录、跑完回滚——**不覆盖生产 baseline**（直接在生产跑会用本地结果覆盖云提炼基线，对照就没了）。样本 = **100 篇已有云提炼行的存量文章**（基线现成、可对比），真实源分布、排除 skip_sources 黑名单。模型 qwen3:8b 起步。

1. **JSON 合规率 ≥95%**（含一次重试内）。
2. **核心字段质量盲评**：summary/keywords/sentiment 与该篇**云提炼基线**人工盲评对比——这三项覆盖主表进推送，质量回退即 anti-goal。
3. **entities 准确率 ≥80%** 且幻觉实体不高频化（对基线）。
4. **单篇耗时** → 200 篇批窗 ≤90 分钟（定频次终值与相位；不达标升 qwen2.5:14b 凌晨档重测）。
5. **资源实测**：Ollama + daemon + Postgres + 前端同跑 90 分钟批量，观察 crawl/sync 周期延迟（线程池 max_workers=4，批量占 1/4——饿死早发现，CTO项5 观察清单）。
6. **bge-m3 vs nomic** A/B（可选，20 条历史查询，阈值与 ground truth 先定）：决定换不换；决策计入**三表重建成本**（承诺 #8）。
7. **双向量必要性**（可选）：摘要向量 vs 原文向量召回对比（默认不加）。

任一质量门不过 → 14B 重测；仍不过 → 回主人重议（含「仅高频源走云」降级路线）。

## 9. 实施分期与测试（CTO2/⑩）

- **Phase 0**：spike（§8，副本库）。
- **Phase 1**：批量任务——`_distill_article` 拆分重构（含 `apply_distill_result` 具名入口与三入口 analyzer 注入）、批量任务注册与开关、共享锁/stop_event、滚动窗口只读候选查询 + 本轮内存去重、COALESCE 覆盖+hash 守卫、异常分类+传输熔断、向量补齐任务、配置与启动校验、防呆告警；**测试**（沿用 MockClient/capture_sql/-m integration 约定）：单篇事务原子性、hash 守卫 0 行分支、熔断不记单篇失败（连接类上抛/语义类记失败分类断言）、COALESCE 不写 NULL（LLM None 场景）、窗口候选查询参数/排除条件（days/limit/skip_sources/无新鲜 distilled/无 failed_tasks）、本轮已尝试 url 不重复领、停摆按滚动窗口收口（窗口内积压触发回退、窗口外历史不触发）、**配置/启动校验用例（MODELS 缺失不注册、base_url 指云拒启、enabled=false 不注册、enabled=true+backend=agent 告警——CTO 建议⑥）**；**文档同步**：旧稿 `news-distillation.md` §0 表中所有处置为「变更/继承但改语义」的行（#1/#2/#6/#8/#10/#13/#14/#20/#23）逐一加标注+状态行（CTO 建议）、CLAUDE.md 提炼链路段改写。
- **Phase 2**：`get_news_in_window` 加 `distilled_only` 参数 + MCP 工具 `get_incremental_news` 透传 + `weixin_report.md` 指令更新 + 停摆回退 title-only（服务端积压信号判定，阈值可配）+ CLI 回填路径对接；**测试**：distilled_only 过滤（未提炼篇不进材料）、停摆回退触发/恢复（积压超阈触发、淡时段不误触发）、其他调用方默认行为不变。
- 部署切换单独一步（§4.1）：删除本地 `.env` 的 `ANALYZER_BACKEND=agent` 行 + `batch_distill.enabled: true` + `MODELS_DISTILL_*` 指向本地；回滚 = `batch_distill.enabled: false` 并恢复 `.env` 的 `ANALYZER_BACKEND=agent` 覆盖（云档冻结前）。

## 10. 风险与遗留

- 本地模型质量是地基，spike §8 把关；不过则回主人重议（14B→仅高频源走云）。
- 16 GB 同跑资源是第二风险，§8 第 5 项实测。
- 「实施时定」余项：相位对齐具体分钟、truncate 是否需要调整、bge-m3/双向量（spike 数据决定）。
- 本稿未覆盖的内容全在功能二（图谱、relations/causal_claims、图检索），不在这里重复。

## 11. 批准时待确认清单（功能一）

1. **推送规则 12-12 的两项真实代价**：① 窗口尾部未提炼篇**永久不进微信报告**（回溯窗口、非延迟，库内可查）；② Ollama 长时间挂掉时最新新闻从报告**整个消失**（缓解：停摆 >3h 自动回退 title-only——my call 待确认）。此规则取代 12-07「没提炼也带标题」。
2. **开关语义变化**：`analyzer.backend` 不再控制派生层；批量提炼受新开关 `batch_distill.enabled` 控制。
3. **bge-m3 换型成本预告**：若 spike 决定换，knowledge_chunks / news_embeddings / agent_memories 三表同 DROP 重建。
4. **qwen4 结论告知**：量化档体积远超 16GB 内存（Ollama 库页 tag 标注 37GB；公开量化资料普遍报约 20-22GB，口径未核实）——无论按哪个数 16GB 机器都装不下；本期用 qwen3:8b 档。
5. **历史积压回填范围**（12-17 实测生产库后新增）：现有 129.7k 篇有正文未提炼的历史文章默认**不回填**——批量任务/停摆判定/回填均按 `crawler.failure_retention_days`（默认 7 天）滚动窗口收口，只处理窗口内创建的文章；要补更早历史走 CLI 分批（129k 篇按本机速度约需 30 天纯算力，不建议默认全量）。
