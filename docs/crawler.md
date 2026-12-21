# Crawler — 新闻爬取管线

五角色分层：**Fetcher（每配置来源一个实例，SourceRunner 并行抓源 + 批次合并）→ Downloader（唯一网络下载入口：WorkerPool + HTTP / WAF 浏览器域名 lane）→ Parser → Storage → Crawler（编排主内容 pipeline 与独立图片更新 pipeline）**。

核心模块：`news/crawler.py`（编排）、`news/fetcher/`（`Fetcher` / `NewsnowFetcher` / `RssFetcher` / `SourceRunner`）、`news/downloader.py`（`Downloader` / `WorkerPool` / WAF lane）。

## 公共 API

| 方法 | 用途 |
|------|------|
| `fetch(url, output_style, with_content=True)` | 单 URL：下载 → 解析 → analyze → 立即落库（入口 `clean_url`；失败抛异常） |
| `fetch_all(output_style, with_content=False)` | 并行抓源 → 合并去重/跳过已有正文 → 主链路（有正文时逐篇即时落库）；返回 `total/hotlist/rss/persisted/failed` |
| `enrich_content(*items)` | 只补正文（`NewsItem` 或 dict 入口，dict 解析后写回字段）；不 analyze、不 persist、不下载图片 |
| `update_images(article_urls=None, force=False, image_storage=None)` | 独立 lazy 图片更新 pipeline；返回 `scanned/downloaded/failed/applied` |
| `sync_from_cloud()` | 从 S3 下载 SQLite → `enrich_content`（仅正文）→ UPSERT PG |
| `retry_failed_tasks()` | content_fetch 重试/backfill（主链路批次，`analyze=False`）+ distill 重试/backfill |
| `stop()` / `close()` | 终态释放；幂等、线程安全、不抛异常；stop 后不新建 Downloader / 线程 / 浏览器 |

## Fetcher：按源实例 + 并行抓源

- `Fetcher`（`news/fetcher/fetcher.py`）抽象基类：属性 `source_id` / `source_name` / `source_type` / `enabled`；`fetch_items(limiter=None) -> List[NewsItem]`。
  - **有效条件**：`url` 非空，或（`guid` 非空且 `content` 非空）；无效条目在 Fetcher 产出边界过滤并记日志。
  - 输出前对非空 `url` 调 `clean_url`（去跟踪参数）。
- `NewsnowFetcher(config, source)`：一个热榜平台一个实例；保留 `NewsFetcher.fetch_data` 重试，保留同平台 title 合并 / ranks / published_date 推导；经 `HostRateLimiter` 限速（interval ±15% 抖动）。
- `RssFetcher(config, feed_cfg, timezone=...)`：一个 feed 一个实例；保留 `RSSParser` / `fetch_feed` 的 `max_items` / `max_age_days` 与无 URL `<content:encoded>` inline fallback（解析为 markdown 放 `NewsItem.content`、保留 `guid`）；经 `HostRateLimiter` 限速（interval ±20% 抖动）。
- `SourceRunner`（`news/fetcher/runner.py`）：
  - `HostRateLimiter.wait(host, interval_ms, jitter_ratio=0)`：按 hostname 共享（per-host 锁 + 单调钟），同 host 串行保最小间隔、不同 host 并行。
  - `SourceRunner([fetchers], source_workers=8, stop_event=None)` / `from_config(config, stop_event=None)`；`fetch_all()` 在线程池中并行 `fetch_items(limiter)`，全部返回后**按配置顺序合并**（不按完成顺序，保证同优先级去重确定性）；单源异常只记日志返回空；线程池在调用内创建并 join（CI 不残留线程）。
  - 慢源在全部返回前会推迟本轮合并/下载；单源受 timeout × 重试次数 + 退避上界约束。

## 主内容 pipeline（即时落库，不等图片）

`Crawler.fetch_all(output_style, with_content=True)`：

1. **Source** — `_get_source_runner().fetch_all()` 并行抓源 + 配置顺序合并。
2. **Dedup / Skip** — `_dedup_items_by_url()`：有 URL 按清洗后 `url` 去重，source `priority` 最高者胜（同 priority 保留先出现）；无 URL 的 RSS inline 按 `(source_id, guid)` 去重。`_filter_existing_content_urls()`：PG 批量查询跳过已有正文的 URL / `(source_id, guid)`；无 PG 时一次探测失败整批跳过（不逐条重试）。
3. **逐条提交** — 有 URL 的 `NewsItem` 提交 `DownloadRequest(kind="html", priority=PRIORITY_HIGH)` 到主链路 Downloader（`_get_main_downloader()`，`max_workers`）。无 URL 但有 inline content 的条目直接走解析完成后的 analyze/persist。
4. **continuation（在完成下载的 worker 线程、锁外执行）**：
   - HTML 成功 → `Parser.parse(source_id, html, url)` 覆盖标题/摘要/作者/发布时间/分类/tags → `analyze=True` 时 `_analyze_items([item])` → **立即 `persist(item)`**（不等其他下载/图片）。
   - **落库校验（settled）**：`save_news_data` `processed>0` 或回读 `article_has_content(url)` 为真；否则 `failed`（`persist did not write content`，不算 settled）。
   - 成功 settle 后 POSTGRESQL 紧接 `_persist_distilled([item])` / `_persist_embeddings([item])`。
   - HTML 失败：非 stop 记 `failed_tasks(content_fetch, error=真实错误)`；仍按现状持久化元数据空正文行（analyze=True 时只算 heat）。
   - 解析返回 None：记 `failed_tasks(content_fetch, error="No content extracted")`（item 72 口径），仍持久化元数据空正文行。
   - persist 抛异常：记录日志、状态 `failed`，不标成功。
5. **pending / stop 协议** — 先持锁 `pending += 1` 再锁外 `submit`；submit 抛异常也走同一完成路径。检测到 `_stopping()` 时置 `cancelled=True`，停止提交剩余条目；迟到回调丢弃（不改 item、不 persist、不记失败、不 submit）；等待循环在 cancelled 后不再等待未完成文章。
6. **返回统计** — `total`（去重/过滤后进入主链路的条数）、`hotlist`、`rss`、`persisted`（settled 通过数）、`failed`（HTML/解析/落库失败数，不含 stopped）。
7. **CI `with_content=False`** — 不创建 Downloader / 线程 / 浏览器，不 import crawl4ai；SourceRunner 线程池调用内创建并 join；保留 `_analyze_items`（heat）与单次批 `persist` 行为，返回 `persisted=len(items), failed=0`。

`Crawler.fetch(url, output_style, with_content=True)` 走同一 `_fetch_parse_item` + 主链路下载器（WAF 同样经 Downloader lane）；入口对 URL 调 `clean_url`；解析失败/下载失败抛异常；持久化 + PG 派生层顺序与现状一致。

`Crawler.enrich_content(*items)` 只做正文补齐（有 URL 且无 content 的条目走 Downloader HTML + Parser）；dict 入口在边界转 `NewsItem` 并写回 `title/content/author/published_at/summary/category/tags`；不 analyze、不 persist、不下载图片。

## Downloader（`news/downloader.py`）

唯一网络下载入口，HTML 与图片共用同一实现类，各自实例/池隔离：

- **主链路 Downloader**（`_get_main_downloader`，`max_workers`，`kind="html"`，WAF 浏览器通道）。
- **图片 pipeline Downloader**（`_get_image_downloader`，`image_max_workers`，`kind="image"`，只走 HTTP，waf_domains 为空）。

接口与结构：

- `DownloadRequest(url, kind, referer="", priority=0)` / `DownloadResponse(ok, error, html, content, content_type)`；`priority` 数值越高越先（HTML `PRIORITY_HIGH`，图片 `PRIORITY_LOW`）。
- `Downloader.submit(req) -> Future[DownloadResponse]` 不阻塞、无界优先级队列；worker 线程惰性创建（首次真正提交才建线程池/Session）。
- **非法 URL**（非 http/https）：立即返回已完成失败 Future `"invalid url: <url>"`，不发请求；协议相对 `//` 补 `https:`。
- **HTTP 通道**：`requests.Session` + `HTTPAdapter` 连接池 ≥ worker 数 + encoding hook；共 3 次尝试（2s/4s 退避，`_sleep_interruptible` 可被 stop 打断）；`stop_event` 置位时在途返回 `"stopped"`。
- **WAF 浏览器通道**：`resolve_channel(url, kind="html") -> "waf_browser" | "http"` 是唯一路由 seam（`kind="image"` 永远 `"http"`；裸域名集合 `{"xueqiu.com", "huxiu.com", "juejin.cn", "36kr.com"}`，hostname 去 `www.` 匹配，可注入）。
  - 每个 WAF 域名一条独立 **lane**：独立队列、专用 worker 线程、独立事件循环线程 + `AsyncWebCrawler`（`browser_type="undetected"` + `headless` + 反自动化 args）、独立最小间隔（`waf_request_interval` 秒 + 抖动）、独立重试（`max_retry` 次）、同域名并发 1，不同域名并行。
  - lane 状态 `starting | ready | failed` + `start_error`：启动异常在 lane 线程内捕获并置 `failed`；随后任务立即返回 `"browser lane start failed: <err>"`（不干等 120s、不误报 `"stopped"`）；只有全局 stop 返回 `"stopped"`。
  - 挑战检测 `_looks_like_waf_challenge`（前 5000 字符匹配 `_WAF_CHALLENGE_SIGNS`）；导航失败/超时或挑战 → 关闭旧浏览器（全新 profile）并重建再试（末次不回收）。阿里云 WAF 按浏览器会话(profile/cookie)拉黑。
  - close 卡住超时 → `_force_stop_crawl4ai_driver` 兜底 `playwright.stop()`，防泄漏 `run-driver` node 进程。
  - 模块顶层不 import crawl4ai（仅 lane 首次使用时惰性 import）；`Crawler.__init__` 不创建 Downloader/线程/浏览器。
- **生命周期**：`stop()` 终态（不 join、唤醒/回收队列任务，stop 后 submit 立即返回 `"stopped"`，不新建线程/浏览器）；`close()` 停止并等待 worker/lane，释放 Session；二者幂等、线程安全、不抛异常。

## 图片更新 pipeline（lazy、独立、可关闭）

`Crawler.update_images(article_urls=None, force=False, image_storage=None)`（daemon `ImageUpdate` job 每 `crawler.image_update_circle` 分钟调用，独立新建 Crawler + `finally stop()`）：

1. `crawler.download_images=false` 或已 stop：**立即返回零计数**（无 DB 扫描/请求/失败记录），正文保留远程图片 URL。
2. 到期失败任务：`get_pending_failures(task_type="image_download", limit=retry_batch_size, backoff_base_minutes=retry_backoff_base_minutes)` → `jobs_by_url`；`list_failure_urls("image_download")` → 全部 pending/failed URL；`blocked_urls = 全部 URL − jobs_by_url.keys()`（**jobs 优先于 blocked**，未到期/永久失败跳过）。
3. 扫描文章：`updated_at >= NOW() - failure_retention_days` 且 `content ILIKE '%http%' OR ... '%<img%' OR ... '%![%'` 宽预筛 + Python `_extract_image_urls` 精确提取远程图片 URL（本地路径跳过，非法占位符也提交并快速失败记录）。每个 URL 本轮唯一 canonical `target_dir`：到期任务用 context 的 `target_dir`（缺省今天 D），其余用 `news/{D}/images`。`article_urls` 指定时只扫描/处理指定文章（grab-one 立即调用）；`force=True` 跳过 blocked/pending 限制与 due 领取。
4. **single-flight**：key = `(id(storage), target_dir, url)`；同一 URL 下载+保存只做一次，多篇引用共享结果。图片 Downloader 提交 `DownloadRequest(kind="image", referer=文章 URL, priority=PRIORITY_LOW)`。
5. continuation：下载成功 → 按 Content-Type/文件名保存（`news/{D}/images/xxx`，`FileStorage.save` 重试 3 次，间隔 `2**attempt`）→ 得到 `saved_path`。失败每 key 一次：到期任务 `mark_failure_retried(task_id, error=真实错误)`；新 URL `record_failure("image_download", {url, target_dir, article_url})`。
6. 批次末按文章汇总 `mapping {old_url: saved_path}`（成功 URL 按长度降序避免前缀误替换）调用 `PostgreSQL.apply_image_updates(article_id, mapping, storage)`（单事务 `SELECT ... FOR UPDATE`；单趟锚定路径 `images/` / `news/YYYY-MM-DD/images/`；legacy 裸路径按候选日期 + `FileStorage.exists` 归一，找不到保留不更新 `updated_at`；同事务刷新 `news_distilled.content_hash`）。到期任务引用文章用一次批量 `find_articles_by_image_urls(urls)` 取。
7. 到期任务成功 URL 在对应文章 apply 成功后才 `mark_failure_completed`；apply 失败保持 pending 下轮重扫；新 URL 成功不写任务。
8. **stop 语义**：批次被 stop 中断时**完全不 apply**（不写 DB、不标 completed/retried、不记新失败）；到期任务保持 pending，新 URL 下次扫描再处理；已保存文件下次可覆盖（幂等）。
9. web `_resolve_image_paths(content, updated_at)` 单趟锚定：`news/YYYY-MM-DD/images/...` → `/media/news/...`；legacy 裸 `images/...` → `/media/news/{updated_at 日期}/images/...`；远程 URL / `//` / `/media/...` 不动，幂等。

## 失败重试系统

`failed_tasks` 表记录失败的 `content_fetch` / `image_download` / `distill` 任务（`max_retry`、`retry_times`、context 含 `error`）。指数退避：`get_pending_failures()` 只取距 `last_retry`（新任务取 `created_at`）已过 `retry_backoff_base_minutes * 2^retry_times` 分钟的任务；每轮先 `cleanup_expired_failures(failure_retention_days)` 清理过期任务。

- **content_fetch 重试契约**（`retry_failed_tasks`，批次 `analyze=False`）：
  - `_retry_content_fetch_failures()` 收集到期 pending 任务为 `(NewsItem, task_id)`（URL 先 `clean_url`；已有正文直接 `mark_failure_completed` 跳过）；`_backfill_missing_content_failures()` 对无正文且无 pending/failed 记录的近期文章先 `record_failure("content_fetch", context, max_retry)` 建 pending 再返回候选；两者合并进同一主内容批次。
  - 逐条结算：`settled`（persist 成功且校验通过）→ `mark_failure_completed`；`failed(error)` → `mark_failure_retried(task_id, error=真实错误)`（不再调用 `record_failure` 吞 pending 行；`persist did not write content` 同样走 retried）；`stopped` 或 persist 抛异常 → 保持 pending 不标 completed/retried。
  - `mark_failure_retried` SQL 将 `error` 写入 `context`（`context = COALESCE(context,'{}'::jsonb) || jsonb_build_object('error', %s)`，参数绑定 `(error, task_id)`）。
  - 批量上限 `retry_batch_size`（默认 200），新任务优先；单条异常只跳过不炸整轮。
- **image_download 重试**归属 `Crawler.update_images()`（见上）。
- **distill 重试/backfill** 保留在 `retry_failed_tasks()` 末尾（`backend=agent` 回滚态由爬取周期驱动）；批量提炼由 `DistillBatchJob` 驱动。

## 关键词 / 分类

`JiebaAnalyzer` 负责 sentiment / keywords / heat（详见 [analyzer.md](analyzer.md)）；`analyze_lock`/专用单线程 Analyzer worker 保证 agent 后端 `asyncio.run`/ChatOpenAI 并发安全；embedding 客户端调用经实例锁串行。Parser 从页面提取的 `tags` 保留在 `NewsItem.tags`。

## 生命周期与并发安全

- `Crawler.__init__` 不创建线程池/Downloader/浏览器；模块顶层不 import crawl4ai。
- 延迟资源 `_get_pg_db()` / `_get_sqlite_db()` / `_get_analyzer()` / `_get_embedding_client()` double-check 加锁（`get_pg_db` 构造失败不缓存坏对象）；`_get_main_downloader()` / `_get_image_downloader()` 在 `_stop_lock` 下惰性创建，stop 后拒绝新建。
- Downloader 池为 Crawler 级共享；一次 `fetch_all`/`enrich_content`/`fetch`/`update_images` 调用的批次状态只在调用内存在，不挂在 Crawler 全局。
- `stop()` 停止并丢弃 main/image Downloader、sqlite、embedding client、analyzer worker（不碰注入的共享 `pg_db`）；`close()` 等待 Downloader worker 结束并关闭自身资源。
- Daemon `Crawl` / `Sync` / `ImageUpdate` 每轮新建 `Crawler` 并在 `finally` 调 `stop()`；`ImageUpdate` 仅在 `crawler.download_images` 为真时注册（间隔 `image_update_circle`）。

### 相关配置（`config.yaml` → `crawler`）

| 键 | 默认 | 说明 |
|----|------|------|
| `timeout` | 30 | 单请求超时（秒） |
| `max_retry` | 3 | HTML 失败重试 max / 失败任务最大重试次数 |
| `max_workers` | 8（yaml 20） | 主链路 HTML WorkerPool 线程数 |
| `source_workers` | 8 | 并行抓源线程池大小（<1 钳 1） |
| `image_max_workers` | 16 | 图片更新 pipeline HTTP worker 数（<1 钳 1） |
| `download_images` | true | 图片更新 pipeline 开关 |
| `image_update_circle` | 60 | ImageUpdate job 调度间隔（分钟） |
| `waf_request_interval` | 3 | WAF 浏览器 lane 请求最小间隔（秒，+1s 抖动） |
| `retry_backoff_base_minutes` | 60 | 失败重试指数退避基数（分钟，每次翻倍） |
| `retry_batch_size` | 200 | 每轮每类型重试上限 |
| `failure_retention_days` | 7 | failed_tasks 过期清理 + 图片扫描窗口天数 |

`postgresql.max_connections` 默认 48（主链路 20 + 图片 16 + 余量 12）。

## 关键文件

| 文件 | 用途 |
|------|------|
| `news/crawler.py` | `Crawler` 编排：主内容 pipeline + 图片更新 pipeline + 重试 |
| `news/fetcher/fetcher.py` | `Fetcher` ABC + `_valid` 校验 |
| `news/fetcher/newsnow.py` | `NewsFetcher` 客户端 + `NewsnowFetcher`（单平台实例） |
| `news/fetcher/rss.py` | `RSSParser` / `ParsedRSSItem` / `RssFetcher`（单 feed 实例） |
| `news/fetcher/runner.py` | `HostRateLimiter` + `SourceRunner`（并行抓源、配置顺序合并） |
| `news/downloader.py` | `Downloader` WorkerPool（HTTP 通道 + WAF 域名浏览器 lane） |
| `news/models.py` | `NewsItem` / `NewsData` dataclass |
| `news/analyzer/` | `Analyzer` / `JiebaAnalyzer` / `AgentAnalyzer` |
| `news/parser/` | `HtmlParser` + Registry + 站点解析器 |
| `news/notifier.py` | HTML report + SMTP email |
| `news/constants.py` | Tier 标签/颜色、来源类型、情感阈值 |
| `utils.py` | 时间格式化、`clean_url()`、`http_get_with_retry` |
