# 实施文档：提炼黑名单——低价值源分流到 jieba

一句话目标：四个低价值源（中国新闻网、观察者网、少数派、稀土掘金）照常抓取入库，但不再调用 DeepSeek 提炼，改走本地 jieba 分析。

方案：`analyzer.distill.skip_sources` 配置黑名单；`AgentAnalyzer.analyze_sentiment` 按源分流；`get_missing_distilled_articles` 反连接查询排除黑名单源（堵住 backfill 绕行）。技术设计文档：`docs/specs/2026-12-02-distill-skip-sources.md`（两份文档一起入库）。

## 全局约束

- 配置键：`analyzer.distill.skip_sources`，类型 `list[str]`，默认 `[]`；本次写入 `["中国新闻网", "观察者网", "少数派", "稀土掘金"]`（写入 config/config.yaml，注意这是生产配置文件，除本键外一字不动）。
- 匹配语义：`item["source_name"]` / `a.source_name` 与配置值**精确相等**才算黑名单。
- 白名单源行为完全不变；黑名单条目不得设置 `item["_distilled"]`。
- 检索层（postgres.py `search_news` / `search_news_semantic`、agent/mcp/news_server.py）**零改动**。
- 提交信息与 PR 描述末尾加归属行（Co-Authored-By / Generated with，见仓库惯例）。
- 每个任务先写失败测试 → 跑它确认失败 → 最小实现 → 跑它确认通过 → 提交。

## 任务 1：配置键加载

**文件**：`config.py`（"distill" 字典，约 222-226 行）、`config/config.yaml`（analyzer.distill 段）。

1. `config.py` 的 distill 归一化字典新增一行：
   `"skip_sources": list(distill_cfg.get("skip_sources") or [])`
2. `config/config.yaml` 的 `analyzer.distill` 段新增：
   `skip_sources: ["中国新闻网", "观察者网", "少数派", "稀土掘金"]  # 提炼黑名单：这些源走 jieba，不烧 LLM`
3. 测试（`tests/test_config.py`）：
   - 断言归一化后 `config["analyzer"]["distill"]["skip_sources"]` 默认为 `[]`（无配置时）；
   - 断言 YAML 里配置的四个源名被原样加载。

验证：`uv run pytest tests/test_config.py -x -q`

## 任务 2：AgentAnalyzer 按源分流

**文件**：`news/analyzer/agent.py`。

1. `__init__`（约 88 行处，读 dcfg 之后）新增：
   `self._skip_sources = frozenset(dcfg.get("skip_sources") or [])`
2. `analyze_sentiment(self, items: list) -> None`（约 110 行）改为先分组再分流：
   - `skip = [it for it in items if it.get("source_name") in self._skip_sources]`
   - `rest = [it for it in items if it.get("source_name") not in self._skip_sources]`
   - `if skip: self._jieba.analyze_sentiment(skip)`（黑名单组**不设置** `_distilled`，jieba 会回填 sentiment_score）
   - `if not rest: return`，其余条目走原有 distill_batch 逻辑（循环体不动）。
3. `analyze_keywords` 不改：它已只处理带 `_distilled` 的条目，其余自动 jieba 兜底。

测试（新增到 `tests/test_agent_agent.py`，沿用该文件现有的 fake/model 配置构造方式）：
- 构造两条 contentful item，一条 `source_name="中国新闻网"`，一条 `source_name="财联社"`；stub `self._client.chat`。
- 断言：黑名单条目没有 `_distilled` 键、sentiment_score 由 jieba 路径写入（非 None）；白名单条目有 `_distilled`；`chat` 恰好被调用 1 次（只白名单）。

验证：`uv run pytest tests/test_agent_agent.py -x -q`

## 任务 3：backfill 堵口（关键）

**文件**：`storage/postgres.py`、`news/crawler.py`。

1. `get_missing_distilled_articles`（postgres.py:1859）新增参数 `skip_sources: Optional[List[str]] = None`；当 `skip_sources` 非空时，`conds.append("a.source_name != ALL(%s)")`、`params.append(skip_sources)`。空/None 时不加条件（行为不变）。CLI 的 date_from/date_to 路径同样生效（同一查询）。
2. `news/crawler.py` 的 `backfill_distilled`（约 1492 行调用处）：调用查询前读取
   `skip_sources = (self._config.get("analyzer", {}).get("distill", {}) or {}).get("skip_sources") or []`
   并传入。CLI `cli/distill.py` 走同一方法，无需改动。
3. 测试（`tests/test_news_distill_db.py`，沿用现有 PG 测试基建）：
   - 插入两篇有正文文章，source_name 分别为黑名单源与白名单源，均无 news_distilled 行；
   - 断言 `get_missing_distilled_articles(skip_sources=["黑名单源"])` 只返回白名单那篇；`skip_sources=None` 两篇都返回。

验证：`uv run pytest tests/test_news_distill_db.py -x -q`

## 任务 4：全量验证 + 文档 + PR

1. 跑全量测试：`uv run pytest -q`（无 skip、无失败才继续）。
2. 把 `docs/specs/2026-12-02-distill-skip-sources.md` 和 `docs/plans/2026-12-02-distill-skip-sources-plan.md`（协调者已给出全文的这两份文件）原样拷入 worktree 对应路径并提交。
3. 分支名 `feat/distill-skip-sources`；开 PR，标题 `feat: 低价值源提炼黑名单（分流到 jieba）`。
4. 你拥有这个 PR 直到可合并：盯 checks，失败就修，修完汇报。

## 验证口径

- 全量 `uv run pytest -q` 通过，无 skip。
- 黑名单源文章落库后：有 sentiment_score / keywords（jieba），无 news_distilled 行、无 news_embeddings 行、无 distill failed_task。
- 白名单源与改造前行为一致（tests/test_crawler_distill.py 既有用例不改仍通过）。
