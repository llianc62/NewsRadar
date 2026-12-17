# 本地批量提炼迁移（功能一）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把云端逐篇 LLM 提炼换成「本地 Ollama 定时批量提炼」——云成本归零，DISTILL 字段与下游行为不变（推送仅加 `distilled_only` 过滤）。

**Architecture:** 爬取链路照旧走 jieba（不烧 LLM）；新增 daemon 定时任务 `DistillBatch`（默认 `interval_min=120`、并发 1、本地 Ollama），每轮：领取（claim/lease）未提炼文章 → 注入的 `AgentAnalyzer` 提炼 → 单篇事务 `apply_distill_result`（hash 守卫 + COALESCE 主表覆盖 + upsert_distilled）→ embeddings 事务外补写 + 反连接补齐 → `_retry_distill_failures` → `backfill_distilled`。推送侧 `get_news_in_window` 加 `distilled_only` 参数（停摆时服务端自动回退 title-only）。

**Tech Stack:** Python 3.12 / uv / pytest / PostgreSQL(psycopg2) / Ollama(OpenAI 兼容端点) / FastMCP

**Spec:** `docs/specs/2026-12-16-local-batch-distill.md`（两份文档一起交给执行者：本计划从 spec 论证，执行时两份都读）

---

## Global Constraints

- `DISTILL_PROMPT` 字段集合一个不砍、prompt 文本不改；relations/causal_claims 属功能二，**不在本计划任何任务内**。
- 批量任务并发覆盖为 **1**（不读 `analyzer.distill.max_concurrency` 的 8）；`truncate_chars` 保持 3000。
- `MODELS_DISTILL_BASE_URL` 必须指向本地（`localhost` / `127.0.0.1`）——非本地 build_batch_analyzer 抛 `ValueError`、daemon 不注册任务并告警。
- 主表覆盖与 hash 守卫公式必须照抄 `storage/postgres.py:141-142` 的 `encode(sha256(convert_to(left(content, 4000), 'UTF8')), 'hex')`，不得改写。
- 主表覆盖必须字段级 `COALESCE`（LLM 值为 None 时不覆盖 jieba 值），主表永不为 NULL。
- embedding 文本公式不变：`标题\n来源名\n日期(YYYY-MM-DD)\n新摘要`；embedding 在事务外写入。
- 不修改 `search_news` / `get_hot_topics` / `get_market_summary` 任何行为与签名；`get_incremental_news` 只新增可选参数 `distilled_only: bool = False`（默认保持旧行为）。
- 爬取侧旧挂接（`fetch_all` 里 `_persist_distilled`/`_persist_embeddings`，`crawler.py:356-357/418-419`）**保留**——那是回滚通道（恢复 `.env` 的 `ANALYZER_BACKEND=agent` + `batch_distill.enabled: false` 即旧行为）。回滚通道完整性的两个保证：传输类异常在 `analyze_sentiment` 层落 jieba 兜底、不中断抓取（Task 3）；回滚态（backend=agent）下 `retry_failed_tasks` 的 distill 重试段与 backfill 仍生效（Task 4 门控保留）。
- 不加图相关表/字段/依赖（图谱属功能二）。
- 测试命令 `uv run pytest <path> -v`；单测沿用 `tests/conftest_db.py` 的 `db` / `mock_cursor` / `capture_sql` 与 `tests/test_analyzer_agent.py` 的 MockClient 模式，不调真实 LLM。
- 提交信息中文、带 `feat:`/`refactor:`/`test:`/`docs:` 前缀，每个任务末尾一次 commit。

## Review Focus

（spec 隐含但任务测试之外最可能咬人的输入类；每条都在下方所属任务里有测试钉住）

1. **Ollama 挂了但被当成单篇语义失败**：连接错误若仍走 `_record_distill_failure`，全批 200 篇会进 failed_tasks 排除 7 天——Task 3 测试断言传输异常上抛且不记 failed。
2. **refetch 竞态下旧结果覆盖新正文**：批量读正文到写入之间用户 refetch——守卫 UPDATE 影响 0 行时必须不写 distilled 也不覆盖主表——Task 4 测试钉 0 行分支。
3. **CLI 与 daemon 同时领取同一篇**：重复提炼双重写 distilled / 重复烧本地 LLM——Task 2 测试钉领取幂等（已领取行不再返回）。
4. **未提炼文章混进推送 / 停摆时该回退却没退**：`distilled_only=True` 时未提炼行必须被排除，但积压超阈值时必须自动回退 title-only——Task 7 测试双向钉住。
5. **LLM 字段为 None 时把主表 jieba 值冲成 NULL**：`COALESCE` 语义——Task 4 测试断言 None 参数与 SQL。

---

### Task 1: Phase 0 spike（本地模型质量/耗时/资源报告）

**Files:**
- Create: `scripts/spike_local_distill.py`
- Create: `docs/spikes/2026-12-16-local-distill-spike.md`（报告，交阿梁/主人判决）

**Interfaces:**
- Consumes: `news.analyzer.agent.AgentAnalyzer`（`DISTILL_PROMPT` / `_build_prompt` / `_validate_distill`，现有）
- Produces: 一份实测报告。**本任务的 gate 结论决定 Task 6 配置里 `batch_distill` 与 `MODELS_DISTILL_MODEL` 的默认档**；任一质量门不过则**停止**，写清不过的项与数字，报告回协调者（阿梁），不要继续 Task 2+。

- [ ] **Step 1: 拉模型 + 确认 Ollama 可用**

Run: `ollama pull qwen3:8b && ollama list | grep qwen3`
Expected: 列表出现 `qwen3:8b`（~5GB）。若拉取失败（网络/磁盘），报告阻塞并停止。

- [ ] **Step 2: 建生产库副本（不碰生产库）**

Run:
```bash
docker exec newsradar-pg psql -U newsradar -d postgres -c "DROP DATABASE IF EXISTS newsradar_spike;"
docker exec newsradar-pg psql -U newsradar -d postgres -c "CREATE DATABASE newsradar_spike;"
docker exec newsradar-pg pg_dump -U newsradar newsradar | docker exec -i newsradar-pg psql -U newsradar -q -d newsradar_spike
```
Expected: `newsradar_spike` 里 `news_articles` / `news_distilled` 行数与生产一致（`SELECT count(*)` 抽查）。**spike 期间只读副本/SELECT 生产，不向生产库写任何提炼行。**

- [ ] **Step 3: 写 spike 脚本 `scripts/spike_local_distill.py`**

要点（脚本是分析工具，无单测要求）：
- 连接 `newsradar_spike`；取 **100 篇已有新鲜云提炼行** 且排除 `analyzer.distill.skip_sources` 的文章（`JOIN news_distilled d ... content_hash 一致`，`ORDER BY random() LIMIT 100`），带出 `title/source_name/published_at/content` 与云基线 7 字段。**基线字段来源（CTO 建议 15）**：`summary/event_type/entities/key_facts/significance` 来自新鲜 `news_distilled` 行；`keywords` 来自主表 `news_articles.tags`、`sentiment` 来自主表 `news_articles.sentiment_score`（`news_distilled` 无这两列——主表已被云端 LLM 在入库时回填）。
- 用 `OpenAIClient(api_key="ollama", base_url="http://localhost:11434/v1", model=<tag>, model_kwargs={"response_format": {"type": "json_object"}}, max_retries=1, request_timeout=120)` **串行**逐篇跑 `AgentAnalyzer._build_prompt` + `_validate_distill`（复用现有代码，不要复制 prompt）。
- 关 thinking：在 prompt 末尾追加 `/no_think`；若输出仍带 `thinking` 字段或明显长思考（输出 token 异常大），改用 Ollama 参数并记录采用的方式。
- 逐篇记录：json 是否一次解析通过、耗时秒、token 数（若响应 usage 可读）、本地 vs 云基线对照的 7 字段。
- 支持 `--model <tag>` 与 `--limit N`，输出 JSON 到 `/tmp/spike_local_distill_<tag>.json`。
- 跑 **qwen3:8b** 100 篇；若 8b 的门不达标**再跑 `ollama pull qwen3:4b` 同样 100 篇**（4b 只为记录速度/质量对照；默认档决策按门）。

- [ ] **Step 4: 跑 spike 并生成报告**

Run: `uv run python scripts/spike_local_distill.py --model qwen3:8b --limit 100`
Expected: 产出 JSON + 控制台汇总：一次性 JSON 合规率、平均/最大单篇耗时、总耗时。
把汇总与 100 篇对照表（cloud vs local 的 summary/keywords/sentiment/entities）写进 `docs/spikes/2026-12-16-local-distill-spike.md`，逐项给出 spec §8 七道门的值：

| 门 | 阈值 | 实测 | 过/不过 |
|---|---|---|---|
| JSON 合规率（含一次重试内） | ≥95% | | |
| summary/keywords/sentiment 盲评 vs 云基线 | 无明显回退（人工抽检 20 篇，列出差异篇给阿梁/主人判） | | |
| entities 准确率 | ≥80% 且无幻觉实体高频化 | | |
| 单篇耗时 ×200 | ≤90 分钟 | | |
| 资源同跑（Ollama+daemon+PG+前端 90min 批量） | crawl/sync 周期延迟可接受（记录观测值） | | |
| bge-m3 vs nomic（可选 A/B） | 记录结论（不换也可） | | |
| 双向量必要性（可选） | 记录结论（默认不加） | | |

- [ ] **Step 5: Commit**

```bash
git add scripts/spike_local_distill.py docs/spikes/2026-12-16-local-distill-spike.md
git commit -m "feat: 本地提炼 spike 脚本与评测报告（qwen3:8b 质量/耗时/资源）"
```
报告里写明 gate 全过还是哪项没过；**任一门不过就停在这里回报**。

---

### Task 2: 存储层——领取表、since 状态、补齐与停摆查询

**Files:**
- Modify: `storage/postgres.py`（`_init_agent_schema` 在 `storage/postgres.py:528` 附近；新方法加在 `get_missing_distilled_articles`（`:1821`）之后）
- Test: `tests/test_distill_claims.py`（Create）

**Interfaces:**
- Consumes: 现有 `get_conn()`、`_DISTILLED_FRESH_JOIN`/`_DISTILLED_FRESH_LEFT`、sha256 公式（`postgres.py:141-142`）、`failed_tasks` 领取语义参照 `get_pending_failures`（`postgres.py:2759-2820`）。
- Produces（Task 4/5/7 依赖，签名一字不差）:
  - `PostgreSQL.claim_missing_distilled_articles(self, *, limit: int, since: Optional[str] = None, date_from: Optional[str] = None, date_to: Optional[str] = None, skip_sources: Optional[List[str]] = None, lease_seconds: int = 7200, claimed_by: str = "") -> List[Dict[str, Any]]` —— 返回与 `get_missing_distilled_articles` 同形状 dict（`url/source_id/source_type/source_name/title/published_at/content`）。`since`/`date_from`/`date_to` 的 SQL 条件与 `get_missing_distilled_articles` 完全同款（`created_at >= %s` / `created_at >= %s::date` / `created_at < %s::date + interval '1 day'`）。
  - `PostgreSQL.release_distill_claims(self, urls: List[str]) -> int`
  - `PostgreSQL.get_or_init_distill_since(self, default_iso: str) -> str`
  - `PostgreSQL.distill_stalled(self, threshold_hours: float, skip_sources: Optional[List[str]] = None) -> bool` —— SQL **必须排除 `skip_sources` 黑名单源**（否则黑名单文章永不提炼 → 3 小时后永久判停摆 → `distilled_only` 永久回退，主人规则无声失效，CTO 阻塞 3）；条件与反连接/领取口径同款（`a.source_name != ALL(%s)`）。
  - `PostgreSQL.check_embedding_dim(self, expected_dim: int) -> Optional[str]` —— 启动维度一致性校验（spec §0 #8/§7，CTO 重要 11）：查 `news_embeddings.embedding` 列类型 `format_type(atttypid, atttypmod)`，返回 `None`（一致或表不存在）或不一致的说明字符串。
  - `PostgreSQL.get_missing_embedding_articles(self, limit: int) -> List[Dict[str, Any]]` —— 行形状 `{url, title, source_name, published_at, content, summary}`（summary 为新鲜 distilled 行摘要）。

- [ ] **Step 1: 写失败测试 `tests/test_distill_claims.py`**

```python
# coding=utf-8
"""领取/租约/停摆/向量补齐 单元测试（mock cursor，无真实 PG）。"""
from __future__ import annotations
import pytest
from tests.conftest_db import capture_sql


class TestClaimMissingDistilled:
    def test_claim_is_atomic_insert_on_conflict_do_nothing(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = [
            ("https://a/1", "s1", "rss", "来源A", "标题1", "2026-12-16", "正文" * 50),
        ]
        rows = db.claim_missing_distilled_articles(
            limit=5, since="2026-12-16 00:00", skip_sources=["观察者网"],
            lease_seconds=7200, claimed_by="daemon")
        assert rows == [{
            "url": "https://a/1", "source_id": "s1", "source_type": "rss",
            "source_name": "来源A", "title": "标题1",
            "published_at": "2026-12-16", "content": "正文" * 50,
        }]
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert any("DELETE FROM distill_claims" in s for s in sqls)
        claim_sql = next(s for s in sqls if "INSERT INTO distill_claims" in s)
        assert "ON CONFLICT (url) DO NOTHING" in claim_sql
        assert "RETURNING url" in claim_sql
        # LIMIT 前先排除已被 claimed 的行，防并发领取时饿死（CTO 重要 8）
        assert "NOT EXISTS (SELECT 1 FROM distill_claims" in claim_sql
        join_sql = next(s for s in sqls if "FROM news_articles" in s)
        assert "NOT EXISTS" in join_sql and "news_distilled" in join_sql
        assert "failed_tasks" in join_sql
        assert "created_at >= %s" in join_sql

    def test_claim_date_range_conditions(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        db.claim_missing_distilled_articles(limit=5, date_from="2026-12-01", date_to="2026-12-10")
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        claim_sql = next(s for s in sqls if "INSERT INTO distill_claims" in s)
        assert "created_at >= %s::date" in claim_sql
        assert "created_at < %s::date + interval '1 day'" in claim_sql

    def test_claim_empty_short_circuits(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = []
        assert db.claim_missing_distilled_articles(limit=5) == []
        # 没有 claim 行时不应有 SELECT 文章语句
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert not any("FROM news_articles" in s for s in sqls)


class TestReleaseAndSince:
    def test_release_deletes_claims(self, db, mock_cursor):
        db.release_distill_claims(["u1", "u2"])
        sql, params = capture_sql(mock_cursor)
        assert "DELETE FROM distill_claims" in sql
        assert list(params[0]) == ["u1", "u2"]

    def test_get_or_init_inserts_then_selects(self, db, mock_cursor):
        # INSERT 走 execute 不消费 fetchone；SELECT value 才 fetchone（CTO 建议 13）
        mock_cursor.fetchone.return_value = ("2026-12-16 00:00",)
        val = db.get_or_init_distill_since("2026-12-16 00:00")
        assert val == "2026-12-16 00:00"
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert any("INSERT INTO distill_state" in s for s in sqls)
        assert any("SELECT value FROM distill_state" in s for s in sqls)
        assert len(sqls) == 2

    def test_check_embedding_dim_mismatch_reported(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = ("vector(1536)",)
        msg = db.check_embedding_dim(768)
        assert msg and "1536" in msg and "768" in msg

    def test_check_embedding_dim_match_or_missing_table_ok(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = ("vector(768)",)
        assert db.check_embedding_dim(768) is None
        mock_cursor.fetchone.return_value = None
        assert db.check_embedding_dim(768) is None


class TestStalledAndMissingEmbeddings:
    def test_distill_stalled_reads_exists(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = (True,)
        assert db.distill_stalled(3.0, skip_sources=["观察者网"]) is True
        sql, params = capture_sql(mock_cursor)
        assert "EXISTS" in sql and "news_distilled" in sql and "published_at" in sql
        assert 3.0 in params
        # 黑名单源不计入积压（CTO 阻塞 3）
        assert "source_name != ALL" in sql and "观察者网" in str(params)

    def test_get_missing_embedding_articles_joins_fresh_distilled(self, db, mock_cursor):
        mock_cursor.fetchall.return_value = [
            ("https://a/1", "标题", "来源", "2026-12-16", "正文", "摘要"),
        ]
        rows = db.get_missing_embedding_articles(10)
        assert rows[0]["summary"] == "摘要" and rows[0]["url"] == "https://a/1"
        sql, params = capture_sql(mock_cursor)
        assert "news_distilled" in sql and "news_embeddings" in sql
        assert "NOT EXISTS" in sql and 10 in params
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_distill_claims.py -v`
Expected: FAIL with `AttributeError: 'PostgreSQL' object has no attribute 'claim_missing_distilled_articles'`

- [ ] **Step 3: 实现 DDL 与五个方法**

`_init_agent_schema` 追加（幂等 `CREATE TABLE IF NOT EXISTS`）：
```sql
CREATE TABLE IF NOT EXISTS distill_claims (
    url        TEXT PRIMARY KEY,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_by TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS distill_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
```
方法实现要点（每条写清）：
- `claim_missing_distilled_articles`：同一 `with self.get_conn()` 内三条语句：**①** `DELETE FROM distill_claims WHERE claimed_at < NOW() - make_interval(secs => %s)`（租约过期回收）；**②** `INSERT INTO distill_claims (url, claimed_at, claimed_by) SELECT a.url, NOW(), %s FROM news_articles a WHERE <与 get_missing_distilled_articles 同款条件：content 非空、非空 url、NOT EXISTS 新鲜 distilled、NOT EXISTS failed_tasks('distill', pending/failed)、skip_sources、since→a.created_at >= %s、date_from/date_to 同款日期条件> AND NOT EXISTS (SELECT 1 FROM distill_claims c WHERE c.url = a.url) ORDER BY a.created_at DESC LIMIT %s ON CONFLICT (url) DO NOTHING RETURNING url`（**LIMIT 前先排除已 claimed 行**——否则被并发进程领取的前 n 行占满 LIMIT、实际领到 0 甚至饿死，CTO 重要 8；租约过期行已被①删掉自然放行）；**③** 若 RETURNING 有 url，再 `SELECT url, source_id, source_type, source_name, title, published_at, content FROM news_articles WHERE url = ANY(%s)` 返回 dict 列表（②返回空就直接 `return []`，不执行③）。
- `release_distill_claims`：`DELETE FROM distill_claims WHERE url = ANY(%s)`，返回 cur.rowcount。
- `get_or_init_distill_since`：`INSERT INTO distill_state (key, value) VALUES ('since', %s) ON CONFLICT (key) DO NOTHING` 后 `SELECT value FROM distill_state WHERE key = 'since'`，返回字符串（仅 2 条语句；INSERT 走 execute 不 fetchone）。
- `distill_stalled(self, threshold_hours, skip_sources=None)`：`SELECT EXISTS(SELECT 1 FROM news_articles a WHERE <有正文非空 url> [AND a.source_name != ALL(%s) 当 skip_sources 非空] AND NOT EXISTS(<新鲜 distilled>) AND COALESCE(a.published_at, a.created_at) < NOW() - make_interval(hours => %s))`，返回 bool(fetchone()[0])。
- `check_embedding_dim(self, expected_dim: int) -> Optional[str]`：`SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = 'news_embeddings'::regclass AND attname = 'embedding' AND NOT attisdropped`；fetchone 为 None（表不存在）→ 返回 None；解析 `vector(N)` 的 N，若 N != expected_dim 返回如 `"news_embeddings.embedding 列维度过期：库中 vector(1536)，配置 embedding_dim=768——换 embedding 模型须 DROP 重建三表"`，一致返回 None。
- `get_missing_embedding_articles`：`SELECT a.url, a.title, a.source_name, a.published_at, a.content, d.summary FROM news_articles a JOIN news_distilled d ON d.url=a.url AND d.content_hash=encode(sha256(convert_to(left(a.content,4000),'UTF8')),'hex') WHERE NOT EXISTS (SELECT 1 FROM news_embeddings e WHERE e.url=a.url) ORDER BY d.distilled_at ASC LIMIT %s`。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_distill_claims.py tests/test_news_distill_db.py -v`
Expected: 全 PASS（旧 DB 测试无回退）。

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py tests/test_distill_claims.py
git commit -m "feat: 提炼领取表/租约、since 状态与向量补齐/停摆查询"
```

---

### Task 3: AgentAnalyzer 异常分类（传输上抛 / 语义记失败）

**Files:**
- Modify: `news/analyzer/agent.py`（`_distill_async` `:165-176`、`distill_batch` `:152-163` 附近）
- Test: `tests/test_analyzer_agent.py`（追加测试类）

**Interfaces:**
- Consumes: 现有 `AgentAnalyzer`（`news/analyzer/agent.py:69`）；测试夹具沿用 `tests/test_analyzer_agent.py` 现有名字：`StubClient`（`responses` 列表，元素可为 `Exception` 实例即抛出）、`make_config()`、`make_analyzer(config, responses, db=None)`、`make_item()`（CTO 建议 12）。
- Produces（Task 5 依赖）:
  - `class DistillTransportError(RuntimeError)` —— 定义在 `news/analyzer/agent.py`。
  - `distill_batch` 遇到连接类异常时抛 `DistillTransportError`（不写 failed_tasks）；语义失败仍返回 `None` 位并记 failed_tasks（旧行为）。
  - **顺序中止**（CTO 阻塞 2）：`max_concurrency == 1` 时 `_distill_async` 走**顺序循环**（不用 gather）——遇 `DistillTransportError` 立即上抛、**剩余条目不再调用 LLM**（批量任务并发恒为 1，故生效）；`max_concurrency > 1`（回滚云档）保留 `gather(return_exceptions=True)` 聚合后上抛。
  - **异常分类边界**（CTO 重要 9）：`_is_transport_error` 覆盖 `openai.APIConnectionError`/`APITimeoutError`、`openai.APIStatusError` 且 `status_code in (404, 429) or status_code >= 500`（模型未拉取/限流/服务端故障 = 服务级不可用），以及内置 `ConnectionError`/`TimeoutError`/`OSError`；其余 4xx（如 400 请求非法）按语义失败记 failed。
  - **回滚通道兜底**（CTO 重要项 1）：`analyze_sentiment`（`news/analyzer/agent.py:110-128`，爬取链路 `fetch_all → _analyze_items → analyze_sentiment` 的调用方）捕获 `DistillTransportError` → 打印告警（`[AgentAnalyzer] 提炼连接异常，整批回退 jieba: ...`）+ `self._jieba.analyze_sentiment(rest)` 后 return——**抓取周期不中断、不写 failed_tasks**。批量任务直接调 `_distill_article`/`distill_batch`，不经 `analyze_sentiment`，不受此捕获影响。

- [ ] **Step 1: 写失败测试（追加到 `tests/test_analyzer_agent.py`）**

```python
class TestTransportErrorClassification:
    def test_transport_error_aborts_remaining_batch(self):
        """并发=1 时首条传输异常即中止，后续条目不调 LLM（CTO 阻塞 2）。"""
        from news.analyzer.agent import DistillTransportError
        db = MagicMock()
        cfg = make_config()
        cfg["analyzer"]["distill"]["max_concurrency"] = 1
        analyzer = make_analyzer(cfg, [ConnectionError("refused"), VALID_JSON], db=db)
        with pytest.raises(DistillTransportError):
            analyzer.distill_batch([make_item(), make_item()])
        assert len(analyzer._client.calls) == 1          # 第二条没被调用
        db.record_failure.assert_not_called()

    def test_semantic_failure_still_records_and_returns_none(self):
        db = MagicMock()
        analyzer = make_analyzer(make_config(), ["not json"], db=db)
        assert analyzer.distill_batch([make_item()]) == [None]
        assert db.record_failure.call_count == 1

    def test_classifier(self):
        from news.analyzer.agent import _is_transport_error
        assert _is_transport_error(ConnectionError("x")) is True
        assert _is_transport_error(TimeoutError("x")) is True
        assert _is_transport_error(RuntimeError("distill JSON 无效: ...")) is False

    def test_api_status_error_classification(self):
        import httpx
        import openai
        from news.analyzer.agent import _is_transport_error
        req = httpx.Request("POST", "http://localhost:11434/v1/chat/completions")
        err503 = openai.APIStatusError("busy", response=httpx.Response(503, request=req), body=None)
        err400 = openai.APIStatusError("bad", response=httpx.Response(400, request=req), body=None)
        assert _is_transport_error(err503) is True
        assert _is_transport_error(err400) is False

    def test_transport_error_in_crawl_path_falls_back_to_jieba_without_raising(self):
        """回滚通道：backend=agent 时传输异常不能中断抓取（CTO 重要项 1）。"""
        db = MagicMock()
        analyzer = make_analyzer(make_config(), [ConnectionError("refused")], db=db)
        items = [make_item(), make_item()]
        analyzer.analyze_sentiment(items)          # 不抛异常
        assert all(it.get("sentiment_score") is not None for it in items)  # jieba 兜底
        assert "_distilled" not in items[0]
        db.record_failure.assert_not_called()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_analyzer_agent.py -k TransportError -v`
Expected: FAIL with `ImportError: cannot import name 'DistillTransportError'`

- [ ] **Step 3: 实现**

`news/analyzer/agent.py`：
```python
class DistillTransportError(RuntimeError):
    """连接类异常（Ollama 不可达/超时/服务端 5xx 等）——批量层须整批中止,不计单篇失败。"""


def _is_transport_error(exc: BaseException) -> bool:
    """服务级不可用判定：openai 连接/超时/状态码 + 内置网络异常。"""
    try:
        import openai
        if isinstance(exc, (openai.APIConnectionError, openai.APITimeoutError)):
            return True
        if isinstance(exc, openai.APIStatusError) and (
                exc.status_code in (404, 429) or exc.status_code >= 500):
            return True
    except ImportError:
        pass
    return isinstance(exc, (ConnectionError, TimeoutError, OSError))
```
`_distill_async`（CTO 阻塞 2 + 重要 9）：`if self._max_concurrency == 1:` 走**顺序**循环——逐条 `await self._distill_one(item)`，`except Exception as exc:` 若 `_is_transport_error(exc)` 则 `raise DistillTransportError(str(exc)[:300]) from exc`（立即中止、剩余条目不再调 LLM），否则 `self._record_distill_failure(item, str(exc)[:300])` 并 append `None`；`else`（回滚云档并发>1）保留 `asyncio.gather(*(run_one(it) for it in items), return_exceptions=True)` 原结构——`run_one` 里 `_is_transport_error` 上抛 `DistillTransportError`，迭代结果遇 `DistillTransportError` 即 `raise`。
`analyze_sentiment`（`:110-128`）：把 `results = self.distill_batch(items)` 包 `try/except DistillTransportError as exc:` → `print(f"[AgentAnalyzer] 提炼连接异常，整批回退 jieba: {exc}")` 后 `self._jieba.analyze_sentiment(rest)` 并 `return`——回滚通道兜底：传输异常在爬取链路不中断、不写 failed_tasks（批量任务不经此函数，不受影响）。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_analyzer_agent.py -v`
Expected: 全 PASS。

- [ ] **Step 5: Commit**

```bash
git add news/analyzer/agent.py tests/test_analyzer_agent.py
git commit -m "feat: 提炼异常分类——连接类上抛 DistillTransportError、语义类照旧记失败"
```

---

### Task 4: 单篇事务 `apply_distill_result` + `_distill_article` 拆分与三入口 analyzer 注入

**Files:**
- Modify: `storage/postgres.py`（`upsert_distilled` `:1730` 附近抽公共 helper + 新方法 `apply_distill_result`）
- Modify: `news/crawler.py`（`_distill_article` `:1370`、`_retry_one_distill` `:1394`、`_retry_distill_failures` `:1414`、`backfill_distilled` `:1443`、`retry_failed_tasks` 的 distill 段 `:1587-1599`）
- Modify: `cli/distill.py`（**过渡最小适配**：Task 4 就把 CLI 修成能跑，保持全套件绿——`analyzer = AgentAnalyzer(config, db=db)` 直接构造传给 `backfill_distilled`；Task 8 再换成 `build_batch_analyzer` 带校验报错文案）
- Modify: `tests/test_news_distill_db.py`（追加 `TestApplyDistillResult`）
- Modify: `tests/test_crawler_distill.py`（适配拆分后的契约）
- Modify: `tests/test_news_distill_integration.py`（`:407/:440` 仍按旧签名调 `_distill_article`/`backfill_distilled`——按新契约更新为注入 analyzer，CTO 重要 10）

**Interfaces:**
- Consumes: `PostgreSQL.get_conn`、`_upsert_distilled_rows` helper（本任务新建）、`AgentAnalyzer.distill_batch`（Task 3 后接口不变）。
- Produces（Task 5/8 依赖，签名一字不差）:
  - `PostgreSQL.apply_distill_result(self, url: str, content_hash: str, result: Dict[str, Any]) -> bool` —— 单篇事务：hash 守卫的 COALESCE 主表覆盖（`WHERE url=%s AND encode(sha256(convert_to(left(content,4000),'UTF8')),'hex')=%s RETURNING id`）→ 0 行返回 `False`（不写 distilled）；命中则同一事务 upsert `news_distilled` 并返回 `True`。**入参预处理（CTO 重要 7）**：`summary_val = result.get("summary") or None`；`tags_val = result.get("keywords") or None`（`keywords` 坏值被 `_validate_distill` 归一为 `[]` 而非 None——`[]` 传进 COALESCE 会清空 jieba tags，`or None` 让空列表走 COALESCE 保留原值）；`sentiment_val = result.get("sentiment")`。
  - `Crawler._distill_article(self, pg: Any, row: Dict[str, Any], analyzer: Any) -> Optional[dict]` —— 注入 analyzer；**返回提炼 dict 原样（不裁剪）或 None（语义失败）；不做任何持久化；传输异常透传 DistillTransportError**。
  - `Crawler._retry_one_distill(self, pg: Any, task: Dict[str, Any], analyzer: Any) -> bool`
  - `Crawler._retry_distill_failures(self, analyzer: Any) -> Dict[str, int]`
  - `Crawler.backfill_distilled(self, pg: Any, analyzer: Any, *, days=None, date_from=None, date_to=None, limit=None, dry_run=False) -> Dict[str, int]`

- [ ] **Step 1: 写失败测试**

`tests/test_news_distill_db.py` 追加（`execute_values` 必须显式 patch——`tests/test_news_distill_db.py:56-75` 同款，CTO 阻塞 4）：
```python
from unittest.mock import patch


class TestApplyDistillResult:
    def test_hash_guard_zero_rows_skips_both_writes(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = None   # UPDATE ... RETURNING 0 行
        ok = db.apply_distill_result("https://a/1", "h1", {
            "summary": "摘要", "keywords": ["k"], "sentiment": 60,
            "event_type": "market", "entities": [], "key_facts": [],
            "significance": 50, "model": "qwen3:8b"})
        assert ok is False
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert len(sqls) == 1 and "UPDATE news_articles" in sqls[0]
        assert "COALESCE" in sqls[0] and "RETURNING id" in sqls[0]
        assert not any("news_distilled" in s for s in sqls)

    def test_guard_ok_writes_distilled_in_same_tx(self, db, mock_cursor):
        mock_cursor.fetchone.return_value = (1,)
        with patch("psycopg2.extras.execute_values") as mock_ev:
            ok = db.apply_distill_result("https://a/1", "h1", {
                "summary": "摘要", "keywords": ["k"], "sentiment": 60,
                "event_type": "market", "entities": [], "key_facts": [],
                "significance": 50, "model": "qwen3:8b"})
        assert ok is True
        sqls = [c[0][0] for c in mock_cursor.execute.call_args_list]
        assert "UPDATE news_articles" in sqls[0] and "RETURNING id" in sqls[0]
        assert "INSERT INTO news_distilled" in mock_ev.call_args[0][1]

    def test_none_and_empty_keywords_preserve_main_table(self, db, mock_cursor):
        """LLM 坏值 None 与 keywords=[] 都不覆盖主表已有值（CTO 重要 7）。"""
        mock_cursor.fetchone.return_value = (1,)
        with patch("psycopg2.extras.execute_values"):
            db.apply_distill_result("https://a/1", "h1", {
                "summary": None, "keywords": [], "sentiment": None,
                "event_type": None, "entities": [], "key_facts": [],
                "significance": None, "model": "m"})
        first_params = mock_cursor.execute.call_args_list[0][0][1]
        assert first_params[:3] == (None, None, None)   # COALESCE 三参全 None（[] 已转 None）
```
`tests/test_crawler_distill.py` 改/加：
```python
def test_distill_article_returns_dict_without_persisting(crawler, mock_pg):
    analyzer = MagicMock(); analyzer.distill_batch.return_value = [VALID_DISTILLED]
    out = crawler._distill_article(mock_pg, {"url": "u1", "title": "t", "source_name": "s",
                                              "published_at": "2026-12-16", "content": "正文" * 10}, analyzer)
    assert out == VALID_DISTILLED
    mock_pg.upsert_distilled.assert_not_called()
    mock_pg.apply_distill_result.assert_not_called()

def test_backfill_uses_injected_analyzer_even_when_backend_jieba(crawler, mock_pg):
    # crawler 的 config 无 analyzer 段 → _get_analyzer() 是 JiebaAnalyzer；注入 analyzer 仍必须执行
    mock_pg.get_missing_distilled_articles.return_value = []   # 或按新领取接口设定
    analyzer = MagicMock(); analyzer.distill_batch.return_value = [VALID_DISTILLED]
    result = crawler.backfill_distilled(mock_pg, analyzer, days=7)
    assert result["total"] == 0

def test_retry_distill_failures_propagates_transport_error(crawler, mock_pg):
    from news.analyzer.agent import DistillTransportError
    analyzer = MagicMock()
    analyzer.distill_batch.side_effect = DistillTransportError("down")
    mock_pg.get_pending_failures.return_value = [
        {"id": 1, "context": {"url": "u1"}},
        {"id": 2, "context": {"url": "u2"}},
    ]
    mock_pg.get_news_content.return_value = {"url": "u1", "title": "t",
        "source_name": "s", "published_at": "2026-12-16", "content": "正文" * 10}
    with pytest.raises(DistillTransportError):
        crawler._retry_distill_failures(analyzer)
    assert len(analyzer.distill_batch.call_args_list) == 1   # 第一条即中止

def test_backfill_propagates_transport_error_and_releases_claims(crawler, mock_pg):
    from news.analyzer.agent import DistillTransportError
    analyzer = MagicMock()
    analyzer.distill_batch.side_effect = DistillTransportError("down")
    mock_pg.claim_missing_distilled_articles.return_value = [
        {"url": "u1", "title": "t", "source_name": "s", "published_at": "p", "content": "正文" * 10},
        {"url": "u2", "title": "t", "source_name": "s", "published_at": "p", "content": "正文" * 10},
    ]
    with pytest.raises(DistillTransportError):
        crawler.backfill_distilled(mock_pg, analyzer, days=7)
    mock_pg.release_distill_claims.assert_called()
```
（`_retry_one_distill` 成功路径测试：`mock_pg.get_news_content` 返回 row、analyzer 返回 dict → 断言 `mock_pg.apply_distill_result` 被调 且 `mark_failure_completed` 被调。）

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_crawler_distill.py tests/test_news_distill_db.py -k "ApplyDistill or distill_article_returns or backfill_uses_injected" -v`
Expected: FAIL（缺方法/签名仍是旧参数）。

- [ ] **Step 3: 实现**

`storage/postgres.py`：
- 把 `upsert_distilled` 的 SQL 执行部分抽成 `_upsert_distilled_rows(self, cur, rows)`，`upsert_distilled` 调它。
- 新增 `apply_distill_result(self, url, content_hash, result)`：**入参预处理**（CTO 重要 7）`summary_val = result.get("summary") or None`、`tags_val = result.get("keywords") or None`（`keywords` 坏值归一为 `[]` 见 `agent.py:236-241`，`[]` 会清空 jieba tags，`or None` 让它走 COALESCE 保留原值）、`sentiment_val = result.get("sentiment")`；在单个 `with self.get_conn() as conn:` 内先执行守卫 UPDATE（参数顺序：summary_val、tags_val、sentiment_val、url、content_hash；`RETURNING id`）；`cur.fetchone()` 为 None → return False；否则组装 rows（content_hash 参数用传入值）调 `_upsert_distilled_rows` 并 return True。

`news/crawler.py`：
- `_distill_article(self, pg, row, analyzer)`：去掉 `self._get_analyzer()` 与 `_persist_*`；`item` 组装不变；`result = analyzer.distill_batch([item])[0]`；`return result`（dict 或 None）。DistillTransportError 不 catch。
- `_retry_one_distill(self, pg, task, analyzer)`：`row = pg.get_news_content(url)`；`result = self._distill_article(pg, row, analyzer)`；`None` → `mark_failure_retried` 返回 False（旧语义）；dict → `ok = pg.apply_distill_result(row["url"], self._content_hash(row["content"]), result)`；若 ok → 调 `self._persist_embeddings([item_with_distilled])`（item 需带 url/title/source_name/published_at + `_distilled=result`），`mark_failure_completed`，返回 True；否则 `mark_failure_retried` 返回 False。
- `_retry_distill_failures(self, analyzer)`：删掉 `self._get_analyzer()`/`hasattr` 门控，直接用注入 analyzer；循环里在通用 `except Exception: continue` **之前**加 `except DistillTransportError: raise`（中止本轮，CTO 重要 6）。
- `backfill_distilled(self, pg, analyzer, *, days=None, date_from=None, date_to=None, limit=None, dry_run=False)`：去掉 `_get_analyzer()` 门控；非 dry_run 走 Task 2 的 claim 接口（`claim_missing_distilled_articles(limit=..., date_from=date_from, date_to=date_to, ...)`，`date_from/date_to` 已在 Task 2 签名中）→ 逐条 `result = self._distill_article(pg, row, analyzer)`：`None`（语义失败，analyzer 已记 failed_tasks）continue；dict → `pg.apply_distill_result(row["url"], self._content_hash(row["content"]), result)` 成功计数 + `_persist_embeddings`；`except DistillTransportError:` → `pg.release_distill_claims(剩余未处理 urls)` 后 `raise`；全部处理完 `release_distill_claims`。**不再在提炼前 `record_failure`**（否则停摆时每轮给每条候选写 pending failed_tasks——CTO 重要 6）。`dry_run` 仅走反连接计数（不 claim、不调 LLM）。
- **CLI 过渡适配**（CTO 重要 11c）：`cli/distill.py` 在 Task 4 即改为 `from news.analyzer.agent import AgentAnalyzer; analyzer = AgentAnalyzer(config, db=db)` 并传 `crawler.backfill_distilled(db, analyzer, ...)`——避免 Task 4 到 Task 8 之间 CLI 是坏的；Task 8 再换成 `build_batch_analyzer`（带校验报错文案）。
- `retry_failed_tasks`（`:1587-1599`）：**保留 distill 重试段，改为 backend 门控**（CTO 重要项 2）——`analyzer = self._get_analyzer(); if hasattr(analyzer, "distill_batch"): self._retry_distill_failures(analyzer); backfill = self.backfill_distilled(pg, analyzer, days=self.failure_retention_days)`。语义：批量态（backend=jieba）`_get_analyzer()` 返回 JiebaAnalyzer 无 `distill_batch` → 自动跳过（由 Task 5 批量任务驱动）；回滚态（恢复 `.env` `ANALYZER_BACKEND=agent`）保留旧行为——distill 失败继续在爬取周期内重试 + backfill 补齐。result 的 `distill_retried/distill_success/distill_backfilled` 键保留不变。
- 补两条测试（`tests/test_crawler_distill.py` 或 `tests/test_failure_retry.py`，其余 retry 段按该文件现有 stub 模式隔离）：
```python
def test_retry_failed_tasks_runs_distill_when_backend_agent_rollback(crawler, mock_pg, monkeypatch):
    analyzer = MagicMock()
    monkeypatch.setattr(crawler, "_get_analyzer", lambda: analyzer)
    crawler._retry_distill_failures = MagicMock(return_value={"total": 0, "success": 0})
    crawler.backfill_distilled = MagicMock(return_value={"total": 0, "success": 0})
    crawler.retry_failed_tasks()
    crawler._retry_distill_failures.assert_called_once_with(analyzer)
    crawler.backfill_distilled.assert_called_once()

def test_retry_failed_tasks_skips_distill_when_backend_jieba(crawler, mock_pg):
    # 真实 config 无 agent 档 → _get_analyzer() 返回 JiebaAnalyzer
    crawler._retry_distill_failures = MagicMock()
    crawler.backfill_distilled = MagicMock()
    crawler.retry_failed_tasks()
    crawler._retry_distill_failures.assert_not_called()
    crawler.backfill_distilled.assert_not_called()
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_crawler_distill.py tests/test_news_distill_db.py tests/test_failure_retry.py -v`
Expected: 全 PASS。若 PG 集成环境可用，再跑 `uv run pytest -m integration tests/test_news_distill_integration.py -v` 确认新签名下集成测试通过（环境不允许则记录并报告，不静默）。

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py news/crawler.py cli/distill.py tests/test_crawler_distill.py tests/test_news_distill_db.py tests/test_failure_retry.py tests/test_news_distill_integration.py
git commit -m "refactor: 提炼契约拆分——apply_distill_result 事务入口 + 三入口注入 analyzer"
```

---

### Task 5: 批量任务模块 `news/distill_batch.py`

**Files:**
- Create: `news/distill_batch.py`
- Create: `tests/test_distill_batch.py`

**Interfaces:**
- Consumes: Task 2 的五个 `PostgreSQL` 方法；Task 3 `DistillTransportError`；Task 4 `Crawler._distill_article/_retry_distill_failures/backfill_distilled/_persist_embeddings/_content_hash` 与 `PostgreSQL.apply_distill_result`；`AgentAnalyzer`（`news/analyzer/agent.py:69`）。
- Produces（Task 6/8 依赖，签名一字不差）:
  - `DEFAULT_BATCH_CONFIG: dict` = `{"enabled": False, "interval_min": 120, "since": "", "claim_limit": 20, "lease_seconds": 7200, "stall_threshold_hours": 3.0}`
  - `load_batch_config(config: dict) -> dict` —— `config.get("batch_distill", {})` 与默认值合并（缺键取默认）。
  - `validate_batch_config(config: dict) -> List[str]` —— 返回告警/错误字符串列表：`MODELS_DISTILL` 缺 model/api_key（含 `"MODELS_DISTILL"`）；base_url 非 localhost/127.0.0.1（含 `"base_url"`）；`enabled` 且 `config["analyzer"]["backend"] == "agent"`（含 `"ANALYZER_BACKEND"`）。
  - `is_local_base_url(base_url: str) -> bool` —— 解析 host 为 `localhost`/`127.0.0.1`/`::1` 为 True。
  - `build_batch_analyzer(config: dict, db=None) -> AgentAnalyzer` —— 缺配置或非本地 base_url 抛 `ValueError`（信息里带 `MODELS_DISTILL` 或 `base_url`）。**并发覆盖为 1**：构造时用 `config` 深拷贝把 `analyzer.distill.max_concurrency` 设 1 后再传（不改调用方原 dict）。
  - `class DistillBatchJob:` `__init__(self, config: dict, db: Any, crawler: Any, analyzer: Any, *, lock=None, stop_event=None) -> None`；`run(self) -> Dict[str, Any]`（键：`claimed/success/failed/embeddings/aborted/stopped/skipped`）。**停机信号用显式 `stop_event` 参数**（`threading.Event`，`_stopped()` = `bool(self._stop_event and self._stop_event.is_set())`），**不用 `crawler._stopping()`**——否则测试 MagicMock 的 truthy 属性会把 job 当停机（CTO 阻塞 5）。
  - `run_embedding_backfill(pg: Any, crawler: Any, *, limit: int = 50) -> int`

- [ ] **Step 1: 写失败测试 `tests/test_distill_batch.py`**

```python
# coding=utf-8
from unittest.mock import MagicMock
import pytest
from news import distill_batch as dbatch

LOCAL_CFG = {
    "analyzer": {"backend": "jieba",
                 "distill": {"truncate_chars": 3000, "retries": 1, "skip_sources": []}},
    "agent": {"models": {"distill": {"model": "qwen3:8b",
                                     "base_url": "http://localhost:11434/v1",
                                     "api_key": "ollama"}}},
    "crawler": {"failure_retention_days": 7},
    "batch_distill": {"enabled": True, "interval_min": 120, "claim_limit": 2},
}

class TestConfig:
    def test_load_defaults(self):
        cfg = dbatch.load_batch_config({})
        assert cfg["interval_min"] == 120 and cfg["enabled"] is False
        assert cfg["claim_limit"] == 20 and cfg["lease_seconds"] == 7200

    def test_validate_missing_models(self):
        cfg = {"batch_distill": {"enabled": True}, "analyzer": {"backend": "jieba"}}
        warns = dbatch.validate_batch_config(cfg)
        assert any("MODELS_DISTILL" in w for w in warns)

    def test_validate_cloud_base_url(self):
        cfg = {"analyzer": {"backend": "jieba"},
               "agent": {"models": {"distill": {"model": "x",
                         "base_url": "https://api.deepseek.com", "api_key": "k"}}}}
        assert any("base_url" in w for w in dbatch.validate_batch_config(cfg))

    def test_validate_backend_agent_warning(self):
        cfg = dict(LOCAL_CFG); cfg["analyzer"] = {"backend": "agent"}
        assert any("ANALYZER_BACKEND" in w for w in dbatch.validate_batch_config(cfg))

    def test_build_rejects_cloud_base_url(self):
        cfg = {"analyzer": {"distill": {}},
               "agent": {"models": {"distill": {"model": "x",
                         "base_url": "https://api.deepseek.com", "api_key": "k"}}}}
        with pytest.raises(ValueError):
            dbatch.build_batch_analyzer(cfg)


class TestJobRun:
    def _job(self, claim_rows, distill_result=None, raise_transport=False, stop_event=None):
        pg = MagicMock()
        pg.claim_missing_distilled_articles.return_value = claim_rows
        pg.get_or_init_distill_since.return_value = "2026-12-16 00:00"
        pg.apply_distill_result.return_value = True
        crawler = MagicMock()
        crawler._content_hash.return_value = "h1"
        if raise_transport:
            from news.analyzer.agent import DistillTransportError
            crawler._distill_article.side_effect = DistillTransportError("down")
        else:
            crawler._distill_article.return_value = distill_result or {"summary": "摘要"}
        analyzer = MagicMock()
        job = dbatch.DistillBatchJob(LOCAL_CFG, pg, crawler, analyzer, stop_event=stop_event)
        return job, pg, crawler

    def test_run_claims_applies_embeds_and_runs_retry_backfill(self):
        row = {"url": "u1", "title": "t", "source_name": "s",
               "published_at": "2026-12-16", "content": "正文" * 10}
        job, pg, crawler = self._job([row])
        out = job.run()
        assert out["claimed"] == 1 and out["success"] == 1
        pg.get_or_init_distill_since.assert_called_once()
        pg.apply_distill_result.assert_called_once_with("u1", "h1", {"summary": "摘要"})
        crawler._persist_embeddings.assert_called()
        crawler._retry_distill_failures.assert_called_once()
        crawler.backfill_distilled.assert_called_once()
        assert crawler.method_calls[-2:] == [m for m in crawler.method_calls if m[0] in ("_retry_distill_failures", "backfill_distilled")]

    def test_transport_error_aborts_batch_and_releases_claims(self):
        rows = [{"url": "u1", "content": "x", "title": "t", "source_name": "s", "published_at": "p"},
                {"url": "u2", "content": "y", "title": "t", "source_name": "s", "published_at": "p"}]
        job, pg, crawler = self._job(rows, raise_transport=True)
        out = job.run()
        assert out["aborted"] == "transport"
        pg.release_distill_claims.assert_called_once_with(["u1", "u2"])
        crawler._retry_distill_failures.assert_not_called()   # 熔断后不跑 retry/backfill

    def test_empty_claim_returns_early(self):
        job, pg, crawler = self._job([])
        out = job.run()
        assert out["claimed"] == 0
        crawler._distill_article.assert_not_called()

    def test_stop_event_releases_remaining_claims_and_skips_retry(self):
        import threading
        stop = threading.Event()
        rows = [{"url": "u1", "title": "t", "source_name": "s",
                 "published_at": "p", "content": "正文" * 10},
                {"url": "u2", "title": "t", "source_name": "s",
                 "published_at": "p", "content": "正文" * 10}]
        job, pg, crawler = self._job(rows, stop_event=stop)

        def _distill(pg_, row_, analyzer_):
            stop.set()                      # 第一篇处理完即停机
            return {"summary": "摘要"}

        crawler._distill_article.side_effect = _distill
        out = job.run()
        assert out.get("stopped") is True
        pg.release_distill_claims.assert_called_with(["u2"])
        crawler._retry_distill_failures.assert_not_called()


class TestEmbeddingBackfill:
    def test_writes_missing_embeddings(self):
        pg = MagicMock()
        pg.get_missing_embedding_articles.return_value = [
            {"url": "u1", "title": "标题", "source_name": "来源",
             "published_at": "2026-12-16", "content": "正文", "summary": "摘要"}]
        crawler = MagicMock()
        n = dbatch.run_embedding_backfill(pg, crawler, limit=10)
        assert n == 1
        item = crawler._persist_embeddings.call_args[0][0][0]
        assert item["url"] == "u1" and item["_distilled"]["summary"] == "摘要"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_distill_batch.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'news.distill_batch'`

- [ ] **Step 3: 实现 `news/distill_batch.py`**

`DistillBatchJob.run` 流程（精确顺序）：
1. `since = load_cfg["since"] or pg.get_or_init_distill_since(datetime.now().isoformat(timespec="seconds"))`；`skip_sources` 取 `config["analyzer"]["distill"]["skip_sources"]`。
2. `while not stop_event_set:` 调 `pg.claim_missing_distilled_articles(limit=claim_limit, since=since, skip_sources=skip_sources, lease_seconds=lease_seconds, claimed_by=f"daemon:{pid}")`；空 → break。
3. 逐条：处理前检查 `self._stopped()`——停机则 `pg.release_distill_claims(未处理 urls 含当前)` 并 `return {..., "stopped": True}`（不跑 retry/backfill）；`result = crawler._distill_article(pg, row, analyzer)`；传 `DistillTransportError` → `pg.release_distill_claims([剩余未处理 urls（含当前）])`，`return {..., "aborted": "transport"}`；`None` → `failed += 1`（failed_tasks 已由 analyzer 记录）；dict → `pg.apply_distill_result(row["url"], crawler._content_hash(row["content"]), result)` 为 True 则 `success += 1` 并构造 item 调 `crawler._persist_embeddings([item])`，False（守卫 0 行）则 `skipped += 1`。全部处理完 → `pg.release_distill_claims(已处理 urls)`（清理成功/失败 claim 行；failed 的由 failed_tasks 排除）。
4. 本轮 claim 空后：`try:` `run_embedding_backfill(pg, crawler, limit=claim_limit)`（总数入 `embeddings`）；`crawler._retry_distill_failures(analyzer)`、`crawler.backfill_distilled(pg, analyzer, days=config["crawler"]["failure_retention_days"])`——其它异常 non-fatal catch 打印后继续；**`except DistillTransportError:` 直接 `return {..., "aborted": "transport"}`**（retry/backfill 内的熔断透传，CTO 重要 6）。
5. `run(self)` 开头若 `self._lock` 非空：**阻塞 `lock.acquire()`，跑完 `finally: lock.release()`**（本功能单任务无竞争；为功能二单飞预留）。
6. `_stopped()` 读 `self._stop_event`（构造参数，见 Interfaces）——**不读 `crawler._stopping()`**。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_distill_batch.py -v`
Expected: 全 PASS。

- [ ] **Step 5: Commit**

```bash
git add news/distill_batch.py tests/test_distill_batch.py
git commit -m "feat: 本地批量提炼任务模块（领取→提炼→事务→向量→retry/backfill）"
```

---

### Task 6: daemon 装配 + config.yaml 的 `batch_distill` 段

**Files:**
- Modify: `config/config.yaml`（在 `analyzer:` 段之后新增 `batch_distill:` 段）
- **Modify: `config.py`**（CTO 阻塞 1：`load_config` 返回固定键集合 `config.py:389-404` 没有 `batch_distill`——不补的话 `config.get("batch_distill", {})` 恒为空、enabled 恒 False、整个批量任务永远不注册，属「照计划做完功能不存在」级）
- Modify: `main.py`（`NewsRadarDaemon.run` 第 5 步注册区 `main.py:174-179`）
- Modify: `tests/test_config.py`（追加 `batch_distill` 段加载用例）
- Create: `tests/test_distill_batch_registration.py`

**Interfaces:**
- Consumes: Task 5 `load_batch_config / validate_batch_config / build_batch_analyzer / DistillBatchJob`；`TaskScheduler.register(name, job, interval_min=...)`（`daemon.py:68`）；`run_blocking(crawler, work)`（`daemon.py:177`）；`Crawler(config, pg_db=db, stop_event=...)`。
- Produces: `news/distill_batch.py` 新增可测装配函数：
  - `register_batch_job(scheduler, config: dict, db: Any, crawler, *, lock=None, stop_event=None, out=print) -> bool` —— enabled=false 返回 False；validate 有 `MODELS_DISTILL`/`base_url` 级错误时打印告警并返回 False（不注册）；`ANALYZER_BACKEND` 告警只打印不影响注册；config 有 `knowledge.embedding_dim` 时调 `db.check_embedding_dim(dim)`，返回错误串则打印告警并返回 False（CTO 重要 11，维度一致性校验）；**注册时构造一次 `analyzer = build_batch_analyzer(config, db)`**（`ValueError` → 告警+返回 False），闭包复用该对象——**配置热改需重启 daemon**（写明，CTO 建议 14）；成功则 `scheduler.register("DistillBatch", job, interval_min=cfg["interval_min"])` 返回 True；job 闭包：`async def job(): runner = DistillBatchJob(config, db, crawler, analyzer, lock=lock, stop_event=stop_event); return await scheduler.run_blocking(crawler, runner.run)`。

- [ ] **Step 1: 写失败测试 `tests/test_distill_batch_registration.py`**

```python
# coding=utf-8
from unittest.mock import MagicMock
from news import distill_batch as dbatch

class FakeScheduler:
    def __init__(self): self.registered = {}
    def register(self, name, job, interval_min=None, times=None):
        self.registered[name] = {"job": job, "interval_min": interval_min, "times": times}
    def has(self, name): return name in self.registered

def _cfg(**over):
    cfg = {
        "analyzer": {"backend": "jieba", "distill": {"skip_sources": []}},
        "agent": {"models": {"distill": {"model": "qwen3:8b",
                  "base_url": "http://localhost:11434/v1", "api_key": "ollama"}}},
        "batch_distill": {"enabled": True, "interval_min": 120},
    }
    return {**cfg, **over}

def test_disabled_does_not_register(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["batch_distill"] = {"enabled": False}
    assert dbatch.register_batch_job(s, cfg, MagicMock(), MagicMock()) is False
    assert not s.has("DistillBatch")

def test_missing_models_not_registered_with_warning(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["agent"] = {"models": {}}
    assert dbatch.register_batch_job(s, cfg, MagicMock(), MagicMock()) is False
    assert not s.has("DistillBatch") and "MODELS_DISTILL" in capsys.readouterr().out

def test_cloud_base_url_refused(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["agent"]["models"]["distill"]["base_url"] = "https://api.deepseek.com"
    assert dbatch.register_batch_job(s, cfg, MagicMock(), MagicMock()) is False
    assert "base_url" in capsys.readouterr().out

def test_enabled_valid_registers_with_interval(capsys):
    s = FakeScheduler()
    assert dbatch.register_batch_job(s, _cfg(), MagicMock(), MagicMock()) is True
    assert s.registered["DistillBatch"]["interval_min"] == 120

def test_backend_agent_still_registers_but_warns(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["analyzer"] = {"backend": "agent", "distill": {"skip_sources": []}}
    assert dbatch.register_batch_job(s, cfg, MagicMock(), MagicMock()) is True
    assert "ANALYZER_BACKEND" in capsys.readouterr().out

def test_register_call_exists_in_daemon_run():
    import inspect
    from main import NewsRadarDaemon
    src = inspect.getsource(NewsRadarDaemon.run)
    assert "register_batch_job" in src and "DistillBatch" not in src  # 名字在 register_batch_job 里

def test_dim_mismatch_blocks_registration(capsys):
    s = FakeScheduler()
    cfg = _cfg(); cfg["knowledge"] = {"embedding_dim": 768}
    db = MagicMock(); db.check_embedding_dim.return_value = "news_embeddings.embedding 列维度过期：vector(1536) vs 配置 768"
    assert dbatch.register_batch_job(s, cfg, db, MagicMock()) is False
    assert not s.has("DistillBatch")
    assert "embedding" in capsys.readouterr().out

def test_load_batch_distill_config_normalizes():
    from config import _load_batch_distill_config
    assert _load_batch_distill_config({}) == {"enabled": False, "interval_min": 120,
        "since": "", "claim_limit": 20, "lease_seconds": 7200, "stall_threshold_hours": 3.0}
    d = _load_batch_distill_config({"batch_distill": {"enabled": True, "interval_min": "60"}})
    assert d["enabled"] is True and d["interval_min"] == 60
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_distill_batch_registration.py -v`
Expected: FAIL with `AttributeError: module 'news.distill_batch' has no attribute 'register_batch_job'`

- [ ] **Step 3: 实现**

`config/config.yaml` 在 `analyzer:` 段之后新增：
```yaml
batch_distill:
  enabled: false          # 本地批量提炼开关（部署时设 true；回滚即设回 false）
  interval_min: 120       # 批量间隔（分钟；spike 可定稿调整，如 60）
  since: ""               # 空=首次启用时刻（自动写入 distill_state）；也可显式 "YYYY-MM-DD HH:MM"
  claim_limit: 20         # 每次领取篇数
  lease_seconds: 7200     # 领取租约（崩溃后过期回收）
  stall_threshold_hours: 3.0  # 推送停摆回退阈值（小时）
```
`config.py`（CTO 阻塞 1）：新增 `_load_batch_distill_config(raw: dict) -> dict` 归一化（enabled bool / interval_min int / since str / claim_limit int / lease_seconds int / stall_threshold_hours float，缺省同上表默认），并在 `load_config` 返回 dict（`config.py:394-404`）加一项 `"batch_distill": _load_batch_distill_config(raw),`。验证：`uv run python -c "from config import load_config; print(load_config('config/config.yaml')['batch_distill'])"` 打印出该 dict。
`news/distill_batch.py` 加 `register_batch_job`（按 Interfaces 描述，含 `print` 告警文案句号说明）。
`main.py`：`run()` 第 5 步注册 `Crawl`/`Sync` 之后加：
```python
batch_cfg = load_batch_config(self.config)
if batch_cfg["enabled"]:
    batch_crawler = Crawler(self.config, pg_db=self.db,
                            stop_event=self._scheduler.stop_event)
    self._distill_lock = threading.Lock()
    register_batch_job(self._scheduler, self.config, self.db,
                       batch_crawler, lock=self._distill_lock,
                       stop_event=self._scheduler.stop_event)
```
（`import threading` 补齐；`from news.distill_batch import load_batch_config, register_batch_job`。）

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_distill_batch_registration.py tests/test_main_daemon.py tests/test_daemon_scheduler.py -v`
Expected: 全 PASS。

- [ ] **Step 5: Commit**

```bash
git add config/config.yaml main.py news/distill_batch.py tests/test_distill_batch_registration.py
git commit -m "feat: daemon 装配 DistillBatch 定时任务与 batch_distill 配置段"
```

---

### Task 7: 推送 `distilled_only` 参数 + 停摆自动回退 title-only

**Files:**
- Modify: `storage/postgres.py`（`get_news_in_window` `:1679-1722`）
- Modify: `agent/mcp/news_server.py`（`get_incremental_news` `:310-350`）
- Modify: `agent/weixin_report.md`（第 12 行）
- Create: `tests/test_news_window_distilled.py`

**Interfaces:**
- Consumes: Task 2 `PostgreSQL.distill_stalled(threshold_hours) -> bool`；现有 `_DISTILLED_FRESH_LEFT`。
- Produces:
  - `PostgreSQL.get_news_in_window(self, start, end, limit=30, *, source_id_blacklist=None, include_distilled=True, distilled_only: bool = False, stall_threshold_hours: float = 3.0, stall_skip_sources: Optional[List[str]] = None) -> List[Dict]`
  - MCP `get_incremental_news(start: str, end: str, max_items: int = 500, distilled_only: bool = False) -> str`
  - `news_server` 模块级 `_stall_threshold_hours: float`（`init_db` 从 `batch_distill.stall_threshold_hours` 读取，默认 3.0）——**阈值可配由这条兑现**（CTO 重要项 3，config 键不再是孤儿）；模块级 `_stall_skip_sources: List[str]`（`init_db` 从 `analyzer.distill.skip_sources` 读取）——**停摆判定必须排除黑名单源**（CTO 阻塞 3，否则黑名单文章永久触发停摆、主人 12-12 规则无声失效）。

- [ ] **Step 1: 写失败测试 `tests/test_news_window_distilled.py`**

```python
# coding=utf-8
import pytest
from unittest.mock import patch
from tests.conftest_db import capture_sql

class TestGetNewsInWindowDistilledOnly:
    def test_distilled_only_filters_out_undistilled_when_running(self, db, mock_cursor):
        with patch.object(type(db), "distill_stalled", return_value=False):
            db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00",
                                  distilled_only=True)
        sql, _ = capture_sql(mock_cursor)
        assert "d.url IS NOT NULL" in sql
        assert "_DISTILLED_FRESH_LEFT" not in sql  # SQL 里是展开后的 JOIN 文本
        assert "LEFT JOIN news_distilled" in sql

    def test_distilled_only_falls_back_to_title_only_when_stalled(self, db, mock_cursor):
        with patch.object(type(db), "distill_stalled", return_value=True):
            db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00",
                                  distilled_only=True, stall_threshold_hours=3.0)
        sql, _ = capture_sql(mock_cursor)
        assert "d.url IS NOT NULL" not in sql
        assert "LEFT JOIN news_distilled" in sql

    def test_default_behavior_unchanged(self, db, mock_cursor):
        db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00")
        sql, _ = capture_sql(mock_cursor)
        assert "d.url IS NOT NULL" not in sql and "LEFT JOIN news_distilled" in sql

    def test_distilled_only_passes_skip_sources_to_stall_check(self, db, mock_cursor):
        with patch.object(type(db), "distill_stalled", return_value=False) as m:
            db.get_news_in_window("2026-12-16 09:00", "2026-12-16 12:00",
                                  distilled_only=True, stall_skip_sources=["观察者网"])
        m.assert_called_once_with(3.0, skip_sources=["观察者网"])


class TestMcpIncrementalNewsDistilledOnly:
    def test_tool_passes_distilled_only_and_threshold_to_db(self, monkeypatch):
        from agent.mcp import news_server as ns
        captured = {}
        class FakeDB:
            is_connected = True
            def get_news_in_window(self, *a, **kw):
                captured.update(kw); return []
        monkeypatch.setattr(ns, "_db", FakeDB())
        monkeypatch.setattr(ns, "_stall_threshold_hours", 5.0, raising=False)
        monkeypatch.setattr(ns, "_stall_skip_sources", ["观察者网"], raising=False)
        ns.get_incremental_news("2026-12-16 09:00", "2026-12-16 12:00", distilled_only=True)
        assert captured["distilled_only"] is True
        assert captured["stall_threshold_hours"] == 5.0
        assert captured["stall_skip_sources"] == ["观察者网"]
```
> 注：现有 `tests/test_mcp_news_server.py` 若对 `_db.get_news_in_window` 调用 kwarg 有严格断言，同步补 `distilled_only=False`。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_news_window_distilled.py -v`
Expected: FAIL（`TypeError: get_news_in_window() got an unexpected keyword argument 'distilled_only'`）。

- [ ] **Step 3: 实现**

- `get_news_in_window`：签名加 `distilled_only: bool = False, stall_threshold_hours: float = 3.0, stall_skip_sources: Optional[List[str]] = None`；join 条件改为 `join = _DISTILLED_FRESH_LEFT if (include_distilled or distilled_only) else ""`；在拼 conditions 前：`if distilled_only and not self.distill_stalled(stall_threshold_hours, skip_sources=stall_skip_sources): conditions.append("d.url IS NOT NULL")`。`distilled_cols` 仍按 `include_distilled` 控制。
- `news_server`：模块顶部 `_stall_threshold_hours = 3.0`、`_stall_skip_sources: List[str] = []`；`init_db`（`:49`）`global` 加两者并赋 `float((cfg.get("batch_distill") or {}).get("stall_threshold_hours", 3.0))` 与 `list((cfg.get("analyzer", {}).get("distill", {}) or {}).get("skip_sources") or [])`；`get_incremental_news` 加参数 `distilled_only: bool = False`（docstring 补一句「True 时只拉已提炼条目（未提炼的不进报告）；批量停摆时服务端自动回退全量（title-only）」），调用改为 `_db.get_news_in_window(start, end, max_items, source_id_blacklist=_blacklist, include_distilled=True, distilled_only=distilled_only, stall_threshold_hours=_stall_threshold_hours, stall_skip_sources=_stall_skip_sources)`。
- `agent/weixin_report.md` 第 12 行整行替换为：
  `1. 调用 get_incremental_news(start, end, distilled_only=true) 拉取窗口增量原料（只拉一次，不要重复拉取）。`

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_news_window_distilled.py tests/test_mcp_news_server.py -v`
Expected: 全 PASS。

- [ ] **Step 5: Commit**

```bash
git add storage/postgres.py agent/mcp/news_server.py agent/weixin_report.md tests/test_news_window_distilled.py
git commit -m "feat: 推送原料 distilled_only 过滤与停摆回退 title-only"
```

---

### Task 8: CLI 注入 analyzer + 文档同步（旧稿/CLAUDE.md）

**Files:**
- Modify: `cli/distill.py`
- Modify: `docs/agent/news-distillation.md`（状态行 + 变更标注）
- Modify: `CLAUDE.md`（§180/§191/§203/§529 相关行）

**Interfaces:**
- Consumes: Task 5 `build_batch_analyzer(config, db)`；Task 4 `Crawler.backfill_distilled(pg, analyzer, ...)`。
- Produces: —

- [ ] **Step 1: 写/跑 CLI 测试**

若已有 CLI 测试文件则补用例、无则新建 `tests/test_cli_distill.py` 最小用例：monkeypatch `build_batch_analyzer` 返回 mock analyzer、mock `Crawler.backfill_distilled` 断言 `analyzer` 被传入；
Run: `uv run pytest tests/test_cli_distill.py -v`
Expected: 先 FAIL（cli/distill.py 当前不传 analyzer，`backfill_distilled` 新签名会报 TypeError）。

- [ ] **Step 2: 改 `cli/distill.py`**

在 `crawler = Crawler(config, pg_db=db)` 之后构建并传入（回滚态/云配置下给明确报错，不静默）：
```python
from news.distill_batch import build_batch_analyzer
try:
    analyzer = build_batch_analyzer(config, db)
except ValueError as e:
    raise ValueError(
        f"cli distill 需要本地 Ollama 提炼配置（MODELS_DISTILL_* 指向 "
        f"localhost 且 batch_distill 段存在）；当前配置不可用：{e}")
result = crawler.backfill_distilled(
    db, analyzer, date_from=start or None, date_to=end or None,
    limit=limit, dry_run=dry_run)
```
> 说明：回滚态（MODELS_DISTILL 指云）下 CLI 回填不可用是设计内的（该态走爬取周期内 retry/backfill，见 Task 4 门控），报错文案如上，不静默。

- [ ] **Step 3: 文档同步（逐处精确改）**

1. `docs/agent/news-distillation.md` 第 3 行状态行后追加一段：
   `> **2026-12-16 变更（本地批量提炼迁移）**：提炼执行者改为本地 Ollama 定时批量（docs/specs/2026-12-16-local-batch-distill.md）；本稿 §2/§7/§8 相关承诺的处置见该 spec §0 对照表（#1 开关语义、#2 写入时点、#6 两段式覆盖、#8 三表维度、#10 降级三层/开关注释、#13 本地模型、#14 领取与熔断、#20 refetch 延迟、#23 配置缺失语义）；其余承诺继承不变。`
2. `CLAUDE.md:191`（新闻提炼派生层段）与 `CLAUDE.md:203`（analyzer config 段）：按事实更新为——写入方新增 `news/distill_batch.py` 的 `DistillBatchJob`（daemon `distill_batch` 开关 + `batch_distill.enabled`，每 2h 批量、本地 Ollama、spike 定档 qwen3:8b）；`analyzer.backend` 只管爬取链路（jieba）；`_retry_distill_failures`/`backfill_distilled` 由批量任务驱动（回滚态 backend=agent 仍走 crawler 门控段）；推送 `get_incremental_news(…, distilled_only=true)`。`CLAUDE.md:529` 行补「本地批量：`.env` 指向 `http://localhost:11434/v1` + `batch_distill.enabled: true`，部署删 `ANALYZER_BACKEND=agent`」。
3. **可执行部署步骤清单**（写进 CLAUDE.md 的 env/运行段，CTO 重要 11）：① `ollama pull qwen3:8b`；② `.env` 删 `ANALYZER_BACKEND=agent` 行，设 `MODELS_DISTILL_BASE_URL=http://localhost:11434/v1`、`MODELS_DISTILL_MODEL=qwen3:8b`、`MODELS_DISTILL_API_KEY=ollama`；③ `config/config.yaml` `batch_distill.enabled: true`；④ 重启 daemon（注册 `DistillBatch`，每 120 分钟）；回滚 = `batch_distill.enabled: false` + 恢复 `.env` 的 `ANALYZER_BACKEND=agent` 行。
4. **`CLAUDE.md:89-91` CLI 注释修正**（CTO 重要 11）：把「requires analyzer.backend: agent + MODELS_DISTILL_*」改为「requires 本地 Ollama 的 `MODELS_DISTILL_*`（base_url 指向 localhost）与 `batch_distill` 配置段；不再依赖 analyzer.backend」。

- [ ] **Step 4: 验证**

Run: `uv run pytest tests/test_cli_distill.py -v` — PASS；`uv run pytest -q` 全量无失败（若与环境相关的既有 skip 不算）。
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add cli/distill.py tests/test_cli_distill.py docs/agent/news-distillation.md CLAUDE.md
git commit -m "feat: CLI 注入批量 analyzer + 旧稿/CLAUDE.md 文档同步"
```

---

## Self-Review（写完自查记录）

- **Spec 覆盖**：§4.1 开关/调度/锁/领取/相位扩展项→Task 2/5/6（相位对齐为需扩展项，本计划不实现——spec 已注明不做则按 2h 计）；§4.2 模型候选与 thinking 关闭→Task 1 spike；§4.3 契约拆分/注入/驱动→Task 4/5；§4.4 两段式覆盖→Task 4；§4.5 事务/守卫/向量补齐→Task 2/4/5；§4.6 推送解耦/停摆积压信号→Task 7；§4.7 回填范围收口（since）→Task 2/5；§7 边界→Task 2/3/4/7；§8 spike 七道门→Task 1；§9 测试与文档同步→各任务 + Task 8。
- **Step 扫描**：每步给签名/断言/命令；无「处理边界情况」类留白；「走 Task 2 的 claim 接口」等选边均已写死。
- **类型一致**：`DistillTransportError`、`apply_distill_result`、`claim_missing_distilled_articles`、`DistillBatchJob.run`、`register_batch_job`、`get_news_in_window(... distilled_only=, stall_threshold_hours=)` 在 Interfaces 与测试中签名一致。
- **Review Focus**：5 条各自钉在 Task 3 / Task 4 / Task 2 / Task 7 / Task 4。
- **比例**：以签名+测试+断言为主，无整段实现转录。
