# 图片原始 URL 映射表与自动补图（image_origins）设计文档

> 2026-12-23 修订：定时 S3 全量对账自愈已移除，改为 CLI 手动检查；以 docs/specs/2026-12-23-image-origin-reconcile-cli.md 为准。

- 日期：2026-12-22
- 状态：已按 CTO 最终评审意见修订，待 CTO 复评 / 待主人批准
- 关联 Item：#83

## 1. 背景与痛点

现状图片更新 pipeline（`news/crawler.py:1520` `update_images`）每 60 分钟扫描近期文章正文里的远程图片 URL，下载保存到 resource S3（MinIO）`news/{D}/images/{文件名}`，然后通过 `apply_image_updates`（`storage/postgres.py:3206`）把正文里的远程 URL **覆盖替换**成带日期的本地相对路径 `news/{D}/images/{文件名}`，同时刷新 `news_distilled.content_hash` 并推进 `updated_at`。

三个痛点：

1. **原图 URL 丢失**：成功替换后，正文只剩本地路径，数据库里没有任何地方记录原始远程 URL（`news_images` 表已废弃，`failed_tasks` 只留失败且 7 天清理）。如果 S3 丢对象，无法按原 URL 重下，也没有第二层保障。
2. **正文被图片下载改动**：图片下载会改写 `content`、`updated_at`，必须连带刷新 `content_hash`，让提炼/检索层和正文写入互相牵连；每次图片下载都触发正文事务。
3. **发现方式靠反复扫描正文**：每轮都要把近期文章正文拉出来做宽筛 + URL 提取，已下载图片只能靠“URL 已被替换掉”来判断不用再下；正文如果保持原 URL 就无法区分“没下过”和“下过了”。

另外存量还有两笔旧账（本次不做迁移）：旧裸路径 `images/...` 的日期靠 `updated_at` 猜，日期漂移的 8,003 篇文章约 44% 图片当前 404；带日期路径是 12-21 新 pipeline 才写入的。

本次的隐藏代价（独立评审指出，已知并接受）：关闭 `apply_image_updates` 会顺带停掉现状里“下载成功时把旧裸 `images/...` 路径改写成带日期路径”的那层部分生效的迁移（`postgres.py:3254-3276` + `crawler.py:1707-1742`），旧裸路径的偶发迁移也一起停止，统一留到后续迁移任务处理。

## 2. 目标 / 非目标 / anti-goals

### 目标

- 独立映射表 `image_origins` 记录 `原始图片 URL ↔ 本地存储 storage_key`，作为来源记录与待下载队列。
- **图片下载链路不再改写 `news_articles.content` / `updated_at` / `content_hash`**；正文是远程 URL 就一直是远程 URL。
- 文章内容写入 PostgreSQL 时，把其中的远程图片 URL 登记进映射表（`storage_key = NULL` 表示待下载）。
- 图片 job 每轮消费 `storage_key IS NULL` 的待下载行；下载失败沿用 `failed_tasks(image_download)` 退避重试。
- 每轮先做一次 S3 对账：已映射 `storage_key` 在 S3 中不存在的行回置 `storage_key = NULL`，同轮重新下载，实现 S3 丢图自愈。
- 详情页渲染时按映射表把远程图片 URL 替换为 `/media/{storage_key}`；未命中则保留远程 URL 直连。

### 非目标

- 不做存量旧路径迁移（旧裸 `images/...` → 带日期路径）——等新设计上线验证后再做。
- 不改已存在的本地路径正文的显示逻辑（`_resolve_image_paths` 保持现状）。
- 不改文件名生成规则，不处理同名覆盖碰撞（映射表如实记录两行指向同一 `storage_key` 并告警）。
- 不改图片下载器、重试/退避机制、浏览器/WAF 通道策略。
- 不改 SQLite 路径（图片 pipeline 本来只在 PostgreSQL 上跑）。
- 不改前端模板、CSS、JS；页面输出的仍是普通 `<img src="/media/...">` 或远程 `<img src="https://...">`。
- **接受对外内容消费者拿到远程 URL**：`agent/mcp/news_server.py:267` `get_news_detail` 等返回的 content 是正文原文，新设计后里面是原始远程图片 URL（不是本地路径）；这是有意行为，不在本次改为本地路径替换。
- 不复活废弃的 `news_images` 表；不改 `update_article_image_url`（仅测试调用）等死代码。

### anti-goals（出现即算失败）

- 图片下载成功或失败导致 `news_articles.content` 或 `updated_at` 或 `news_distilled.content_hash` 发生变化。
- 为了保留原图信息往正文注入 `data-origin` / 附带链接 / 其它属性。
- 把图片字节存进 PostgreSQL。
- 每轮 60 分钟重新扫描全表正文来发现 URL（首次 7 天种子除外）。
- 映射表查询出错导致新闻详情页 500（必须降级为原样远程 URL 并记日志）。
- S3 LIST 失败（异常/超时）被当成“对象列表为空”，从而清空全部 `storage_key`。
- 新图下载后详情页仍显示远程 URL（映射/渲染链路没接通）。
- 已有本地路径的旧文章显示回归（`_resolve_image_paths` 行为被破坏）。

## 3. 总体技术结构

### 3.1 角色与数据流

```text
【写入（正文落库时，同一事务/页）】
  文章写入 PG（save_news_data / update_article_full）
    → 共享提取 + 归一（extract_image_urls / normalize_image_url）
    → INSERT image_origins ... ON CONFLICT DO NOTHING（storage_key = NULL）
         │
         │ 待下载队列（storage_key IS NULL）
         ▼
【图片 job（每 60 分钟，入口 main.py:230）】
  1. S3 对账：LIST news/ 下 images key
       缺失 → UPDATE image_origins SET storage_key = NULL, updated_at = NOW()
       LIST 失败 → 跳过对账不清映射
  2. 消费待下载：SELECT ... WHERE storage_key IS NULL
       过滤 blocked / 退避中的 failed_tasks
  3. Downloader（带 referer）下载 → 存 S3 news/{今天}/images/{文件名}
  4. 成功：UPDATE image_origins SET storage_key = %s, updated_at = NOW()
             （对应失败任务标 completed）
     失败：record_failure('image_download')，storage_key 保持 NULL
         │
         │ 映射表 image_origins（original_url_hash → storage_key）
         ▼
【显示（web/news.py 详情页）】
  GET /news/{id}
    → 提取图片位置的远程 URL
    → normalize_image_url + sha256，批量 SELECT original_url_hash, storage_key
       命中 → 远程 URL 换成 /media/{storage_key}
       未命中 → 保留远程 URL（浏览器直连）
    → 现有 _resolve_image_paths（已有本地路径 → /media/...，不改）
    → Jinja markdown 渲染 → <img src="/media/news/..." | "https://...">
    → 浏览器 GET /media/news/... → media_proxy → 302 presigned 跳转 S3
```

### 3.2 映射表

```sql
CREATE TABLE IF NOT EXISTS image_origins (
    original_url_hash CHAR(64) PRIMARY KEY,   -- sha256(归一化 URL) hex
    original_url      TEXT NOT NULL,          -- 归一化 URL（保留 query）
    storage_key         TEXT NULL,              -- 已下载: news/YYYY-MM-DD/images/xxx；NULL=待下载/丢失
    referer           TEXT NOT NULL DEFAULT '', -- 首次登记时所在文章 URL，下载时作 Referer
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),  -- 首次登记时间
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()   -- 最近一次映射变更时间（写入/清空 storage_key）
);
CREATE INDEX IF NOT EXISTS idx_image_origins_pending
    ON image_origins (created_at) WHERE storage_key IS NULL;
CREATE INDEX IF NOT EXISTS idx_image_origins_storage_key
    ON image_origins (storage_key);
```

- 主键用 `sha256(canonical_url)`：图片签名 URL 可能超过 Postgres btree 单条索引项上限（约 2.7KB）；正常 URL 也省索引空间。查询方先归一化 + 算 hash。`CHAR(64)` 依赖 sha256 hex 永远是 64 个字符的固定长度假设。
- `storage_key IS NULL` 统一表示“待下载”与“已下载但 S3 丢失被对账回置”，无需状态枚举。`updated_at` 语义为“最近一次映射变更时间”：下载成功写入/更新 `storage_key` 时 `updated_at = NOW()`；对账把 `storage_key` 回置 `NULL` 时也 `updated_at = NOW()`；健康行对账不写库所以不动，`created_at` 首次登记后不变。
- 同一 URL 被多篇文章引用只占一行；`created_at` 保持首次登记时间；`referer` 存首次登记时的文章 URL（后续 `ON CONFLICT DO NOTHING` 不改写），下载时作为 `Referer` 请求头（沿用现有 `update_images` 传 `referer=文章 URL` 的行为，`news/crawler.py:1664-1667`；`Downloader._download_http` 在 `news/downloader.py:817` 发送）；没有文章 URL 时为空串/不发。
- 索引 `storage_key` 供恢复/对账/反查一个对象对应哪些来源 URL。
- 建表走 `PostgreSQL._run_migrations` 新增一段幂等 migration（`information_schema.tables` 检查风格同现有 `failed_tasks` migration），同时补进 `storage/postgres.sql` 供全新库初始化。

### 3.3 URL 归一规则（共享函数）

新增共享工具模块（如 `news/image_urls.py`；具体文件名实施时定），导出：

- `normalize_image_url(raw: str) -> str`：
  1. 去首尾空白；
  2. HTML 实体解码（`&amp;` → `&`）；
  3. 协议相对 `//host/...` 补成 `https://host/...`；
  4. 丢弃 `#fragment`；
  5. **query 原样保留**（不排序、不删参数、不改编码）；path 大小写不动；`http://` 与 `https://` 不合并。
- `image_url_hash(canonical: str) -> str`：sha256 hex。
- 远程图片 URL 提取 + 锚定替换函数，供三处共用：
  - 入库登记：只提取图片目标位置（Markdown `![...](url)` 与 HTML `<img ... src="url">`），过滤合法远程 URL（http(s):// 与 `//`）；
  - 详情页替换：同样只匹配图片目标位置，按原始字符串锚定替换；
  - 排除非远程（`images/`、`news/`、`/media/`、`data:`）；
  - **跳过围栏代码块**（复用现有 `strip_fenced_blocks`，与 `_extract_image_urls` 一致）：登记和渲染替换都跳，避免 juejin 等代码块里的 `![x](url)` 被当成图片目标登记/改写；
  - **HTML 属性正则统一用 `(?<![-\w])src=`**（与 `crawler.py:1325` 提取器一致），不用 `web/news.py:53` 现有会产生 `\bsrc=` 误配 `data-src` 的写法；Markdown 目标匹配沿用 `_MD_IMG_TARGET_RE` 形态并在代码块外执行；
  - 现有 `_resolve_image_paths` 保持不动（其自身行为不在本次改动范围）。

现状抽样：近期 177 条远程图片 URL 中 87 条（49%）带 query（如七牛 `?imageView2/2/w/1000/format/png/...`），属于功能性参数，绝不能剥。全库抽样 `&amp;` 0 条（解析层已 `html.unescape`）、协议相对 Markdown 6 条、fragment 0 条。

已知取舍（我的 call）：host 不做大小写归一——同一 host 的大小写两种拼写各占一行、各下载一次；方向保守（`ON CONFLICT DO NOTHING` 不去重），无错误影响，接受。

### 3.4 登记写入（候选入表）

在 PostgreSQL 内容写入的三个入口挂接：`save_news_data`（`storage/postgres.py:1431`，覆盖主抓取、`grab` 入库、云端同步 `sync_from_cloud`）、`update_article_content`（`:2807`，**当前无生产调用方，仅测试调用**）、`update_article_full`（`:2817`，生产 refetch 走这里）。

#### 事务语义（已按 psycopg2 2.9.12 实测/文档核实，推翻现有注释的“savepoint”说法）

- psycopg2 的 `with conn:` 是**整个事务提交或回滚**（正常退出 commit，异常回滚），**不是 savepoint**；`_execute_batch_retry`（`:1592-1633`）docstring 写的“savepoint”是错误认知：每成功退出一页（100 行）就已经提交了，后续页失败/重试回滚不了已提交页。
- 因此**登记必须与那一页正文 INSERT 在同一个 `with conn:` 块内提交**：同一事务里先 INSERT 正文并拿到返回行，再做 `image_origins` 插入，二者同生共死；不能把登记放在 `_execute_batch` 全部跑完之后（那时正文早已逐页提交，“一并回滚”不成立）。
- **登记异常不得被 `except psycopg2.Error`（`:1612`）吞掉走 100→10→1 降级**：否则系统性登记失败（如表/列不存在）会整批文章静默变成 `processed=0, skipped=N`。实现须把登记段移出该 try，或把登记异常包装成非 `psycopg2.Error` 的子类（如 `ImageOriginRegistrationError`）重抛；异常退出 `with conn:` 会回滚该页正文 INSERT，调用方收到异常（显式失败）。
- `update_article_content` / `update_article_full` 现有 `with self.get_conn() as conn:` 块内补登记，异常直接向外抛（不在内部吞）。

#### 逐分支登记规则（四个 UPSERT SQL 模板 `:150-198` 精确行为）

| 分支 | RETURNING 返回行 | 本次是否写入正文 | 是否登记候选 |
|---|---|---|---|
| 新插入（hotlist / RSS / manual / fallback） | 是 | 是（新正文） | 登记 |
| hotlist 冲突：旧 `content` 为 NULL/'' 且新 content 非空 | 是（`DO UPDATE ... WHERE` 满足） | 是（回填新正文） | 登记 |
| hotlist 冲突：旧 `content` 非空，或新 content 为 NULL/'' | 否（WHERE 过滤） | 否 | 不登记 |
| RSS 冲突：旧 `content` 为 NULL/'' | 是 | 是（`CASE` 回填 `EXCLUDED.content`） | 登记 |
| RSS 冲突：旧 `content` 非空（无论新旧内容是否相同） | 是 | 否（`CASE` 保留旧正文） | 不登记 |
| manual 冲突（`_MANUAL_INSERT_SQL` 覆盖） | 是 | 是（覆盖为 `EXCLUDED.content`） | 登记 |
| `skip_existing`（RSS / manual `DO NOTHING`） | 否 | 否 | 不登记 |
| fallback 插入报错 | — | — | 报错 |

- 判定标准是“**该行本次是否写入了正文**”。注意 RSS/hotlist 保留旧正文时 RETURNING 仍返回最终行且 content 可能是旧值；已实测 ON CONFLICT DO UPDATE 的 RETURNING 里表别名指向最终行、`excluded` 不允许出现在 RETURNING，**不能靠 `返回 content == 传入 content` 判定**（旧正文非空且与新内容相同是重抓 RSS 的常态，会误判）。实现可用“upsert 前同事务按冲突键查旧 content 是否为空”或等价 SQL 改造来精确区分；`hotlist` 的 WHERE 已天然过滤掉未写入行，`skip_existing` 不返回行。
- `referer`：`save_news_data` 取该条的 `item.url`；`update_article_content` / `update_article_full` 取该文章 `url`。无正文/无远程图片 URL 不写任何行。

登记 SQL：

```sql
INSERT INTO image_origins (original_url_hash, original_url, referer)
VALUES (...), ...
ON CONFLICT (original_url_hash) DO NOTHING;
```

- 已存在行（含已有 `storage_key`、已有 `referer`）不受影响，不重复下载、不覆盖映射；
- 登记失败 → 该页正文 INSERT 一起回滚，异常向 `save_news_data` 调用方抛出，不静默。

### 3.5 图片 job（每 60 分钟）

入口仍为 `ImageUpdate` job（`main.py:230`，周期 `crawler.image_update_circle` 默认 60）。每轮：

1. **对账（先做；仅完整周期轮次执行）**：
   - 分页 LIST S3 `news/` 前缀（现有 `S3Client.list_objects` 默认 `max_keys=1000` 会截断且失败返回 `[]`，对账需用不截断的分页实现，且**失败必须能区分**：返回错误/抛异常/None，不能当空集）；
   - 只取 key 形如 `news/.../images/...` 作为存在集合；
   - **仅 S3 资源存储支持列举**；`LocalStorage`（`storage/files.py:68-99`）没有列举接口，此时跳过对账并记一条日志，不报错；
   - `SELECT original_url_hash, storage_key FROM image_origins WHERE storage_key IS NOT NULL`，对 `storage_key` 不在存在集合的行执行 `UPDATE ... SET storage_key = NULL, updated_at = NOW()`（对存在的行**不写库**，避免每轮 30 多万行 UPDATE）；
   - LIST 失败：记日志，跳过本轮对账（不清任何映射），继续后续待下载处理。
2. **消费待下载**：
   - 候选 = `SELECT original_url_hash, original_url, referer FROM image_origins WHERE storage_key IS NULL`；
   - `failed_tasks` 退避/跳过语义沿用现有：到期失败重试受 `retry_batch_size` 限制，其余 pending/failed 阻塞；新 pending 不受限；历史 `failed_tasks.context->>'url'` 可能是未归一化 URL（`//`、HTML 实体等），与队列比对前用 `normalize_image_url` 归一；归一后没有对应 `image_origins` 行的到期任务不驱动下载，留在表里由 7 天清理自然过期；
   - `failed_tasks` 去重索引按原串 `COALESCE(context->>'url','')`（`postgres.py:424-427`），同一归一化 URL 可能存在多条历史 pending/failed 行：按归一化 URL 分组只下载一次；**成功后把该归一化 URL 匹配到的所有 pending/failed 行统一标 completed**（避免残留行让 URL 永远被 `blocked_urls` 阻塞）；到期任务对应队列行**已有 `storage_key`** 时直接把这些任务标 completed，不再下载；
   - 下载统一用 `original_url`（已归一化），`referer` 取行里的 `referer`（空则不发 Referer 头）；single-flight key 仍包含 `(storage, target_dir, canonical_url)`，保存到 `news/{今天}/images/{文件名}`（`_image_filename` 不改）；
   - 成功：`UPDATE image_origins SET storage_key = %s, updated_at = NOW() WHERE original_url_hash = %s`；对原来有失败任务的 URL 统一 `mark_failure_completed`；写映射失败按 apply 失败处理，不标 completed；
   - 失败：沿用现有内联 `pg.record_failure("image_download", ...)`（`crawler.py:1763-1773`）记 `failed_tasks(task_type='image_download', context.url=canonical_url, context.article_url=referer, ...)`，`storage_key` 保持 NULL。
3. **按文章限定调用（`cli/grab.py --images` 用）**：
   - `update_images(article_urls=[...], force=True, ...)` 签名保持：从这些文章已落库的 `content` 里提取远程图片 URL（归一化），**先对这些 URL 做一次幂等 `INSERT ... ON CONFLICT DO NOTHING` 登记**（保证映射表缺失/文章早于功能上线时 grab 也能工作），再只处理匹配的 `image_origins` 行；`force=True` 时无视已有 `storage_key` 强制重下并更新映射；**`force` 仅在限定调用生效，完整周期轮次传 `force=True` 时忽略并记日志（不解除 blocked、不重下已映射行）**；
   - 限定调用**跳过 S3 对账**（不触发每小时那种全量 LIST，不阻塞交互命令）；
   - 文章未落库或正文无远程图片 URL 时不下载；`fetch_with_local_images`（MARKDOWN/HTML 本地输出）路径不变，不经过映射表。
4. **挂接移除**：`update_images` 不再扫描正文（`_scan_image_articles` 不再用于常规发现，仅种子 CLI 可复用同口径逻辑）、不再调用 `find_articles_by_image_urls` / `apply_image_updates`、不再刷新正文/hash/updated_at；`apply_image_updates`、`rewrite_article_image_content` 等旧函数暂保留不删（后续迁移旧数据可能复用），但不在图片 pipeline 调用链上。
5. **返回口径**（保留 `update_images` 现有四个键，语义重定义）：

   | 键 | 新语义 |
   |---|---|
   | `scanned` | 本轮从 `image_origins` 选中的候选行数（`storage_key IS NULL` 且未被退避阻塞 + `force` 选中的已映射行） |
   | `downloaded` | 本轮下载并保存成功的行数 |
   | `failed` | 本轮下载或保存失败的行数 |
   | `applied` | 本轮成功写入/更新 `image_origins.storage_key` 的行数（≤ `downloaded`；写映射失败不计；不再表示正文改写篇数） |

   S3 对账的缺失置空数量不进返回字典，只记日志/统计打印。

### 3.6 详情页显示（渲染时替换）

`GET /news/{article_id}`（`web/news.py:436`）目前对 content 做 `_resolve_image_paths`（`:58`）后用 `{{ article.content | markdown }}` 渲染（`news_detail.html:57`，mistune `escape=False`，`web/config.py:52`）。

新增一步，在 `_resolve_image_paths` 之前：

1. 从正文**图片目标位置**提取远程 URL（`http(s)://` 或 `//`），逐个 `normalize_image_url` + `image_url_hash`，去重后批量查：

   ```sql
   SELECT original_url_hash, storage_key FROM image_origins
   WHERE original_url_hash = ANY(%s) AND storage_key IS NOT NULL;
   ```

2. 单趟锚定替换：命中映射的图片目标，把该位置原始 URL 字符串替换为 `/media/{storage_key}`；未命中的远程 URL 保持原样；
3. 然后执行现有 `_resolve_image_paths` 处理正文里原本就是本地路径的部分（`news/...` → `/media/news/...`，旧 `images/...` → 按 `updated_at` 日期）——**该函数逻辑不改**；
4. markdown 渲染输出 `<img src="/media/news/...">` 或 `<img src="https://...">`。

要求：

- 正文没有远程图片 URL 时不发查询；
- 查表异常：记 warning 日志，正文原样继续渲染（远程图直连），**不得让详情页 500**；
- 渲染阶段不写缓存、不修改数据库；
- `/media/{path}` 路由（`web/news.py:452`）与 S3 presigned 流程不变。

### 3.7 首次上线种子

上线后一次性把最近 7 天文章登记进队列（与现有扫描窗口一致）：

- CLI 命令（如 `python -m cli.backfill_image_origins --days 7`，具体命令名实施时定）：查询 `news_articles WHERE updated_at >= NOW() - interval '7 days' AND content <> ''`，用共享提取/归一函数取远程图片 URL，批量 `INSERT ... ON CONFLICT DO NOTHING`；
- 幂等、可重复执行；不自动挂到每轮 job；**旧于 7 天的文章不登记**（维持现状：仍显示远程 URL，间接下载依赖源站可访问）；
- 已含本地路径的旧文章不会产生候选。

## 4. 备选与取舍

| 方案 | 做法 | 结论 |
|---|---|---|
| **A. 映射表 + 正文照旧替换**（前一版初稿） | 下载后 `apply_image_updates` 把正文 URL 换成本地路径，同时写 `(storage_key, original_url)` | 已被主人否掉：仍要改正文、刷新 `content_hash`、每轮扫正文发现 URL，且映射表丢了/不同步时页面仍依赖本地路径 |
| **B. 映射表 + 正文不替换 + 入库登记 + 对账自愈**（选定） | 正文永远是远程 URL；写入 PG 时登记 URL；job 消费 `storage_key IS NULL`；每轮 S3 对账把丢失对象回置 NULL | **主人已定**：正文与 hash 零改动；队列化后不需要扫正文；S3 丢图自动补；映射丢失也只是退化为远程直连 |
| C. 在 `news_articles` 加 JSONB 列存 `{storage_key: original_url}` | 不建新表，文章行内保存映射 | 否：共享图多文章重复存、行变宽、全量恢复/对账需扫大表、语义混杂 |
| D. 正文内嵌 `data-origin` / 文末附原链接 | 信息随正文保留 | 否（主人否决）：改正文会触发 `content_hash` 失效、需重烧 LLM 提炼，污染解析/前端 |

选定方案 B 的辅助取舍（**我的建议 / 我的 call**，主人未特别指定）：

- URL 归一：保留 query，仅做去空白、HTML 实体解码、`//`→`https://`、去 fragment；不做跨协议合并、不删跟踪参数。
- 主键用 URL 哈希而非 URL 文本（btree 长度上限、索引大小）。
- 队列状态用 `storage_key IS NULL`，不引入状态枚举列。
- 对账每轮做一次，全量 LIST + 内存比对；对健康行不写 `last_checked_at`，避免每轮几十万行更新。
- 渲染查表只对图片目标位置替换，复用锚定正则；查表失败降级为远程 URL。
- 种子范围与现有扫描窗口一致：`updated_at` 近 7 天（主人已定）。
- 对账频率每 60 分钟一轮（主人已定）。

## 5. 技术上下文

| 位置 | 现状 | 本次关系 |
|---|---|---|
| `news/crawler.py:1520` `update_images` | 扫描近期正文 → 下载 → `apply_image_updates` 改写 | 改为消费 `image_origins` 待下载队列 + 每轮 S3 对账；去掉正文扫描/改写调用 |
| `news/crawler.py:1428` `_scan_image_articles`、`1311` `_extract_image_urls`、`1418` `_is_candidate_image_url`、`1447` `_save_image_response`、`102` `_image_filename` | 扫描/提取/过滤/保存/命名 | 提取与过滤迁入共享工具模块；保存/命名/下载器不变 |
| `news/parser/quality.py:72` `is_valid_media_url` | 远程/协议相对 URL 校验 | 复用 |
| `storage/postgres.py:1431` `save_news_data`、`:1562` `_execute_batch`、`:1592-1633` `_execute_batch_retry` | 批量 UPSERT；docstring 误称 savepoint，实际 `with conn:` 每页提交/回滚 | 每页 INSERT + 候选登记放同一 `with conn:` 事务；用 RETURNING/等价手段区分本次是否写入正文 |
| `storage/postgres.py:2807` `update_article_content`（当前无生产调用，仅测试）、`:2817` `update_article_full`（生产 refetch） | 正文更新入口 | 更新成功同事务登记候选 |
| `storage/postgres.py:3206` `apply_image_updates`、`rewrite_article_image_content` | 正文替换 + hash 刷新 | 图片 pipeline 不再调用；函数暂保留 |
| `storage/postgres.py:2897` `record_failure`、`:3080` `mark_failure_completed`、`:3287` `cleanup_expired_failures` | `failed_tasks` 失败记录/重试/7 天清理 | 沿用；失败 URL 改用归一化 URL |
| `storage/postgres.py:331` `_run_migrations` | 幂等 schema migration | 新增 `image_origins` 表 + 索引 migration |
| `storage/postgres.sql` | 全新库 DDL | 同步新增 `image_origins` |
| `storage/s3.py:174` `list_objects` | 默认 `max_keys=1000`，异常返回 `[]` | 对账需新增不截断、可区分失败的分页 LIST 方法 |
| `web/news.py:58` `_resolve_image_paths`、`:436` 详情路由、`:445` 调用点、`:452` `/media/{path}` | 本地路径解析 + 渲染 + 媒体代理 | 详情路由在 `_resolve_image_paths` 前插入映射查表替换；其余不改 |
| `web/config.py:52` mistune 渲染 | `escape=False` | 不改 |
| `main.py:230` `ImageUpdate` job、`config.py:142` `image_update_circle` | 每 60 分钟触发 | 不改周期；job 内容改为“对账 + 消费队列” |

## 6. 边界与错误处理

| 场景 | 预期行为 |
|---|---|
| 正文无远程图片 URL | 写入不产生候选；详情页不发查询 |
| 同一 URL 多篇文章引用 | 表中一行；共享 `storage_key`；重复登记 `DO NOTHING` |
| 冲突 UPSERT 未实际写入正文（hotlist 旧正文非空 / RSS 旧正文非空 / `skip_existing`） | 按 §3.4 逐分支表判定：不从旧正文登记 URL；只登记本次真正写入正文的行（含 RSS/hotlist 旧正文为空时的回填分支） |
| 同一 URL 首次登记文章 URL 为空 | `referer` 空串，下载不发 Referer；后续文章再引用该 URL 不覆盖已存 referer（`DO NOTHING`） |
| 历史 `failed_tasks(image_download)` 是未归一化 URL | 比对前 `normalize_image_url`；能对上队列行的按退避处理，对不上的到期任务忽略并等 7 天清理；同一归一 URL 多条历史 pending/failed 行时去重下载，成功后统一标 completed；到期任务对应行已有 `storage_key` 时直接标 completed |
| 登记插入失败 | 该页正文 INSERT 一并回滚（同 `with conn:` 事务），异常向 `save_news_data` 调用方抛出；不被 `except psycopg2.Error` 降级吞掉 |
| 下载失败（网络/WAF/超时） | 记 `image_download` 失败任务，`storage_key` 保持 NULL，按既有退避重试；页面显示远程 URL |
| 保存失败/写映射失败 | 不标 completed，`storage_key` 保持 NULL，下轮重试；页面显示远程 URL |
| S3 对象丢失 | 详情页在该对象被对账发现前仍输出 `/media/{storage_key}` → S3 404（**至多一个周期的缺图窗口**，≤60 分钟）；下一轮对账置 `storage_key = NULL`（`updated_at = NOW()`），同轮/下轮重新下载并写入新日期 `storage_key` 后恢复。不是“立即回退远程 URL” |
| S3 LIST 失败/超时 | 记日志，跳过本次对账；不清空任何 `storage_key` |
| 非 S3 资源存储（`LocalStorage`） | 不支持列举 → 跳过对账并记日志；下载/队列/渲染其余逻辑照常 |
| 原 URL 已失效且 S3 丢失 | 下载持续失败并退避；映射保留原 URL 以便排查，无法自愈 |
| 两个不同原 URL 撞同一 `storage_key` | 两行共享 `storage_key`，后保存覆盖文件；写入 `storage_key` 时若发现该 key 已属于其它 hash，打 warning；显示都用被覆盖后的文件（既有命名问题，本次不修） |
| 页面查映射异常 | 记 warning，原样渲染正文（远程 URL），不 500 |
| 映射表为空/丢失 | 全部远程 URL 直连，页面可用；**不会自动恢复**——登记只发生在正文写入和种子 CLI，既有文章不会重写；需手动重跑种子 CLI（可放宽 `--days` 覆盖更老文章）或 grab 时幂等重登记。页面可用性降级正常 |
| `download_images=false` | 不跑图片 job（同现状），页面远程直连；**正文写入仍会登记映射行**（PG 写入层不感知 `download_images` 配置），行保持 `storage_key=NULL` 待下载，重新开启后由下一轮 job 消费（我的 call：不为此引入新配置/传参） |
| 代码围栏里的 `![x](url)` / `<img src>` | 共享提取与渲染替换都跳过围栏代码块，不收为候选、不改写 |
| `grab --images` | 入库后对单篇文章正文 URL 立即处理对应队列行（`force=True` 时无视已有 storage_key 重下），**不做全量 S3 对账** |
| 旧正文含裸 `images/...` 或 `news/...` | 不登记候选；`_resolve_image_paths` 按现状显示 |
| 文章 refetch 换新图 | 新 URL 登记为 NULL 待下；旧 URL 映射保留（孤儿行，无害） |
| 云端同步/换机 | 文章经 `save_news_data` 落库时自动登记远程 URL，新环境图片 job 自动补图 |
| 并发：页面读取时队列更新中 | `storage_key` 由 NULL→值原子生效；读到旧值就显示远程 URL，无一致性问题 |

## 7. 风险与遗留

- **每小时全量 LIST 成本**：当前 `news/` 下约 347,091 个对象、347 次 LIST（实测列表可拿到）；对象数与耗时随数据增长，若后续明显变慢再考虑改为增量对账或降频（主人已定每 60 分钟一轮）。
- **候选登记覆盖完整性**：生产正文写入 PG 的入口为 `save_news_data`、`update_article_full`（`update_article_content` 当前无生产调用，仅测试）；以后新增正文写路径必须调用同一登记 helper（风险点）。
- **`save_news_data` 的逐页事务改造**：psycopg2 `with conn:` 是整事务并非 savepoint（现有 `_execute_batch_retry` docstring 误称 savepoint、每页成功已提交）——实施必须把每页 INSERT（带 RETURNING）+ 登记放在同一 `with conn:` 块内，登记异常包装成非 `psycopg2.Error` 重抛不被页重试吞掉；同时保持原有页内 100→10→1 降级重试与 processed/skipped 计数语义，改造存风险，实施时需核对现有批量写入/失败重试测试。
- **现有测试改造面**：`tests/test_image_update.py`（旧扫描/改写行为，约 580 行）、`tests/test_storage_image_updates.py`、`tests/test_crawler_images.py`、`tests/test_failure_retry.py`、`tests/test_cli_grab.py`、`tests/test_main_daemon.py` 都围绕旧行为，需按新语义改写；`tests/test_postgres_lifecycle.py:156-168` 用 `fetchone.side_effect` 顺序给 migration 喂值，新 migration 的 `SELECT EXISTS` 会打乱顺序，必须同步更新。`_localize_item_images`（`crawler.py:497-499`）依赖迁出的提取函数，需保留兼容。
- **旧裸路径的偶发迁移停止**：关闭 `apply_image_updates` 后，下载成功顺带改写旧裸 `images/...` 的那层部分迁移也停止（见 §1），纳入后续迁移任务。
- **force 重下遗留孤儿对象**：`force=True` / 对账回置后重下会写到新日期 `storage_key`，旧对象没有 GC，只增不减；后续可做清理任务。
- **原 URL 失效**：恢复只是尽力而为；带签名/防盗链/已删除的原图无法补回；第一保障仍是 S3 自身备份。
- **7 天窗口外**：上线种子只覆盖近 7 天；更老文章里剩余远程 URL 不登记、不下载（与现状扫描窗口一致）。
- **旧数据两笔账未处理**：裸 `images/...` 的日期漂移 404，以及已写入本地路径文章没有原 URL 映射；待新设计上线验证后按另立迁移任务处理。
- **映射表孤儿行**：refetch 更换图片/URL 后旧行保留，后续如需清理另做。
- **Referer 取首次登记文章 URL**：同一图片 URL 被不同来源文章引用时只记第一次的 Referer（与现有“谁触发下载用谁”略有差异）；如某源站对 Referer 要求苛刻，可能影响下载成功率，可在对账/失败日志里观察。
- **本轮未验证**：S3 LIST 对账完整耗时、`save_news_data` RETURNING 改造细节、详情页查表实现的性能压测，均留待实施与验收阶段验证。

## 8. 文档同步（实施文档任务必须列上）

图片管线从“扫正文改写”换成“入库登记队列 + 渲染查表替换”，是行为级变化，实施计划需包含：

- `docs/crawler.md`：更新图片更新 pipeline 描述（队列消费、对账自愈、不再改写正文/不再刷新 `content_hash`、返回口径、种子命令）。
- `docs/storage.md`：新增 `image_origins` 表 DDL/字段语义/索引（pending 部分索引、storage_key 索引）、`normalize_image_url` + sha256 主键约定、登记与对账的读写方式。
- `docs/web.md`：详情页渲染段（现 `web.md:25`、`:88-91`）补“渲染时按 `image_origins` 把远程图 URL 替换为 `/media/{storage_key}`、未命中保留远程 URL、查表失败降级”的说明。
- `CLAUDE.md`：同步图片管线/相关入口（web 详情页渲染行、`update_images`、`storage` 方法）的说明，删掉/改写“图片下载替换正文并刷新 hash”的旧描述。
- `docs/specs/2026-12-21-downloader-refactor.md`：不改历史文档，但其“图片回写刷新 `news_distilled.content_hash`”的描述已被本设计取代，在 `docs/crawler.md` 里标注现状口径即可。
- 实施计划的任务里必须列上 §7 指出的存量测试改造（`test_image_update.py`、`test_storage_image_updates.py`、`test_crawler_images.py`、`test_failure_retry.py`、`test_cli_grab.py`、`test_main_daemon.py`、`test_postgres_lifecycle.py`）。

## 9. 验证与验收要点

每条对应 §2 目标/anti-goals，验收时逐条给出命令与观察结果：

1. **新图端到端（核心 anti-goal：下载后页面必须走本地图）**
   - 准备二选一：
     - 单篇：`python -m cli grab-one "<含远程图片的文章 URL>" --output-style postgresql --content --images`（`grab-one` 的 URL 是位置参数，`cli/grab.py:20-31`，`--output-style` 可用短选项 `-o`）；
     - 完整周期（daemon 定时器没有 HTTP 触发）：`.venv/bin/python -c 'from config import load_config; from news.crawler import Crawler; c = Crawler(config=load_config("config/config.yaml")); print(c.update_images()); c.close()'`；
   - `psql` 查：`SELECT original_url, storage_key FROM image_origins WHERE original_url LIKE '%<测试图>%'` → 1 行且 `storage_key` 形如 `news/YYYY-MM-DD/images/...`；
   - 查 `news_articles`：该文 `content` 仍含原始远程 URL；图片 job 前后对 `content`、`updated_at`、`news_distilled.content_hash` 拍快照比对，三者完全不变；
   - `curl -s http://127.0.0.1:8000/news/<id> | grep -o '/media/news/[^"]*'` → 出现本地 `/media/` 地址，且正文该图不再输出远程 URL；请求 `/media/news/...` 返回 200/302 到可打开的 S3 对象。
2. **未下载/下载失败回退**：构造必然失败的远程图片 URL → job 后 `image_origins.storage_key IS NULL`、`failed_tasks` 有 `image_download` 行 → 详情页 200 且该 `<img src="https://...">` 保持远程 URL。
3. **S3 丢图自愈**：删除某个已映射 `storage_key` 对应对象 →（对账前详情页请求该图得到 404，缺图窗口 ≤ 一个周期）→ 跑一轮完整 job（先对账后下载）→ 对账把它置 `storage_key=NULL（updated_at=NOW()）`，同轮/下轮重下并回填新的 `storage_key`（新日期路径）且对象存在 → 详情页图片地址随映射更新并可加载。
4. **对账 LIST 失败不清空**：mock S3 LIST 抛异常/返回错误 → 跑一轮 job → 所有 `storage_key` 保持不变，仅记日志。
5. **渲染查表失败不 500**：mock 映射查询抛异常 → `GET /news/<id>` 返回 200，异常图片保持远程 URL 并记 warning。
6. **登记逐分支（对照 §3.4 表）**：
   - 新插入含远程图 → 登记；
   - RSS 冲突旧 `content` 为空 → 回填新正文并登记；
   - RSS 冲突旧 `content` 非空（分别测新内容相同与不同）→ 不登记；
   - hotlist 冲突旧 `content` 为空 → 回填并登记；旧 `content` 非空 → 不返回不登记；
   - manual 冲突 → 覆盖并登记；`skip_existing` → 不登记；
   - 登记插入失败（mock `image_origins` 插入抛 `psycopg2.Error`）→ 该页正文 INSERT 回滚（查不到该行）、异常抛给调用方，且 `save_news_data` 不把它计为 skipped 静默成功。
7. **URL 归一**：单测覆盖 `normalize_image_url`——保留 query 原样（不排序不删）、`//host/a.jpg?x=1#f` → `https://host/a.jpg?x=1`、`&amp;` 解码、`http://host/a` 与 `https://host/a` 为不同 hash；同一 URL 重复登记 `DO NOTHING`。
8. **种子**：跑 `--days 7` 种子 CLI 两次 → 只有 `updated_at` 近 7 天文章里的远程图 URL 入表，重复执行行数不增；更老文章不登记。
9. **`grab --images` 限定调用**：mock S3 LIST 断言未被调用（跳对账）；删除对应 `image_origins` 行后仍能幂等登记并下载成功；`force=True` 对已映射 URL 重新下载并更新 `storage_key`。
10. **旧文章回归**：已有 `images/...` / `news/...` 本地路径的文章详情页输出与改前一致；`_resolve_image_paths` 既有测试全部通过；围栏代码块里的 `![x](url)` 不被渲染替换改写；`data-src="..."` 不被当成 `src=` 命中。
11. **返回口径**：`update_images` 返回值四键按 §3.5 表格语义，`applied <= downloaded`，失败场景数字对应一致。
12. **历史失败任务与多条 pending**：预置未归一化历史 `failed_tasks` URL（`//`/`&amp;` 形态）→ 正确归一参与阻塞/到期；没有对应 `image_origins` 行的到期任务被忽略等 7 天清理；同一归一 URL 多条 pending/failed 行 → 只下载一次、成功后全部标 completed、后续不再被阻塞；到期任务对应行已有 `storage_key` → 直接标 completed 不下载。
13. **`download_images=false`**：文章写入仍产生 `image_origins` 行且 `storage_key IS NULL`；不跑 job、不下载；详情页远程直连；改回 true 后下一轮队列被消费。
14. **Referer**：首次登记文章 URL 非空 → 下载请求带该 `Referer`；`referer` 为空 → 请求不带 Referer 头。
15. **非 S3 存储**：`LocalStorage` 下跑 job → 对账跳过并记日志，不报错。
16. **文档同步**：§8 的 `docs/crawler.md`、`docs/storage.md`、`docs/web.md`、`CLAUDE.md` 更新在验收时核对已落库。
