# 2026-12-21 下载器统一抽象与抓取下载管线并发重构（设计文档 v8）

状态：v8 按主人 2026-12-21 文档评论折入命名与适配修正：统一数据结构改复用现有 `Fetcher`/`NewsItem`（不改名、不新增类）；补 `normalize_item_urls` 删除影响说明、慢源对批次合并的影响上界、`cli/grab.py --images` 保留并适配立即下载。v7 的并行抓源 + 批次合并、即时落库、图片独立 pipeline、WorkerPool/WAF lane 等设计不变。WAF 自适应降级识别另送 CTO 评估（未纳入 v8）。待 CTO 复核 → 待主人批准
关联 item：[73 · NewsRadar 下载器统一抽象与抓取下载管线并发重构](item:73)（前置：[72](item:72)、相关：[66](item:66)、[74](item:74)、[75](item:75)）

修订记录（v8，2026-12-21 主人文档评论）：`SourceFetcher` 名字不改，继续用现有基类 `Fetcher`（子类 `NewsnowFetcher`/`RssFetcher` 一个来源一个实例）；`SourceItem` 不新增，复用现有 `NewsItem` dataclass 作全链路统一结构（校验放 Fetcher 产出边界）；补 `normalize_item_urls` 删除影响（清洗迁入 Fetcher 产出前，其余直接入口继续 `clean_url`）；补慢源影响（合并等待最慢源，受单源 timeout×3+退避上界约束；超时/失败返回空）；`cli/grab.py --images` 保留并用单篇立即更新适配（DB 单篇 `update_images(article_urls=[url], force=True)`，MARKDOWN/HTML 保留 `images/xxx` 相对路径）；WAF 域名自动识别/降级方案另送 CTO 评估，§9 删除 grab --images 待确认项并重编号为 8 项。
修订记录（v7，2026-12-21 主人决定）：去掉 fetcher 与 downloader 之间的 channel 生产消费模式——`Fetcher` 在 `source_workers` 线程池并行抓取，全部返回后按配置顺序合并，沿用现有 `_dedup_items_by_url`（source priority 最高）与 `_filter_existing_content_urls`，再逐条提交主链路 WorkerPool，文章完成即 analyze+persist；删除 `item_channel`/ingest consumer/在途准入/背压/异常收尾样板与 first-seen 语义变化。
修订记录（v6，2026-12-21 主人最终决定）：撤销 v5 的“去掉 guid、URL 唯一、无 URL 丢弃”决定——RSS 存在无 `<link>` 但把正文放在 `<content:encoded>` 的条目，保留统一数据结构透传 `guid`/`content`；`url` 可为空，此时身份为 `(source_id,guid)`；RSS inline fallback 保留（无 URL 条目跳过 HTML 下载直接用 inline 正文入库）；Storage 保持现状唯一键（hotlist `url`、rss `(source_id,guid)`、manual `(source_id,url)`），删除 URL 唯一迁移/去重/备份要求；其余 v5 已过 CTO 的评审内容（hash、连接池、锚定路径、analyzer、重试契约、图片 pipeline 等）不变。
修订记录（v5，2026-12-21）：折入 CTO v4 评审全部阻塞/重要/建议——图片回写同事务刷新 `news_distilled.content_hash`；PG 连接池预算 10→48 + `_get_pg_db` 加锁；单趟锚定路径解析/归一（含 legacy 存在性校验与未解析不更新 updated_at）；analyzer/embedding 一次性初始化 + agent 后端专用单线程 Analyzer 防跨 loop；重试 analyze 标志写死；settled 需落库校验（热榜 skipped 不算 settled）；`mark_failure_retried` 持久化 error；blocked URL 数据源；ImageUpdate stop 不 apply；apply_image_updates SELECT FOR UPDATE；SourceRunner per-host 共享限速器与既有合并/age 语义；CI 约束修正；图片 URL 批量查询；WAF lane 启动错误容器；in-flight 准入背压；删除清单/锚点/文档同步/返回统计/异常收尾等补齐。另按主人 2026-12-21 追加决定：NewsItem 去掉 `guid` 与 `content`，`clean_url` 后的 `url` 是唯一标识，源条目无 URL 直接丢弃（不再支持无 link 的 RSS inline fallback）；Storage 唯一键统一到 URL（存量迁移）。
修订记录（v4，2026-12-21 主人文档评论）：角色 `Source` 改名 `Fetcher` 并定义 `NewsItem` 数据结构（§3.4）；主链路正文解析后立即 persist，不再等待图片；图片下载移出主链路，成为独立、lazy、可关闭的 image update pipeline（§3.6.4）；新闻源改为并行增量 channel：各源产出即入队，下游 worker 从队列逐条取（§3.4）；相应更新目标/角色/图/配置/边界/验证/取舍。
修订记录（v4 builder check 后补齐）：图片采用**带日期的存储相对路径** `news/{D}/images/xxx`（web 直解，解耦 updated_at，跨天/多批可混），批次末按文章 `apply_image_updates`（长度降序 + legacy 归一）；失败条目（HTML 失败/解析 None）仍持久化元数据空正文行（parse None 不记 failed_tasks，与现状一致）；`update_images` 每 URL 唯一 canonical target_dir + `blocked_urls` 跳过未到期/永久失败；扫描窗口按 `updated_at`；`enrich_content` 明确不做 analyze/persist。
修订记录（v3）：按主人决定采用并发工作模型 C（文章状态机 + WorkerPool + 本地 continuation）——§3.5.0、§4；五角色/两通道/按域名 lane 不变。
修订记录（v2）：按 CTO 首轮意见折入（重试逐条结算、图片下载+保存 single-flight、pending 协议、派发配额、config 白名单、CI 约束、派生层、文档同步、验证命令、RSS inline 条目、clean_url 实际语义、ImageProcessor 细节、回调锁规则等）。

## 1. 背景与痛点

NewsRadar 当前抓取管线 `fetch_all → enrich_content → analyze → persist` 中，正文与图片走两套串行衔接的实现：

- 普通 HTTP 请求、WAF 浏览器请求、图片下载、失败重试的策略散落在 `news/crawler.py`（`_run_batch_parse`、`_download_and_parse`、`_download_with_crawl4ai`、`_run_batch_image_download`、`_retry_*`）、`news/images.py`（`ImageProcessor`）和 `utils.py`（`http_get_with_retry`）里，各自建线程池、各自管重试/退避/限频。
- **主链路等图片**：`enrich_content` 先等全部正文 HTML 下载解析完（`_run_batch_parse` 的 `wait` 循环），再下全部图片（`_run_batch_image_download`），最后才 `persist`；图片下载慢会拖住文章可阅读时间，且无法单独关闭图片下载。
- **来源批量收集**：`NewsnowFetcher.fetch()` / `RssFetcher.fetch()` 先把所有平台/feed 全部抓完返回 list，下游才开始去重和下载；一个慢源拖住全部文章进入 pipeline。
- WAF 站点（xueqiu/huxiu/juejin/36kr）共用一个 `AsyncWebCrawler` + 全局 `_crawl4ai_arun_lock` + 全局 3s 间隔；任一篇失败重试回收浏览器会阻塞所有 WAF 站点。
- 失败重试 `retry_failed_tasks` 排在 `fetch_all` 之后；content/image 重试均逐条串行；列表阶段 10 个平台 + 15 个 feed 串行（默认 1s 间隔）。

实测证据（2026-12-21 daemon 日志与 PostgreSQL）：

- `Phase 1 done` 在 197–438s 完成 64–411 篇；慢尾部主要是 WAF 重试与浏览器回收。
- 每轮数十次 `crawl4ai WAF challenge ... recycling browser (3/3)`。
- 近 7 天 108 篇空正文（cls-depth 59、cls-hot 25、huxiu 16 等）；10:47/11:47/12:47 三轮 `Lazy retry: content_retried=102/100/96` 全部 success，并各重下 219/163/156 张图片后丢弃（热榜 `ON CONFLICT DO NOTHING` 导致，单独由 item 72 跟踪）。

主人 2026-12-21 文档评论定的方向（v4 依据）：

1. 角色叫 **Fetcher**，并明确其产出数据结构（不再是含糊的 dict/“Source”）。
2. **正文解析完立即落库，不等图片**；图片下载是 update 操作、lazy 操作，是跳出主 pipeline 的额外 pipeline，可关闭（关闭时正文保留原始网络图片地址）。
3. 新闻源并行抓取（v4 原定并行增量 channel；v7 主人改定去掉 channel）：**并行抓源 + 批次合并**——各源在线程池里并行抓取，全部返回后按配置顺序合并，沿用现有去重与已有正文过滤，再逐条交给下游 WorkerPool；下游不关心条目来自哪个源。
4. （最终决定，v6）**保留 guid 与无 URL inline 透传**：RSS 可能没有 `<link>` 而把正文放在 `<content:encoded>`；保留统一数据结构里的 `guid` 与 `content` 字段；无 link 条目 `url` 为空，不能用 url 唯一，沿用 `(source_id,guid)` 唯一；有 URL 的条目仍以清洗后的 `url` 为抓取入口与热榜唯一键。

## 2. 目标 / 非目标 / anti-goals

### 目标

1. **角色与命名**：五个角色为 **Fetcher、Downloader、Parser、Storage、Crawler（编排）**。`Fetcher` 是取列表来源的统一抽象：一个配置来源（一个热榜平台或一个 RSS feed）对应一个 `Fetcher` 实例，产出统一的 `NewsItem`（schema 见 §3.4，含 `guid` 与 inline `content`）；有 URL 时 `clean_url` 后的 `url` 是抓取入口与热榜唯一键，无 URL 的 RSS inline 条目以 `(source_id, guid)` 唯一；产出前对非空 URL 调 `clean_url`；删除 `normalize_item_urls`；`utils.normalize_url` 仅在保留行为不变前提下改名 `clean_url`。无 URL 且无 `content`/`guid` 的无效条目丢弃并记日志；Storage 唯一键保持现状（hotlist `url`、rss `(source_id,guid)`、manual `(source_id,url)`），不做 URL 唯一迁移。不设独立 URL 清洗角色。
2. **Fetcher 并行抓源 + 批次合并（§3.4）**：所有启用 Fetcher 在 `source_workers`（默认 8）线程池里并行运行 `fetch_items()`；全部返回后按配置顺序合并成一个列表，沿用现有 `_dedup_items_by_url`（source priority 最高；无 URL 按 `(source_id,guid)`）与 `_filter_existing_content_urls`，再逐条提交主链路 WorkerPool。保留每 host 最小请求间隔 + 抖动、单源失败隔离；无 channel、无流式交接。
3. **主链路正文即时落库（§3.6.1）**：主内容 pipeline 为 SourceRunner 并行抓源 → 合并去重/跳过已有正文 → 逐条提交 WorkerPool 下载 HTML → `Parser.parse` → analyze → **立即 persist 该文章**；**主链路不下载图片、不等待图片**。文章可读时间只取决于正文下载+解析+落库。
4. **图片更新 pipeline 独立、lazy、可选（§3.6.4）**：图片下载从主 pipeline 完全拆出，作为 `Crawler.update_images()` / daemon `ImageUpdate` job 独立运行；`crawler.download_images`（默认 true）可关闭——关闭时不发起任何图片下载、不记图片失败，正文保留原始远程图片 URL（浏览器直接加载远程图）。开启时图片 pipeline 扫描近期文章中的远程图片 URL（按 `updated_at` 窗口），每个 URL 唯一 target_dir + single-flight（下载+保存只一次），批次末按文章汇总应用替换：写入**带日期的存储相对路径** `news/{D}/images/xxx`（web 直接按路径解析，不依赖 updated_at；可混合多天图片），失败记 `image_download` 失败任务并按现有退避重试。
5. **并发工作模型 C（主人已定，§3.5.0）**：Downloader 内为共享 `WorkerPool` 并发工作模型；**仅网络 I/O 拆为原子工作项**（`html`、`image`），解析、图片保存、markdown 更新/URL 替换、DB 更新是 continuation（在完成下载的同一 worker 线程、释放锁后执行，不单独入队）；文章状态机管 pending；不做通用 DAG，不引入 Celery/RQ/Ray/Prefect 等外部任务框架。主链路与图片 pipeline 各自持有一个 Downloader 实例（同一实现类），各自池隔离：主链路 `max_workers`（config.yaml 20）跑 HTML；图片 pipeline `image_max_workers`（默认 16）跑图片。
6. **WAF 浏览器通道**：主链路 Downloader 中每个 WAF 域名（xueqiu/huxiu/juejin/36kr）一条独立 lane（并发固定 1、`waf_request_interval=3s` + 抖动、独立 `AsyncWebCrawler`、挑战时回收重建、保留 `_force_stop_crawl4ai_driver` 兜底）；域名之间互不阻塞，无全局 arun 锁；lane 启动失败返回真实错误并记失败任务，只有真正停止才返回 `"stopped"`；图片只走 HTTP 通道，不启动浏览器。
7. **生命周期兼容 item 68**：daemon 的 crawl / sync / 新增 ImageUpdate 每个 job 每轮新建 `Crawler` 并释放；`Downloader` 随 Crawler 创建/stop/close；stop 为终态，stop 后不新建线程池/浏览器/lane；不泄漏。
8. **失败语义与重试契约（§3.6.3）**：`failed_tasks` 表结构不变。content_fetch 重试的 settled = 正文解析成功且 persist 成功（不要求图片）；只有 settled 且 persist 成功才 `mark_failure_completed`；failed 用 `mark_failure_retried(task_id, error=真实错误)`（不得用 `record_failure` 吞掉 pending 行）；stopped 保持 pending 不落库不标完成；backfill 先 `record_failure` 建 pending 再进同一契约。image_download 失败与重试归属图片 pipeline（同一 `failed_tasks` 表与退避语义）。
9. **输出语义**：正文 markdown、标题覆盖、author/published_at/summary/category/tags 赋值规则不变；图片更新前正文保留原始远程图片 URL，更新后替换为带日期的存储相对路径 `news/{D}/images/xxx`（web `_resolve_image_paths` 先直解 `news/YYYY-MM-DD/images/...` → `/media/...`，再兼容旧 `images/xxx` 按 `updated_at` 日期解析）；没有图片内容时失败条目仍按现状持久化元数据行（content 为空）；POSTGRESQL 模式下 `_persist_distilled` / `_persist_embeddings` 保留（随文章 persist 后执行）；图片更新在 `apply_image_updates` 同事务刷新 `news_distilled.content_hash` 防提炼行失配；`fetch()` 失败抛异常语义保留。
10. **批次隔离**：一次 `fetch_all`/`enrich_content`/`fetch` 调用是一个主内容批次；一次 `update_images()` 调用是一个图片更新批次；状态只属该批次，调用结束释放；同一 Crawler 可被并发调用，批次互不串扰，不在常驻 Crawler 上累积缓存。
11. **CI 安全**：CI 模式（`cli/crawl.py:46` `fetch_all(OutputStyle.SQLITE)`，默认 `with_content=False`）只取列表不下载；`Crawler` 构造、`fetch_all` 默认路径以及 `download_images=false` 时不 import crawl4ai、不创建 Downloader/浏览器线程（SourceRunner 线程池批内创建并 join）；保留 `_analyze_items` 与 SQLite 一次批 persist 的 CI 行为；已有正文过滤的 PG 存在性查询在无 PG 时一次探测失败即整批跳过（不逐条重试）；`fetch_all` 签名默认值不变。
12. **文档同步（§3.8）**：`docs/crawler.md`、`docs/storage.md`、`CLAUDE.md`、`config/README.md` 同步新结构/命名/配置，修正 WAF 域名 3→4。

### 非目标

- 不修解析质量、站点 parser 覆盖、丢图、脏图片 URL 过滤（item 74）；不改 `ClsParser` 门槛（item 66）。
- 不修热榜空正文死循环、upsert 冲突策略（item 72）；本稿只定重试批次的结算契约。
- 不治理 WAF/SSL/代理失败根因，不改 WAF 域名名单（item 75）。
- 不改 `Parser`（`HtmlParser`+registry）解析逻辑、`FileStorage`/S3 存储实现（新增 `exists` 检查除外）、PostgreSQL/SQLite schema（仅新增 Storage 方法，不做唯一键迁移）、web API 路径（仅 `_resolve_image_paths` 单趟锚定修正）、前端、analyzer/提炼算法。
- 不做全量 asyncio/aiohttp 重写；HTTP 通道仍 requests 线程池。
- 不引入分布式任务队列/DAG 框架（Celery/RQ/Dramatiq/Ray/Dask/Prefect/Airflow/Dagster）；不把 crawl4ai `arun_many` 当统一任务模型（仅 WAF 浏览器通道实现）。
- 不新增新闻源类型、不改源列表配置。
- 不改 `clean_url` 清洗结果（含无 query 时保留 fragment 的实际行为），只改名与调用点搬移。
- 不清理 web/batch 常驻 Crawler 关机不调 `stop()` 的既有问题（列为待主人复核 §9）。
- 不改变主链路正文下载 + 解析 + 落库的先后元数据结果；不把图片下载改回主链路等待。

### anti-goals（技术上做到也算失败）

- 主链路 persist 仍等待图片下载或任何图片任务；关闭 `download_images` 时仍发起图片请求/写 `image_download` 失败/启动图片 job。
- 文章在图片下载完成前不可读（媒体已返回 200 但正文未落库）。
- 图片更新后 web 页面图片 404：新旧路径解析混用出错、跨天/多批次图片日期对不上、或同一 URL 只更新部分引用文章。
- Fetcher 退化为串行抓源（hotlist 与 RSS 串行、同类型源串行）；一个源失败导致其他源条目丢失；同 host 不遵守最小间隔；合并顺序不确定导致同优先级去重结果漂移。
- 每轮结束线程/浏览器/事件循环不释放或随轮次增长（item 68 复现）；`stop()`/`close()` 后仍新建线程池/浏览器/lane。
- WAF 站点成功率下降或触犯频控；WAF lane 并发被提高或间隔被缩短。
- HTML 任务被图片任务挤占/饿死（主链路与图片 pipeline 池必须隔离）。
- 任何文章 pending 永不为 0/挂死；停止后迟到回调仍改 item 或发起新 submit。
- 单任务/回调异常中断其他任务或丢失败记录；回调抛异常导致文章不结算。
- 同一更新批次同一图片 URL 被下载两次或保存两次；single-flight 在保存落定前移除导致重复下载。
- 重试批次 stop 打断后仍 persist 未结算的空正文或对未落库条目标 completed；失败重试路径用 `record_failure` 吞 row。
- 落库内容与现状语义不一致（标题覆盖、图片路径替换、元数据、空正文行为、派生层缺失）。
- `Crawler` 构造/CI 只取列表路径 import crawl4ai、创建线程或浏览器。
- lane 启动失败被误报为 `"stopped"` 而不记失败；回收丢 `_force_stop_crawl4ai_driver` 兜底导致 node driver 泄漏。
- `clean_url`/URL 清洗结果或去重语义与现状不符（改名除外；跨源同 URL 仍按 source priority 最高保留，同 priority 保留配置顺序在前者）。

## 3. 总体技术结构

### 3.1 角色

| 角色 | 职责 | 现状对应 | 变化 |
|---|---|---|---|
| **Fetcher** | 一个配置来源（热榜平台 / RSS feed）一个实例；`fetch_items()` 返回 `List[NewsItem]`（URL 已 `clean_url`）；由 SourceRunner 并行抓取并按配置顺序合并 | `news/fetcher/newsnow.py`、`rss.py`、`fetcher.py` | 基类 `Fetcher` 名称不变；`NewsnowFetcher`/`RssFetcher` 改为按源实例（一个源一个）；复用现有 `NewsItem`；并行抓源 + 批次合并；`normalize_item_urls` 移除 |
| **Downloader** | 唯一网络下载入口（HTML 与图片共用同一实现类，各自实例/池）；内部两层：**WorkerPool 并发工作模型** + 通道策略（HTTP / WAF 浏览器 lane、域名路由、限频、重试、Referer） | `_download_with_crawl4ai`、`_download_and_parse` 下载部分、`ImageProcessor` 下载部分、`http_get_with_retry` | **新增** `news/downloader.py`（单文件，不新增角色/包） |
| **Parser** | HTML → Markdown + 元数据 | `news/parser/*` | 不变 |
| **Storage** | 图片/S3/本地存储、文章 DB、失败任务表 | `storage/*`、`failed_tasks` | 新增 `apply_image_updates(article_id, mapping, image_storage)`：单事务 `SELECT FOR UPDATE` + 锚定 legacy 归一（存在性校验）+ old_url 长度降序替换 + 同事务刷新 `news_distilled.content_hash` + 条件更新 `updated_at`；新增 `list_failure_urls`/`find_articles_by_image_urls`/`FileStorage.exists`；现有唯一键（hotlist `url`、rss `(source_id,guid)`、manual `(source_id,url)`）保持现状不做迁移；`update_article_image_url` 保留兼容 |
| **Crawler（编排）** | 主内容 pipeline（并行抓源 → 合并去重/跳过已有正文 → 文章状态机 → HTML 任务 → 解析/analyze/即时 persist；content_fetch 重试）；图片更新 pipeline（`update_images()`：扫描远程图片 → 图片任务 → 保存/回写/失败记录；image_download 重试） | `news/crawler.py` | 拆成两条 pipeline；删两段式/ImageProcessor；`enrich_content` 仅正文 |

### 3.2 结构图

**主内容 pipeline（即时落库，不等图片）：**

```mermaid
flowchart TB
  subgraph SRC[SourceRunner 并行抓源线程池 source_workers]
    S1["Fetcher 实例<br/>热榜平台 / RSS feed"]
    S2["Fetcher 实例<br/>..."]
  end
  S1 -->|fetch_items| M["按配置顺序合并为 NewsItem 列表"]
  S2 --> M
  M --> DEDUP["去重 / 跳过已有正文<br/>URL 按 source priority<br/>无 URL 按 source_id+guid"]
  DEDUP -->|逐条 submit| DL["Downloader / WorkerPool<br/>max_workers 线程 + WAF 域名 lane"]
  DL -->|html 完成| CONT["continuation 同 worker 线程，锁已释放<br/>Parser.parse → analyze → 立即 persist"]
  CONT -->|persist 成功| DONE["文章可读<br/>正文暂留远程图片 URL"]
  CONT -->|parse 或 persist 失败| FAIL["failed_tasks content_fetch<br/>或下一轮补"]
  DONE -.->|可选：图片异步更新| IMG["image update pipeline §3.6.4"]
```

**图片更新 pipeline（独立 job / lazy / 可关闭）：**

```mermaid
flowchart TB
  JOB["daemon ImageUpdate job<br/>crawler.update_images，独立 Crawler"] --> CHK{"crawler.download_images 开启?"}
  CHK -->|false| NOOP["no-op：不请求、不记失败<br/>正文保留远程图片 URL"]
  CHK -->|true| SCAN["扫描 updated_at 窗口内文章的远程图片 URL<br/>加 get_pending_failures image_download 到期任务<br/>每个 URL 选唯一 target_dir"]
  SCAN --> SF["批次图片 single-flight<br/>key = storage + target_dir + url"]
  SF -->|原子任务 image，priority 低| IDL["Downloader 实例<br/>image_max_workers HTTP 线程"]
  IDL -->|bytes 完成| SAVE["continuation：FileStorage.save 重试 3 次<br/>saved_path = news/D/images/xxx"]
  SAVE -->|批次末按文章汇总| UPD["legacy images/ 归一 + old_url 长度降序<br/>apply_image_updates 单事务"]
  SAVE -->|失败| REC["记录 image_download 失败任务，每 key 一次"]
  UPD --> DONE2["图片本地化完成"]
```

### 3.3 单篇文章时序

**主链路（正文可读不等图片）：**

```mermaid
sequenceDiagram
  participant SR as SourceRunner 并行 Fetcher
  participant B as 合并去重批次
  participant D as Downloader WorkerPool
  participant P as Parser
  participant DB as Storage DB
  SR->>SR: 线程池并行 fetch_items，按配置顺序合并
  SR->>B: NewsItem 列表
  B->>B: URL 按 priority 去重 / 跳过已有正文
  B->>D: 逐条 submit html，priority=HIGH
  D-->>B: html 结果，continuation
  B->>P: parse html
  P-->>B: markdown + meta + 图片 URL
  B->>B: analyze sentiment 与 keywords
  B->>DB: 立即 persist，正文含远程图片 URL
  Note over DB: persist 成功 → 文章可读，不等图片
  Note over B: 图片 URL 留给独立 image update pipeline 后续更新
```

**图片更新（独立执行，按 URL 单飞去重）：**

```mermaid
sequenceDiagram
  participant C as Crawler.update_images 批次
  participant D as Downloader 图片池
  participant S as FileStorage
  participant DB as article DB
  C->>C: 扫描 updated_at 窗口内文章，每个 URL 唯一 target_dir
  C->>D: submit image，url，referer=文章 URL
  D-->>C: bytes + content_type
  C->>S: save 重试 3 次 → saved_path = news/D/images/xxx
  alt 成功，批次末按文章汇总
    C->>DB: 长度降序映射 + legacy 归一 → apply_image_updates 单事务
  else 失败
    C->>DB: 记 image_download failed_tasks，每 key 一次
  end
  Note over C: 同一 URL 的所有引用文章共享一个 Future(saved_path)
```

### 3.4 Fetcher 设计（命名、数据结构、并行抓源与批次合并）

**命名与类结构**

- `news/fetcher/fetcher.py`：抽象基类 **`Fetcher` 名称不变**（不改名，主人 2026-12-21 评论）。
- 一个配置来源一个实例：热榜平台 → `NewsnowFetcher`（一个平台实例，内部复用 `NewsFetcher.fetch_data`），RSS feed → `RssFetcher`（一个 feed 实例，复用 `RSSParser` / `fetch_feed` 逻辑）。现有 `NewsnowFetcher`/`RssFetcher` 的多源聚合循环迁到 `SourceRunner`；类名保留，不再新增 `NewsnowSourceFetcher`/`RssSourceFetcher`。
- 抽象契约（示意）：
  - 属性：`source_id`、`source_name`、`source_type`（`"hotlist"` | `"rss"`）、`enabled`；来源 tier/priority 由 Crawler 按配置补充，不塞进 item。
  - 方法：`fetch_items() -> List[NewsItem]`（取一个源的数据并返回条目列表；内部请求/解析失败记日志并返回空列表，不抛跨源异常）。
- `SourceRunner`（`news/fetcher/runner.py`，Crawler 持有）：`fetch_all() -> List[NewsItem]`；把所有 enabled 实例提交到 `ThreadPoolExecutor(max_workers=source_workers)` 并行执行 `fetch_items()`；`as_completed` 收结果后按提交/配置顺序拼接（不按完成顺序，保证同优先级去重确定性）；持有按 hostname 共享的限速器（host→下一次允许时间 + 锁 + 单调钟），同一 host 的请求之间保持既有 `interval`（1s）+ 抖动；线程池在调用内创建并 join（CI 不残留线程）；单源失败只记日志返回空；无 channel、无队列、无 producer/consumer。

**统一数据结构：复用现有 `NewsItem`（`news/models.py:9`，不新增类）**

Fetcher 产出、合并去重、HTML 下载解析、analyze、persist 全链路统一用现有 `NewsItem` dataclass（不再另设 `SourceItem`，也不再以裸 dict 在阶段间透传）：
- 来源字段均已存在：`source_id`/`source_name`/`source_type`/`title`/`url`/`guid`/`mobile_url`/`published_at`/`summary`/`content`/`author`/`category`/`tags`/`rank`/`ranks`/`heat_score`。
- 已有附加字段保留默认：`tier`/`priority`（Fetcher 产出时不填，Crawler 按来源配置补）、`sentiment_score`/`crawled_at`（analyze/落库阶段填）；DB id 不在模型里。
- 字段语义：`url` 非空时已过 `clean_url`，作抓取入口与热榜唯一键；仅无 `<link>` 的 RSS inline 条目可为空。`guid` 为 RSS/Atom/JSON Feed 条目 id（entry.id / guid / JSON Feed id），缺省回退 `url`；无 URL 时与 `source_id` 构成唯一键。`content` 仅在无 URL 的 RSS inline 兜底承载 `HtmlParser` 解析后的 markdown；有 URL 条目为空，正文由 Parser 产出后写入。
- 有效条件（写死）：**`url` 非空，或（`guid` 非空且 `content` 非空）**；两者都不满足的条目无效。校验放在 `Fetcher.fetch_items()` 产出边界（过滤无效并记日志），不放 `NewsItem.__post_init__`（避免影响云同步/测试/SQLite 还原等既有构造路径）；比现状“无 URL 有 guid 无 content 也落空行”略严，当前 enabled 源 `empty_url=0`，无实际影响。
- analyzer 已兼容 `NewsItem` 属性访问，落库 `NewsData` 直接承载 `NewsItem`，减少 dict→NewsItem 转换。`clean_url` 在 Fetcher 产出条目前对非空 URL 调用（`platform_id` 保持不传）。

**身份键**：有 URL 的条目以清洗后的 `url` 为抓取入口与热榜冲突键；RSS 记录按 `(source_id, guid)` 唯一（`guid` 来自 RSS `<guid>` / Atom `<id>` / JSON Feed `id`，缺省回退 `url`）。`url` 与 `guid` 同时为空的条目无法识别，丢弃并记日志。`url` 可空用于保留 RSS 无 `<link>` 但有 `<content:encoded>` 的 inline 条目（`rss.py:524-550` 的 fallback 保留，inline HTML 仍用 `HtmlParser` 解析为 markdown 放 `content`）；当前 enabled 源实测 `empty_url = 0`。

**并行抓源与批次合并语义**

- 上游：每个源在独立线程里抓取，单源失败只记日志返回空列表，不影响其他源；结果全部返回后按配置顺序合并（不按完成顺序）。无 URL 的 RSS 条目走 inline fallback：`<content:encoded>` 经 `HtmlParser` 解析为 markdown 放 `content`、`guid` 作身份，透传到下游；`url` 与 `guid` 都无的无效条目丢弃并记日志。保留各自既有行为：NewsNow 同平台 title 合并/ranks/published_date 推导、RSS `fetch_feed` 的 `max_items`/`max_age_days`。
- **限频归属**：由 `SourceRunner` 持有按 **hostname 共享**的限速器（host→下一次允许时间 + 锁 + 单调钟），不再每个源各自 sleep；最小间隔与抖动沿用各来源现有实现（NewsNow `crawler.newsnow.interval`/±15%，RSS `crawler.rss.interval`/±20%；具体数值以代码/配置为准）；同 host 多源共享节奏，不同 host 并行。
- 下游：合并后的列表按配置顺序交给 `fetch_all` 的既有批处理步骤：URL 清洗已在 Fetcher 产出前完成 → `_dedup_items_by_url`（有 URL 按清洗后的 `url` 去重，保留 source `priority` 最高者，同 priority 保留配置顺序在前者；无 URL 的 inline 条目按 `(source_id, guid)` 去重，同键保留先出现）→ `_filter_existing_content_urls`（批量查 DB 跳过已有正文）→ 逐条提交主链路 Downloader。下游不关心条目来自哪个源（`source_id` 只用于落库与去重优先级）。
- **无 channel/无背压机制**：不设 `item_channel`、ingest consumer、在途准入或取消哨兵；一轮条目数有界（数十到数百），全部进入 Downloader 队列即可（§3.5.1 队列无界）。批次停止由主链路 `cancelled` 标志统一处理（§3.6.1）。
- 结束：所有源线程返回（线程池 `with` 退出即 join）后进入去重/提交；单源失败不影响其他源。
- **慢源影响**：`SourceRunner` 等全部源返回后才合并，慢源会推迟本轮全部条目的去重与下载提交；其他源仍并行抓完并保留结果，只是要等慢源。单源耗时有上界：请求 `timeout` × 最多 3 次尝试 + 退避（NewsNow 约 ≤75s、RSS 约 ≤96s；正常秒级），到点/失败只记日志返回空，不抛跨源异常。若实测慢源上界不可接受，后续再加 source 阶段 deadline（到点置该源 stop_event 并跳过，记录日志），v8 不新增配置。

### 3.5 Downloader 设计（`news/downloader.py`）

命名：`Downloader`（推荐；`Grabber` 与 `cli/grab.py`、`grab-one` 冲突；`Fetcher` 已被来源占用）。单文件，不拆包目录；内部两层：`WorkerPool`（并发工作模型）+ 网络通道策略。主链路与图片 pipeline 各持有一个 `Downloader` 实例（同一实现类），池隔离：主链路 `max_workers`（HTML），图片 job `image_max_workers`（图片）。

#### 3.5.0 并发工作模型（WorkerPool + 文章状态机 + 本地 continuation；主人 2026-12-21 选定 C）

- **WorkerPool（共享并行工作池）**：`Downloader` 内部执行层，管理任务队列、worker 线程、优先级、WAF 域名 lane、锁与生命周期。**原子工作项只有两类网络 I/O**：`html`、`image`，由 `DownloadRequest(kind, url, referer, priority)` 描述；主链路池只接 html，图片 job 池只接 image；重试下载按 kind 重新入对应池。
- **本地步骤是 continuation，不入队**：下载完成时 Downloader 释放全部内部锁并在完成该任务的 worker 线程上调用 continuation——主链路的 `Parser.parse` → analyze → persist；图片 pipeline 的 `FileStorage.save`（重试 3 次）→ DB 回写/失败记录。continuation 产生的新网络任务只在锁外 `submit` 回同一个池。理由：CPU/内存或单次保存步骤受 GIL 限制，拆成独立排队只增加大对象跨线程传递与状态追踪；若实测某步成为瓶颈，再定义新 work kind（或 ProcessPool），模型接口不变。
- **主链路文章状态机**（Crawler 主批次上下文持有，每篇文章一个状态对象）：

```mermaid
stateDiagram-v2
    state "等正文" as WaitContent
    state "解析" as Parse
    state "persisted" as Persisted
    state "failed" as Failed
    state "stopped" as Stopped
    [*] --> WaitContent
    [*] --> Parse: 已有 content
    WaitContent --> Parse: HTML 下载成功
    WaitContent --> Failed: HTML 下载失败或非法 URL
    WaitContent --> Stopped: stop 中断
    Parse --> Persisted: parse 成功，analyze，persist 成功
    Parse --> Failed: parse 无内容或 persist 失败
    Parse --> Stopped: stop 中断，未 persist
    Persisted --> [*]
    Failed --> [*]
    Stopped --> [*]
```

- 状态机只在完成回调里做内存迁移，释放锁后由 continuation 执行解析/analyze/persist 并回写状态；**无图片状态**（图片不属于主链路）。
- **图片 pipeline 批次状态**：扫描到的 key 集合与 single-flight 表（见 §3.6.4），独立于主链路。
- **不做通用 DAG/全阶段任务化**：parse/analyze/persist/markdown 替换/DB 回写都是 continuation 不入队；不引入 Celery/RQ/Ray/Prefect 等；crawl4ai 的 `arun_many`（dispatcher + rate limiter + 流式结果）只做页面抓取批处理，不能调度图片保存/DB 回写等任务，不作为统一任务模型，只继续作 WAF 浏览器通道实现（见 §3.5.3、§4）。

#### 3.5.1 接口与生命周期

- `DownloadRequest`：`url`、`kind`（`"html"` | `"image"`）、`referer`（默认空）、`priority`（数值越高越先；HTML 高，图片低）。
- `DownloadResponse`：成功标志、错误文本、载荷——HTML 为按响应编码解码文本（保留 charset 修复 hook），图片为原始 bytes + `content_type`；失败带真实原因（HTTP/SSL 错误文本、`"WAF challenge detected"`、`"stopped"`、`"invalid url: ..."`、lane 启动错误文本等）。
- **唯一异步入口** `Downloader.submit(request) -> Future[DownloadResponse]`；同步调用方（单篇 `fetch`）用 `.result()`，不提供独立阻塞 `download()`。`submit` 不阻塞；队列无界（单轮任务量有界）。
- 生命周期：由 `Crawler` 惰性创建并持有；`Downloader.stop()` 终态释放（不 join）、`close()` 释放并等待；二者幂等、线程安全、不抛异常；stop 后 `submit` 立即返回已完成失败 Future（error `"stopped"`），不新建线程/浏览器。`Crawler.stop()`/`close()` 调用对应方法，兼容 item 68。
- **惰性/CI**：模块顶层不 `import crawl4ai`（只在 WAF 浏览器 lane 首次使用时 import）；`Crawler.__init__` 不创建 Downloader/线程池/浏览器；只有真正提交下载任务才创建资源。

#### 3.5.2 批次范围、实例隔离与并发调用

- 一次 `fetch_all`/`enrich_content`/`fetch` 调用创建一个主内容批次（文章 pending 集合、outcomes、cancelled）；一次 `update_images()` 调用创建一个图片更新批次（single-flight 表、计数、cancelled）；调用结束释放，不挂在 Crawler 全局。
- 主链路 Downloader（html 池）与图片 Downloader（image 池）是两个实例/两个线程池，图片任务不占 HTML worker，HTML 不等图片；两个 job 可并发运行而互不影响（`Crawler` 每轮新建，见 item 68）。
- 同一 Crawler 可被并发调用（web fetch/refetch），各批次状态独立；Downloader 池为 Crawler 级共享资源。

#### 3.5.3 通道、路由与域名策略

- `_WAF_DOMAINS`（`news/crawler.py:74`：xueqiu/huxiu/juejin/36kr，hostname 去 `www.` 匹配）的 **HTML** 请求走浏览器通道；其余 HTML 与全部图片走 HTTP 通道（协议相对 `//` 补 `https:`）。
- **非法 URL**：无 scheme/非 http(s)（如模板占位符 `article.coverUrl`）在 `submit` 时立即失败 `"invalid url: ..."`，不发请求。
- **WAF 路由单点 seam（为自动降级预留，零成本）**：通道选择只在 `Downloader` 内一个函数判断（输入 URL → 返回 `waf_browser` | `http`），`_WAF_DOMAINS` 集合作为参数注入（默认静态常量）；`submit`/派发器/lane 不各自判断。后续自动降级阶段只替换该函数内部（静态种子 ∪ 运行时 learned 集合），lane 结构不动。
- **HTTP 通道**：沿用现有 `requests.Session` 配置与编码 hook，`HTTPAdapter` 连接池大小 ≥ 该实例 worker 数（主链路 `max_workers`，图片 job `image_max_workers`）；单请求超时 `timeout`（30s）；**共 3 次尝试**（首次 + 2 次重试，2s/4s 退避，沿用 `http_get_with_retry`）；stop_event 置位时在途返回 `"stopped"`、退避可被打断。
- **浏览器通道**（仅主链路）：每个 WAF 域名一条独立 lane——独立任务队列 + 专用 worker 线程 + 独立 `AsyncWebCrawler`（undetected + magic + simulate_user，参数沿用现状）+ 独立最小间隔计时（`waf_request_interval` 3s + 抖动）+ 独立重试（`max_retry` 共 3 次尝试）与挑战换浏览器重建；同域名串行（并发 1）；不同域名并行。浏览器按 lane 惰性创建（该域名首笔任务时）。
  - **启动失败（可落地机制）**：每条 lane 是独立对象，含状态 `starting | ready | failed` 与 `start_error`；启动在 lane 线程内执行，用 `Future`/`Event` 接收结果（启动异常 `try/except` 写入 `start_error` 并置 `failed`，不再只靠 `ready.wait(120)` 干等后把 `None` 当 `"stopped"`）；lane 处于 `failed` 时，后续提交给该域名的任务**立即返回同一个真实错误**（`"browser lane start failed: <err>"`），不进等待/不重试启动；只有全局 stop 才返回 `"stopped"`；非 stop 场景由 Crawler 记 `content_fetch` 失败。`stop()/close()` 将启动中的 lane 标记停止并唤醒等待者。
  - **回收兜底**：每条 lane 的 close/recycle 保留 `_force_stop_crawl4ai_driver` 等价逻辑（`news/crawler.py:2162`），防 `close()` 卡住后泄漏 run-driver node 进程。
  - `stop()/close()` 统一关闭所有 lane 的浏览器、事件循环线程与 lane worker；stop 后 lane 不重建。

#### 3.5.4 派发与并发配置

- 每个 Downloader 实例内有 `max_workers` 个 HTTP worker（主链路默认取 `crawler.max_workers`，图片 job 取 `crawler.image_max_workers`）；worker 从队列取任务执行，任务完成回调 continuation 后继续；worker 从不持任务阻塞等待配额（主链路池只有 HTML 任务，图片池只有图片任务）。
- 优先级队列保留（`priority` 高者先）；同一池当前只有一种 kind，不需要 HTML/图片跨类型配额公式。
- 浏览器 lane 使用专用 worker，不占 HTTP worker 槽位（主链路中 WAF HTML 走 lane worker 执行导航，完成后同线程 continuation）。
- 配置值与钳制：`max_workers`（默认 8，`config.yaml` 20；<1 钳 1）；`image_max_workers`（默认 16；<1 钳 1）；`source_workers`（默认 8；<1 钳 1）；均须写进 `config.py::_load_crawler_config` 白名单（`:85-101`）并在 `config/config.yaml` 给示例，否则会被 load_config 丢弃（item 62 同款坑）。

#### 3.5.5 continuation 与回调线程硬规则

- 回调/continuation 在 Downloader 释放所有内部锁与在途状态之后执行；持批次锁只做内存状态迁移，**不得持锁调用** `submit`、`Parser.parse`、`FileStorage.save`、DB 写。
- continuation 内异常必须捕获并保证当前文章/任务状态终结（失败记日志；主链路 mark_failure_retried/persist 失败处理按 §3.6.3/§3.6.4），不能导致 wait 永久阻塞或丢失败记录。
- HTML 失败仍记 `content_fetch`（真实错误，`"stopped"` 除外）；解析无内容时沿用现有行为（不写正文只打印；重试契约中算 failed error `"No content extracted"`；质量分类留给 item 74）。

#### 3.5.6 图片 single-flight（下载 + 保存为一个单元，属图片 pipeline）

- 单元 key：`(storage 标识, target_dir, url)`；`target_dir = news/{更新日期}/images`（批次开始时间所在日期 D）。保存成功返回的 `saved_path` 是**带日期的存储相对路径** `news/{D}/images/xxx`（不是裸 `images/xxx`）；web 按路径里的日期直接解析，因此同一文章可混合不同日期的图片、跨批次/跨天更新不依赖 `updated_at`。
- 图片批次维护 `images: key -> Future[saved_path or failure]`：
  - 首次引用：创建 Future，登记 key，提交 `DownloadRequest(kind="image", url, referer=文章URL, priority=LOW)`；owner continuation 下载成功 → 按现有 ImageProcessor 细节保存（Content-Type→扩展名 `EXT_MAP`、文件名提取/去重、`FileStorage.save` 失败重试 3 次间隔 `2**attempt`，`images.py:222-235`）→ resolve `saved_path`（`news/{D}/images/xxx`，如 `news/2026-12-21/images/xxx.jpg`）；失败（下载或保存）→ 记一次 `image_download` 失败任务（每 key 一次）→ resolve 失败。
  - 后续引用（在途或已 resolved）：挂同一 Future，成功直接共享 `saved_path`，失败共享失败；不再下载、不再保存、不再重复记失败。
  - Future 在“路径或失败”落定后才出在途；结果缓存在图片批次内供后续引用，批次结束整体释放；不保留图片 bytes（owner 保存后丢弃）。
- 同一 URL 被多篇文章引用时共享同一 `saved_path`；DB 回写不在单张 owner continuation 里立即做，而是批次末按文章汇总映射后 `apply_image_updates` 一次替换（见 §3.6.4，解决并发/前缀 URL 误替换与旧路径归一）；失败所有引用文章保留原远程 URL。

### 3.6 Crawler 编排（主内容 pipeline 与图片更新 pipeline 分离）

#### 3.6.1 主内容 pipeline（完成即落库）

1. **Source 阶段**：`fetch_all` 调 `SourceRunner.fetch_all()`：所有 enabled `Fetcher` 提交到 `ThreadPoolExecutor(source_workers)` 并行执行 `fetch_items()`（单源请求/解析失败只记日志返回空，不影响其他源）；结果按配置顺序合并为一个 `List[NewsItem]`（不按完成顺序，保证去重确定）。无 channel、无流式交接。
2. **合并后去重/过滤（沿用现有批处理语义）**：
   - `_dedup_items_by_url`（改为操作 `NewsItem`）：有 URL 的按清洗后的 `url` 去重，保留 source `priority` 最高者（同 priority 保留配置顺序在前者）；无 URL 的 RSS inline 条目按 `(source_id, guid)` 去重（同键保留先出现）；无 URL 且无 guid 的无效条目已在 Fetcher 过滤。
   - `_filter_existing_content_urls`（改为操作 `NewsItem`）：批量查 DB 跳过已有正文的 URL 与无 URL 的 `(source_id, guid)`；无 PG 时一次探测失败整批跳过（不逐条重试）。
3. **提交与处理**：对过滤后的每个条目建立文章状态并分配：
   - 有 `url` 的 `NewsItem`：先持锁 `pending += 1`，锁外提交 `DownloadRequest(kind="html", priority=HIGH)` 给主链路 Downloader；不设 channel/在途准入，队列无界（单轮条目数有界）。
   - 无 `url` 但有 inline `content` 的 RSS 条目（以及 `enrich_content` 传入的已有 content 条目）：不提交 HTML 下载，直接走第 4 步的 analyze/persist（`Parser.parse` 跳过，图片由 image update pipeline 后续处理）。
   - 提交前若检测到 `_stopping()`：持锁置批次 `cancelled=True`，不再提交剩余条目，直接进入收尾（已提交的按第 5 步处理）。
4. **HTML continuation**（continuation 上有批次级 `analyze` 开关：`fetch_all`/`fetch` 为 true；content retry/backfill 为 false，与现状一致）：
   - 成功 → `Parser.parse(source_id, html, url)`（标题覆盖、author/published_at/summary/category/tags 赋值规则沿用现状）→（`analyze=True` 时）`_analyze_items([article])` → **立即持久化该文章**（逐篇持久化，或对当前已就绪文章立即小批 flush，不等待任何其他在途下载/图片）→ **落库校验**：`settled` 需 `save_news_data processed>0` 或回读 `article_has_content(url)` 为真（热榜 `ON CONFLICT DO NOTHING` skip 不算成功）→ POSTGRESQL 下紧接 `_persist_distilled([article])` / `_persist_embeddings([article])`（保持现状派生层）；文章状态 `persisted`。
   - 落库未写入（如热榜 DO NOTHING skipped / PG 不可用）→ 视为 `failed(error="persist not written")`，不标 persisted；retry 契约里任务保持 pending/按 failed 处理（§3.6.3）。
   - HTML 失败 → 非 stop 时记 `failed_tasks(content_fetch)`（真实错误）→ 状态 `failed`；**仍按现状持久化元数据行（content=''，`analyze=True` 时 `_analyze_items([article])` 对无正文条目只算 heat）**，不写正文。
   - 解析返回 None → 不记 `failed_tasks`（与现状一致）→ 状态 `failed`，仍持久化元数据行（content=''）；由下一轮 `_backfill_missing_content_failures` 或重试契约补抓；质量分类留给 item 74。
   - persist 抛异常（DB 异常）→ 记录日志、状态 `failed`、不写成功标记；普通抓取下轮重新抓到会重试；重试契约里任务保持 pending（§3.6.3）。
5. **pending 协议与停止**（主链路批次，沿用 v2/v3 已过 CTO 规则）：
   - 先持锁 `pending += 1` 再锁外 `submit`；submit 抛异常或立即完成都走同一完成路径扣减；回调内异常在 `finally` 扣减，保证文章终结不挂死。
   - 批次有 `cancelled` 标志：检测到 `_stopping()` 时持锁置 `cancelled=True` 并停止提交剩余条目；之后迟到回调一律丢弃（不改 item、不 persist、不记失败、不 submit）。已 persist 的文章保留，未完成文章维持未落库/原状（web refetch 保留原正文）；等待循环在 cancelled 后不再等待未完成文章（视为 stopped），避免挂死。
   - 回调在 Downloader 释放所有锁后进行；continuation 不在锁内做 parse/analyze/DB 写。
6. **批次结束与返回统计**：所有已提交文章到达 persisted/failed/stopped（或 cancelled 提前退出等待）后 `fetch_all` 返回。统计口径写死：`total` = 通过去重与跳过已有正文后进入主链路的文章数（= `hotlist`+`rss`，含后续 failed 的文章）；新增 `persisted`（落库校验通过数）与 `failed`（HTML/解析/落库失败数，不含 stopped）供通知与测试；不等待任何图片。`with_content=False`（CI）时 `persisted=len(items)`、`failed=0`（SQLite 一次批 persist 的语义）。
7. `with_content=False`（CI）：不创建 Downloader/浏览器线程、不 import crawl4ai；SourceRunner 线程池调用内创建并 join；保留 `_analyze_items`（heat）与 SQLite 一次批 persist 的 CI 行为；已有正文过滤的 PG 存在性查询在无 PG 时一次探测失败后整批跳过（不逐条重试）；不排队下载任何 HTML/图片。

#### 3.6.2 Crawler 公共 API 契约

- `enrich_content(*items)`：只做正文补齐（有 URL 无 content 的条目走 Downloader HTML + parser；已有 content 的跳过）；**不做 analyze、不 persist**（与现状一致，调用方各自负责）；保留为同步方法供 `retry_failed_tasks`、`sync_from_cloud`、web refetch 使用；**不再下载图片**（`with_image` 参数从主链路 API 移除，调用方同步改）。
- `Crawler.fetch(url, ...)`：单 URL 正文下载/解析/立即持久化；入口对 URL 调 `clean_url`（**新增保护**：现状 `Crawler.fetch` 本身不清洗，由 web 入口先洗，直接调用方未覆盖；幂等、属明确行为变化）；失败仍抛异常（web 用异常标 failed，`web/news.py:135-146`）；analyze/persist/派生的执行顺序与现状一致（`crawler.py:345-371` 语义保留正文部分）；`with_image` 与 `target_storage` 图片相关分支移除（`cli/grab.py`、`web/news.py`、`StorageTarget` 等调用点见 §3.6.5），图片由 ImageUpdate pipeline 统一用 `_resource_storage`。
- `fetch_all`：SourceRunner 并行抓源 + 批次合并驱动；`with_content=True` 时主链路如上（`analyze=True`）；`with_image` 参数移除；返回统计按 §3.6.1 口径（total/hotlist/rss + 新增 persisted/failed）。
- `sync_from_cloud`：云端行经 `enrich_content`（仅正文）→ `save_news_data`；图片由后续 ImageUpdate pipeline 覆盖。
- web refetch：`enrich_content(article)` 后 `update_article_full` 保存正文；图片（若有）留给 ImageUpdate pipeline。
- `update_images(article_urls=None, force=False, image_storage=None)`：新增图片更新方法（§3.6.4），daemon ImageUpdate job 以默认参数调用（周期扫描）；`article_urls` 指定时只处理这些文章（`force=True` 跳过 blocked/pending 限制），供 `grab-one --images` 单篇立即调用；`image_storage` 可覆盖默认 `_resource_storage`（CLI 用本地存储）；与主链路无调用关系。
- `cli/grab.py --images` 适配（**保留立即下载行为**，主人 2026-12-21 评论）：`grab_one` 先 `crawler.fetch(...)`（主链路不等待图片），若 `--images` 为真：DB 输出（POSTGRESQL/SQLITE）立即调 `crawler.update_images(article_urls=[clean_url(url)], force=True, image_storage=LocalStorage)`；MARKDOWN/HTML 文件输出在写入 md/html 前用同一图片 Downloader 做单篇同步下载并把正文图片替换为相对 md 文件的 `images/xxx`（保持本地可离线打开，不套 DB 的 `news/{D}/images/...` 路径，不写 `image_download` 失败任务）。daemon/web 主链路仍不等待图片。
- `retry_failed_tasks`：只做 content_fetch 重试/backfill（§3.6.3）与 distill 重试/backfill；image_download 重试移入 `update_images()`。

#### 3.6.3 content_fetch 重试的逐条结算契约

- `_retry_content_fetch_failures` 取到期的 pending `content_fetch` 任务 → 还原 `(item, task_id)`；`_backfill_missing_content_failures` 对无正文且无 pending/failed 记录的近期文章先 `record_failure("content_fetch", context, max_retry)` 建 pending 任务（返回 None 说明已有 pending/failed 跳过）→ 与前者合并进同一主内容批次（走同一 HTML 下载/解析/即时持久化流程）。
- 重试/backfill 批次统一 `analyze=False`（与现状 `retry_failed_tasks` 不新增 analyze 一致，避免二义性）。
- 批次结束或被 stop 打断后逐条处理结果（settled = **正文解析成功且 persist 实际写入成功**：`save_news_data processed>0` 或回读 `article_has_content(url)` 为真；热榜 `ON CONFLICT DO NOTHING` skip 判为 failed，不要求图片）：
  - `settled` → 该条目已随主链路 persist；对其 `task_id` 调 `mark_failure_completed`（落库成功之后）。
  - `failed(error)` → `mark_failure_retried(task_id, error=<真实错误文本>)`（递增 `retry_times`/退避，并把 `error` 合并进 `failed_tasks.context` JSON：`context = context || jsonb_build_object('error', %s)`；现状 `mark_failure_retried` 签名有 error 但 SQL 未落库，需修）；**不得调用 `record_failure`**（pending 行已存在，`ON CONFLICT DO NOTHING` 静默返回，`postgres.py:2844-2852`）。
  - `stopped` → 不 persist、不标 completed、不标 retried（task 保持 pending，等下一次退避窗口）。
  - persist 抛异常：该条目不算 settled，task 保持 pending；不得标 completed。
- 结果计数保持 `content_retried`/`content_success` 字段语义；现有 `tests/test_failure_retry.py:628-662` 的顺序断言语义保留（persist 之后才 completed）。与 item 72 的边界：本契约保证“仅 settled+persist 成功才 completed”；热榜 `ON CONFLICT DO NOTHING` 本体由 item 72 修（需与 item 72 的落库校验对齐，先后或同批合入皆可）。

#### 3.6.4 Image Update pipeline（独立、lazy、可关闭）

- **配置**：`crawler.download_images`（默认 `true`）、`crawler.image_update_circle`（分钟，默认 60）、`crawler.image_max_workers`（默认 16）；扫描窗口取 `crawler.failure_retention_days`（默认 7 天）。
- **调度**：daemon 注册独立 job `ImageUpdate`（与 crawl/sync 同级），每轮使用**新建的 `Crawler`**（item 68：try/finally `crawler.stop()`，job 结束释放）；`download_images=false` 时不注册/直接 no-op，不发起任何图片请求、不写 `image_download` 失败。
- **`Crawler.update_images(article_urls=None, force=False, image_storage=None)` 工作流**（默认参数=daemon 周期 job 的扫描；`article_urls`/`force` 仅用于 grab-one 等单篇立即调用；下文扫描按默认参数描述）：
  1. 生成批次时间戳 `now = get_configured_time(timezone)`，更新日期 `D = now.strftime("%Y-%m-%d")`，新图片 `target_dir = news/{D}/images`，storage = `self._resource_storage`。
  2. **到期失败任务 + blocked URL 集合**：
     - `get_pending_failures(task_type="image_download")`（现有退避、claim 推进 `last_retry`）到期任务放入 `jobs_by_url[url]`，保留 context 的旧 `target_dir`/`article_url`；
     - 新增 Storage 方法 `list_failure_urls(task_type="image_download", statuses=("pending","failed"))` 取全部失败任务 URL 集合；**`blocked_urls = 全部 pending/failed URL − jobs_by_url 的 key`**（claim 后 failure 仍是 pending 状态，所以必须先减去本轮到期的 jobs，**jobs 优先于 blocked**）。
  3. **扫描文章**：按 `updated_at >= now - failure_retention_days` 选近期文章（不是 `created_at`，保证 refetch/云端同步旧文章也能补图）；SQL 宽预筛（`content ILIKE '%http%' OR content ILIKE '%<img%' OR content ILIKE '%![%'` 等，覆盖协议相对 `//` 与大小写）+ Python `_extract_image_urls(content)` 精确提取；对每个远程图片 URL：
     - 在 `jobs_by_url`（到期重试）→ 追加引用文章 id；
     - 在 `blocked_urls`（未到期 pending 或 permanent-failed）→ **跳过**（不绕过退避，也不对永久 failed 的 URL 每轮重建；正文保留远程 URL）；
     - 其他 → 新建 job，`target_dir = news/{D}/images`，记录引用文章 id。
     URL 在本轮只有一个 canonical `target_dir`（到期任务用 context，否则今天 D），避免同一 URL 出现 D1/D2 两个 single-flight key 并发双下。
  4. **批次图片 single-flight**（§3.5.6）：按 `(storage 标识, canonical target_dir, url)` 聚合唯一 key → 图片 pipeline 自己的 `Downloader`（`image_max_workers` HTTP worker；不建浏览器 lane）提交 `DownloadRequest(kind="image", url, referer=文章URL, priority=LOW)`。
  5. **continuation 保存/失败**：
     - 下载成功 → `FileStorage.save`（重试 3 次，Content-Type 扩展名/文件名规则沿用 ImageProcessor）→ `saved_path = news/{target_dir 的 D}/images/xxx`，resolve Future。
     - 下载/保存失败 → 每 key 记一次失败：到期 pending 任务 → `mark_failure_retried(error=真实错误)`；新 URL → `record_failure("image_download", context{url,target_dir,article_url})`；正文保留远程 URL。
     - 非法/占位符 URL 由 Downloader 入口快速失败（`"invalid url"`），同样按失败记录；清理前每轮可能重记并占一条 pending 到 7 天清理，属预期（item 74 负责过滤）。
  6. **批次末按文章统一回写（仅正常结束；被 stop 中断则不回写）**：
     - **stop 语义**：批次被 stop 中断时**完全不 apply**（不写 DB、不改 content/updated_at、不标 completed/retried）；到期任务保持 pending 等下一退避窗口，新 URL 下次扫描再处理；已保存文件下次可能重复下载（覆盖写，幂等，可接受）。已 resolve 成功的 key 也留待下轮（不做部分收尾）。
     - 正常结束：成功的 `url→saved_path` 按引用文章分组（扫描阶段已记录引用 id；到期任务引用文章用**一次批量查询** `find_articles_by_image_urls(urls)` 取，禁止逐 URL 做全表 `position` 扫描）。
     - 对每篇文章调用新的 `Storage.apply_image_updates(article_id, mapping, image_storage)`：
       - 单事务里 `SELECT content, updated_at, created_at FROM news_articles WHERE id=%s FOR UPDATE`，**在锁定的最新 content 上**计算替换（与并发 refetch/cloud sync 冲突时后提交者胜；被 refetch 覆盖后下轮扫描会重新本地化）；
       - **单趟锚定解析本地图片路径，禁止盲替换 `images/`**：只匹配 Markdown 图片目标 `](...)` 与 HTML `src="..."` 里的本地相对路径；远程 `http(s)://`、协议相对 `//`、已是 `/media/...`、已带日期 `news/YYYY-MM-DD/images/...` 一律不匹配（远程 URL 里含 `/images/` 不受影响；两遍盲替换会重复加前缀，必须避免）；
       - **legacy 裸 `images/...` 归一**：先做存储存在性校验（`FileStorage.exists(key)`，Local/S3 各实现）——候选日期依次为文章当前 `updated_at` 日期、`created_at` 日期、`failed_tasks(image_download)` 历史 `target_dir` 日期；命中 `news/{date}/images/{filename}` 才归一为带日期路径；**找不到文件则保留裸路径不固化**并记 warning，标记本文存在 unresolved bare path；
       - **新映射替换**：本批成功的 `old_url → news/{D}/images/xxx` 按 `old_url` 长度降序在锁定 content 上替换（防前缀 URL 误替换），远程 URL 精确匹配不受锚定本地正则影响；
       - 仅当有实际替换/归一时 UPDATE content；**`updated_at = NOW()` 仅当有变更且不存在 unresolved legacy bare path**（unresolved 时保持原 `updated_at`，避免改变旧裸路径的现有解析日期）；无任何变更不更新 `updated_at`；
       - **同事务刷新 `news_distilled.content_hash`**：content 变更后按与 `_DISTILLED_FRESH_JOIN`/`_content_hash` 完全相同的哈希口径（`sha256(content[:4000])`）更新 `news_distilled SET content_hash = 新hash WHERE url = article.url`（无蒸馏行则 no-op）——否则改 content 后哈希失配，带图文章的提炼行被检索判 stale 丢掉，且 `batch_distill` backfill 会重烧一遍 LLM；
       - DB 回写失败：不把到期任务标 completed，下轮重扫重试（可能重复下载文件，幂等）。
     - **web `_resolve_image_paths` 同步改单趟锚定正则**：只在图片目标位置匹配；`news/YYYY-MM-DD/images/...` → `/media/news/YYYY-MM-DD/images/...`；旧裸 `images/...` → `/media/news/{updated_at 日期}/images/...`；远程 URL/`/media/...` 不动；一次替换（不二次命中），重复调用幂等。
  7. **到期失败任务标记**：属于到期 pending 任务的成功 URL，在对应文章 `apply_image_updates` 成功后才 `mark_failure_completed(task_id)`；失败已 `mark_failure_retried(error=真实错误)`（error 写进 context）；`"stopped"` / stop 中断保持 pending、不标完成。
  8. **结束**：所有 key 落定或 stop 后返回统计；批次内 single-flight 表释放；不保留图片 bytes。
- **关闭行为**：`download_images=false` 时正文里保留原始远程图片 URL（前端 Markdown 渲染直接引用远程图）；重新启用后由扫描自动处理仍未本地化的远程图片。
- **stop/close**：图片 Downloader 同 item 68 终态释放；图片批次的 callback 丢弃规则与主链路一致。
- **不依赖主链路完成**：可对历史文章补图；主链路 persist 后无需等待图片 pipeline。

#### 3.6.5 旧实现删除/合并清单

- `news/crawler.py` 移除/改写：`normalize_item_urls`（删除影响：唯一调用点是 `fetch_all`（`crawler.py:414`），URL 清洗迁入每个 Fetcher 产出前；其余直接入口继续调 `clean_url`——`_retry_one_content_fetch` 重试 context、`_rows_to_newsdata` 云端/SQLite 还原、web `fetch_news_by_url`、`scripts/migrate_normalize_urls.py`，无路径绕过清洗）、`_run_batch_parse`、`_download_and_parse`、`_run_batch_image_download`、`_download_with_crawl4ai`、`_ensure_crawl4ai`、`_recycle_crawl4ai`、`_throttle_waf_request`、`_is_waf_domain`、`_get_executor`、`_get_image_processor`、`_retry_image_download_failures`（并入 `update_images`）、`_dedup_items_by_url`/`_filter_existing_content_urls`（保留，改为操作 `NewsItem`，保留 URL 与 `(source_id,guid)` 两种键）；`MAX_IMAGE_PROCESSOR_WORKERS`、`StorageTarget` 枚举及相关分支移除；`crawler.py:423`（`with_image` 调用）、`:1603`（image retry 段）、`:1917`（cloud sync with_image）、`:2014`（`crawl_cycle` 的 `fetch_all(..., True, True)` 参数）。
- 其余 `with_image`/`target_storage` 调用点同步：`cli/grab.py:14`、`:27`、`:40-42` **保留 `--images`**，改调单篇立即图片路径（DB 输出 `update_images(article_urls=[url], force=True, image_storage=LocalStorage)`；MARKDOWN/HTML 写入前单篇同步下载并保留 `images/xxx` 相对路径）；`StorageTarget` 枚举移除，CLI 不再向 `fetch` 传 `target_storage`；`web/news.py:140`（`crawler.fetch` 参数）、`:162`（refetch 的 `enrich_content(..., with_image=True)`）；`web/news.py:152-181` `_run_refetch` 签名同步。
- `news/images.py`：删除 `ImageProcessor` 类；扩展名映射/文件名提取/保存重试 3 次移入图片 pipeline continuation（或作为 Downloader 辅助函数）；`_extract_image_urls` 保留/移至 Crawler util；`docs/storage.md:73` 的 ImageProcessor 描述同步删除。
- `news/fetcher/`：基类 `Fetcher`（`fetcher.py:8`）**名称不改**，`fetcher/__init__.py` 导出同步；`NewsnowFetcher`/`RssFetcher` **类名保留**、改为一个配置来源一个实例（多源循环移到 `SourceRunner`）；新增 `SourceRunner`（并行抓源、按配置顺序合并、per-host 共享限速器；复用 `NewsFetcher.fetch_data`、`RSSParser`、单 feed 抓取逻辑，保留 NewsNow 同平台 title 合并/ranks/published_date 推导与 RSS `fetch_feed` 的 `max_items`/`max_age_days` 行为）；`RSSParser.ParsedRSSItem.guid` 保留并透出到 `NewsItem.guid`；**保留无 URL 的 RSS inline fallback（原 `rss.py:524-550`：`<content:encoded>` 经 `HtmlParser` 解析为 markdown 放 `NewsItem.content`）**；**不新增模型类**，复用现有 `NewsItem`（`news/models.py:9`）。
- **Storage/DB 保持现有唯一键，不做迁移（v6 主人决定）**：
  - `NewsItem`、`_to_newsdata`、`_rows_to_newsdata`、失败任务 context 保留 `guid`；
  - 唯一约束保持现状：hotlist `ON CONFLICT (url) DO NOTHING`、rss `ON CONFLICT (source_id,guid) DO UPDATE`（`content` 空填充 CASE 保持现状）、manual `ON CONFLICT (source_id,url) DO UPDATE`；无 URL 的 RSS inline 行 `url` 为空、按 `(source_id,guid)` 落库；`_filter_existing_content_urls` 的无 URL 按 guid 查库分支保留；
  - item 72 仍单独修热榜 `DO NOTHING` 空正文回写；本稿的 settled 落库校验（§3.6.3：`processed>0` 或回读 `article_has_content`）在 item 72 未合入期间兜底；
  - `Storage` 新增方法：`list_failure_urls(task_type, statuses)`（backend list）、`find_articles_by_image_urls(urls)`（**单条批量查询**，替代逐 URL `position()` 全表扫；现 `postgres.py:3043-3052` 无索引约每 URL 一次全表扫描）、`apply_image_updates(article_id, mapping, image_storage)`（§3.6.4 单事务，含 `SELECT ... FOR UPDATE`、`news_distilled.content_hash` 刷新）；`FileStorage`（Local/S3）新增 `exists(key)`（L1 head/exists）。
  - `mark_failure_retried` SQL 修：`context = context || jsonb_build_object('error', %s)` 真正持久化 error（现签名有 error 但 SQL 未用，`postgres.py:3002-3023`）。
- `news/downloader.py` 新增（WorkerPool + Downloader + 请求/响应 dataclass）。
- `main.py:74-96`、`:207-209`：注册并运行 `ImageUpdate` job（新建 Crawler、try/finally stop，沿用 item 68 模式）；`config.py::_load_crawler_config` 白名单加新键；`config/config.yaml` 加注释示例；`_get_pg_db` 加锁 double-check（§3.7）。
- `_record_content_fetch_failure`/`_record_image_download_failures`/`_record_*` 语义保留（image 记录在 update_images 中使用）。

#### 3.6.6 analyze 与派生层（并发安全）

- **顺序与开关**：主链路 `fetch_all`/`fetch` 的 `analyze=True`：parse 成功 → `_analyze_items([article])` → 即时 persist → PG 派生层；`enrich_content`/content retry/backfill/cloud sync/web refetch `analyze=False`（保持现状不新增 analyze）；失败/空正文条目只算 heat。
- **初始化并发安全**：`_get_analyzer`、`_get_embedding_client`、`_get_pg_db` 都加锁 double-check（或批次开始前主线程一次性初始化），避免 20+ continuation 并发首建多个 analyzer/embedding/连接池实例。
- **agent 后端并发安全**：`AgentAnalyzer` 的 `distill_batch` 内部 `asyncio.run` 且共享 LangChain `ChatOpenAI`（绑定 event loop），不能让多个 continuation 线程各自调用；Crawler 增加专用**单线程 Analyzer worker**（唯一 event loop/ChatOpenAI owner；接收文章，可在 worker 内合小批/按 `distill.max_concurrency` 调度，continuation 取结果），jieba 后端可 inline。embedding 调用经 Crawler 级互斥或同一专用线程串行使用共享 client。
- **图片更新与蒸馏 hash 交互**：`apply_image_updates` 在同一事务刷新匹配的 `news_distilled.content_hash`（§3.6.4），保证图片本地化后带图文章的提炼行仍通过 `_DISTILLED_FRESH_JOIN` 新鲜度校验、不会被 backfill 重烧一轮 LLM。
- `retry_failed_tasks` 末尾的 distill 重试/backfill 段保留；`with_image`/`image_download` 段移出。

### 3.7 配置

- 新增键（必须写入 `config.py::_load_crawler_config` 白名单 `:85-101` 与 `config/config.yaml` 注释示例，同步 `config/README.md`）：
  - `crawler.source_workers`（默认 8，<1 钳 1）：Fetcher 并行抓源线程数（SourceRunner 线程池大小）。
  - `crawler.image_max_workers`（默认 16，<1 钳 1）：图片 pipeline Downloader 的 HTTP worker 数。
  - `crawler.download_images`（默认 true）：图片更新 pipeline 开关；false 时不下图片、不记图片失败、正文保留远程 URL。
  - `crawler.image_update_circle`（默认 60，分钟）：ImageUpdate job 调度间隔。
- **PG 连接池预算（并发 continuation 首次把 20+16 路写库变成现实）**：`postgresql.max_connections` 默认与 config.yaml 从 10 提到 **48**（预算：主链路 `max_workers` 20 + 图片 `image_max_workers` 16 + web/sync/其它余量 12；config.py:196/config.yaml:325 同步默认值与 README）；`_get_pg_db` 加锁 double-check（现 `crawler.py:234-240` 无锁懒建竞态）；如需进一步保护可在 `PostgreSQL.get_conn` 加等待/超时（实施时定）。低配环境显式改小 `max_connections` 时可能 PoolError，需如实报错并记日志（不静默）。
- 沿用：`max_workers`（主链路 HTML 池，代码/config.py 默认 8，config.yaml 20）、`timeout`、`max_retry`、`waf_request_interval`、`retry_batch_size`、`retry_backoff_base_minutes`、`failure_retention_days`。
- 不再需要 v3 的 `image_cap = min(image_max_workers, max_workers - html_reserve)` 跨类型配额公式（主链路与图片 pipeline 池隔离）；`image_max_workers` 直接作为图片池大小。
- 不开放配置：WAF lane 并发（每域名固定 1）、WAF 域名名单（沿用 `_WAF_DOMAINS`）；扫描窗口沿用 `failure_retention_days`。

### 3.8 文档同步

- `docs/crawler.md`：改写为 Fetcher 并行抓源 + 批次合并 + 主内容 pipeline（即时落库）+ 图片更新 pipeline（lazy/可关）+ WorkerPool/按域名 lane；修正 WAF 域名 3→4（含 36kr）；删除两段式/ImageProcessor/旧重试描述。
- `docs/storage.md:73` 等 ImageProcessor/guid 描述；`CLAUDE.md:151-193`、`:176` 等旧实现描述同步；模块清单加 `news/downloader.py`、SourceRunner/ImageUpdate job；WAF 域名单补 36kr。
- `config/README.md`：补 4 个新键 + `postgresql.max_connections` 新默认值（48）说明。
- 本设计文档与后续实施文档引用保持有效。

## 4. 备选与取舍

| 方案 | 做法 | 代价/结果 | 结论 |
|---|---|---|---|
| A 局部修补 | 保留两段式与独立 ImageProcessor 池，修全局 WAF 锁、重试串行 | 改动小，但阶段屏障、主链路等图片、策略散落仍在 | 不选 |
| **B 统一 Downloader + WorkerPool 并行工作模型** | 本稿：统一入口、两通道、按域名 lane、文章状态机、本地 continuation | 中等改动；线程模型风险可控 | **主人已定方向** |
| C asyncio 重写 | 全链路 async/aiohttp | 瓶颈不在线程切换；与同步 parser/DB/analyzer 桥接改动大 | 不选；接口稳定后可换 HTTP 通道内部实现 |

**并发粒度取舍（主人已定 C）**：

| 粒度 | 做法 | 代价/收益 | 结论 |
|---|---|---|---|
| A 文章级完整原子任务 | 一个 worker 做完下载→解析→图片→保存 | 简单但多图文章占住 worker、跨文章图去重难 | 不选 |
| B 所有阶段都拆原子任务 | 下载/解析/保存/替换全进队列 | 状态传递/大对象搬运；parse/替换受 GIL 无并行收益 | 不选 |
| **C 文章状态机 + WorkerPool 网络原子任务 + 本地 continuation** | §3.5.0 | 网络并发与隔离最好，本地步骤无调度开销 | **主人已定** |

**主链路与图片的耦合（主人 2026-12-21 文档评论已定）**：旧设计（等图片齐再 persist）被推翻——旧方案图片慢会拖住阅读且无法关图片；选定**正文解析后立即 persist，图片下载拆为独立、lazy、可关闭的 ImageUpdate pipeline**，正文保留远程 URL，图片异步 update 回写。

**Source 获取（v7 主人 2026-12-21 决定）**：v4 曾定并行增量 channel；v7 主人决定去掉 fetcher→downloader 之间的 channel 生产消费，改为**并行抓源 + 批次合并**：Fetcher 在 `source_workers` 线程池并行抓取，全部返回后按配置顺序合并，沿用现有 URL 去重（source priority 最高）/已有正文过滤，再逐条提交 WorkerPool；文章完成即 analyze+persist 的增量落库不变。统一数据结构复用现有 `NewsItem`（§3.4，主人评论：不新增类）。**主人最终决定（v6）**：保留 `guid` 与无 URL 的 RSS inline `content` 透传；`url` 可为空（用 `(source_id,guid)` 唯一）；Storage 保持现有唯一键，不做迁移。

**命名**：`Fetcher` 保持原名不改（主人 2026-12-21 评论），子类 `NewsnowFetcher`/`RssFetcher` 保留原名；统一数据结构复用现有 `NewsItem`；`Downloader`（我的建议；`Grabber` 与 `grab-one` 冲突；`Fetcher` 已用于来源）；`ImageUpdate` 为我的建议名。

**开源工具/参考模型**：标准库 `ThreadPoolExecutor`/`queue` 足够；不引 Celery/RQ/Dramatiq/arq/taskiq（需 broker，`failed_tasks` 已承担持久重试）与 Ray/Dask/Prefect/Airflow/Dagster（重型）；Crawlee/Scrapy 作概念参考不采用（URL 抓取中心/框架重）；crawl4ai `arun_many`（`MemoryAdaptiveDispatcher`/`SemaphoreDispatcher`/`RateLimiter`/stream）只做页面抓取批处理，不能调度图片保存/DB 回写，也不是按 WAF 域名的 lane，仅用作 WAF 浏览器通道实现。

**我的自决（主人/CTO 可推翻）**：
- 复用现有 `NewsItem` 作统一结构（已含 guid/content/url/tier/priority/sentiment/crawled_at 等，Fetcher 只填来源字段，后续阶段补其余）；校验放 Fetcher 产出边界；SourceRunner 并行抓源、按配置顺序合并、按 hostname 共享限速器；不做 channel/在途准入；跨源 URL 去重沿用现有 priority 规则（无 URL 按 `(source_id,guid)`）；慢源等全部返回，受单源 timeout/重试上界约束。
- ImageUpdate job 独立调度、默认 60min、扫描窗口 7 天按 `updated_at`；图片存储 `_resource_storage`；写带日期路径 `news/{D}/images/xxx`；批次末 `apply_image_updates`（`SELECT FOR UPDATE`、锚定路径、legacy 存在性校验、长度降序）；**图片批次被 stop 中断完全不 apply**；单 URL canonical target_dir + blocked_urls。
- 主链路 per-article analyze→persist（`fetch_all`/`fetch` analyze=True；retry/enrich/cloud/refetch False）；落库校验（processed/readback）才算 settled；`mark_failure_retried` 把 error 写进 context；analyzer/embedding 一次性加锁初始化 + agent 后端专用单线程 Analyzer；PG 池预算默认 48。
- `apply_image_updates` 同事务刷新 `news_distilled.content_hash`（选择不重烧 LLM）；未找到实际文件的 legacy 裸路径保留不固化、不更新 updated_at。
- `Downloader` 类名；解析/保存为 continuation 不入队；`cli/grab.py --images` 保留并适配为单篇立即下载（DB 单篇 update_images；本地文件保留 `images/xxx` 相对路径）；WAF 域名自适应降级另评估不纳入 v8。

## 5. 技术上下文

- 现有一体化抓取/等图片链路：`news/crawler.py:373` `fetch_all`（`:414` `normalize_item_urls`、`:417` 去重、`:419` 过滤已有正文、`:422-423` `enrich_content`、`:426` `_analyze_items`、`:429` `persist`、`:430-433` `_persist_distilled`/`_persist_embeddings`）；`:446` `enrich_content`；`:499` `_run_batch_parse`；`:748` `_download_and_parse`；`:802` `_run_batch_image_download`；`:297` `fetch`（`:345-371` parse/失败抛异常/分析/持久化/派生）；`:828-832` 图片目录 `news/{today}/images`；`:853-876` 图片 URL 长度降序替换；`:253` `_get_executor`、`:261` `_get_image_processor`、`:208` `session()`；调用点 `:423`、`:1603`、`:1917`、`:2014`。
- WAF/浏览器现状：`:74` `_WAF_DOMAINS`、`:555` `_is_waf_domain`、`:569` `_ensure_crawl4ai`（`:605-628` 启动 `ready.wait(120)` 缺错误传播）、`:630` `_recycle_crawl4ai`、`:648` `_throttle_waf_request`、`:666` `_download_with_crawl4ai`（`:686-687` 把启动失败误报 `"stopped"`）、`:2048` `stop`、`:2107` `close`、`:2130` `_close_crawl4ai`、`:2162` `_force_stop_crawl4ai_driver`。
- 图片/存储：`news/images.py:44` `ImageProcessor`、`:125` `download`、`:175` `_download_and_save`、`:222-235` 保存重试 3 次、`:237` `_extract_filename`、`:75-82` `EXT_MAP`；`web/news.py:52-67` `_resolve_image_paths`（现状盲 `replace("images/")`，需改单趟锚定）；`storage/postgres.py:3043-3052` `find_articles_by_image_url`（无索引逐 URL 全表 `position` 扫）、`:3054-3068` `update_article_image_url`（单 URL `REPLACE` + `updated_at=NOW()`）；`updated_at` 被多处改动：`postgres.py:74/:92/:2787/:3064-3066`、`crawler.py:828-832` 目标目录按保存当天；`_extract_image_urls` `news/crawler.py:1018`。
- 蒸馏 hash 契约：`storage/postgres.py:140-157` `_DISTILLED_FRESH_JOIN`（`sha256(left(content,4000))` 等值 join）、`:1810`/`:1871-1917` 检索/实体聚合；`news/crawler.py:1310-1312` `_content_hash`、`:1339-1358` `_persist_distilled`/`_persist_embeddings`；改动 content 必须同事务刷新 `news_distilled.content_hash`。
- 连接池/analyzer：`storage/postgres.py:220-224` `ThreadedConnectionPool(maxconn=配置)`、`:1343-1355` `get_conn`；`config.yaml:325` `postgresql.max_connections: 10`、`config.py:196` 默认 10；`news/crawler.py:234-240` `_get_pg_db` 无锁懒建、`:272-280` `_get_analyzer`、`:1314-1337` `_get_embedding_client`；`news/analyzer/agent.py:89-120`/`:133-141`/`:182-213` `AgentAnalyzer`（`asyncio.run` + 共享 `ChatOpenAI`）。
- 来源：`news/fetcher/fetcher.py:8` `Fetcher`、`news/fetcher/__init__.py` 导出；`news/fetcher/newsnow.py:39` `NewsFetcher`、`:195` `NewsnowFetcher`、`:222` `fetch`、`:108` `crawl_websites`（`:111-184` 间隔/jitter、`:136-170` 同平台 title 合并/ranks/published_date）；`news/fetcher/rss.py:64` `RSSParser`、`:367` `RssFetcher`、`:382` interval、`:445` `fetch_feed`、`:596` `fetch`、`:612-618` jitter、`:524-550` inline HTML（无 URL）条目（保留）；`news/models.py:9` `NewsItem`。
- 重试/失败：`news/crawler.py:1036` `_record_content_fetch_failure`、`:1060` `_record_image_download_failures`、`:1088` `_retry_content_fetch_failures`、`:1132` `_retry_one_content_fetch`（`:1144` `normalize_url`）、`:1252` `_backfill_missing_content_failures`、`:1563` `retry_failed_tasks`（`:1595-1613` content settle 顺序；`:1617-1621` image 段将移出）；`storage/postgres.py:2824` `record_failure`（`:2844-2852` pending 唯一键）、`:2900` `get_pending_failures`、`:2989` `mark_failure_completed`、`:3002-3023` `mark_failure_retried`（签名有 error 但 SQL 未存）、`:2856` `get_missing_content_articles`、`:2971` `article_has_content`、`:1359` `save_news_data`（`:1449` processed/skipped）、`:101-119` `_HOTLIST_INSERT_SQL`/`_RSS_INSERT_SQL`/`_MANUAL_INSERT_SQL`（唯一键保持现状，不迁）。
- 配置/CI/调度：`config.py:85-101` `_load_crawler_config` 白名单；`config/config.yaml` `crawler` 段（`max_workers: 20`、`waf_request_interval: 3`）；`cli/crawl.py:46` `fetch_all(OutputStyle.SQLITE)`（默认 `with_content=False`，`news/crawler.py` 签名 `373-377`）；`pyproject.toml:38` `addopts = "-m 'not integration'"`；`main.py:74-96` daemon 每轮新建 Crawler、`main.py:207-209` 其他 job 注册/运行参考；`main.py:179` web 共享 Crawler；`web/news.py:135-146` `_run_fetch_url`、`:152-181` `_run_refetch`、`:140/:162` with_image 调用；`cli/grab.py:14/:27/:40-42`；`docs/storage.md:73`。
- URL 清洗：`utils.py:78` `normalize_url`（`:88-93` 无 query 原样返回含 fragment）、`:114` `MAX_IMMEDIATE_RETRIES`、`:117` `http_get_with_retry`；调用方 `web/news.py:545`、`scripts/migrate_normalize_urls.py`；测试 `tests/test_url_normalize_pipeline.py`。
- 解析：`news/parser/parser.py:37` `HtmlParser`、`:54` `parse`；`news/parser/registry.py:9` `Registry`、`:70` `parse`；站点注册 `news/parser/sites/__init__.py`。
- 相关文档/测试：`docs/crawler.md`、`docs/parser.md`、`docs/storage.md`、`CLAUDE.md:146-194`、`docs/specs/2026-12-20-daemon-crawler-resource-leak.md`；现有测试 `tests/test_crawler_images.py`、`tests/test_crawler_crawl4ai.py`、`tests/test_crawler_stop.py`、`tests/test_crawler_dedup.py`、`tests/test_refetch.py`、`tests/test_web_routes.py`、`tests/test_failure_retry.py`（`:628-662`）、`tests/test_cloud_sync.py`、`tests/test_url_normalize_pipeline.py`。
- 前置/并行独立问题：item 66、72、74、75。

## 6. 边界与错误处理

- **Source 阶段边界**：`SourceRunner` 用 `ThreadPoolExecutor(source_workers)` 并行跑 enabled `Fetcher.fetch_items()`，单源失败只记日志返回空、不中断其他源；结果按配置顺序合并（同优先级去重确定性），线程池调用内创建并 join。无 URL 的 RSS 条目保留 inline fallback（`<content:encoded>` 解析为 markdown 放 `content`，`guid` 为身份，直接进解析/分析/落库，不走 HTML 下载）；`url` 与 `guid` 都无的无效条目丢弃并记日志；URL 清洗在 Fetcher 产出前对非空 URL 调用 `clean_url`（行为与现状逐字一致，§3.4）；非 Fetcher 入口（`Crawler.fetch` 入口——新增保护、web fetch/refetch、重试 context 还原、云端行还原、迁移脚本）仍逐个调用 `clean_url`；删除 `normalize_item_urls` 无遗漏（原唯一调用点 `crawler.py:414` 已由 Fetcher 内清洗替代）。**限频归属**：`SourceRunner` 按 hostname 共享限速器（一个 host 一把计时，同 host 多源共享；不同 host 并行），保留各来源 interval/抖动与 NewsNow 合并/ RSS max_items/max_age_days 语义。**去重**：跨源同 URL 沿用现有 priority 规则（同 priority 保留配置顺序在前者），无 URL 按 `(source_id, guid)` 去重；DB 已有正文过滤批量查询、无 PG 一次失败整批跳过。落库唯一键保持现状：hotlist `url`、rss `(source_id,guid)`、manual `(source_id,url)`，不做迁移。
- **主链路边界**：`with_content=False`（CI）不创建 Downloader/浏览器线程、不 import crawl4ai；SourceRunner 线程池调用内创建并 join；保留 `_analyze_items`（heat）+ SQLite 一次批 persist；已有正文过滤在无 PG 时一次探测失败整批跳过（不逐条重试）；不下载任何资源。有 URL 的 NewsItem 创建文章状态后提交 HTML（无 channel/在途准入，队列无界但单轮有界）；无 URL 但有 inline content 的 RSS 条目与 enrich 传入的已有 content 条目直接解析/分析/落库（不下载 HTML，图片由 image pipeline 后续处理）；无图片阶段。文章 persist 逐篇/就绪即写，不等其他下载；persist 失败不标任何成功。
- **落库校验与失败条目**：`settled` 必须 `save_news_data processed>0` 或回读 `article_has_content(url)` 为真；热榜 `ON CONFLICT DO NOTHING` skip（正文没写入）不算 settled，retry 批次按 failed 走 `mark_failure_retried`，普通抓取状态 failed；空正文失败元数据行按现状持久化（HTML 失败记 `failed_tasks`；解析 None 不记 failed_tasks 只落空正文等 backfill）；`analyze` 开关写死（`fetch_all`/`fetch` true；retry/enrich/cloud/refetch false）；PG 派生层随 persist 后写。
- **WAF 判定与 lane**：去 `www.` 匹配 `_WAF_DOMAINS`；WAF 站点图片走 HTTP（图片 pipeline，无浏览器）；lane 对象状态 `starting|ready|failed` + `start_error`，启动异常/超时捕获并写入真实错误（`"browser lane start failed: <err>"`），该 lane 后续任务立即返回同真实错误不等待；只有全局 stop 返回 `"stopped"`；挑战检测沿用 `_WAF_CHALLENGE_SIGNS`；回收保留 force-stop driver 兜底；stop/close 关所有 lane、启动中 lane 唤醒停止、不重建。
- **失败与重试**：HTTP 共 3 次尝试（`MAX_IMMEDIATE_RETRIES=3`，2s/4s 退避）；浏览器共 `max_retry`（默认 3）次尝试；stop_event 可中断在途与退避；`"stopped"` 不写 `failed_tasks`；解析 None 在重试契约算 failed（普通抓取不写正文只打印，质量分类归 item 74）。`mark_failure_retried(task_id, error=...)` SQL 必须 `context = context || jsonb_build_object('error', %s)` 真正持久化 error；content retry 的 completed 只在落库校验通过后标；failed 用 `mark_failure_retried`（不得 `record_failure` 吞 pending 行）；backfill 先 `record_failure` 再进批次；重试批次 `analyze=False`。
- **图片 pipeline 边界**：`download_images=false` 完全 no-op（无请求、无失败记录、无 job）；扫描窗口按 `updated_at >= now - failure_retention_days`；SQL 宽预筛 `content ILIKE '%http%' OR content ILIKE '%<img%' OR content ILIKE '%![%'` + Python `_extract_image_urls` 精确提取；每个 URL 本轮唯一 canonical target_dir（到期 pending 失败任务用 context，否则批次日期 D）；`blocked_urls = 全部 pending/failed URL − jobs_by_url`（jobs 优先；未到期 pending 与 permanent-failed 不绕过退避）；single-flight key `(storage, target_dir, url)`；下载/保存失败每 key 记一次 `image_download`；保存重试 3 次；图片只走 HTTP、不建浏览器；占位符非法 URL 入口 `"invalid url"` 快速失败，每轮各留一条失败记录到 7 天清理（预期，item 74 过滤）。
- **图片批次 stop**：被 stop 中断时**完全不 apply**（不写 DB、不改 content/updated_at、不标 completed/retried）；到期任务保持 pending 等下一退避窗口；新 URL 下次扫描；已保存文件下次可能重复下载（覆盖幂等）。
- **图片路径/回写边界**：成功 `saved_path = news/{D}/images/xxx`（带日期，web 直解，不依赖 updated_at）；到期任务引用文章用 `find_articles_by_image_urls(urls)` 单条批量查询（不做逐 URL 全表 `position`）；`apply_image_updates(article_id, mapping, image_storage)` 单事务 `SELECT content, updated_at, created_at ... FOR UPDATE` 在最新 content 上计算；**单趟锚定本地路径**（只匹配 Markdown `](...)`/HTML `src="..."` 里的本地相对路径，远程 `http(s)`/`//`/`/media/...`/带日期 `news/...` 不动，禁止盲 replace `images/`）；legacy 裸 `images/` 先做存储 `exists` 校验（候选日期：当前 `updated_at`、`created_at`、failed_tasks 历史 target_dir 日期），命中才归一为 `news/{date}/images/...`，找不到保留裸路径不固化并 warning；新映射按 old_url 长度降序替换；仅实际变更时 UPDATE content，**`updated_at = NOW()` 仅当有变更且无 unresolved legacy bare path**；**同事务按与 `_DISTILLED_FRESH_JOIN` 相同口径刷新 `news_distilled.content_hash`**（无行 no-op），避免检索丢提炼行/重烧 LLM；并发 refetch/cloud sync 整字段覆写时后提交者胜，被覆盖的图片本地化下轮扫描重新做；DB 回写失败不标 completed。web `_resolve_image_paths` 改单趟锚定正则（先带日期路径直解 `/media/...`，再 legacy 裸 `images/` 按 `updated_at` 日期；远程 URL 不动、幂等）。
- **回调/锁规则（硬）**：回调在 Downloader 释放所有锁与在途状态后执行；continuation 中不在持锁时调用 submit/parse/save/DB；批次锁只护内存状态；回调异常必须捕获并在 `finally` 结算/记录，不能挂死等待方。
- **停止/取消**：主链路/图片批次都有 `cancelled`；`stop` 后迟到回调丢弃不改 item；已落库文章保留；未完成保持未落库（web refetch 保留原正文）。`Crawler.stop()/close()` 关主链路与图片 Downloader 实例、lane 浏览器、事件循环、线程池；幂等不抛异常。
- **ImageProcessor 细节保留**：保存失败重试 3 次（间隔 2**attempt）；文件名/Content-Type 扩展名映射（无扩展名回退哈希）；Referer=文章 URL；替换正文 URL 按长度降序一次替换（防短 URL 前缀误替换，沿用 `crawler.py:855-876`）。
- **并发安全**：`_get_pg_db`/`_get_analyzer`/`_get_embedding_client` 加锁 double-check 或批次前主线程一次性初始化；PG 池 `postgresql.max_connections` 默认 48（20+16+12 余量，config.py/config.yaml/README 同步）；`apply_image_updates` 行锁串行；agent 后端 analyze 经专用单线程 Analyzer（唯一 event loop/ChatOpenAI），多个 continuation 不各自 `asyncio.run`；embedding 调用经互斥/专用线程。
- **配置/CI**：4 个新键（`source_workers` 8、`image_max_workers` 16、`download_images` true、`image_update_circle` 60）进 `config.py::_load_crawler_config` 白名单与 config.yaml/README；`source_workers/image_max_workers` <1 钳 1；`Crawler.__init__` 不创建线程/浏览器、模块不顶层 import crawl4ai；`fetch_all` 签名默认 `with_content=False` 不变。
- **派生层**：保持 `fetch()`/`fetch_all()` POSTGRESQL persist 后的 `_persist_distilled`/`_persist_embeddings`（随每篇文章 persist 后立即调用）；`enrich_content` 不自动 analyze/persist；图片更新同事务刷新 content_hash（见上）。

## 7. 风险与遗留

- **Source 并行抓取但不与下载重叠**：source 阶段全部返回后才去重并提交下载；与 v4 channel 方案相比少了“首条源结果立即开抓”的秒级重叠，换来无 channel 样板代码、去重保持现有 priority 规则与确定性（结果按配置顺序合并）。同 host 源在共享限速器下仍近似串行，收益是不同 host 源并行与原 hotlist→RSS 串行消除。
- **图片延迟/关闭**：主链路落库时正文含远程图片 URL；本地化延迟到 ImageUpdate 周期（默认 60min）；关闭开关时永远远程加载（依赖外网可达/防盗链）。风险是远程图裂/慢，但正文阅读不受影响。
- **legacy 裸路径 drift**：旧图片实际目录日期来自下载当天，`updated_at` 被 retry/refetch/upsert 挪动，现状就可能已 drift。`apply_image_updates` 按候选日期做存储存在性校验，命中才固化；找不到文件则保留裸路径、不固化、不更新 `updated_at` 并 warning；找不到的旧图仍可能按现状日期解析失败（不新引入损坏，但也不保证修复），处置口径 §9.1。S3 存在性检查为额外 HEAD 请求，注意量。
- **蒸馏 hash 刷新**：图片更新改 content 必须在同事务按 `_DISTILLED_FRESH_JOIN` 同口径刷新 `news_distilled.content_hash`；漏刷会让带图文章提炼行被判 stale 并触发 `batch_distill` 重烧 LLM。选刷新而非改哈希口径（改动小）；需跨模块测试覆盖，成本口径送主人知晓（§9.2）。
- **PG 连接池并发**：默认 48（20+16+12 余量）；daemon crawl/image 并发 + web 共享池；若环境把 `postgresql.max_connections` 调小到并发以下，`get_conn` 会抛 PoolError（显式失败记日志，不静默）；可后续加等待/超时（实施时定）。`_get_pg_db` 加锁。
- **analyzer/embedding 并发**：agent 后端经专用单线程 Analyzer 串行（单 event loop/ChatOpenAI），避免跨 loop 破坏，但 LLM 吞吐按该线程串行/其内部调度；jieba 后端 inline 不受影响。embedding 调用串行化可能略增 persist 延迟。
- **图片扫描成本**：每轮 ImageUpdate 扫近 7 天 `updated_at` 文章（宽 SQL 预筛 + Python 精确提取）；量大后需 `updated_at` 索引/缩短窗口/增量游标（遗留优化）；到期任务引用文章用单条批量查询（不做逐 URL 全表扫）。
- **多浏览器资源**：WAF 域名各自浏览器（最多 4 个）并发活跃，内存/CPU 高于现状单浏览器；实测线程/chrome 进程/内存（item 68 验收）；超预算降级共享 2 槽按域名亲和（接口不变）。
- **WAF 行为**：按域名 lane 并行后总并发提高；各域名仍串行 3s+抖动，观察 1–2 轮日志确认挑战率不上升；上升则降频或回退域名间串行。
- **continuation 占住 worker**：解析、图片保存（S3 + 3 次退避重试，最坏十几秒）、markdown 替换、DB 更新在 continuation 里同步执行，占 worker 槽位；WAF lane 专用 worker 也承担该文解析/落库；实测明显影响再拆独立 work kind（模型接口不变）。
- **前置 item 72**：热榜 `DO NOTHING` 不修空正文空转仍在；本稿落库校验已使“skip 不算 settled”，但与 item 72 的 upsert/content 填充修复需协调；建议先合 72、66 再做本重构。
- **旧测试改写**：`test_crawler_images.py`、`test_crawler_crawl4ai.py`、`test_crawler_stop.py`、`test_failure_retry.py`、`test_cloud_sync.py`、`test_url_normalize_pipeline.py`、`test_crawler_dedup.py`、`test_refetch.py`、`test_web_routes.py` 等以旧私有方法/dict schema 为断言对象；等价迁移到新接口/`NewsItem`（含 guid/content）/两条 pipeline 契约，不删覆盖；`test_failure_retry.py` 的 “mark completed only after persist” 保留并去掉等图片部分。
- **无 URL RSS inline 条目**：依赖 feed 自带全文，内容/图片以 feed 为准、无页面可重抓；落库 `url` 为空、按 `(source_id,guid)` 唯一；其正文里的远程图片由 image update pipeline 后续扫描本地化（按 `updated_at` 窗口）。当前 enabled 源实测 `empty_url=0`，风险低但保留能力。
- **Source 并发收益**：同 host（NewsNow 平台、RSSHub）在 per-host 共享限速器下仍近似串行；收益是跨 host feed 并行与 hotlist/RSS 两大块并行（原为串行）；验收按日志实际时间。
- **慢源延迟合并**：SourceRunner 等最慢源；故障/慢源最坏约 timeout×3+退避（NewsNow ~75s、RSS ~96s）后才返回空/超时，其他源结果已拿到但要等它才进入去重/下载，整批下载推迟该时长；正常秒级。若实测出现再考虑 source 阶段 deadline（跳过未完成源）作后续优化。
- **单轮内存**：合并后的 `NewsItem` 列表与未完成文章状态都在内存（单轮数百条量级），无在途准入；若未来源数量/条目数暴涨再考虑分批窗口（遗留）。
- **遗留优化**：HTTP 通道换 aiohttp（接口不变）；图片 pipeline 跨轮复用；下载失败指标/告警（item 75）；web/batch 常驻 Crawler 关机清理（§9）；WAF 静态域名自动降级：A 阶段（确定性信号 403/412/429/503、WAF cookie/header、挑战特征 + 进程内 learned 集合，首次命中立即短路升级浏览器）另开 item 挂 item 75 辖区、重构合入后再做；B 阶段（200 静默垃圾页靠 parser 质量兜底）等 item 74 落地后再评估；本次仅保留 §3.5.3 路由单点 seam；浅层 `_DISTILLED_FRESH_JOIN` 若改哈希口径需另评估。
- **待主人确认**：§9 全部（legacy 处置、hash/连接池口径、默认值、CI、常驻 crawler、lane 启动失败、命名/排期）。
- **实施时定**：锁粒度/单测拆分；S3 `exists` 实现与候选日期探测细节；池等待超时。

## 8. 验证与验收要点

### 8.1 命令

- 单元回归：`uv run pytest -q`（`pyproject.toml` 默认 `-m 'not integration'`）
- 重点定向：`uv run pytest -q tests/test_downloader.py tests/test_source_fetcher.py tests/test_crawler_content_pipeline.py tests/test_image_update.py tests/test_crawler_stop.py tests/test_crawler_images.py tests/test_crawler_crawl4ai.py tests/test_failure_retry.py tests/test_cloud_sync.py tests/test_url_normalize_pipeline.py tests/test_crawler_dedup.py tests/test_refetch.py tests/test_web_routes.py tests/test_parser_*.py tests/parser_sites/`
- 集成测试：`uv run pytest -q -m integration`，前置：本地 PostgreSQL 与 MinIO 已起（`docker compose up -d`）且 `.env` 可用；无环境时明确未验证，不算通过。
- 浏览器通道单测用 stub/monkeypatch lane（不启动真实浏览器）；真实浏览器只在人工/daemon 对比轮跑。

### 8.2 必须覆盖的测试用例

- **Fetcher / NewsItem / 并行抓源**：
  - 复用现有 `NewsItem` 作全链路条目结构（不新增类，字段含 guid/content；有 URL 时 url 已 clean_url；无 URL 的 RSS inline 条目 url 空、guid 与解析后的 markdown content 保留；url 与 guid 都为空的无效条目在 Fetcher 产出边界丢弃并记日志；rank/ranks/source_type 正确；NewsItem 其他既有构造路径不受校验改动影响）；RSSParser 保留 guid；NewsNow 同平台 title 合并/ranks、RSS max_items/max_age_days 与 inline fallback 保留。
  - 无 URL inline 条目端到端：Fetcher 产出带 guid+content（markdown）→ 去重按 `(source_id,guid)`、跳过已有正文 → 不走 HTML 下载 → 直接 analyze/persist（content 含远程图片 URL）→ 图片由 image pipeline 后续按 `updated_at` 窗口本地化。
  - 并行抓源：多个源并发执行（一个源延迟不阻塞其他源开始抓取，但 `fetch_all` 等全部源返回后合并）；结果按配置顺序合并；单源异常不影响其他源且返回空；`source_workers` 生效/钳制；线程池调用内创建并 join（无残留线程）。
  - 按 hostname 共享限速器：同 host 多源共享最小间隔（NewsNow ±15%/RSS ±20% jitter）、不同 host 并行。
  - 去重：跨源同 URL 保留 source priority 最高者（同 priority 保留配置顺序在前者）；无 URL 同 `(source_id,guid)` 去重；DB 已有正文 URL/`(source_id,guid)` 跳过；无 PG 时一次探测失败整批跳过（不逐条重试）。
  - 无 channel：不存在 `item_channel`/ingest consumer/在途准入；停止信号在提交前检查（cancelled 后不再 submit）。
- **主内容 pipeline（即时落库、不等图片）**：
  - mock 下载器：A 下载快、B 慢，A parse+persist 在 B 完成前已写入 DB（无整批等待）。
  - 主链路完全不调用图片下载/不创建图片 Downloader；persist 后正文保留远程图片 URL；`download_images=false` 无图片请求/无 `image_download`/正文远程 URL。
  - 落库校验：`save_news_data` skipped / processed=0 / readback 无 content → 不算 settled；热榜冲突 skip 用例走 failed→`mark_failure_retried`（retry）或 failed（普通）；失败条目仍持久化元数据空正文行；parse None 不记 failed_tasks、仍落空正文；persist 异常保持 pending。
  - pending 协议：先加 pending 再 submit；submit 异常/回调异常仍终结；stop 后迟到回调不改 item、不再提交剩余条目、等待循环不挂死。
  - `enrich_content` 只富化不 analyze/persist；`fetch` 入口调 clean_url（新增）、失败抛异常；`fetch_all` 主链路 analyze=True、统计口径 total/hotlist/rss+persisted/failed；`retry` analyze=False；`fetch_all` PG 下派生层仍写。
  - CI：`with_content=false` 不 import crawl4ai、不创建 Downloader/浏览器线程，SourceRunner 线程池调用内创建并 join，保留 `_analyze_items` + SQLite 一次批 persist。
- **content_fetch 重试契约（content-only）**：
  - stop 打断重试批次 → 未完成条目不 persist、不标 completed、保持 pending；
  - failed 项调用 `mark_failure_retried`（非 `record_failure`）且 `context.error` 实际持久化为真实错误（`mark_failure_retried` SQL 用例）；
  - 仅 settled 项 persist，persist 成功后标 completed；persist 失败保持 pending；backfill 先 `record_failure` 建 pending 后走同一契约；
  - 重试批次 `analyze=False`（不调用 analyzer）；`test_failure_retry.py:628-662` 顺序语义保留。
- **Image Update pipeline**：
  - `update_images()` 按 `updated_at` 窗口扫描到远程图；`download_images=false` 全程 no-op；到期失败任务 URL 用 context target_dir、其余用今天 D，同 URL 不会双 key；`blocked_urls = pending/failed − jobs`，未到期与 permanent-failed 被跳过，jobs 优先于 blocked；
  - 同一 URL 被 2 篇引用 → 下载 1 次、保存 1 次、两篇都替换为 `news/{D}/images/xxx`；web `_resolve_image_paths` 单趟锚定：远程 URL 含 `/images/` 不被改写、带日期路径直解、legacy 裸路径按 updated_at、两遍幂等；
  - 批次末 `apply_image_updates`：`SELECT FOR UPDATE`；旧裸 `images/` 经存储存在性校验命中才归一；文件不存在则保留裸路径且**不更新 updated_at**（warning）；新映射按 old_url 长度降序（前缀 URL 不错替换）；仅实际变更才 UPDATE；`news_distilled.content_hash` 同事务刷新 → 检索仍水合、不触发重提炼（跨模块用例）；
  - 与 refetch/cloud sync 并发：后提交者胜，被覆盖后下轮扫描重新本地化；
  - stop 中途：图片批次完全不 apply、不标 completed/retried、到期保持 pending、再次运行可重下（幂等）；`image_download` 到期任务成功 → DB apply 成功后才 `mark_failure_completed`；失败 `mark_failure_retried(real error)`；stopped 保持 pending；
  - `find_articles_by_image_urls` 批量查询（一次查询而非逐 URL 全表扫）；非法/占位符 URL 快速失败并记失败（每轮到 7 天清理，预期）；ImageUpdate job 新 Crawler + finally stop 无残留；`image_max_workers` 生效。
- **WorkerPool / Downloader / WAF lane**：
  - HTML 与图片不同池互不阻塞；WAF HTML 走域名 lane、普通域名/图片不走；慢 WAF 域名不阻塞其他域名与 HTTP；
  - lane 启动抛异常/超时 → 状态 failed、`start_error` 真实文本、后续任务立即返回真实错误并记 `content_fetch`（不干等 120s、不误报 stopped）；stop 唤醒启动中 lane；stop/close 关闭所有 lane 浏览器/事件循环/worker 不重建；force-stop driver 兜底保留；
  - HTTP 共 3 次尝试/退避、stop 可中断；非法 URL 直接失败不发请求；stop 后 submit 立即 `"stopped"`；
  - 生命周期 item 68：stop/close 释放线程池/浏览器/事件循环/lane worker；stop 后不重建。
- **并发基础设施**：
  - 并发 persist 超原 maxconn=10 规模的用例（N 路并发写库不抛 PoolError；`postgresql.max_connections` 默认 48 被 config 读取）；`_get_pg_db`/`_get_analyzer`/`_get_embedding_client` 并发首调只建一个；
  - agent 后端 N 篇并发 continuation：经专用单线程 Analyzer 串行、无跨 event loop 复用错误；jieba inline；embedding 调用串行/线程安全；
  - 配置白名单读取 4 个新键与钳制（source_workers 8 / image_max_workers 16 / download_images true / image_update_circle 60 / postgres max_connections 48）；Storage 唯一键保持现状（hotlist url / rss `(source_id,guid)` / manual `(source_id,url)`，无 URL 的 RSS inline 按 `(source_id,guid)` 落库）与现有 upsert 行为用例（不做 URL 唯一迁移）。
- **细节保留**：图片保存重试 3 次、文件名/扩展名规则、Referer；`clean_url` 行为（无 query 保留 fragment、有 query+fragment 去追踪参数与 fragment、`platform_id` 不传）与调用点；文档断言不替代行为断言；无新增 skip/xfail；`test_parser_*`/`parser_sites` 全过。

### 8.3 真实一轮抓取对比（人工）

- 同一配置跑 crawl 与 ImageUpdate：确认主链路文章解析后立即出现在 web/DB（不等图片）；图片随后按 ImageUpdate 周期更新，页面图片 URL 为 `/media/news/{date}/images/...` 且能打开；检索仍返回提炼字段、无新增重提炼。
- 记录 crawl 耗时、WAF recycle 次数、并行抓源总耗时 vs 原 hotlist/RSS 串行、线程峰值/结束后线程/chrome 进程/内存与 item 68 基线持平、PG 连接使用不超 48。
- 关闭 `download_images` 跑一轮：无图片请求/无 image 失败记录、正文显示远程图。
- 抽样输出：标题覆盖/元数据/空正文/失败记录条数与预期一致（item 72 修复后空正文显著下降）。

## 9. 待主人复核/确认

1. **legacy 裸 `images/` drift 处置口径**：推荐采用“存储存在性校验（当前 updated_at 日期 → created_at 日期 → failed_tasks 历史 target_dir 日期）命中才归一；找不到则保留裸路径不固化、不更新 `updated_at` 并 warning”；是否接受、或要另做存量迁移修复（fail 的旧图不保证修好）。
2. **蒸馏 hash 口径**：`apply_image_updates` 同事务刷新 `news_distilled.content_hash`（推荐；不重烧 LLM、改动小）；替代方案是改哈希口径剔除图片路径（影响面大）。请知晓成本口径。
3. **PG 连接池默认值 10→48**（config.py/config.yaml/README 同步）；低配环境覆写风险自担。
4. **图片更新默认值**：`download_images=true`、`image_update_circle=60` 分钟、扫描窗口 `failure_retention_days`（7 天）；可调整。
5. **CI 只取列表不下载的现状**：建议维持（`with_content=False`，本稿加约束与测试）。
6. **web/batch 常驻 Crawler 关机从不 stop()**：拆 lane 后 web 抓过 WAF 会常驻最多 4 套浏览器到进程退出；是否纳入本次清理？建议单独 follow-up。
7. **WAF lane 启动失败误报 `"stopped"`**：建议本稿一并修（§3.5.3 已写机制）；如不愿扩大范围可回退遗留。
8. **命名/排期**：`Fetcher` 不改名（现有基类+子类）、复用 `NewsItem`（主人评论）；保留 guid 与无 URL inline 透传、Storage 唯一键保持现状（主人 v6 最终决定）；v7 去掉 channel 改为并行抓源+批次合并（主人 2026-12-21 决定）；`Downloader`/`ImageUpdate`（我的建议）；实施顺序建议先 66/72 再做本重构。

## 10. 修订对照（含 v4 主人评论与 v5 CTO 评审折入索引）

- v8 / 主人 2026-12-21 文档评论：Fetcher/NewsnowFetcher/RssFetcher 不改名、复用现有 NewsItem（不新增类）、校验放 Fetcher 产出边界；normalize_item_urls 删除影响说明；慢源影响上界；grab-one --images 保留并单篇立即适配；WAF 自适应降级另评估；§9 重编号 8 项 → §3.1/§3.4/§3.6.2/§3.6.4/§3.6.5、§4、§6、§7、§9、§10
- v7 / 主人 2026-12-21 决定：去掉 Fetcher→Downloader 的 channel 生产消费，改为并行抓源 + 批次合并（按配置顺序）+ 沿用现有 priority 去重与已有正文过滤；删除 first-seen、ingest consumer、在途准入与背压 → §1、§2、§3.1/§3.2/§3.3/§3.4/§3.6.1/§3.6.2/§3.6.5、§3.7/§3.8、§4、§6、§7、§8、§9、§10
- v6 / 主人最终决定：保留 guid 与无 URL RSS inline fallback（NewsItem 含 guid/content、url 可空、身份 `(source_id,guid)`）+ Storage 唯一键保持现状不做迁移 → §1/§2 目标 1、§3.4、§3.6.1/§3.6.5、§4、§5、§6、§7、§8.2、§9.8（撤销 v5 的去 guid/URL 唯一迁移决定）
- v5 / 主人追加决定（已被 v6 撤销）：去掉 guid、URL 唯一、无 URL 源条目丢弃 + Storage 唯一键迁 URL → §2 目标 1、§3.4 schema/唯一标识、§3.6.1/§3.6.5、§6、§8.2、§9.9
- v5 / CTO 阻塞 1（distilled hash 刷新）→ §3.6.4 步骤 6、§3.6.6、§6、§7、§8.2
- v5 / CTO 阻塞 2（PG 池 10→48 + `_get_pg_db` 锁）→ §3.6.5、§3.7、§5、§6、§7、§8.2、§9.3
- v5 / CTO 阻塞 3（锚定路径解析/归一，禁盲 replace）→ §3.6.4 步骤 6、§6、§8.2
- v5 / CTO 阻塞 4（analyzer/embedding 并发安全，agent 专用线程）→ §3.6.6、§5、§6、§7、§8.2
- v5 / CTO 阻塞 5（legacy 存在性校验，找不到不固化/不 bump updated_at）→ §3.6.4、§6、§7、§8.2、§9.2
- v5 / CTO 重要 6-16：重试 analyze=False（§3.6.3/3.6.6）；落库校验 settled（§3.6.1/3.6.3）；`mark_failure_retried` 存 error（§3.6.3/3.6.5/§6）；`list_failure_urls`/blocked/jobs 优先（§3.6.4/§6）；ImageUpdate stop 不 apply（§3.6.4/§6/§8.2）；`SELECT FOR UPDATE` 并发 refetch（§3.6.4/§6）；per-host 限速器与既有合并/age 语义（§3.4/§6/§8.2）；CI 约束修正（§2 目标 11、§3.6.1/§6/§8.2）；`find_articles_by_image_urls` 批量查询（§3.6.4/§3.6.5/§7）；WAF lane 启动错误容器（§3.5.3/§6/§8.2）；在途准入背压（§3.4/§6/§7/§8.2）
- v5 / CTO 建议 17-24：删除清单与调用点（§3.6.5）；`Crawler.fetch` clean_url 新增说明（§3.6.2/§6）；锚点与测试列表（§5/§8.1）；updated_at 仅变更时更新/宽预筛/非法 URL 预期（§3.6.4/§6）；NewsItem 核对（§3.4/§8.2）；返回统计口径（§3.6.1/§3.6.2）；ingest 异常收尾（§3.4/§8.2）；文档同步与配置检查（§3.7/§3.8/§8.2）
- v5 二轮 CTO（迁移面 1 重要 + 2 建议）：迁移保留规则写死（有内容优先/updated_at/id；空字段补齐、不比输入更空；双非空不拼接）+ 全 source_type 碰撞扫描含 manual + manual upsert 并入 URL 统一 + 备份/单事务/演练回滚 → §3.6.5、§7、§8.2；first-seen 身份不变 + 后到内容空填充用例 → §3.6.5/§7/§8.2；`NewsItem.url` 无默认值 + `__post_init__`/产出端非空校验 → §3.4/§8.2
- v4 主人评论 1-3（Fetcher/NewsItem、即时落库+图片 lazy pipeline、source channel）→ §2/§3/§4/§6/§8
- v3 并发模型 C（WorkerPool+状态机+continuation）与 v2 CTO 19 条 → §2/§3.5/§3.6/§4/§6/§8/§9
