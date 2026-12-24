# Storage — 双存储架构

NewsRadar 使用两种存储后端，分别服务于不同的运行模式。两者共享相同的 fetch 逻辑。

## 架构总览

```
storage/
├── postgres.py   # PostgreSQL 后端 — daemon 使用（~1272 行）
├── postgres.sql  # DDL schema
├── sqlite.py     # SQLite 后端 — Cloud CI 使用（~208 行）
├── sqlite.sql    # DDL schema
├── s3.py         # S3/MinIO 客户端（~301 行）
├── files.py      # FileStorage ABC — 本地 + S3 实现（~126 行）
└── __init__.py
```

## PostgreSQL（Canonical Store）

本地 daemon 的主存储。特性：

- **连接池**：`ThreadedConnectionPool`（psycopg2）
- **批量 UPSERT**：`execute_values` + `ON CONFLICT ... DO UPDATE`
- **去重**：hotlist 按 `source_id + url`，RSS 按 `source_id + guid`
- **全文搜索**：GIN 索引 + `pg_bigm`/`pg_trgm` 扩展，支持 CJK 的 `to_tsvector('simple', ...)` 和 `ILIKE` 模糊搜索
- **两种 UPSERT 模板**：`_UPDATE_SET` 保留已有 content，`_UPDATE_SET_OVERWRITE` 替换（manual/articles 需要完整刷新）；热榜冲突仅在已有行正文为空且新正文非空时回填 content（`_HOTLIST_INSERT_SQL`）
- **图片原始 URL 映射（`image_origins`）**：`original_url_hash CHAR(64) PRIMARY KEY`（`sha256(normalize_image_url(url))` hex；`normalize_image_url` 去空白 / HTML 实体解码 / `//`→`https://` / 去 fragment，query 原样保留、http/https 不合并）、`original_url TEXT NOT NULL`、`storage_key TEXT NULL`（`NULL` = 待下载或 S3 丢失被手动对账 CLI 回置）、`referer TEXT NOT NULL DEFAULT ''`（首次登记文章 URL，下载时作 Referer）、`created_at`/`updated_at`；索引 `idx_image_origins_pending (created_at) WHERE storage_key IS NULL`、`idx_image_origins_storage_key (storage_key)`。正文写入同事务登记（`save_news_data` 每页 INSERT 与登记同一 `with conn:` 事务；登记异常包装 `ImageOriginRegistrationError` 重抛并回滚该页；`update_article_content` / `update_article_full` 同事务登记）；读写方法：`record_image_urls`、`get_image_local_keys`、`get_pending_image_origins`、`get_image_origins_by_hashes`、`set_image_origin_storage_key`（写前查 `storage_key` 撞键并 warning）、`clear_missing_image_origins`、`list_mapped_image_origins(days=None)`（`days` 传入时追加 `updated_at >= NOW() - make_interval(days => %s)` 过滤最近 N 天，`None` 返回全部）、`get_article_contents_by_urls`、`get_article_contents_for_image_seed`、`list_failure_contexts`、`mark_failures_completed`。
- **图片更新旧回写（保留不调用）**：`apply_image_updates(article_id, mapping, image_storage)`（单事务 `SELECT ... FOR UPDATE` 锁定最新 content，单趟锚定替换本地图片路径，同事务刷新 `news_distilled.content_hash`）与 `rewrite_article_image_content`、`find_articles_by_image_urls` 保留供后续旧数据迁移，但图片 pipeline 不再调用；正文与 `content_hash` 在图片下载链路中零改动。辅助方法：`list_failure_urls`、`list_articles_for_audit(days)`（只读窗口内 `source_id/content/created_at`，排除 url 为空的 RSS inline 旁路文章）、`mark_failure_retried(task_id, error="", error_kind="")` 把 error 合并进 `failed_tasks.context`（`error_kind` 非空时追加 `jsonb_build_object('error_kind', %s)`，空时不覆盖已有值）、`list_failure_records(days, task_types)` 只读查询窗口内失败行
- **失败任务上下文（`failed_tasks`）**：`context.error_kind` 稳定取值 `waf_challenge`/`ssl_eof`/`ssl_error`/`proxy_error`/`timeout`/`connection_error`/`http_4xx`/`http_5xx`/`parse_empty`/`parse_low_quality`/`browser_error`/`browser_start_failed`/`persist_failed`/`image_save_failed`/`invalid_url`/`backfill_missing`/`stopped`/`unknown`；`parse_low_quality` 首次记录附带 `quality_flags`（list[str]，重试路径随 error 字符串保留）；backfill 补建任务写 `backfill_missing`，重试失败由真实 kind 覆盖（`error_kind=""` 不清空）。不新增 `feed_fetch` 行（RSS/NewsNow 源接口失败只记日志），不新建统计表；`python -m cli fetch-stats` 仅只读聚合 `content_fetch`/`image_download` 任务行（按 source/host/error_kind 输出未解决与已完成计数，旧记录缺 error_kind 显示 `legacy`，天数上限 clamp 到 `failure_retention_days`）。
- **Schema 迁移**：`_run_migrations()` 幂等迁移（含 Migration 012 `image_origins` 建表/索引），在每次 `init_schema()` 时执行

### 迁移历史

| # | 内容 |
|---|------|
| 001 | 重建 `idx_fulltext` GIN 索引，加入 `content` 列 |
| 002 | 创建 `pg_trgm` 扩展 + `idx_fulltext_trgm` CJK 模糊搜索 |
| 003 | 创建 `failed_tasks` 表（失败重试） |
| 004 | `ranks` 列从 `SMALLINT[]` 改为 `JSONB`（热度评分历史） |
| 012 | 创建 `image_origins` 表 + `idx_image_origins_pending` / `idx_image_origins_storage_key`（图片原始 URL 映射与待下载队列） |

## SQLite + S3（Cloud CI Backend）

GitHub Actions 中的轻量级存储：

- **按日分库**：每天一个 `.db` 文件 → 上传 S3
- **去重**：`INSERT OR IGNORE`，每条每天只写一次
- **Notifier 下载**：notifier workflow 下载当日 DB → 关键词匹配 → 邮件

### 与 PG 的关键差异

| | PostgreSQL | SQLite |
|---|---|---|
| 热度计算 | 完整（增量 + 云端快照） | 仅百分位快照 |
| `ranks` 字段 | JSONB，完整历史轨迹 | 无 |
| 内容正文 | 有（daemon 下载） | 默认无（CI 不下载正文） |
| 搜索 | 全文搜索 + 模糊 | 简单 LIKE |

## 云端同步（Cloud Sync）

`Crawler.sync_from_cloud()` — daemon 启动/定时执行：

1. 从 S3 下载每日 SQLite DB 文件
2. 筛选 `crawled_at` 晚于 PG 最新云同步时间的行
3. 补下载正文（`enrich_content`，不含图片/不 analyze/不 persist）
4. UPSERT 到 PG（`crawled_from="cloud"`）；正文写入时自动登记远程图片 URL 到 `image_origins`，图片由独立 ImageUpdate pipeline（`update_images`）消费待下载队列；S3 丢图检查改由 `python -m cli reconcile-image-origins [--days N]` 手动对账（默认 7 天，按 `image_origins.updated_at` 过滤，缺失回置待下载）

云端快照的 heat_score 为百分位值（`total=0`，被 `_process_hotlist_heat` 跳过，原值保留）。后续 daemon 自己抓取时增量算法接管。

## FileStorage（图片/文件存储）

`storage/files.py` — `FileStorage` ABC，两个实现：

- **LocalStorage**：本地文件系统
- **S3Storage**：MinIO/S3 兼容对象存储

接口：`save(data, path, content_type="")` / `get(path)` / `exists(path) -> bool`（Local 判断文件存在，S3 `head_object` 404 返回 False）；`S3Storage.list_all_keys(prefix="") -> list | None` 委托 `S3Client.list_all_objects`（`list_objects_v2` 全量分页不截断，失败记 error 并返回 `None`，供 `reconcile-image-origins` 手动对账与 `migrate-legacy-image-paths` 构建日期索引，区分“空桶”和“列举失败”；`LocalStorage` 无此接口，CLI 报错退出）。

图片本地化由 `Crawler.update_images()` 独立 pipeline 完成：图片保存到带日期路径（保存重试 3 次），image_origins 链路为 `news/{D}/images/{original_url_hash 前 12 位}_{原文件名}`、旧本地化链路为 `news/{D}/images/xxx`；成功仅更新 `image_origins.storage_key`，不改写正文/`content_hash`；详情页渲染时 `_apply_image_origin_map` 查表把远程图片 URL 替换为 `/media/{storage_key}`，`_resolve_image_paths` 继续单趟锚定解析旧裸 `images/...` 与带日期路径（远程未命中 / `/media/...` 不动）。旧 `ImageProcessor` 类已删除。

存量旧裸图片路径由一次性 CLI `python -m cli migrate-legacy-image-paths [--apply] [--batch-size N] [--limit N]` 迁移：默认 dry-run 不写库，`--apply` 才把正文旧裸 `images/<file>` 改写为 S3 实际存在的 `news/YYYY-MM-DD/images/<file>`（只改 `news_articles.content`，不改 `updated_at`）；文章更新按 `content` 旧值乐观锁（`WHERE id = %s AND content = %s`），并发改写则跳过并计入冲突；`news_distilled` 按 `content_hash = old_hash` 原子守卫刷新（`UPDATE ... WHERE url = %s AND content_hash = %s`，不做读时预检，原本 stale 的行不命中）；S3 不存在的路径保留原样并计未解析数；可重跑幂等。**执行 `--apply` 前必须完成 `news_articles`/`news_distilled` 两表备份并验证可恢复（`pg_dump -Fc` + `pg_restore` 到临时库核对行数），先 `--limit 500 --apply` 小批量验证再全量执行。**

S3 配置有两套（均在 `config.yaml` 的 `storage` 段）：

| 用途 | Env 前缀 | 说明 |
|------|----------|------|
| Cloud | `CLOUD_S3_*` | SQLite DB 文件传输 |
| Resource | `RESOURCE_S3_*` | 文章图片 + 项目文件 |

## 关键文件

| 文件 | 用途 |
|------|------|
| `storage/postgres.py` | PG 连接池、UPSERT、全文搜索、迁移 |
| `storage/postgres.sql` | DDL schema 定义 |
| `storage/sqlite.py` | SQLite 持久化 |
| `storage/sqlite.sql` | SQLite DDL |
| `storage/s3.py` | S3/MinIO 客户端封装 |
| `storage/files.py` | FileStorage ABC + Local/S3 实现 |
| `config.py` | `_load_storage_config()` — S3 配置两套 |
