# 本地提炼与事件图谱 讨论记录（2026-12-10 ~ 12-16）

> **用途**: 记录从问题提出到方案定稿的讨论脉络、已定决策、被否路线、调研核实与待确认事项。它是两份实施用设计文档的背景：
> - 功能一（先做）：`docs/specs/2026-12-16-local-batch-distill.md` —— 提炼迁移到本地模型（Orca item 52 承接）
> - 功能二（后做）：`docs/specs/2026-12-16-event-graph-retrieval.md` —— 实体事件关系图谱与检索升级（Orca item 39 承接）
>
> 原 12-12 组合设计稿 `2026-12-12-local-distill-event-graph.md`（CTO 四轮评审通过）已被上述两稿拆分取代，保留作历史。

---

## 1. 缘起

- **item 52**（主人 12-10）：新闻提炼走云端 LLM API，约 ¥5/天，想落到本地模型——「只是简单的文字提炼」。
- **item 39**（主人 12-04）：能否不逐篇 LLM 提炼，改「纯文本清洗 + RAG」。
- **12-12 主人拍板**：39 和 52 是同一需求的两条路线（「不再逐篇提炼」vs「照提炼、换本地模型」），合并评估、一起拍板。

## 2. 现状盘点（读代码结论，后续讨论的事实基础）

- 提炼 `DISTILL_PROMPT`（`news/analyzer/agent.py:27`）每篇一次云 LLM 调用，产出 summary/event_type/entities/key_facts/keywords/sentiment/significance 落 `news_distilled` 副表。
- 已有检索：`search_news` 向量（Ollama nomic-embed-text + pgvector HNSW）+ 词面双通道；`get_entity_news` 实体精确通道（基于 entities 字段、时间线）；`get_market_summary` 按 event_type/significance 聚合。
- **关键发现**：entities / event_type / significance 这些提炼字段就是现有系统的「世界模型」雏形——实体索引、汇总分组、必读排序全依赖它。embedding 文本 = 标题+来源+日期+**LLM 摘要**（contextual retrieval 技巧，`crawler.py:1336`）。
- 调度器 `daemon.py:28 TaskScheduler` 已支持定时；机器为 Apple M6 / 16 GB；Ollama 已跑 embedding。

## 3. 讨论主线与结论（时间序）

### 3.1 目标重述与检索定位（12-11）
主人明确最终目标：**快速检索到全部相关新闻内容**，供大模型做整体分析（后续接股票、行情、公告数据）；检索支持关键字/自然语言/实体关联词扩展；沉淀可增量更新的「大世界模型」（主体、主体关系、事件与影响关联）；远期网页动态关系网与预测。
- 结论：**检索单位是整篇文章，不切片**（新闻短文切片丢上下文无收益）；检索跳数封顶 2-3 跳（再多「万物皆相关」等于没检索）。
- 体量不是瓶颈：几万~几十万篇下 Postgres 全文+HNSW 亚线性，不上切片式 RAG。
- 编号澄清：切片式 RAG 不需要；检索索引层与实体关系层需要。

### 3.2 大模型「世界知识」核实（12-11）
现代 LLM 权重含静态世界知识（parametric knowledge），但冻结在训练截止、长尾实体易幻觉、无来源不可溯源。**本地增量图谱补的正是「最新 + 细粒度 + 可溯源」那半**——两者分工不重复：图管当前状态，大模型管推理与背景常识。
- 核实说明：该环境 web search 当时不可用，基于既有研究共识；后续核实改用 curl/Context7/gh（见 §7）。

### 3.3 关系图谱设计（12-11 ~ 12-12）
- **节点类型**：person / organization（subtype：company、government_body、institution、social_org）/ region / product / concept / event / news。**news 是证据层不是主体**；event 是因果与检索枢纽。
- **边类型**：affiliated_with、participates、mentioned_in、reported_by、causes。
- **别名**：实体带规范名+别名映射（Wikidata 范式）；别名种子从存量 entities 按频次生成，短名/高风险别名不自动入表。
- **事件聚类**：同事件多篇报道聚成一个 event 节点，news 保留 url 溯源；高置信自动合并、边缘凌晨 LLM 复核；合并记 `merged_from` 可追溯退回。
- **宁可晚合不错合**：实体对不上先落 `is_temp` 临时节点，凌晨复核后合并；错合（马云↔马化腾）是灾难，晚合只是暂时检索不全。
- **causes 因果边**：宁缺勿滥——只抽文中白纸黑字「导致/引发/因此」；时序校验由代码做；边强制带 evidence 与 evidence_url 可溯源。
- **边有效期**（借 Graphiti 设计后自研 schema）：valid_from/valid_to 多段，回放历史状态是远期预测层地基。
- **因果/预测分三层**：①事件关联（易，聚类+共现）②因果链抽取（本期纳入，明说+时序校验）③预测（远期消费层，**智能主体是大模型，图是推理材料**）。
- **不上 Neo4j**：规模用不到其强项；16 GB 挤不下 JVM；同库事务/备份/迁移一致；schema 可导出不锁死。

### 3.4 提炼执行方式与成本（12-12）
- 主人确认：**提炼保留、字段一个不砍**（key_facts/significance 都会影响推送与汇总），只加 relations 与 causal_claims（图用）。
- 早期我先提议砍 key_facts、重构推送——**均收回**：违反「原功能不受影响」 premise。
- 主人定：本地部署模型、**白天每 2 小时批量 + 凌晨兜底**（1-2h 间隔本地 8B 可承接，整机 16GB 需防资源争抢）；推送与提炼**解耦**：推送只消费已提炼行，缺的最新篇忽略（**12-12 主人言明「没提炼的就忽略掉」→ 12-16 记入，取代 12-07「没提炼也带标题」的旧决策**；其真实代价见 §8）。
- 模型选型：16 GB 约束；qwen3:8b 起步、qwen2.5:14b q4 上限测试；最终由 spike 实测定档（qwen4 调研见 §7）。

### 3.5 现有实现 match 与 MiroFish（12-12）
- 逐个 match 开源：**Microsoft GraphRAG**（LLM 抽关系建图+社区摘要+增量 update；成本模型同云提炼，不整体引入）、**LightRAG**（轻量增量、双层检索；仍每篇 LLM 抽取）、**GDELT/ICEWS**（新闻事件图谱先例、规则抽取零 LLM）、**Wikidata**（实体注册表范式）、**Graphiti**（时序边设计直接借鉴）、**Concordia/OASIS**（agent 社会模拟研究参考）。
- 结论：**借设计不借底盘**（中文财经+现有 Postgres 地基+成本约束下无现成整车）。
- 主人找到 **MiroFish**（github.com/666ghj/MiroFish，88k stars，AGPL-3.0，Python）：群体智能推演引擎——从种子材料建 GraphRAG 世界、上千带记忆 agent 人设、双平台模拟、ReportAgent 出预测报告（即「里世界推演」）。实测其五步工作流、依赖 GraphRAG+Zep、README 自警告 LLM 消耗大。
- **三段式定位**：NewsRadar 图谱基座（本期）→ 检索增强（本期消费方）→ MiroFish 式推演（远期消费层，对接候选，本期不引入：AGPL、重 LLM、每次模拟重建世界；基座 schema 保证可导出）。

### 3.6 评审过程（12-12 ~ 12-13）
- 按 `programming-docs` 两段式；全设计文档含 7 项必含 + 新旧承诺对照表（对 `docs/agent/news-distillation.md`）20 条。
- **builder check**（fresh 评审读文档核代码）：17 个小窟窿全部折入（传输熔断、content_hash 守卫、别名 (alias,node_type) 主键、edge_id 多段有效期、行号修正等）。
- **CTO 四轮**：第 1 轮未答（回合中断）→ 续单；第 2 轮「通过 + 措辞修正」→ 第 3 轮**独立评审回报后撤回**，给出 5 阻塞 + 12 重要 + 8 建议（DDL 级矛盾：节点身份唯一约束绕过聚类、边幂等键含 now()、因果时序校验按写法会抽空因果层；`_distill_article` 衔接假设、`backend` 开关语义失效等）→ 全部折入 v3 → 第 4 轮**最终通过**。
- 教训（CTO 自记）：大方案出结论前须等独立评审回报齐。

### 3.7 12-16 拆分决定（主人）
主人 12-16 要求：把讨论结果写成讨论记录文档；**本次需求当作两个功能分开实现，写两份技术设计文档，本次先实现「提炼迁移到本地模型」**。
- 拆分结果：**功能一 本地批量提炼**（item 52 承接，先做）；**功能二 实体事件关系图谱 + 检索升级**（item 39 承接）。
- 两稿自 12-12 组合稿（CTO 四轮通过版）按功能切分：TTD 通用约束（事务、熔断、守卫、锁）落功能一；图的相关设计（DDL v3、对齐、聚类、因果、并集检索）落功能二；功能一的提炼 dict 返回契约与单篇事务缝是功能二的接入点。

---

## 4. 已定决策索引

| 决策 | 结论 | 性质 |
|---|---|---|
| 检索单位 | 整篇不切片；实体通道加图扩展；跳数封顶 2-3 跳 | 主人已定 |
| 提炼执行者 | 云端逐篇退役 → 本地 Ollama 批量 | 主人已定 |
| 提炼字段 | DISTILL 旧字段一个不砍；新增 relations/causal_claims | 主人已定 |
| 提炼时点 | 白天每 2 小时 + 凌晨兜底；推送解耦无时序约束 | 主人已定 |
| 图存储 | Postgres 三表，不上 Neo4j；借 Graphiti 有效期设计 | 主人已定 |
| 图谱结构 | 节点类型表 / news=证据层 / event=枢纽 / 别名 / 聚类 | 主人已定方向 |
| 合并原则 | 宁可晚合不错合；错合灾难 | 主人已定原则 |
| 因果抽取 | 只抽明说 + 时序校验；宁缺勿滥；可溯源 | 主人已定原则 |
| 推送未提炼篇 | 「忽略掉」——窗口尾部永久不进报告（取代 12-07 带标题） | 主人已定（12-12），批准时再确认代价 |
| 拆分为两功能 | 先做本地提炼迁移，图后续 | 主人已定（12-16） |
| Graphiti 边有效期 | 多段 valid_from/valid_to | my call |
| 平表备案 | 不采纳方向，记录为图受阻时退路 | my call（备案） |
| 别名种子 | 从现有 entities 按频次生成，短名/高风险不自动入表 | my call |
| 回填窗口 | 滚动 30 天默认，全量 CLI 可选 | my call |
| 批量并发 1、共享锁 | 16GB 资源保护 | my call |

## 5. 明确被否 / 收回的提议

- 「砍 key_facts / 砍 significance」→ **收回**（推送 agent 消费，砍=改推送行为）。
- 「Phase 3 推送重构（检索选篇+现场生成）」→ **删除**（主人：微信推送没有变）。
- 「复用 `_distill_article` 直调做批量」→ 独立评审证伪（自取 analyzer + 自带持久化）→ 改**拆分重构**。
- 「embedding 改喂清洗原文」（若凌晨单批）→ 12-12 小时级批量方案下**撤回**（维持摘要向量）。
- 「凌晨单批」→ 改白天每 2h + 凌晨兜底 → 最终 2h 连续覆盖（含夜间）。
- 「Neo4j」/「引入 GraphRAG/LightRAG 整车」/「引入 MiroFish」→ 均不引入本期（理由见 §3.3/3.5）。

## 6. 调研与核实记录

- **qwen4（12-16，直接 curl ollama.com 库页 HTTP 200 实测）**：
  - 存在：`qwen4:latest` = `qwen4:35b-a3b`，Ollama 描述「Alibaba's newest open model, fast and efficient…」，Apache 2.0，MoE **35B 总参 / 3B 激活**，1M context，Text+Image。
  - 体积：`35b-a3b`（q4 档）**37 GB**、`35b-a3b-nvfp4` 36 GB、`bf16`/`mlx-bf16` 114 GB（Ollama 库页 tag 标注；公开量化资料普遍报约 20-22GB，口径未核实）——「更少资源」指**每 token 计算量**（3B 激活），不是内存；**无论哪个口径都装不进 16 GB 的 daemon 机器**，本期不可用。
  - `qwen3.8-flash-next`（同库页面）描述为「将支撑 Qwen4 的架构的实验预览」。
  - 结论进入功能一 spike：模型档位仍实测定——qwen3:8b 起步、qwen2.5:14b q4 上限测试；配置保持 env 一行切换，将来换机或出现 ≤16GB 档 qwen4 即可切。
  - 备注：WebSearch 工具该环境下不可用（restricted network / 返回无来源伪结果），故上述全部来自直接抓取。
- **MiroFish 实抓（12-12）**：stars 88,092；AGPL-3.0；Python；topics 含 knowledge-graph/agent-memory/financial-forecasting/social-prediction；工作流五步（GraphRAG 建图→人设注入→双平台并行模拟→ReportAgent 报告→深度互动）；.env 需 LLM API（推荐 qwen-plus，自警告消耗大）+ Zep Cloud。
- **工具可用性记录（12-16）**：env 内 WebSearch 不可用；curl 特定站点（ollama.com）可用；Context7 MCP 可用；`gh api` 可用。

## 7. 待主人批准时确认清单（功能一批准时随批文给）

1. **推送规则（12-12）两项真实代价**：① 窗口尾部未提炼文章**永久不进微信报告**（窗口回溯式覆盖，错过即缺席，非延迟；库内可查）——取代 12-07「没提炼也带标题」；② Ollama 长时间挂掉时最新新闻从报告**整个消失**。缓解：批量停摆 >3h 自动回退 title-only（my call，阈值可配，可否决）。
2. **开关语义变化**：`analyzer.backend` 不再控制派生层；批量提炼改受新开关 `batch_distill.enabled` 控制（功能二再加 `graph.enabled`）。
3. **bge-m3 换型成本预告**（spike 有数据后才决定）：换 embedding 模型须 knowledge_chunks / news_embeddings / agent_memories **三表同 DROP 重建**。
4. **qwen4 结论**：量化档体积远超 16GB 内存（Ollama 页标注 37GB；公开量化资料普遍报约 20-22GB，口径未核实），本期用 qwen3:8b 档，换机后一行配置可切。

## 8. 文档关系

| 文档 | 状态 | 说明 |
|---|---|---|
| `docs/agent/news-distillation.md` | 已实施（历史） | 旧提炼设计稿；变更承诺标注见功能一对照表；派生层架构继承 |
| `docs/specs/2026-12-12-local-distill-event-graph.md` | **已取代**（保留历史） | 12-12 组合稿（CTO 四轮通过版）；12-16 拆分为两稿 |
| `docs/specs/2026-12-16-local-batch-distill.md` | 待 CTO 评审 | **功能一**：本地批量提炼迁移（先做） |
| `docs/specs/2026-12-16-event-graph-retrieval.md` | CTO 通过，定稿存档（2026-12-17 主人决定暂不实施） | **功能二**：实体事件关系图谱 + 检索升级（需要时再启动） |
