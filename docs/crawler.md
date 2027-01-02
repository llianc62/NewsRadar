# Crawler — 新闻爬取管线

五角色分层：**Fetcher（每配置来源一个实例，SourceRunner 并行抓源 + 批次合并）→ Downloader（唯一网络下载入口：WorkerPool + HTTP / WAF 浏览器域名 lane）→ Parser → Storage → Crawler（编排主内容 pipeline 与独立图片更新 pipeline）**。

核心模块：`news/crawler.py`（编排）、`news/fetcher/`（`Fetcher` / `NewsnowFetcher` / `RssFetcher` / `SourceRunner`）、`news/downloader.py`（`Downloader` / `WorkerPool` / WAF lane）。

## 公共 API

| 方法 | 用途 |
|------|------|
| `fetch(url, output_style, with_content=True)` | 单 URL：下载 → 解析 → analyze → 立即落库（入口 `clean_url`；失败抛异常） |
| `fetch_all(output_style, with_content=False)` | 并行抓源 → 合并去重/跳过已有正文 → 主链路（有正文时逐篇即时落库）；返回 `total/hotlist/rss/persisted/failed` |
| `enrich_content(*items)` | 只补正文（`NewsItem` 或 dict 入口，dict 解析后写回字段）；不 analyze、不 persist、不下载图片 |
| `update_images(article_urls=None, force=False, image_storage=None)` | 独立 lazy 图片更新 pipeline（消费 `image_origins` 待下载队列）；返回 `scanned/downloaded/failed/applied` |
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
3. **逐条提交** — 有 URL 的 `NewsItem` 提交 `DownloadRequest(kind="html", priority=PRIORITY_HIGH, type=<初始类型>)` 到主链路 Downloader（`_get_main_downloader()`，`max_workers`）；初始类型由共享 `HostChannelPolicy.is_browser_first(url)` 解析为显式 `"http"` 或 `"browser"`。无 URL 但有 inline content 的条目直接走解析完成后的 analyze/persist。
4. **continuation（在完成下载的 worker 线程、锁外执行）**：
   - HTML 成功 → `Parser.parse(source_id, html, url)` 覆盖标题/摘要/作者/发布时间/分类/tags → `analyze=True` 时 `_analyze_items([item])` → **立即 `persist(item)`**（不等其他下载/图片）。
   - **落库校验（settled）**：`save_news_data` `processed>0` 或回读 `article_has_content(url)` 为真；否则 `failed`（`persist did not write content`，不算 settled）。
   - 成功 settle 后 POSTGRESQL 紧接 `_persist_distilled([item])` / `_persist_embeddings([item])`。
   - **解析质量契约**：`_parse_with_quality` 返回三元组 `(result, error_kind, error)`；判定顺序固定：先 `(result.get("quality") or {}).get("hard_fail")` → `(None, "parse_low_quality", "Low quality content (flags: <flag1, flag2>)")`，再 `result is None / 空 markdown` → `(None, "parse_empty", "No content extracted")`；缺 `quality` 键按通过。三个调用点（`_fetch_parse_item`、`_on_main_download_done`、`enrich_content` 的 `on_done`）均消费 `error_kind` 与 `error`，不硬编码。
   - **ifeng 时间线页兜底**：`ifeng.com` 的 `/loc/timeline/event/<id>`（ishare/PC）服务端 HTML 是空 React 壳，首次解析为空/drop/hard_fail 时由 `news/ifeng_timeline.py` 走 `external-gateway` 时间线 API（`/timeline/front/api/timelines/{id}`）兜底，仅取首页 50 条合成 `<article>` 再进正常解析/质量门；API 失败记 warning 并降级为空结果，沿用原 `parse_empty` → browser 升级路径。
   - **HTTP→browser 升级**：初始 `type=="http"` 的请求遇到 `waf_challenge`、解析空（`parse_empty`）或解析低质量（`parse_low_quality`）时，按五步协议（cond 内标记 host/置 `type="browser"`/`state="wait"`/`pending += 1` → 释放锁 → submit → add_done_callback → 当前回调 finally `pending -= 1`）重新提交 browser；升级判定先于失败记录（不产生 pending 失败行/空正文 persist）。`waf_challenge` 调用 `mark_browser_first` 学习 host；`parse_empty`/`parse_low_quality` 只升级当前 URL 不学习；browser 初始路径不再升级；`browser_start_failed` 清除已学 host。
   - 最终失败：记 `failed_tasks(content_fetch, error=真实错误, error_kind=...)`（`resp.error_kind or "unknown"` / `parse_empty` / `parse_low_quality` / `persist_failed`）；`parse_low_quality` 首次 context 附加 `quality_flags`（从 error 字符串提取，重试路径 `mark_failure_retried` 不改签名、flags 随 error 保留）；仍按现状持久化元数据空正文行（analyze=True 时只算 heat）。
   - persist 抛异常（普通批次）记 `persist_failed`；重试批次保持任务 pending 不消耗重试次数。
5. **pending / stop 协议** — 先持锁 `pending += 1` 再锁外 `submit`；submit 抛异常也走同一完成路径。检测到 `_stopping()` 时置 `cancelled=True`，停止提交剩余条目；迟到回调丢弃（不改 item、不 persist、不记失败、不 submit）；等待循环在 cancelled 后不再等待未完成文章。升级重提交在取消/停止时不再 submit、不污染 host 学习。
6. **返回统计** — `total`（去重/过滤后进入主链路的条数）、`hotlist`、`rss`、`persisted`（settled 通过数）、`failed`（HTML/解析/落库失败数，不含 stopped）；结束后按 `error_kind` 打印一行失败分类计数。
7. **CI `with_content=False`** — 不创建 Downloader / 线程 / 浏览器，不 import crawl4ai；SourceRunner 线程池调用内创建并 join；保留 `_analyze_items`（heat）与单次批 `persist` 行为，返回 `persisted=len(items), failed=0`。

`Crawler.fetch(url, output_style, with_content=True)` 走 `_fetch_parse_item` 同步循环 + 主链路下载器：初始 type → 下载 → 解析/质量门（`parse_low_quality` / `parse_empty`）→ 必要时升级 browser 一次 → 仍失败抛普通异常（`无法提取页面正文内容: <error>`，空 markdown/低质量不返回空正文 item）；`waf_challenge` 学习 host、`browser_start_failed` 清除学到的 host；入口对 URL 调 `clean_url`；持久化 + PG 派生层顺序与现状一致。

`Crawler.enrich_content(*items)` 只做正文补齐（有 URL 且无 content 的条目走 Downloader HTML + Parser）；与主批次同一升级语义（`waf_challenge`/`parse_empty`/`parse_low_quality` 可升级一次 browser；取消/停止后不重提交、不学习 host）；低质量失败首次记录带 `quality_flags`；dict 入口在边界转 `NewsItem` 并写回 `title/content/author/published_at/summary/category/tags`；不 analyze、不 persist、不下载图片。

## Downloader（`news/downloader.py`）

唯一网络下载入口，HTML 与图片共用同一实现类，各自实例/池隔离：

- **主链路 Downloader**（`_get_main_downloader`，`max_workers`，`kind="html"`，共享 `HostChannelPolicy`）。
- **图片 pipeline Downloader**（`_get_image_downloader`，`image_max_workers`，`kind="image"`，只走 HTTP，不参与路由/升级）。

接口与结构：

- `DownloadRequest(url, kind, referer="", priority=0, type="auto")` / `DownloadResponse(ok, error, html, content, content_type, error_kind="")`；`priority` 数值越高越先（HTML `PRIORITY_HIGH`，图片 `PRIORITY_LOW`）；`type` 取 `"auto" | "http" | "browser"`。
- `HostChannelPolicy(seed_domains=_WAF_DOMAINS)`：静态种子 `{"xueqiu.com", "huxiu.com", "juejin.cn", "36kr.com"}`（去一个前导 `www.` 后精确匹配，不扩子域）+ 进程内粘性学习集合（无 TTL、不落库）；方法 `is_browser_first` / `mark_browser_first` / `clear_browser_first` / `lane_key`（锁保护，lane key 与学习键均为规范化 hostname）。daemon 创建并共享给每轮 Crawler 及长驻 Web/batch crawler；未注入时 Crawler 自建。
- `Downloader.resolve_channel(url, kind="html", requested="auto") -> "browser" | "http"`：`kind != "html"` 永远 `"http"`；`requested` 显式值优先；`auto` 查 `HostChannelPolicy`；非法 `requested` 抛 `ValueError`。
- `Downloader.submit(req) -> Future[DownloadResponse]` 不阻塞、无界优先级队列；worker 线程惰性创建（首次真正提交才建线程池/Session）。
- **非法 URL**（非 http/https）：立即返回已完成失败 Future `"invalid url: <url>"`、`error_kind="invalid_url"`；协议相对 `//` 补 `https:`。stop 后立即返回 `"stopped"` / `error_kind="stopped"`。
- **HTTP 通道**：`requests.Session` + `HTTPAdapter` 连接池 ≥ worker 数 + encoding hook；共 3 次尝试（2s/4s 退避，`_sleep_interruptible` 可被 stop 打断）；`stop_event` 置位时在途返回 `"stopped"`。异常按类型分类（`proxy_error`/`invalid_url`/`ssl_eof`/`ssl_error`/`timeout`/`connection_error`/`unknown`），状态码归类 `http_4xx`/`http_5xx`。
  - **WAF 硬信号**：`kind=="html"` 时在 `raise_for_status` 前用 `looks_like_waf_response(status, headers, body)` 检查；2xx 挑战页或 WAF 状态 `{403, 412, 429, 503}` 配合强挑战/anti-bot cookie（`acw_sc__v2`/`__jsluid_s`/`__jsl_clearance`，`acw_tc` 不算）返回 `ok=False, error="WAF challenge detected", error_kind="waf_challenge"`，不进入原地重试（交由 Crawler 升级 browser）；普通 403/404/429 归 `http_4xx`/`http_5xx`。2xx 判据为强组合：挑战标记 + 极短可见文本（<200 字符）或标记位于 title/meta/script；普通长文出现“滑动验证”不判 WAF；`kind=="image"` 不做 WAF 检查。
  - **SSL EOF 新连接重试**：`error_kind=="ssl_eof"` 时下一次尝试换用一次性新建 Session（保留 headers/hook/proxy 配置，用后关闭）并加 0–1s 抖动退避；证书类 `ssl_error` 不换 Session。
  - **代理直连**：`crawler.proxy_bypass_hosts`（默认 `["csrc.gov.cn"]`，加载时规范化）命中 host 及其子域时使用 `requests.Session(trust_env=False)` 直连（同时忽略环境代理/`NO_PROXY`/`REQUESTS_CA_BUNDLE`/`CURL_CA_BUNDLE`/`.netrc`）；其余走普通 Session；`close()` 关闭两者。
- **WAF 浏览器通道**：
  - 每个规范化 host 一条独立 **lane**：独立队列、专用 worker 线程、独立事件循环线程 + `AsyncWebCrawler`（`browser_type="undetected"` + `headless` + 反自动化 args + `max_pages_before_recycle=1` 每页回收并重启浏览器进程，避免复用会话被阿里云 WAF 挑战，代价是每页一次 Chromium 启动）、独立最小间隔（`waf_request_interval` 默认仍 3 秒 + 0–1s 抖动，本轮不调）、独立重试（`max_retry` 默认仍 3 次）、同域名并发 1，不同域名并行。
  - lane 状态 `starting | ready | failed` + `start_error`：启动异常在 lane 线程内捕获并置 `failed`；随后任务立即返回 `"browser lane start failed: <err>"`、`error_kind="browser_start_failed"`（不干等 120s、不误报 `"stopped"`）；只有全局 stop 返回 `"stopped"`。
  - 挑战检测统一走 `looks_like_waf_challenge`（严格判据）；挑战/空 html 返回 `error="WAF challenge detected"`、`error_kind="waf_challenge"`；`arun` 异常或 `result.success=False` 返回 `browser_error`。挑战或导航失败 → 关闭旧浏览器（全新 profile）并重建再试（末次不回收）。阿里云 WAF 按浏览器会话(profile/cookie)拉黑。
  - close 卡住超时 → `_force_stop_crawl4ai_driver` 兜底 `playwright.stop()`，防泄漏 `run-driver` node 进程。
  - 模块顶层不 import crawl4ai（仅 lane 首次使用时惰性 import）；`Crawler.__init__` 不创建 Downloader/线程/浏览器。
- **生命周期**：`stop()` 终态（不 join、唤醒/回收队列任务，stop 后 submit 立即返回 `"stopped"`，不新建线程/浏览器）；`close()` 停止并等待 worker/lane，释放普通与直连 Session；二者幂等、线程安全、不抛异常。

## 图片更新 pipeline（lazy、独立、可关闭）

图片管线基于 `image_origins` 映射表（`original_url_hash → storage_key`，详见 [storage.md](storage.md)）；**图片下载链路不改写 `news_articles.content` / `updated_at` / `news_distilled.content_hash`**（一次性 `migrate-legacy-image-paths` 迁移 CLI 是存量旧正文的例外），正文始终保留远程图片 URL，详情页渲染时再查表替换为本地 `/media/...`。

- **候选登记**：正文写入 PostgreSQL 时（`save_news_data` 每页同一事务、`update_article_content`、`update_article_full`）用共享 `news/image_urls.py` 提取远程图片 URL，幂等 `INSERT INTO image_origins ... ON CONFLICT DO NOTHING`（`storage_key = NULL` 待下载；`referer` 为首次登记文章 URL）。登记与那一页正文 INSERT 同事务提交；登记异常包装为 `ImageOriginRegistrationError` 重抛（不被 `psycopg2.Error` 的 100→10→1 降级吞掉，该页正文一并回滚）。只有本次实际写入正文的行登记（hotlist 旧正文空回填 / RSS 旧正文空回填 / manual 覆盖；RSS 旧正文非空不登记；`skip_existing` 不登记）。
- **首次种子**：`python -m cli backfill-image-origins --days 7` 把近 7 天有正文文章的远程图片 URL 幂等登记进队列（不挂每轮 job）。
- **手动对账**：`python -m cli reconcile-image-origins [--days N]`（默认 7、最小 1）复用 `S3Storage.list_all_keys("news/")` 全量列举，检查 `image_origins.updated_at` 在最近 N 天内的已映射行（`list_mapped_image_origins(days)`）；S3 名单中不存在的行 `clear_missing_image_origins` 回置 `storage_key=NULL`（`updated_at=NOW()`），不立即下载，由下一轮 60 分钟图片 job 重下。`--days` 过滤的是 `updated_at`（最近一次写映射/回置时间），不是图片首次下载时间，更早的老图需传更大的 `--days`。S3 配置缺失/`list_all_keys` 不存在/抛异常/返回 `None` → 打印错误、退出码 1、**不清任何映射**。定时 `update_images` 不做任何 S3 列举/对账。
- **存量旧路径迁移**：`python -m cli migrate-legacy-image-paths [--apply] [--batch-size N] [--limit N]` 一次性把正文旧裸 `images/<file>` 改写为 S3 实际存在的 `news/YYYY-MM-DD/images/<file>`；不传 `--apply` 仅演练（默认 dry-run，不写库）；`--batch-size` 默认 500、每批单事务提交；`--limit` 可小批量验证。日期优先级：文章 `updated_at` 日期、`created_at` 日期、`created_at - 1 天`、`created_at + 1 天`；S3 都不存在的保持原样并报告未解析数。只改 `news_articles.content`、不改 `updated_at`；对改写前后 `content_hash`（`sha256(content[:4000])`）变化的文章，按 `UPDATE news_distilled SET content_hash = %s WHERE url = %s AND content_hash = old_hash` 原子守卫刷新提炼行（不做读时预检，原本 stale 的行不命中）；文章更新带 `content = 旧正文` 乐观锁，读取后被并发改写的跳过并报告冲突数；可重跑幂等（已带日期路径不再改写）。S3 列举失败/无图片对象时不写库并退出码 1。执行 `--apply` 前必须完成 `news_articles`/`news_distilled` 两表备份并验证可恢复（`pg_dump -Fc`、`pg_restore` 到临时库核对行数），并先带 `--limit 500 --apply` 小批量验证再全量执行。

`Crawler.update_images(article_urls=None, force=False, image_storage=None)`（daemon `ImageUpdate` job 每 `crawler.image_update_circle` 分钟调用，独立新建 Crawler + `finally stop()`）：

1. `crawler.download_images=false` 或已 stop：**立即返回零计数**（无 DB 查询/请求/失败记录）。
2. 完整周期轮次（`article_urls is None`）只消费待下载队列，不做任何 S3 列举/对账（丢图检查改由 `python -m cli reconcile-image-origins` 手动触发）。完整轮次忽略 `force=True`（记 warning，不解除 blocked、不重下已映射行）。
3. 完整周期候选：
   - `get_pending_failures(task_type="image_download", limit=retry_batch_size, backoff_base_minutes=retry_backoff_base_minutes)` 取到期任务；`list_failure_contexts("image_download")` 取全部 pending/failed 行；两边 `context.url` 先 `normalize_image_url`（历史未归一化 URL 与归一后的队列行比对）。
   - 非法 URL 的到期任务逐条 `mark_failure_completed`；`get_pending_image_origins()` 取 `storage_key IS NULL` 行，过滤非法 URL 后按 `original_url` 建索引；对全部到期合法 norm 的 hash 去重后调一次 `get_image_origins_by_hashes`。
   - 到期 norm：对应队列行为 pending → 候选；队列行已有 `storage_key` → 这些到期任务逐个 `mark_failure_completed`、不下载；无对应 `image_origins` 行 → 忽略（等 7 天清理）。`blocked = failure 合法 norm − 到期 norm`；pending 行不在 blocked 且未作为到期候选 → 候选。
   - 每个候选携带 `hash`、`original_url`、`referer`（只取行里的 `referer`，空则不发 Referer 头）、`due_ids`、`failure_ids`。
4. 限定轮次（`article_urls` 非 None，grab-one `--images`）：`get_article_contents_by_urls([clean_url(u)...])` → 从已落库 `content` 提取远程 URL → `record_image_urls` 幂等登记 → `get_image_origins_by_hashes` 取候选（`force=False` 丢弃已有 `storage_key` 行；`force=True` 全部保留并重下更新）；不 claim failed_tasks、不算 blocked。
5. **single-flight**：key = `(id(storage), target_dir, canonical_url)`（`target_dir = news/{今天}/images`）；图片 Downloader 提交 `DownloadRequest(kind="image", referer=行 referer, priority=PRIORITY_LOW)`。
6. 成功 → 按 Content-Type/文件名保存（`FileStorage.save` 重试 3 次，间隔 `2**attempt`）：image_origins 链路为 `news/{D}/images/{original_url_hash 前 12 位}_{原文件名}`，旧本地化链路仍为 `news/{D}/images/xxx` → `set_image_origin_storage_key(hash, saved_path)`（写前同事务检查 `storage_key` 撞键并 warning）成功才计 `applied`；随后 `mark_failures_completed(due_ids | failure_ids)`。写映射失败/异常不标 completed、不计 applied。失败 → 到期任务逐个 `mark_failure_retried(task_id, error=真实错误, error_kind=...)`；`due_ids` 与 `failure_ids` 均为空时 `record_failure("image_download", {url: 归一化 URL, article_url: referer, target_dir, error, error_kind}, max_retry)`，`storage_key` 保持 NULL；下载失败透传 `resp.error_kind or "unknown"`，保存失败 `image_save_failed`。
7. **stop 语义**：批次被 stop 中断时不更新映射、不标 completed/retried、不记新失败；已保存文件下次可覆盖（幂等）。
8. 返回四键：`scanned` = 本轮选中候选行数，`downloaded` = 下载保存成功数，`failed` = 下载/保存失败数，`applied` = 成功写入 `storage_key` 行数（≤ downloaded）。
9. 旧函数 `apply_image_updates` / `rewrite_article_image_content` / `_scan_image_articles` / `find_articles_by_image_urls` 保留不删，但不在 `update_images` 调用链上。
10. web `_resolve_image_paths(content, updated_at)` 单趟锚定：`news/YYYY-MM-DD/images/...` → `/media/news/...`；legacy 裸 `images/...` → `/media/news/{updated_at 日期}/images/...`；远程 URL / `//` / `/media/...` 不动，幂等（详情页渲染前还会按 `image_origins` 把已映射远程图替换为 `/media/{storage_key}`，见 [web.md](web.md)）。

## 失败重试系统

`failed_tasks` 表记录失败的 `content_fetch` / `image_download` / `distill` 任务（`max_retry`、`retry_times`，context 含 `error` 与稳定 `error_kind`）。`error_kind` 取值：`waf_challenge`、`ssl_eof`、`ssl_error`、`proxy_error`、`timeout`、`connection_error`、`http_4xx`、`http_5xx`、`parse_empty`、`parse_low_quality`、`browser_error`、`browser_start_failed`、`persist_failed`、`image_save_failed`、`invalid_url`、`backfill_missing`、`stopped`、`unknown`；`parse_low_quality` 首次 context 带 `quality_flags`（list[str]）。指数退避：`get_pending_failures()` 只取距 `last_retry`（新任务取 `created_at`）已过 `retry_backoff_base_minutes * 2^retry_times` 分钟的任务；每轮先 `cleanup_expired_failures(failure_retention_days)` 清理过期任务。统计只覆盖 `content_fetch`/`image_download` 任务行，不记录 RSS/NewsNow 源接口失败，不新增表；`python -m cli fetch-stats [--days N] [--task-type ...]` 只读聚合 source/host/error_kind 的未解决/已完成计数与占比（天数 clamp 到 `[1, failure_retention_days]`，旧记录缺 `error_kind` 记 `legacy`）；`python -m cli parser-audit [--days N]` 只读按源输出 parser 类型/长度/质量 flags 与 `parse_empty`/`parse_low_quality` 未解决/已完成计数（`FIXTURE_TEST_MAP` 维护 source_id→fixture 测试映射，空正文行单列 `empty_content` 不计入指标）。

- **content_fetch 重试契约**（`retry_failed_tasks`，批次 `analyze=False`）：
  - `_retry_content_fetch_failures()` 收集到期 pending 任务为 `(NewsItem, task_id)`（URL 先 `clean_url`；已有正文直接 `mark_failure_completed` 跳过）；`_backfill_missing_content_failures()` 对无正文且无 pending/failed 记录的近期文章先 `record_failure("content_fetch", context, max_retry)` 建 pending（context `error_kind="backfill_missing"`）再返回候选；两者合并进同一主内容批次，与主批次同一 HTTP→browser 升级协议。
  - 逐条结算：`settled`（persist 成功且校验通过）→ `mark_failure_completed`；`failed(error)` → `mark_failure_retried(task_id, error=真实错误, error_kind=...)`（不再调用 `record_failure` 吞 pending 行；`persist did not write content` 同样走 retried，`error_kind="persist_failed"`）；`stopped` 或 persist 抛异常 → 保持 pending 不标 completed/retried。
  - `mark_failure_retried(task_id, error="", error_kind="")` SQL 将 `error` 合并进 `context`；`error_kind` 非空时追加 `|| jsonb_build_object('error_kind', %s)`（参数绑定 `(error, error_kind, task_id)`），为空时只更新 error、不覆盖已有 kind。
  - 批量上限 `retry_batch_size`（默认 200），新任务优先；单条异常只跳过不炸整轮；批次结束打印失败分类计数。
- **image_download 重试**归属 `Crawler.update_images()`（见上）。
- **distill 重试/backfill** 保留在 `retry_failed_tasks()` 末尾（`backend=agent` 回滚态由爬取周期驱动）；批量提炼由 `DistillBatchJob` 驱动。

## 关键词 / 分类

`JiebaAnalyzer` 负责 sentiment / keywords / heat（详见 [analyzer.md](analyzer.md)）；`analyze_lock`/专用单线程 Analyzer worker 保证 agent 后端 `asyncio.run`/ChatOpenAI 并发安全；embedding 客户端调用经实例锁串行。Parser 从页面提取的 `tags` 保留在 `NewsItem.tags`。

## 生命周期与并发安全

- `Crawler.__init__` 不创建线程池/Downloader/浏览器；模块顶层不 import crawl4ai。
- 延迟资源 `_get_pg_db()` / `_get_sqlite_db()` / `_get_analyzer()` / `_get_embedding_client()` double-check 加锁（`get_pg_db` 构造失败不缓存坏对象）；`_get_main_downloader()` / `_get_image_downloader()` 在 `_stop_lock` 下惰性创建，stop 后拒绝新建。
- Downloader 池为 Crawler 级共享；一次 `fetch_all`/`enrich_content`/`fetch`/`update_images` 调用的批次状态只在调用内存在，不挂在 Crawler 全局。
- `stop()` 停止并丢弃 main/image Downloader、sqlite、embedding client、analyzer worker（不碰注入的共享 `pg_db`）；`close()` 等待 Downloader worker 结束并关闭自身资源。
- Daemon `Crawl` / `Sync` / `ImageUpdate` 每轮新建 `Crawler` 并在 `finally` 调 `stop()`；`ImageUpdate` 仅在 `crawler.download_images` 为真时注册（间隔 `image_update_circle`）。Daemon 持有共享 `HostChannelPolicy` 传给每轮 Crawler 及长驻 Web/batch crawler，学习结果跨周期生效。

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
| `waf_request_interval` | 3 | WAF 浏览器 lane 请求最小间隔（秒，+1s 抖动；本轮不调整） |
| `proxy_bypass_hosts` | `["csrc.gov.cn"]` | HTTP 直连主机（含子域，规范化小写/去 www）；命中使用 `trust_env=False` Session，忽略环境代理/NO_PROXY/证书 env/.netrc |
| `retry_backoff_base_minutes` | 60 | 失败重试指数退避基数（分钟，每次翻倍） |
| `retry_batch_size` | 200 | 每轮每类型重试上限 |
| `failure_retention_days` | 7 | failed_tasks 过期清理窗口天数（种子 CLI 默认 `--days 7`） |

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
