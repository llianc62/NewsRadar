# 下载器统一抽象与抓取下载管线并发重构 实施文档

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 按 v8 设计实现统一 `Downloader`（WorkerPool + WAF 域名 lane）、并行抓源 + 批次合并、正文完成即落库、独立 lazy 图片更新 pipeline 与重试/并发基础设施加固。

**Architecture:** 保持 `Fetcher`/`NewsnowFetcher`/`RssFetcher` 名称，复用现有 `NewsItem` 作全链路条目；新增 `SourceRunner` 并行抓源、`Downloader`（`news/downloader.py`）统一 HTML/图片网络任务；`Crawler` 编排主内容 pipeline（完成即 analyze+persist）与独立 `update_images()` 图片 pipeline；Storage 增加图片回写/失败查询方法。

**Tech Stack:** Python 3.13、requests、crawl4ai（仅 WAF lane 惰性 import）、psycopg2、SQLite、pytest、uv。

**Spec:** `docs/specs/2026-12-21-downloader-refactor.md`（v8；两份文档一起读）

**Ordering:** 按 spec §7 / §9.8 已批准顺序，item 66（ClsParser 纯图门槛）与 item 72（热榜空正文 `ON CONFLICT DO NOTHING` 死循环）先合入再开始本计划。可执行 gate：`news/parser/sites/cls.py` 不再以 `< 100` 长度门槛拒绝纯图稿、存在 CLS 纯图 parse 用例；`storage/postgres.py` 热榜 INSERT 对空正文有回填/非 `DO NOTHING` 语义、存在热榜空正文补录用例；两项测试通过且 item 66/72 已 done。当前 HEAD e107643 未满足此 gate，未满足前不得启动 Task 6。

## Global Constraints

- 不新增第三方依赖；测试命令 `uv run pytest -q`（`pyproject.toml` 默认 `-m 'not integration'`）；集成测试 `uv run pytest -q -m integration` 需本地 PG/S3，不可用则报告未验证。
- 执行节奏：Task 1-5 各自保持全量单测绿；Task 6-9 是一个原子架构重构弧（主链路/图片/重试切换与对应断言迁移在弧内完成，旧私有方法与旧测试的最终删除统一归 Task 9），每任务跑其目标测试，Task 10 必须全量绿且无 skip/xfail。旧 `_run_batch_parse`/`_download_and_parse`/`_run_batch_image_download`/旧 crawl4ai 方法/`ImageProcessor` 从 Task 6 起不再被新主链路调用，但代码与旧测试保留到 Task 9 一次性删除并迁移，避免弧内测试红。
- 命名写死：保留 `Fetcher`、`NewsnowFetcher`、`RssFetcher`；复用 `news.models.NewsItem`（不新增 `SourceItem`/`SourceFetcher`）；新增 `SourceRunner`、`Downloader`、`DownloadRequest`、`DownloadResponse`、`ImageUpdate`；`utils.normalize_url` 改名 `clean_url`；移除 `StorageTarget`、`ImageProcessor`、`normalize_item_urls`。
- 配置新增并写入 `config.py::_load_crawler_config` 白名单与 `config/config.yaml`：`crawler.source_workers=8`、`crawler.image_max_workers=16`、`crawler.download_images=true`、`crawler.image_update_circle=60`；`download_images` 布尔解析写死：bool 原值，字符串 `true/1/yes`（忽略大小写）为 True、`false/0/no` 为 False，其余取 bool(value)；`postgresql.max_connections` 默认 10→48（config.py / config.yaml / config/README.md）。
- `Fetcher` 每个配置来源一个实例；`fetch_items(limiter=None) -> List[NewsItem]` 产出前对非空 `url` 调 `clean_url`；有效条件写死：`url` 非空，或（`guid` 非空且 `content` 非空），无效丢弃并日志；基类 `Fetcher._valid(item: NewsItem) -> bool` 是 `@staticmethod`，校验在 Fetcher 产出边界，不改 `NewsItem.__post_init__`。
- 来源阶段并行抓源后按配置顺序合并；去重沿用 `_dedup_items_by_url` source priority（同 priority 保留配置顺序在前），无 URL 按 `(source_id, guid)` 去重；已有正文过滤批量查询，无 PG 时一次探测失败整批跳过。
- 主链路不下载/等待图片：HTML 完成 → `Parser.parse` →（analyze=True 时）analyze → 立即 persist；失败条目仍持久化元数据空正文行；settled 需 `save_news_data processed>0` 或回读 `article_has_content(url)` 为真（热榜 skip 不算）；`fetch_all(output_style, with_content=False)` 无 `with_image` 参数；`Crawler.fetch` 入口新增 `clean_url`；`enrich_content` 不 analyze/persist/图片；CI `with_content=False` 保留 `_analyze_items` + SQLite 一次批 persist，不 import crawl4ai、不建 Downloader/浏览器线程。
- 图片 pipeline：`Crawler.update_images(article_urls=None, force=False, image_storage=None)`；保存路径 `news/{D}/images/xxx`；single-flight key `(storage, target_dir, url)`；stop 中断批次完全不 apply、不标 completed/retried；`apply_image_updates` 单事务 `SELECT FOR UPDATE`、单趟锚定路径（禁盲 replace `images/`）、legacy 裸路径候选日期存在性校验（找不到保留且不更新 `updated_at`）、old_url 长度降序、同事务刷新 `news_distilled.content_hash`（`sha256(content[:4000])` hex）；`mark_failure_retried(task_id, error)` 必须把 error 写入 `context`。
- Storage 唯一键保持现状不做迁移：hotlist `url`、rss `(source_id,guid)`、manual `(source_id,url)`；无 URL RSS inline 条目保留并透传 `guid`/`content`；`_WAF_DOMAINS` 4 个裸域名（xueqiu.com/huxiu.com/juejin.cn/36kr.com；hostname 去 `www.` 后匹配），WAF 路由判断收敛在 `Downloader.resolve_channel(url, kind="html") -> "waf_browser" | "http"` 单点（集合参数注入；`kind="image"` 永远 `http`），图片只走 HTTP；lane 并发 1、`waf_request_interval=3s` + 抖动、独立 AsyncWebCrawler；启动失败返回 `"browser lane start failed: <err>"`，只有 stop 返回 `"stopped"`；保留 `_force_stop_crawl4ai_driver` 兜底。
- 生命周期：`Crawler.__init__` 不建线程池/浏览器、模块顶层不 import crawl4ai；`stop()/close()` 幂等、线程安全、不抛异常、stop 后不重建资源；`cli/grab.py --images` 保留并立即执行单篇更新（DB 输出走单篇 `update_images(article_urls=[url], force=True, image_storage=LocalStorage)`；MARKDOWN/HTML 写入前单篇同步下载并保留相对 `images/xxx`，不写 `image_download` 失败任务）。
- 不动 Parser 逻辑、analyzer 算法、Storage schema、web 路由、前端、WAF 自动降级（item 75/74 后续）；测试不得新增 skip/xfail；`docs/crawler.md`、`docs/storage.md`、`CLAUDE.md` 在 Task 10 同步；`config/README.md` 的配置键说明归 Task 1（Task 10 只核对不重复改）。

## Review Focus

- **Source 阶段停止/慢源**：一个源阻塞或 `_stopping()` 在源抓取中被置位时，源线程受 timeout 上界约束返回空；`fetch_all` 不提交任何 HTML、批次干净返回、无线程泄漏（测试：mock 慢源 + stop 置位）。
- **热榜 skip 落库**：`save_news_data` 返回 `processed=0` 且回读无正文时，文章不算 settled；重试批次按 failed 走 `mark_failure_retried(error=...)`，普通批次状态 failed 不 phantom persisted（测试：mock `save_news_data` skipped/processed=0）。
- **图片批次被 stop 中断**：中途 stop 时完全不调用 `apply_image_updates`，到期任务保持 pending、不标 completed/retried；再次运行可重下（测试：stop 后断言 DB 方法未调用）。
- **WAF lane 启动失败/关闭**：启动抛异常时等待者立即得到真实错误文本而非 `"stopped"`，不干等 120s；`stop()/close()` 后 lane 线程/浏览器被清理且不再新建（测试：fake AsyncWebCrawler.start 抛错 + stop）。
- **legacy 裸图片路径未找到文件**：`apply_image_updates` 找不到 `news/{date}/images/...` 时保留裸路径、`updated_at` 不更新、不固化错误日期；同事务 `content_hash` 只在 content 实际变更时刷新（测试：FakeStorage.exists=False）。

## Spec §8.2 用例归属（执行前逐项核）

- **Task 3/4**：HTTP 3 次尝试/退避、stop 打断在途与退避、非法 URL、stop 后 submit `"stopped"`、顶层不 import crawl4ai（子进程断言）、WAF 域名并行/同域串行/3s 间隔、lane 启动失败真实错误、stop/close 清理且不重建、force-stop driver 兜底、图片不走浏览器。
- **Task 5**：`_get_pg_db`/`_get_analyzer`/`_get_embedding_client` 并发首调只建一个（Barrier）、agent 后端 N 并发经专用单线程 Analyzer 无跨 loop、embedding 串行、`analyze_heat(NewsItem)`。
- **Task 6**：SourceItem→NewsItem 有效性（含 `guid+content`、`guid` 无 content 无效）、并行抓源与配置顺序（a 慢 b 快仍顺序）、单源异常隔离、慢源上界/stop 在源阶段不提交任何 HTML、per-host 限速器同 host 共享与不同 host 并行、`source_workers` 钳制、去重 priority 与无 URL `(source_id,guid)`、DB 已有正文跳过、无 PG 整批跳过、inline 无 URL 端到端、主链路快慢篇完成即落库（mock persist 时间，快篇先写入）、主链路不建/不调图片 Downloader、热榜 skip 不算 settled、失败仍写元数据空正文、解析 None 不记 failed_tasks、`enrich_content` 只富化、`Crawler.fetch` clean_url、返回 stats、CI `with_content=False` 不 import crawl4ai/不建 Downloader+SQLite 一次批 persist、dict↔NewsItem 边界、`download_images` 配置键读取。
- **Task 7**：backfill 先 record_failure、settled/failed/stopped 逐条、failed 用 `mark_failure_retried`（error 持久化）不用 `record_failure`、persist 成功后才 completed、persist 失败保持 pending、analyze=False、stop 打断保持 pending、`test_failure_retry.py:628-662` 顺序语义。
- **Task 8**：扫描 `updated_at` 窗口、`download_images=false` no-op、到期 context target_dir/新 D/canonical、blocked=全部 pending/failed−jobs、jobs 优先 blocked、同 URL 两篇单下载单保存、长度降序映射/前缀 URL、legacy 存在性（含 failed_tasks 历史 target_dir）、未命中保留并保持 updated_at、hash 同事务刷新后检索仍水合、单事务 `FOR UPDATE`、stop 不 apply/不标 completed/保持 pending、apply 成功后才 mark_failure_completed、失败 mark_failure_retried(real error)、`find_articles_by_image_urls` 批量、非法 URL 记失败、web resolver 幂等/`/media` 不动、`image_max_workers`。
- **Task 9**：daemon ImageUpdate job 每轮新建 Crawler + finally stop、`download_images=false` 不注册、grab-one `--images` 立即行为（DB/POSTGRESQL 单篇 update_images、本地文件相对 `images/xxx`、不写失败任务）、CI 保持、旧方法/ImageProcessor/StorageTarget 清除。
- **Task 10**：文档同步 + 全量单测/定向测试/可选 integration 报告。

### Task 1: 配置新键与 `clean_url` 改名

**Files:**
- Modify: `config.py:78-101`（`_load_crawler_config`）、`config.py:185-197`（`_load_postgresql_config`）、`config/config.yaml:1-20` 与 `postgresql` 段、`config/README.md`
- Modify: `utils.py:76-108`、`news/crawler.py:39,1144,1992`、`web/news.py:39,545`、`scripts/migrate_normalize_urls.py:32,45`
- Test: `tests/test_config.py`、`tests/test_url_normalize_pipeline.py`

**Interfaces:**
- Consumes: 现有 `normalize_url` 行为、`config._load_crawler_config`/`_load_postgresql_config`。
- Produces: `utils.clean_url(url: str, platform_id: str = "") -> str`；config 键 `crawler.source_workers: int`、`crawler.image_max_workers: int`、`crawler.download_images: bool`、`crawler.image_update_circle: int`、`postgresql.max_connections: int`。

- [ ] **Step 1: Write failing config and URL tests**

```python
from config import _load_crawler_config, _load_postgresql_config
from utils import clean_url

def test_new_crawler_keys_via_whitelist():
    cfg = _load_crawler_config({"crawler": {
        "source_workers": 3, "image_max_workers": 5,
        "download_images": False, "image_update_circle": 20,
    }})
    assert cfg["source_workers"] == 3 and cfg["image_max_workers"] == 5
    assert cfg["download_images"] is False and cfg["image_update_circle"] == 20
    d = _load_crawler_config({})
    assert d["source_workers"] == 8 and d["image_max_workers"] == 16
    assert d["download_images"] is True and d["image_update_circle"] == 60
    assert _load_postgresql_config({})["max_connections"] == 48

def test_clean_url_keeps_old_semantics():
    assert clean_url("https://x/a?id=2&utm_source=s#frag") == "https://x/a?id=2"
    assert clean_url("https://x/a#frag") == "https://x/a#frag"
    assert clean_url("https://x/a?utm_source=s") == "https://x/a"

def test_pool_budget_invariant_in_config_yaml():
    from config import load_config
    cfg = load_config("config/config.yaml")
    c = cfg["crawler"]
    assert c["max_workers"] + c["image_max_workers"] + 12 <= cfg["postgresql"]["max_connections"]
```

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest -q tests/test_config.py tests/test_url_normalize_pipeline.py`
Expected: FAIL — `ImportError: cannot import name 'clean_url'` / missing config keys。

- [ ] **Step 3: Implement rename + config keys**

在 `utils.py` 定义 `clean_url` 并删除 `normalize_url`；更新所有 import/调用点（含 `tests/test_url_normalize_pipeline.py`）。在 `_load_crawler_config` 加 4 键（`download_images` 用现有布尔解析约定），`_load_postgresql_config` 默认改 48；`config/config.yaml` 与 `config/README.md` 同步示例/默认值（config.yaml 的 `postgresql.max_connections: 48`）。

- [ ] **Step 4: Run tests and verify pass**

Run: `uv run pytest -q tests/test_config.py tests/test_url_normalize_pipeline.py`
Expected: PASS。再跑 `uv run pytest -q` 确认无旧 `normalize_url` 残留引用。

- [ ] **Step 5: Commit**

```bash
git add config.py config/config.yaml config/README.md utils.py news/crawler.py web/news.py scripts/migrate_normalize_urls.py tests/test_config.py tests/test_url_normalize_pipeline.py
git commit -m "refactor: rename normalize_url to clean_url and add crawler config keys"
```

### Task 2: Storage 图片回写/失败查询/`exists`/error 持久化

**Files:**
- Modify: `storage/files.py:29-135`（`FileStorage`/`LocalStorage`/`S3Storage`）、`storage/postgres.py:2824-3068`
- Test: `tests/test_storage_image_updates.py`（新增）

**Interfaces:**
- Consumes: `FileStorage.save/get`、`PostgreSQL.get_conn`、`failed_tasks` 表、`news_distilled`。
- Produces:
  - `FileStorage.exists(self, path: str) -> bool`（Local: `(data_dir/path).is_file()`；S3: `head_object`，404 返回 False，其他 S3 错误按现有风格处理/抛出）
  - `PostgreSQL.list_failure_urls(self, task_type: str, statuses: tuple[str, ...] = ("pending", "failed")) -> set[str]`
  - `PostgreSQL.find_articles_by_image_urls(self, urls: List[str]) -> List[int]`
  - `PostgreSQL.apply_image_updates(self, article_id: int, mapping: Dict[str, str], image_storage: FileStorage) -> bool`（返回 `True` 表示 content 实际变更；`False` 表示无需变更；DB 异常向上抛）
  - `PostgreSQL.mark_failure_retried(self, task_id: int, error: str = "") -> None`（把 `error` 写入 `context`；外部签名不变）
  - 模块级纯函数 `rewrite_article_image_content(content: str, mapping: Dict[str, str], image_storage: FileStorage, candidate_dates: List[str]) -> tuple[str, bool, bool]`（返回 `new_content, changed, has_unresolved_legacy`）
- 锁死契约：`apply_image_updates` 单事务 `SELECT content, updated_at, created_at FROM news_articles WHERE id=%s FOR UPDATE`；用该行的 `url` 与 `failed_tasks` 表 `task_type='image_download'` 且 `context->>'article_url' = article.url`（或 `context->>'url' IN mapping keys`）取历史 `context->>'target_dir'` 解析 YYYY-MM-DD，拼 `candidate_dates = [updated_at.date(), created_at.date()] + 历史日期`（按此顺序去重）；只在 `changed` 时 UPDATE content；`updated_at=NOW()` 仅当 `changed and not unresolved`；同事务用 `hashlib.sha256(new_content[:4000].encode("utf-8")).hexdigest()` 更新 `news_distilled SET content_hash=%s WHERE url=%s`（无行 no-op）；找不到文件的 legacy 裸 `images/...` 保留并告警。`rewrite_article_image_content` 按 spec §3.6.4：只替换 Markdown 图片目标/HTML `src` 的本地相对路径，远程 `http(s)://`、`//`、`/media/...`、已带日期路径不动；候选日期依次查 `news/{date}/images/{filename}` 存在性；新映射按 `old_url` 长度降序替换。

- [ ] **Step 1: Write failing storage tests**

```python
from storage.files import LocalStorage
from storage.postgres import rewrite_article_image_content, PostgreSQL

class FakeStorage:
    def __init__(self, keys): self.keys = set(keys)
    def exists(self, key): return key in self.keys

def test_rewrite_anchors_and_legacy_exists(tmp_path):
    md = "![a](https://cdn/a.jpg) ![b](images/old.jpg) ![c](https://cdn/x/images/y.jpg)"
    mapping = {"https://cdn/a.jpg": "news/2026-12-21/images/a.jpg"}
    st = FakeStorage({"news/2026-12-21/images/old.jpg"})
    out, changed, unresolved = rewrite_article_image_content(md, mapping, st, ["2026-12-21"])
    assert changed and not unresolved
    assert "news/2026-12-21/images/a.jpg" in out
    assert "news/2026-12-21/images/old.jpg" in out
    assert "https://cdn/x/images/y.jpg" in out

def test_legacy_missing_is_unresolved_and_kept():
    md = "![b](images/missing.jpg)"
    out, changed, unresolved = rewrite_article_image_content(md, {}, FakeStorage(set()), ["2026-12-21"])
    assert out == md and not changed and unresolved

def test_mark_failure_retried_binds_error_then_task_id():
    captured = {}
    class Cur:
        rowcount = 1
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, sql, params): captured.update(sql=sql, params=params)
    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def cursor(self): return Cur()
    pg = PostgreSQL.__new__(PostgreSQL)
    pg.get_conn = lambda: Conn()
    pg.mark_failure_retried(7, "boom")
    assert captured["params"] == ("boom", 7)
    assert "jsonb_build_object('error', %s)" in captured["sql"]

def test_apply_image_updates_unresolved_does_not_bump_updated_at(monkeypatch):
    # fake conn/cursor 记录 execute 的 SQL 与参数；content 含 images/missing.jpg 且 FakeStorage.exists=False
    # 断言：不执行含 updated_at = NOW() 的 UPDATE、不传 content_hash、返回 False 或仅 changed=False 时不 UPDATE
```

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest -q tests/test_storage_image_updates.py`
Expected: FAIL — `ImportError`/missing `rewrite_article_image_content` 与 `exists`。

- [ ] **Step 3: Implement Storage additions**

实现 `FileStorage.exists` 两后端与上述 PostgreSQL 方法/纯函数；`mark_failure_retried` SQL 在 SET 里增加 `context = COALESCE(context, '{}'::jsonb) || jsonb_build_object('error', %s)`，并保持 WHERE `id = %s`，因此参数绑定顺序必须是 **`(error, task_id)`**（不是 `(task_id, error)`）；`list_failure_urls` 返回 `set`；`find_articles_by_image_urls` 单条批量查询（`ANY(%s)` + `position` 或 `unnest`，返回 distinct id）；`apply_image_updates` 使用 `rewrite_article_image_content` 和 `candidate_dates = [updated_at.date(), created_at.date()] + failed_tasks context target_dir 日期`。测试必须断言事务语义：`unresolved=True` 时不加 `updated_at=NOW()`；`changed=False` 时不执行 UPDATE、不刷新 `content_hash`；`changed=True` 时 `content_hash` 参数等于 `hashlib.sha256(new_content[:4000].encode()).hexdigest()`。

- [ ] **Step 4: Run tests and verify pass**

Run: `uv run pytest -q tests/test_storage_image_updates.py tests/test_postgres_write.py`
Expected: PASS；若无 PG 集成环境，注明未跑 integration。

- [ ] **Step 5: Commit**

```bash
git add storage/files.py storage/postgres.py tests/test_storage_image_updates.py
git commit -m "feat: add image update storage helpers and persist failure error"
```

### Task 3: `Downloader` HTTP 核心（request/response、WorkerPool、submit）

**Files:**
- Create: `news/downloader.py`
- Test: `tests/test_downloader.py`

**Interfaces:**
- Consumes: `utils.http_get_with_retry` 的 3 次尝试/2s/4s 退避语义、`utils.clean_url`（仅入口保护如需）、`config` dict。
- Produces:
  - `@dataclass DownloadRequest(url: str, kind: str, referer: str = "", priority: int = 0)`（`kind` 为 `"html"` | `"image"`）
  - `@dataclass DownloadResponse(ok: bool = False, error: str = "", html: str = "", content: bytes = b"", content_type: str = "")`
  - `class Downloader(config: dict, max_workers: int, kind: str = "html", waf_domains: Optional[Set[str]] = None, stop_event: Optional[threading.Event] = None)`；方法 `submit(request: DownloadRequest) -> Future[DownloadResponse]`、`resolve_channel(self, url: str, kind: str = "html") -> str`（返回 `"waf_browser"`/`"http"`）、`stop() -> None`、`close() -> None`。
  - 模块函数 `_sleep_interruptible(seconds: float, stop_event: Optional[threading.Event]) -> None`（有 event 时用 `stop_event.wait(seconds)`，否则 `time.sleep`），默认 `_WAF_DOMAINS = {"xueqiu.com", "huxiu.com", "juejin.cn", "36kr.com"}`。
- 契约：`submit` 不阻塞；队列无界；HTML/图片 worker 只做网络任务；非法 URL（无 http/https）立即返回已完成失败 Future（`error="invalid url: <url>"`），不发请求；HTTP 共 3 次尝试、2s/4s 退避均经 `_sleep_interruptible` 可被 stop 即时打断；stop 后提交立即返回 `"stopped"`；`stop()/close()` 幂等、线程安全、不抛异常；模块顶层不 import crawl4ai；`Crawler.__init__` 不创建 Downloader。

- [ ] **Step 1: Write failing HTTP core tests**

```python
import threading
from news.downloader import Downloader, DownloadRequest

def test_invalid_url_fails_fast():
    d = Downloader({}, max_workers=2)
    try:
        r = d.submit(DownloadRequest(url="article.coverUrl", kind="html")).result(timeout=1)
        assert not r.ok and r.error.startswith("invalid url")
    finally:
        d.close()

def test_http_retries_three_times_then_succeeds(monkeypatch):
    calls = {"n": 0}
    class Resp:
        status_code = 200; headers = {"Content-Type": "text/html; charset=utf-8"}; text = "<html>ok</html>"
        def raise_for_status(self): pass
    def fake_get(self, url, **kw):
        calls["n"] += 1
        if calls["n"] < 3: raise __import__("requests").RequestException("boom")
        return Resp()
    monkeypatch.setattr("news.downloader.requests.Session.get", fake_get)
    monkeypatch.setattr("news.downloader._sleep_interruptible", lambda *a, **k: None)
    d = Downloader({}, max_workers=2)
    try:
        r = d.submit(DownloadRequest(url="https://e.com/a", kind="html")).result(timeout=2)
        assert r.ok and "ok" in r.html and calls["n"] == 3
    finally:
        d.close()

def test_stop_interrupts_backoff_and_submit_after_stop():
    import time
    from news.downloader import _sleep_interruptible
    ev = threading.Event(); t0 = time.monotonic()
    th = threading.Thread(target=_sleep_interruptible, args=(5, ev)); th.start()
    time.sleep(0.05); ev.set(); th.join(1)
    assert not th.is_alive() and time.monotonic() - t0 < 1
    d = Downloader({}, max_workers=1); d.stop()
    r = d.submit(DownloadRequest(url="https://e.com/a", kind="image")).result(timeout=1)
    assert not r.ok and r.error == "stopped"

def test_import_downloader_does_not_import_crawl4ai():
    import subprocess, sys
    out = subprocess.check_output([sys.executable, "-c",
        "import news.downloader, sys; print('crawl4ai' in sys.modules)"])
    assert out.strip() == b"False"
```

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest -q tests/test_downloader.py`
Expected: FAIL — `ModuleNotFoundError: news.downloader`。

- [ ] **Step 3: Implement `news/downloader.py` core**

实现 dataclasses、优先级队列（`heapq` + 锁/条件变量或稳定优先级）、worker 线程、`requests.Session`（HTTPAdapter 池 ≥ max_workers，复用 encoding hook）、`http_get_with_retry` 等价的 3 次尝试（2s/4s 退避经 `_sleep_interruptible(seconds, stop_event)` 可在 stop 时立即返回 `"stopped"`）、`resolve_channel(url, kind="html")` 单点（`waf_domains` 默认 `_WAF_DOMAINS`；`kind="image"` 永远 `"http"`），以及 `stop/close` 生命周期。WAF lane 留到 Task 4，但 seam 签名先确定。增加 `test_http_inflight_stop_returns_stopped`（fake Session.get 阻塞在 Event 上，另一线程 stop()，断言 Future 结果为 stopped）。

- [ ] **Step 4: Run tests and verify pass**

Run: `uv run pytest -q tests/test_downloader.py`
Expected: PASS；含子进程 `crawl4ai` import 断言、退避 stop 打断、在途 stop。

- [ ] **Step 5: Commit**

```bash
git add news/downloader.py tests/test_downloader.py
git commit -m "feat: add Downloader HTTP worker pool core"
```

### Task 4: `Downloader` WAF 浏览器域名 lane

**Files:**
- Modify: `news/downloader.py`
- Test: `tests/test_downloader_waf.py`

**Interfaces:**
- Consumes: Task 3 的 `Downloader`/`resolve_channel`/`submit`/`stop`/`close`。
- Produces: `Downloader` 对 `resolve_channel(url, kind="html") == "waf_browser"` 的 HTML 请求每域名一条独立 lane（专用队列、worker 线程、独立 `AsyncWebCrawler`、独立 `waf_request_interval=3s` + 抖动、独立重试 `max_retry` 次、挑战回收重建、force-stop driver 兜底），lane 状态 `starting|ready|failed` + `start_error`；启动异常返回 `error="browser lane start failed: <err>"`；只有 stop 返回 `"stopped"`；stop/close 关闭所有 lane 浏览器/事件循环/线程且不重建；图片请求不启动浏览器（`resolve_channel(url, "image") == "http"`）。

- [ ] **Step 1: Write failing lane tests**

```python
import threading, time
from news.downloader import Downloader, DownloadRequest

class FakeCrawler:
    starts = 0; fail_start = False
    def __init__(self, **kw): pass
    async def start(self):
        FakeCrawler.starts += 1
        if FakeCrawler.fail_start: raise RuntimeError("no browser")
    async def arun(self, **kw):
        raise RuntimeError("unused")
    async def close(self): pass

def test_lane_start_failure_returns_real_error_not_stopped(monkeypatch):
    fake_mod = type("M", (), {"AsyncWebCrawler": FakeCrawler, "BrowserConfig": lambda **k: None, "CrawlerRunConfig": lambda **k: None})()
    monkeypatch.setitem(__import__("sys").modules, "crawl4ai", fake_mod)
    FakeCrawler.starts = 0; FakeCrawler.fail_start = True
    d = Downloader({"crawler": {"waf_request_interval": 0, "max_retry": 1}}, max_workers=1,
                   waf_domains={"huxiu.com"})
    try:
        r = d.submit(DownloadRequest(url="https://www.huxiu.com/a.html", kind="html")).result(timeout=2)
        assert not r.ok and r.error.startswith("browser lane start failed:") and r.error != "stopped"
    finally:
        d.close()

def test_channel_seam_bare_domains_and_image_never_browser():
    d = Downloader({}, max_workers=1, waf_domains={"huxiu.com"})
    try:
        assert d.resolve_channel("https://www.huxiu.com/a.html") == "waf_browser"
        assert d.resolve_channel("https://www.huxiu.com/a.jpg", kind="html") == "waf_browser"
        assert d.resolve_channel("https://www.huxiu.com/a.jpg", kind="image") == "http"
        assert d.resolve_channel("https://example.com/a", kind="html") == "http"
    finally:
        d.close()

def test_stop_closes_lanes_and_never_recreates(monkeypatch):
    # fake AsyncWebCrawler 记录 start/close；启动 lane 后 stop()：
    # 断言 close 计数增加，再 submit 得到 error == "stopped" 且 start 计数不再增加
    # （用 FakeCrawler 成功 arun 返回带正文 HTML 的 result 验证 lane ready 后关闭）
    assert FakeCrawler.starts >= 1  # 关闭后不得再增加

def test_same_domain_serial_and_different_domains_parallel(monkeypatch):
    # fake arun 用 sleep+Event 记录 events=[(host,start,end)]；两个域名各提交 2 个任务
    events = _run_fake_lanes(monkeypatch, hosts=("huxiu.com", "xueqiu.com"), req_gap=0.04)
    assert _max_active(events, host="huxiu.com") == 1
    assert _max_total(events) == 2
    assert _min_start_gap(events, host="huxiu.com") >= 0.04

def test_lane_force_stop_driver_fallback(monkeypatch):
    calls = []
    monkeypatch.setattr(Downloader, "_force_stop_crawl4ai_driver",
                        lambda self, *a: calls.append("force"))
    # fake AsyncWebCrawler.close 抛 TimeoutError；close() 后断言 calls == ["force"]
    assert calls == ["force"]
```

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest -q tests/test_downloader_waf.py`
Expected: FAIL — WAF 请求走 HTTP 或 lane 行为缺失。

- [ ] **Step 3: Implement WAF lanes in `Downloader`**

按 spec §3.5.3：每 WAF 域名独立 lane 对象（队列/worker/浏览器/间隔/重试/状态容器），`resolve_channel(url, kind)` 仅此一处判断（`waf_domains` 注入的是裸域名集合，`www.` 在匹配前剥掉）；启动在 lane 线程执行并以 Future/Event 传结果与 `start_error`；挑战检测沿用 `_WAF_CHALLENGE_SIGNS` 与回收重建；关闭前保留 `_force_stop_crawl4ai_driver` 等价兜底；`stop()/close()` 标记启动中 lane 并唤醒等待者。**不要修改/删除 `Crawler` 旧 crawl4ai 方法**（唯一删除与 `test_crawler_crawl4ai.py` 迁移归 Task 9）。

- [ ] **Step 4: Run tests and verify pass**

Run: `uv run pytest -q tests/test_downloader.py tests/test_downloader_waf.py`
Expected: PASS；本任务只跑新测试，旧 `tests/test_crawler_crawl4ai.py` 保持现状并在 Task 9 迁移。

- [ ] **Step 5: Commit**

```bash
git add news/downloader.py tests/test_downloader_waf.py
git commit -m "feat: add per-domain WAF browser lanes to Downloader"
```

### Task 5: 并发安全的共享资源与 Analyzer 适配 `NewsItem`

**Files:**
- Modify: `news/crawler.py:234-280,1314-1358`（`_get_pg_db`/`_get_analyzer`/`_get_embedding_client`/`_get_sqlite_db` 加锁；新增专用单线程 Analyzer worker/embedding 锁）、`news/analyzer/agent.py:133-214`（支持 `NewsItem` 属性与 `_distilled` 动态属性）、`news/analyzer/analyzer.py:40-60`（`analyze_heat` 的 `heat_score` 赋值改为兼容 dict/NewsItem 的 setter）
- Test: `tests/test_concurrency_resources.py`（新增）

**Interfaces:**
- Consumes: existing `create_analyzer`, `AgentAnalyzer`, `JiebaAnalyzer`, `NewsItem`。
- Produces: Crawler 的 `_get_pg_db()`/`_get_analyzer()`/`_get_embedding_client()` 线程安全 double-check；`Analyzer.analyze_heat` 与 `AgentAnalyzer` 的 `analyze_sentiment`/`analyze_keywords`/`distill_batch` 对 dict 与 `NewsItem` 均可工作（`_distilled` 用动态属性 getattr/setattr）；Crawler 专用单线程 Analyzer worker（只允许该线程创建/调用 agent analyzer 的 event loop/OpenAI client，continuation 提交并取得结果；stop 时关闭 join）；embedding 调用经互斥/专用线程串行。

- [ ] **Step 1: Write failing concurrency/NewsItem analyzer tests**

```python
from news.models import NewsItem
from news.analyzer.agent import AgentAnalyzer

CFG = {"app": {"timezone": "Asia/Shanghai"}, "crawler": {},
       "storage": {"local": {"data_path": "output"}}}

def test_agent_analyzer_accepts_newsitem():
    class Stub(AgentAnalyzer):
        def __init__(self):
            self._skip_sources = frozenset()
            self._jieba = None
        def distill_batch(self, items):
            return [{"sentiment": 80, "summary": "s", "keywords": ["k"]} for _ in items]
    it = NewsItem(title="t", source_id="s", url="https://e/a", content="body")
    a = Stub()
    a.analyze_sentiment([it]); a.analyze_keywords([it])
    assert getattr(it, "_distilled")["summary"] == "s"
    assert it.sentiment_score == 80 and it.tags == ["k"]

def test_analyze_heat_accepts_newsitem():
    from news.analyzer.jieba import JiebaAnalyzer
    it = NewsItem(title="t", source_id="s", url="https://e/a", rank=1,
                  ranks=[[1, 10]], published_at="")
    JiebaAnalyzer({"app": {"timezone": "Asia/Shanghai"}, "analyzer": {}}).analyze_heat([it])
    assert isinstance(it.heat_score, int) and it.heat_score >= 0

def test_crawler_lazy_resources_single_instance(monkeypatch):
    import threading, time
    import news.analyzer as analyzer_mod
    calls = {"n": 0}; lock = threading.Lock()
    def fake_create(config, db=None):
        with lock: calls["n"] += 1
        time.sleep(0.03)
        return object()
    monkeypatch.setattr(analyzer_mod, "create_analyzer", fake_create)
    c = Crawler(CFG, pg_db=object())
    barrier = threading.Barrier(8)
    def call():
        barrier.wait(); c._get_analyzer()
    ts = [threading.Thread(target=call) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert calls["n"] == 1

def test_agent_concurrent_continuations_use_single_analyzer_thread():
    # fake analyzer 记录 threading.get_ident()；8 线程并发 _analyze_items([NewsItem(title="t", source_id="s", url="https://e/a", content="body")])
    seen, peak = _run_concurrent_analyze_probe()
    assert len(set(seen)) == 1 and seen[0] not in _caller_thread_ids
    assert peak == 1
```

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest -q tests/test_concurrency_resources.py`
Expected: FAIL — `NewsItem` 无 `.get`/`_distilled` 访问失败或并发构造多次。

- [ ] **Step 3: Implement locks + Analyzer worker + NewsItem compatibility**

加锁 double-check（`_get_pg_db` 构造失败不缓存坏对象；`_get_analyzer`/`_get_embedding_client` 并发首调只构造一次；stop 后按现有约定处理）；`Analyzer.analyze_heat` 与 `AgentAnalyzer` 内部用 `getattr/setattr`/`_get/_set` 兼容 dict/NewsItem（`_distilled` 动态属性）；Crawler 提供专用单线程 Analyzer worker（线程/队列，stop 时关闭 join），所有 `_analyze_items`（含 agent backend）经该 worker 执行；embedding 调用加锁串行；`_persist_distilled`/`_persist_embeddings` 用 getattr 兼容 NewsItem 与 dict 取 `_distilled`。

- [ ] **Step 4: Run tests and verify pass**

Run: `uv run pytest -q tests/test_concurrency_resources.py tests/test_analyzer.py tests/test_analyzer_agent.py`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py news/analyzer/agent.py tests/test_concurrency_resources.py
git commit -m "fix: make lazy resources concurrency-safe and adapt analyzer to NewsItem"
```

### Task 6: `Fetcher` 按源实例 + `SourceRunner` + 主内容 pipeline

**Files:**
- Modify: `news/fetcher/fetcher.py:8-30`、`news/fetcher/newsnow.py:39-260`、`news/fetcher/rss.py:367-635`、`news/fetcher/__init__.py`
- Create: `news/fetcher/runner.py`
- Modify: `news/crawler.py:373-555,668-1260,1310-1385,1649-1705,1910-2025`（主链路、去重/filter、`_analyze_items`/`_to_newsdata`/`_persist_distilled`/`_persist_embeddings`/`_record_*` 的 NewsItem/dict 兼容、`sync_from_cloud`/`crawl_cycle`/fetch 内部调用点；**Task 6 不删除旧 `_run_batch_parse`/`_download_and_parse`/`_run_batch_image_download`/旧 crawl4ai 方法**，这些旧方法与旧测试统一由 Task 9 删除/迁移）
- Modify: `web/news.py:135-181`（去掉 `crawler.fetch`/`enrich_content` 的 `with_image`/`target_storage` 传参）、`cli/grab.py:14-42`（本任务先改为无 `with_image` 调用，Task 9 恢复 `--images` 单篇行为）
- Test: `tests/test_source_fetcher.py`（新增）、`tests/test_crawler_content_pipeline.py`（新增）、更新 `tests/test_crawler_dedup.py`、`tests/test_rss_fetcher.py`、`tests/test_rss_parsing.py`、`tests/test_url_normalize_pipeline.py`（去掉对 `normalize_item_urls` 的直接 import，改断言 Fetcher 产出已清洗）、`tests/test_refetch.py`（签名/NewsItem 边界）、`tests/test_web_routes.py`（`_run_fetch_url`/`_run_refetch` 去参数；resolver 行为断言归 Task 8）；`tests/test_crawler_stop.py` 的新黑盒用例放 `test_crawler_content_pipeline.py`，旧 stop 用例随旧方法在 Task 9 迁移

**Interfaces:**
- Consumes: Task 1 `clean_url`/新配置键、Task 3/4 `Downloader`/`DownloadRequest`/`DownloadResponse`、Task 5 analyzer 兼容。
- Produces:
  - `news/fetcher/fetcher.py`: `class Fetcher(ABC)` 保持名；属性 `source_id: str`、`source_name: str`、`source_type: str`、`enabled: bool`；抽象方法 `fetch_items(self, limiter: Optional[HostRateLimiter] = None) -> List[NewsItem]`；基类 `@staticmethod _valid(item: NewsItem) -> bool` 做 `url` 非空或（`guid` 非空且 `content` 非空）校验。
  - `news/fetcher/newsnow.py`: `class NewsnowFetcher(Fetcher)` 构造 `(__init__(self, config: dict, source: dict))`；每实例一个平台，保留旧 `NewsFetcher.fetch_data` 重试、同平台 title 合并/ranks/published_date 推导、interval+jitter（经注入 limiter）；输出 `List[NewsItem]`，url 已 `clean_url`。
  - `news/fetcher/rss.py`: `class RssFetcher(Fetcher)` 构造 `(__init__(self, config: dict, feed_cfg: dict, timezone: str = DEFAULT_TIMEZONE))`；每实例一个 feed，保留 `RSSParser`/`fetch_feed` 的 `max_items`/`max_age_days`、inline HTML fallback（无 URL 条目解析 markdown 放 `NewsItem.content`，`guid` 保留），输出 `List[NewsItem]`，url 已 `clean_url`。
  - `news/fetcher/runner.py`: `class HostRateLimiter`（`wait(host, interval_ms, jitter_ratio=0.0) -> None`，per-host 锁 + 单调钟）；`class SourceRunner`（`__init__(self, fetchers: Sequence[Fetcher], source_workers: int = 8, stop_event: Optional[threading.Event] = None)`、`@classmethod from_config(cls, config: dict, stop_event=None) -> "SourceRunner"`、`fetch_all(self) -> List[NewsItem]`：ThreadPoolExecutor 并行 `fetch_items(limiter)`，`as_completed` 后按传入/配置顺序拼接，单源异常捕获日志返回空；线程池调用内创建并 join）。
  - `news/crawler.py`: `fetch_all(self, output_style: OutputStyle, with_content: bool = False) -> dict`（无 `with_image`）；同步 `crawl_cycle` 调 `fetch_all(OutputStyle.POSTGRESQL, True)`、`sync_from_cloud` 调 `enrich_content(article)`、`web/news.py` `_run_fetch_url`/`_run_refetch` 去参数；`enrich_content(self, *items: NewsItem | dict) -> None`（无 with_image，只补正文不 analyze/persist；dict 入口在边界转 `NewsItem`，完成解析后把 `title/content/author/published_at/summary/category/tags` 写回原 dict）；`Crawler.fetch(self, url: str, output_style: OutputStyle, with_content: bool = True) -> None`（入口 `clean_url`，无 `with_image`/`target_storage`）；`_dedup_items_by_url(items: List[NewsItem]) -> List[NewsItem]`、`_filter_existing_content_urls(items: List[NewsItem]) -> List[NewsItem]`；`persist(self, *items, output_style: OutputStyle)` 返回 persist 结果 dict（POSTGRESQL 为 `save_news_data` 的 `{"processed","skipped"}`；其他输出返回 `None` 或空 dict；测试 monkeypatch `persist` 而非虚构 `_persist_article`）；`_get_main_downloader(self) -> Downloader`（惰性，`max_workers`；测试 monkeypatch 点）；`_get_source_runner(self) -> SourceRunner`（测试 monkeypatch 点）；`_dict_to_newsitem(row: dict) -> NewsItem`、`_writeback_newsitem(row: dict, item: NewsItem) -> None`；`_analyze_items`/`_to_newsdata`/`_persist_distilled`/`_persist_embeddings`/`_record_content_fetch_failure`/`_record_image_download_failures` 必须同时支持 `NewsItem` 与 dict 字段读取（analyzer 由 Task 5 支持双类型；`_to_newsdata` 已接收 NewsItem 时直接复用、字段补 tier/priority）。
- 主链路契约（spec §3.6.1，写死）：SourceRunner → 合并去重/filter → 每篇建状态并提交 HTML（`priority` 高）；HTTP 完成 continuation 在同一 worker 线程锁外执行 `Parser.parse(source_id, html, url)`（字段赋值规则沿用现状）→ analyze=True 时 `_analyze_items([item])` → 立即 persist → settled 校验（`processed>0` 或 `article_has_content(url)`）→ PG `_persist_distilled`/`_persist_embeddings`；HTML 失败/解析 None 仍持久化元数据空正文行（HTML 失败非 stop 记 `content_fetch` 失败，解析 None 不记 `failed_tasks`；retry 批次契约归 Task 7）；停止置 `cancelled`、迟到回调丢弃、不 submit、不挂死；返回 `{"total","hotlist","rss","persisted","failed"}`，CI `with_content=False` 保留 `_analyze_items` + SQLite 一次批 persist（`persisted=len(items)`,`failed=0`）且不 import crawl4ai/不建 Downloader。

- [ ] **Step 1: Write failing fetcher/SourceRunner tests**

```python
import threading, time
from news.models import NewsItem
from news.fetcher.fetcher import Fetcher
from news.fetcher.runner import SourceRunner

class FakeFetcher(Fetcher):
    def __init__(self, sid, items, delay=0.0, fail=False):
        self.source_id, self.source_name, self.source_type = sid, sid, "rss"
        self.enabled = True; self._items, self._delay, self._fail = items, delay, fail
    def fetch_items(self, limiter=None):
        time.sleep(self._delay)
        if self._fail: raise RuntimeError("boom")
        return list(self._items)

def test_source_runner_parallel_and_config_order():
    # a 慢、b 快：结果仍按配置顺序 [a, b]，证明不是完成顺序
    a = FakeFetcher("a", [NewsItem(title="A", source_id="a", url="https://e/a")], delay=0.05)
    b = FakeFetcher("b", [NewsItem(title="B", source_id="b", url="https://e/b")])
    out = SourceRunner([a, b], source_workers=2).fetch_all()
    assert [x.source_id for x in out] == ["a", "b"]

def test_source_failure_isolated():
    good = FakeFetcher("a", [NewsItem(title="A", source_id="a", url="https://e/a")])
    bad = FakeFetcher("b", [], fail=True)
    out = SourceRunner([good, bad], source_workers=2).fetch_all()
    assert [x.source_id for x in out] == ["a"]

def test_shared_host_limiter_serializes_same_host_and_parallel_hosts():
    from news.fetcher.runner import HostRateLimiter
    limiter = HostRateLimiter(); starts = []
    def call(host): limiter.wait(host, 40, 0.0); starts.append((host, time.monotonic()))
    ts = [threading.Thread(target=call, args=("api.example.com",)) for _ in range(2)]
    t0 = time.monotonic(); [t.start() for t in ts]; [t.join() for t in ts]
    same = sorted(v for h, v in starts if h == "api.example.com")
    assert same[1] - same[0] >= 0.035
    starts.clear(); t0 = time.monotonic(); ta = threading.Thread(target=call, args=("a.com",)); tb = threading.Thread(target=call, args=("b.com",))
    ta.start(); tb.start(); ta.join(); tb.join()
    assert time.monotonic() - t0 < 0.08  # 不同 host 不互相等待

def test_fetcher_validity_rule():
    assert not Fetcher._valid(NewsItem(title="bad", source_id="x"))
    assert not Fetcher._valid(NewsItem(title="bad-guid", source_id="x", guid="g1"))
    assert Fetcher._valid(NewsItem(title="ok", source_id="x", url="https://e/a"))
    assert Fetcher._valid(NewsItem(title="inline", source_id="x", guid="g1", content="# md"))
```

- [ ] **Step 2: Run failing fetcher tests**

Run: `uv run pytest -q tests/test_source_fetcher.py`
Expected: FAIL — 旧 `Fetcher` 无 `fetch_items`/无 `SourceRunner`。

- [ ] **Step 3: Implement per-source Fetcher + SourceRunner**

按 Interfaces 拆分 `NewsnowFetcher`/`RssFetcher`，保留 `Fetcher` 名称；删除 `normalize_item_urls` 并各 Fetcher 产出前 `clean_url`；输出 `List[NewsItem]`，无效条目过滤日志；`SourceRunner` 并行、配置顺序合并、per-host 限速器、调用内线程池 join；更新 `news/fetcher/__init__.py` 导出。

- [ ] **Step 4: Write failing main pipeline tests**

```python
import threading, time
from news.models import NewsItem
from news.crawler import Crawler, OutputStyle
from news.downloader import DownloadResponse

CFG = {"app": {"timezone": "Asia/Shanghai"}, "crawler": {},
       "storage": {"local": {"data_path": "output"}}}

def test_fast_article_persisted_before_slow(monkeypatch):
    crawler = Crawler(CFG)
    persisted_at = {}
    # monkeypatch _get_source_runner 返回两篇 A/B；_get_main_downloader 的 fake submit
    # 用 Future + Event：A 立即 set_result(DownloadResponse(ok=True, html="<p>x</p>"))，
    # B 挂起；monkeypatch crawler.persist 记录 A/B 写入时间；释放 B 前断言 A 已写入且 B 未写入。

def test_stop_before_submit_no_html_submitted(monkeypatch):
    ev = threading.Event(); ev.set()
    crawler = Crawler(CFG, stop_event=ev)
    class FakeSR:
        def fetch_all(self): return [NewsItem(title="A", source_id="a", url="https://e/a")]
    called = []
    class FakeD:
        def submit(self, req): called.append(req)
    monkeypatch.setattr(crawler, "_get_source_runner", lambda: FakeSR())
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: FakeD())
    res = crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert called == [] and res["persisted"] == 0 and res["failed"] == 0

def test_hotlist_skip_not_settled(monkeypatch):
    # mock save_news_data -> {"processed": 0, "skipped": 1} 且 article_has_content=False；
    # 断言文章不入 persisted 计数（普通批次 failed/重试批次 mark_failure_retried）
```

- [ ] **Step 5: Implement main pipeline rewrite**

在 `Crawler` 改 `fetch_all`/`enrich_content`/`fetch`/`persist`/`_dedup_items_by_url`/`_filter_existing_content_urls` 与 dict↔NewsItem 兼容层；新主链路不再调用旧 `_run_batch_parse`/`_download_and_parse`/`_run_batch_image_download`/旧 crawl4ai 方法（但**本任务保留这些旧方法与 `ImageProcessor` 让旧测试继续绿**，Task 9 统一删除）；实现 `_get_source_runner`、`_get_main_downloader`、批次状态/pending 协议/cancelled/逐篇 continuation persist 与 settled 校验；`_persist_postgresql` 返回 `save_news_data` 结果、`persist` 返回结果；`_analyze_items` 支持 NewsItem/dict 与 analyze 开关；`_dict_to_newsitem`/`_writeback_newsitem` 接入 sync/refetch；`Crawler.fetch` 入口 `clean_url`、保留失败抛异常和派生层顺序。

- [ ] **Step 6: Run main tests and update old crawler tests**

Run: `uv run pytest -q tests/test_source_fetcher.py tests/test_crawler_content_pipeline.py tests/test_crawler_dedup.py tests/test_rss_fetcher.py tests/test_rss_parsing.py tests/test_url_normalize_pipeline.py tests/test_refetch.py tests/test_web_routes.py`
Expected: PASS；`test_crawler_stop.py` 旧方法用例暂保留（Task 9 迁移），新停止黑盒用例放 `test_crawler_content_pipeline.py`；不删覆盖。

- [ ] **Step 7: Commit**

```bash
git add news/fetcher news/crawler.py web/news.py cli/grab.py tests/test_source_fetcher.py tests/test_crawler_content_pipeline.py tests/test_crawler_dedup.py tests/test_rss_fetcher.py tests/test_rss_parsing.py tests/test_url_normalize_pipeline.py tests/test_refetch.py tests/test_web_routes.py
git commit -m "refactor: parallel per-source fetchers and immediate-persist main pipeline"
```

### Task 7: `content_fetch` 重试逐条结算契约

**Files:**
- Modify: `news/crawler.py:1036-1305,1563-1648`（`_record_content_fetch_failure`、`_retry_content_fetch_failures`、`_retry_one_content_fetch`、`_backfill_missing_content_failures`、`retry_failed_tasks`）
- Test: `tests/test_failure_retry.py`（本任务**只负责 content_fetch 重试用例**：628-662 顺序语义、:757-850 backfill/隔离、mock 旧 `_download_and_parse` 全部迁到新主链路/Downloader fake；:951-1000 的 image_download integration 用例归 Task 8）

**Interfaces:**
- Consumes: Task 6 主链路批次（同一下载/解析/即时 persist 流程）、Task 2 `mark_failure_retried(task_id, error=...)`（内部 SQL 绑定 `(error, task_id)`）。
- Produces: `Crawler.retry_failed_tasks() -> dict`（保留现有计数键；`enrich_content` 不再带 with_image；image 段移出）；重试/backfill 批次统一 `analyze=False`；逐条结果 `settled/failed(error)/stopped`；backfill 先 `record_failure("content_fetch", context, max_retry)`。

- [ ] **Step 1: Write failing retry contract tests**

```python
def test_retry_failure_uses_mark_failure_retried_with_error(monkeypatch):
    # fake pg: mark_failure_retried 记录调用；mark_failure_completed 记录；
    # 批次解析失败 -> 断言 mark_failure_retried(task_id, error="No content extracted")
    # 断言 record_failure 未被调用，且 analyze 未被调用

def test_retry_stopped_keeps_pending_and_backfill_records_first():
    # stop 中断 -> mark_failure_completed 未调、mark_failure_retried 未调、persist 未调；
    # backfill 先 record_failure("content_fetch", context, max_retry) 返回 task_id 再进入批次；
    # persist 抛异常 -> 任务保持 pending（不 completed）
    assert completed_calls == [] and retried_calls == [] and persisted == []
```

- [ ] **Step 2: Run test to verify fail**

Run: `uv run pytest -q tests/test_failure_retry.py`
Expected: FAIL — 旧 `retry_failed_tasks` 用 `enrich_content(with_image=True)` 且批量 mark completed、error 未写入。

- [ ] **Step 3: Implement retry contract**

按 spec §3.6.3：`_retry_content_fetch_failures` 取到期任务；`_backfill_missing_content_failures` 先 `record_failure("content_fetch", context, max_retry)` 建 pending 再并入同一批次；批次 `analyze=False`；逐条 settled→`mark_failure_completed`（persist 后），failed→`mark_failure_retried(task_id, error=真实错误)`，stopped/persist 抛异常保持 pending；不调用 `record_failure` 吞 pending；`retry_failed_tasks` 移出 image retry（Task 8 接管）。

- [ ] **Step 4: Run tests and verify pass**

Run: `uv run pytest -q tests/test_failure_retry.py`
Expected: PASS；含 `mark_failure_retried` 持久化 error SQL 用例、persist 后 completed 顺序、analyze=False、backfill 先 record_failure。

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py tests/test_failure_retry.py
git commit -m "fix: content_fetch retry settles each task and persists error"
```

### Task 8: 图片更新 pipeline + web 单趟路径解析

**Files:**
- Modify: `news/crawler.py`（新增 `update_images`、图片批次/单飞/回写/失败记录；移除 `_retry_image_download_failures` 与 `retry_failed_tasks` 的 image_download 重试段；旧 `_run_batch_image_download`/`ImageProcessor` 仍保留到 Task 9 删除）、`web/news.py:52-67`（`_resolve_image_paths`）
- Test: `tests/test_image_update.py`（新增）、`tests/test_web_routes.py`（resolver 用例）、`tests/test_failure_retry.py:951-1000`（image_download 相关 integration 用例迁到新 update_images 契约）

**Interfaces:**
- Consumes: Task 2 Storage 方法、Task 3/4 `Downloader`、Task 6 主链路/`persist` 语义、`_extract_image_urls`。
- Produces: `Crawler.update_images(self, article_urls: Optional[Sequence[str]] = None, force: bool = False, image_storage: Optional[FileStorage] = None) -> dict`，返回 `{"scanned": int, "downloaded": int, "failed": int, "applied": int}`；`Crawler.__init__` 读取 `self.download_images = bool(cfg.get("download_images", True))`（config.py 已解析）；`web/news.py::_resolve_image_paths(content: str, updated_at) -> str`（单趟锚定正则：`news/YYYY-MM-DD/images/...` → `/media/news/...`；legacy 裸 `images/...` → `/media/news/{updated_at日期}/images/...`；远程/`/media/...` 不动、幂等）；`_get_image_downloader(self) -> Downloader`（`image_max_workers`、kind="image"、无 WAF；测试 monkeypatch 点）。
- 契约：`download_images=false` 时 `update_images` 立即返回零计数 dict（无 DB 扫描/请求/失败记录）；扫描 `updated_at >= now - failure_retention_days` 文章，SQL 宽预筛 `content ILIKE '%http%' OR content ILIKE '%<img%' OR content ILIKE '%![%'` + `_extract_image_urls`；`get_pending_failures(task_type="image_download", backoff_base_minutes=self.retry_backoff_base_minutes, limit=self.retry_batch_size)` 取到期任务；到期 pending 用 context target_dir、其余用今天 D；`list_failure_urls("image_download")` 得 blocked 集合，`blocked_urls = pending/failed URL − jobs_by_url`；`article_urls` 指定时只扫描这些文章（`force=True` 跳过 blocked/pending 限制）；单飞 key `(id(storage), target_dir, url)`；保存 `news/{D}/images/xxx`，保存重试 3 次；失败每 key 一次（到期 `mark_failure_retried(error)`，新 URL `record_failure("image_download", context)`）；批次末按文章 `apply_image_updates`（DB 异常不把到期任务标 completed）；stop 中断**完全不 apply**、不标 completed/retried；到期任务 apply 成功后才 `mark_failure_completed`；停后保持 pending。

- [ ] **Step 1: Write failing image update / web path tests**

```python
from types import SimpleNamespace
from web.news import _resolve_image_paths

def test_web_resolve_anchored_single_pass_idempotent():
    md = ("![a](news/2026-12-21/images/a.jpg) ![b](images/old.jpg) "
          "![c](https://cdn/x/images/y.jpg) ![d](/media/news/a.jpg)")
    out = _resolve_image_paths(md, "2026-12-20 10:00:00")
    assert "/media/news/2026-12-21/images/a.jpg" in out
    assert "/media/news/2026-12-20/images/old.jpg" in out
    assert "https://cdn/x/images/y.jpg" in out
    assert "![d](/media/news/a.jpg)" in out
    assert _resolve_image_paths(out, "2026-12-20 10:00:00") == out

def test_update_images_stop_does_not_apply():
    # Event 门控：fake Downloader.submit 返回 pending Future 并 set started；
    # 主线程 wait(started) 后调用 crawler.stop()/stop_event.set()，再 set_result(stopped)；
    # join update_images 线程；fake pg 记录调用
    assert fake_pg.apply_calls == [] and fake_pg.completed_calls == []
    assert result["applied"] == 0
```

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest -q tests/test_image_update.py`
Expected: FAIL — `Crawler.update_images` 不存在 / `_resolve_image_paths` 仍盲替换。

- [ ] **Step 3: Implement image pipeline + web resolver**

在 `Crawler` 实现 `update_images`（`download_images=false` no-op、扫描、blocked、single-flight、保存/失败 continuation、批次末 `apply_image_updates`、stop 语义、`article_urls`/`force`/`image_storage` 目标模式）；删除 `_retry_image_download_failures` 与 `retry_failed_tasks` 的 image 段（旧 `_run_batch_image_download`/`ImageProcessor` 留给 Task 9）；改 `web/news.py::_resolve_image_paths` 单趟锚定正则并更新 `tests/test_web_routes.py`、迁移 `tests/test_failure_retry.py:951-1000` 图片 integration 用例。

- [ ] **Step 4: Run tests and verify pass**

Run: `uv run pytest -q tests/test_image_update.py tests/test_web_routes.py tests/test_failure_retry.py`
Expected: PASS；覆盖 §8.2 图片用例（same URL 2 篇单次下载、blocked−jobs 优先、stop 不 apply、mark completed 顺序、legacy 存在性含 failed_tasks 历史 target_dir、hash 刷新后检索水合、invalid URL 失败）。

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py web/news.py tests/test_image_update.py tests/test_web_routes.py tests/test_failure_retry.py
git commit -m "feat: add lazy image update pipeline and anchored image path resolver"
```

### Task 9: 调用点迁移、daemon `ImageUpdate` job、grab-one 适配与旧实现删除

**Files:**
- Modify: `main.py:74-210`（新增 `ImageUpdate` job 注册/运行：新建 Crawler + try/finally `stop()`）、`cli/grab.py`、`news/crawler.py`（删 `StorageTarget`、`ImageProcessor` 引用、旧 `with_image`/`target_storage`/旧批处理/crawl4ai 方法）、`news/images.py`（删除 `ImageProcessor` 类；扩展名/文件名/保存重试辅助在 Task 8 已迁入新图片 pipeline）
- Modify: `cli/crawl.py` 保持 `with_content=False` 调用；唯一迁移旧测试：`tests/test_main_daemon.py`、`tests/test_daemon_scheduler.py`、`tests/test_crawler_crawl4ai.py`、`tests/test_crawler_stop.py`、`tests/test_crawler_images.py`、`tests/test_cloud_sync.py`、`tests/test_web_routes.py`（Task 6 已改 `web/news.py` 签名调用，本任务不再改 web/news.py）

**Interfaces:**
- Consumes: Task 6 主链路 API、Task 8 `update_images`、Task 2/3/4 Storage/Downloader。
- Produces: `main.py` 模块函数 `_image_update_interval(config: dict) -> Optional[int]`（`crawler.download_images` 为 false 时返回 `None`，否则返回 `int(crawler.image_update_circle)` 默认 60）与 `NewsRadarDaemon._image_update_job(self) -> dict`（每轮新建 `Crawler(self.config, pg_db=self.db, stop_event=self._scheduler.stop_event)`，`try: return await self._scheduler.run_blocking(crawler, crawler.update_images)`，`finally: crawler.stop()`）；注册时 `if interval is None: 不注册`；`cli/grab.py` 保留 Python 参数名 `with_image` 与 CLI flag `--images`：POSTGRESQL 走 `crawler.update_images(article_urls=[clean_url(url)], force=True, image_storage=LocalStorage(...))`；MARKDOWN/HTML 写文件前单篇同步下载并保留相对 `images/xxx`（不写 `image_download` 失败任务）；SQLITE/MARKDOWN/HTML 区分见 spec；`Crawler.crawl_cycle` 调 `fetch_all(OutputStyle.POSTGRESQL, True)`（Task 6 已改）；`news/images.py` 不再导出 `ImageProcessor`。

- [ ] **Step 1: Write failing caller/daemon tests**

```python
import asyncio, inspect
from main import _image_update_interval

@pytest.mark.asyncio
async def test_image_update_job_runs_and_stops_fresh_crawler(monkeypatch):
    from main import NewsRadarDaemon
    # 复用 tests/test_main_daemon.py:_job_daemon 的最小 daemon/scheduler 模式：
    # fake Crawler.update_images 记录调用并返回 {"scanned": 1}；连续 await daemon._image_update_job() 两次
    assert events == ["init", "update", "stop", "init", "update", "stop"]
    assert created[0] is not created[1]
    assert all(cr.stop_tid == cr.update_tid for cr in created)

def test_image_update_not_registered_when_download_images_false():
    assert _image_update_interval({"crawler": {"download_images": False, "image_update_circle": 60}}) is None
    assert _image_update_interval({"crawler": {"download_images": True, "image_update_circle": 20}}) == 20

def test_grab_one_keeps_with_image_flag_and_immediate_call(monkeypatch):
    from cli.grab import grab_one
    assert "with_image" in inspect.signature(grab_one).parameters
    # 用 typer.testing.CliRunner 调 ["grab-one", "https://e.com/a", "-o", "postgresql", "--images"]，
    # monkeypatch Crawler.fetch/update_images，断言 update_images 被立即调用且 article_urls 仅含 clean_url(url)
```

- [ ] **Step 2: Run tests to verify failure**

Run: `uv run pytest -q tests/test_main_daemon.py tests/test_crawler_stop.py tests/test_web_routes.py`
Expected: FAIL — 旧 signature/旧 job/旧 ImageProcessor 引用。

- [ ] **Step 3: Implement caller migrations and cleanup**

更新 `main.py` 实现 `_image_update_interval`/`_image_update_job` 并在启动注册（`download_images=false` 不注册；每轮新建 Crawler + finally stop）；改 `cli/grab.py` 完整恢复 `--images`（参数名保持 `with_image`）按 spec 做 POSTGRESQL `update_images(article_urls=[url], force=True, image_storage=LocalStorage)` 与 MARKDOWN/HTML 写文件前单篇同步下载（相对 `images/xxx`，不写 `image_download` 失败任务）；删除 `StorageTarget`、旧 `with_image`/`target_storage` 分支、`_get_executor`、`_get_image_processor`、旧 `_run_batch_parse`/`_download_and_parse`/`_run_batch_image_download`/旧 crawl4ai 方法与 `ImageProcessor` 类；把 `tests/test_crawler_images.py`/`test_crawler_crawl4ai.py`/`test_crawler_stop.py` 的旧方法断言迁移到新 API/Downloader/update_images（保留覆盖，不删测试意图）；`web/news.py`/`sync_from_cloud`/`crawl_cycle` 调用点已在 Task 6 改，本任务只核验；确保 `cli/crawl.py` 仍 `fetch_all(OutputStyle.SQLITE)` 且默认 `with_content=False`。

- [ ] **Step 4: Run tests and verify pass**

Run: `uv run pytest -q tests/test_main_daemon.py tests/test_daemon_scheduler.py tests/test_crawler_crawl4ai.py tests/test_crawler_stop.py tests/test_crawler_images.py tests/test_cloud_sync.py tests/test_web_routes.py`
Expected: PASS；无 skip/xfail；测试覆盖 stop/close 后不重建资源。

- [ ] **Step 5: Commit**

```bash
git add main.py cli/grab.py cli/crawl.py news/crawler.py news/images.py tests
git commit -m "refactor: wire ImageUpdate job, adapt grab-one images, remove legacy crawler paths"
```

### Task 10: 文档同步与全量验证

**Files:**
- Modify: `docs/crawler.md`、`docs/storage.md:73`、`CLAUDE.md:146-194`（`config/README.md` 四键/48 说明已在 Task 1 完成，本任务只核对）
- Test: 全量单元/定向测试（不新增 skip/xfail）

**Interfaces:**
- Consumes: Tasks 1-9 全部实现。
- Produces: 文档与代码一致（五角色、并行抓源 + 批次合并、即时落库、图片 lazy pipeline、WorkerPool/WAF lane、配置新键、WAF 域名 3→4 含 36kr、`Downloader`/`SourceRunner`/`ImageUpdate` 模块清单、删除 ImageProcessor/两段式旧描述）。

- [ ] **Step 1: Update docs**

按 spec §3.8 同步三份文档；将 `docs/storage.md` 中 ImageProcessor 描述替换为图片 pipeline/`apply_image_updates` 说明；`CLAUDE.md` 更新 crawler/模块/AI 入口描述；核对 `config/README.md` 已有 4 新键与 `max_connections=48`（缺则补正）。

- [ ] **Step 2: Run targeted + full suite**

Run: `uv run pytest -q tests/test_downloader.py tests/test_downloader_waf.py tests/test_source_fetcher.py tests/test_crawler_content_pipeline.py tests/test_storage_image_updates.py tests/test_concurrency_resources.py tests/test_image_update.py tests/test_main_daemon.py tests/test_daemon_scheduler.py tests/test_crawler_stop.py tests/test_crawler_images.py tests/test_crawler_crawl4ai.py tests/test_failure_retry.py tests/test_cloud_sync.py tests/test_url_normalize_pipeline.py tests/test_crawler_dedup.py tests/test_refetch.py tests/test_web_routes.py tests/test_config.py tests/test_rss_fetcher.py tests/test_rss_parsing.py tests/test_parser_*.py tests/parser_sites/`
Expected: PASS（记录跳过/失败，不静默）。
Run: `uv run pytest -q`
Expected: PASS（`pyproject.toml` 默认排除 integration）。

- [ ] **Step 3: Optional integration check**

若本地 PG/MinIO 可用：`uv run pytest -q -m integration`；不可用则明确报告“未验证 integration”。

- [ ] **Step 4: Commit**

```bash
git add docs/crawler.md docs/storage.md CLAUDE.md config/README.md
git commit -m "docs: sync crawler architecture and configuration docs"
```
