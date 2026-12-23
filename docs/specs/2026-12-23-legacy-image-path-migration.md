# 存量旧图片裸路径全量迁移（migrate-legacy-image-paths）设计文档

- 日期：2026-12-23
- 状态：主人已复议（保持 `updated_at` 优先；备份硬前置确认） / 待 CTO 快速复评 / 待主人批准
- 关联 Item：#92
- 关联文档：`docs/specs/2026-12-22-image-origin-map.md`（`image_origins` 新图片链路；本任务处理其遗留的存量旧路径）

## 1. 背景与痛点

旧图片 pipeline 写入正文时，图片目标保存为不带日期的相对路径 `images/<filename>`；图片对象实际存放在 S3 的 `news/YYYY-MM-DD/images/<filename>`。详情页渲染时 `_resolve_image_paths`（`web/news.py:66`）对旧裸路径只能拿文章 `updated_at` 的日期拼 key，再转成 `/media/news/YYYY-MM-DD/images/<filename>`。

一旦文章 `updated_at` 的日期与图片实际落盘日期不一致，页面就会请求一个不存在的日期目录而 404。2026-12-23 主人选择方案 B：**全量迁移所有正文里的旧裸路径，统一成带日期的 `news/YYYY-MM-DD/images/<filename>`**，彻底去掉对 `updated_at` 猜日期的依赖。

2026-12-23 只读核对现状（PostgreSQL + S3 全量 LIST）：

- 正文含旧裸图片目标的文章：**74,941 篇**；可改写的图片引用按出现次数 **246,045 处**（按文章 + 文件名去重约 241,964 处；另有 5 处找不到对象，合计 246,050 处）。
- 其中当前页面能正常解析（`updated_at` 日期 key 存在）的引用：228,455 处；按 `updated_at` 日期找不到、但可回退到 `created_at` 日期或前后 1 天命中的：15,661 + 1,883 + 46 = 17,590 处。
- S3 中任何日期目录都找不到的图片：**5 处，涉及 2 篇文章**（财联社文章 431456 1 处；虎嗅文章 190848 4 处）。
- 已写入带日期路径的文章：577 篇、2,416 处引用，S3 全部存在，本次不动。
- 已写入 `image_origins` 的新链路只登记远程 URL，不覆盖这些旧正文；存量文章原远程 URL 已被历史迁移覆盖，无法从这里补回。
- 预期改写 74,939 篇（74,941 篇含裸目标，其中 2 篇只含那 5 处未解析图片，保持原样）；只读模拟前 4000 字符 hash 变化、会生成 hash 更新项的约 74,374 篇；其中 7,724 篇有 `news_distilled` 行，存储 hash 与新正文不同的 7,660 行（预检已移除，实际命中由 SQL 的 `content_hash = old_hash` 原子条件决定）。
- `data-src` 双属性只读核对：正文含 `data-src` 的 2 篇文章中，同一 `<img>` 同时含 `data-src` 与 `src` 的标签 **0 个（0 篇）**；保留现有 `\bsrc=` 正则并把已知残留记入 §7。
- 同名文件跨日期碰撞只读核对（规则 1 `updated_at` 日期优先选中日期 ≠ `created_at` 日期且同名多目录存在不同 ETag）：**884 处 / 696 篇 / 209 个文件名**；其中 `created_at` 日期对象存在且 ETag 与规则 1 所选取不同的 **812 处 / 655 篇 / 177 个文件名**（来源：东方财富 475、爱范儿 165、环球时报 144 等）。主人 2026-12-23 复议决定：**保持 `updated_at` 优先（页面现状优先）**，接受该碰撞风险并记录在案。

## 2. 目标 / 非目标 / anti-goals

### 目标

- 新增一次性 CLI 命令 `python -m cli migrate-legacy-image-paths [--apply] [--batch-size N] [--limit N]`，默认 **dry-run（演练，不写库）**，传 `--apply` 才真正更新数据库；`--batch-size` 默认 500、最小 1；`--limit` 可选、最小 1，限制只扫描前 N 篇文章用于小批量验证。
- 扫描正文含 `images/` 的文章，对每个 Markdown 图片目标 / HTML `<img src>` 中的旧裸路径 `images/<filename>`，按固定优先级在 S3 对象日期中选一个存在的日期，改写为 `news/YYYY-MM-DD/images/<filename>`：
  1. 文章 `updated_at` 对应日期的 key 存在 → 用该日期（保持当前页面显示结果不变）；
  2. 否则用文章 `created_at` 对应日期；
  3. 否则用 `created_at - 1 天`；
  4. 否则用 `created_at + 1 天`；
  5. 仍找不到 → 保持原裸路径不动，计入未解析数并报告。
- 路径日期索引来自一次 `S3Storage.list_all_keys("news/")`，不逐张发 HEAD 请求。
- 只改 `news_articles.content`，**不改 `updated_at`**，不改其它列。
- `--apply` 对每篇 `new_content != content`、文章 `url` 非空且改写后 `content_hash`（`sha256(content[:4000])`）会变的文章，一律携带 `(url, old_hash, new_hash)` 执行 `UPDATE news_distilled SET content_hash = %s WHERE url = %s AND content_hash = %s`；**不做读时 `stored_hash` 预检**，由 SQL `content_hash = old_hash` 条件原子守卫：原本新鲜的行刷新为新 hash，原本 stale 的行不命中、保持 stale；避免读后并发 backfill 生成的旧 hash 行漏刷新。
- `--apply` 的每条文章更新带 `content = 旧正文` 的乐观并发保护：若抓取/同步在读取与更新之间改写了该文章，跳过该文章（不覆盖新正文、不更新对应 hash）并计入冲突数，重跑可处理剩余旧路径。
- 分批提交，可重复执行（已带日期路径不再被改写，仍会被 `content LIKE '%images/%'` 扫到）；一次运行输出扫描文章数、计划/实际改写文章数与引用数、未解析数、提炼 hash 更新尝试/实际更新数、冲突数。
- 同步更新 `docs/crawler.md`、`docs/storage.md`、`CLAUDE.md`，说明新增的一次性迁移命令。

### 非目标

- 不下载、不重下、不删除任何图片，不修改 `image_origins` 表及新图片 pipeline。
- 不修改 5 处 S3 里不存在的图片，不重新抓那 2 篇源文章（另行决定）。
- 不修改正文里已带日期的路径 `news/YYYY-MM-DD/images/...`、远程 URL、`/media/...`、`data:` 或其它本地路径（如 `/img/...`）。
- 不新增数据库表、迁移或第三方依赖；不新增定时任务。
- 不改详情页渲染 `_resolve_image_paths`、不改下载器/失败重试/`content_hash` 计算公式。
- 不清理历史死代码（`apply_image_updates`、`rewrite_article_image_content` 等）和旧的裸路径解析分支。

### anti-goals（出现即算失败）

- dry-run 模式对 `news_articles` 或 `news_distilled` 发出任何写操作。
- 并发写入时静默覆盖抓取/同步刚写入的新正文，或把对应提炼行的 hash 更新写坏。
- 并发冲突发生时计数不报告、仍以正常完成掩盖冲突。
- `--apply` 后仍存在可解析的旧裸 `images/...` 路径（除 5 处 S3 不存在的以外）。
- 改写非图片目标文本，或误改远程 URL、`/media/...`、已带日期路径里的 `images/` 片段。
- 迁移导致 `updated_at` 变化，或导致任何原本新鲜的 `news_distilled` 行因为 hash 不匹配而变 stale。
- 迁移把原本已经 stale 的 `news_distilled.content_hash` 更新成新正文 hash，从而伪装成新鲜（必须靠 SQL `WHERE content_hash = old_hash` 命中 0 行）。
- 修改 5 处未解析图片的原文，或无声吞掉未解析计数。
- S3 配置缺失、`list_all_keys` 不存在、抛异常、返回 `None` 或返回空图片索引时，仍然写数据库或返回成功退出码。
- 同一命令第二次 `--apply` 仍改写正文或 hash（不幂等；`scanned` 仍可为非 0，但不得产生改写）。

## 3. 总体技术结构

新增共享纯逻辑模块 `news/image_paths.py`，CLI 与 PG 读写分离：

```text
S3Storage.list_all_keys("news/")
        │ keys = ["news/2026-07-01/images/a.jpg", ...]
        ▼
build_image_object_dates(keys)
        │ {filename: {"2026-07-01", ...}}
        ▼
PostgreSQL.get_legacy_image_articles(after_id, batch_size)
        │ (id, url, created_at, updated_at, content)
        ▼
rewrite_legacy_image_paths(content, dates_by_name, created_at, updated_at)
        │ new_content, rewritten_refs, unresolved_refs
        ├── apply=False（默认 dry-run）：只累计统计，不写库
        └── apply=True：同一事务批量执行
              UPDATE news_articles SET content = %s
               WHERE id = %s AND content = %s          -- 旧正文乐观锁；冲突则跳过该篇
              （不更新 updated_at）
              UPDATE news_distilled SET content_hash = %s
               WHERE url = %s AND content_hash = %s    -- old_hash 原子守卫：只刷新当前仍匹配的行
              （仅当该文章 UPDATE 命中且 new_hash != old_hash 时执行）
```

### 3.1 `news/image_paths.py` 纯函数

- `build_image_object_dates(keys: Iterable[str]) -> Dict[str, Set[str]]`
  - 只收集匹配 `^news/(\d{4}-\d{2}-\d{2})/images/(.+)$` 的 key，返回 `文件名 -> 日期字符串集合`；忽略其它 key。
- `choose_legacy_image_date(dates: Set[str], created_at: datetime, updated_at: datetime) -> Optional[str]`
  - 优先级固定实现为：`updated_at` 日期（若存在）、`created_at` 日期、`created_at - 1 天`、`created_at + 1 天`；都不在 `dates` 返回 `None`。
  - 同日多个候选或 ±1 天同时存在时按上述顺序取第一个，确定性选择。
- `rewrite_legacy_image_paths(content: str, dates_by_name: Mapping[str, Set[str]], created_at: datetime, updated_at: datetime) -> Tuple[str, int, int]`
  - 返回 `(new_content, rewritten_refs, unresolved_refs)`；替换次数按出现次数计。
  - 锚定正则与详情页一致：Markdown 图片目标 `_MD_IMAGE_TARGET_RE = re.compile(r'(!\[[^\]]*\]\()([^\s)]+)([^)]*\))')`，HTML `<img src>` `_HTML_IMAGE_SRC_RE = re.compile(r'(<img\b[^>]*?\bsrc=)(["\'])([^"\']+)(\2)', re.IGNORECASE)`；只处理目标文本以 `images/` 开头的路径。HTML 的 `\bsrc=` 与渲染层 `_resolve_image_paths` 逐字一致（会匹配 `data-src=`）是有意选择：迁移与渲染必须改同一个属性才不错位；今后修改渲染层正则时必须同步改 `rewrite_legacy_image_paths`。
  - 日期切分统一用 `updated_at/created_at.strftime("%Y-%m-%d")`（psycopg2 连接带 `timezone=Asia/Shanghai`），与渲染层 `_resolve_image_paths` 的 `date_str` 生成方式一致；不转 UTC，保证 `updated_at` 优先规则与页面解析同一天。
  - `created_at`/`updated_at` 在 `news_articles` 均为 `TIMESTAMPTZ NOT NULL`（`storage/postgres.sql:29-30`），函数签名不接收 `None`。
  - 文件名是 `images/` 之后的部分；命中日期时替换为 `news/{date}/images/{filename}`；未命中保持原 target 并把 `unresolved_refs` 加一。
  - 远程 URL（`http://`/`https://`/`//`）、`/media/...`、已带日期 `news/...`、普通正文中的 `images/` 字符串都不匹配或原样返回。

### 3.2 PostgreSQL 读写方法（`storage/postgres.py`）

- `get_legacy_image_articles(self, after_id: int, limit: int) -> List[Tuple[int, str, datetime, datetime, str]]`
  - SQL 走主键游标分页，避免全表排序和长时间持锁：
    ```sql
    SELECT a.id, a.url, a.created_at, a.updated_at, a.content
    FROM news_articles a
    WHERE a.id > %s AND a.content LIKE %s
    ORDER BY a.id
    LIMIT %s
    ```
    参数 `(after_id, "%images/%", limit)`；返回 `(id, url, created_at, updated_at, content)`。
- `apply_legacy_image_updates(self, updates: List[Tuple[int, str, str, Optional[str], Optional[str], Optional[str]]]) -> Tuple[int, int, List[int]]`
  - 每个元素为 `(article_id, old_content, new_content, url, old_hash, new_hash)`；`url` 为文章 URL；`old_hash`/`new_hash` 为 `None` 表示不需要更新 hash，否则两者非空且 `url` 非空。
  - 在同一个 `with self.get_conn()` 事务内逐条处理：先 `UPDATE news_articles SET content = %s WHERE id = %s AND content = %s`（参数顺序 `new_content, article_id, old_content`，绝不出现 `updated_at`）；仅当 `cur.rowcount == 1` 且 `old_hash is not None` 时执行 `UPDATE news_distilled SET content_hash = %s WHERE url = %s AND content_hash = %s`（参数 `new_hash, url, old_hash`）；若文章 `rowcount == 0`（读取后被并发改写），不执行对应 hash 更新，并把 `article_id` 加入冲突列表。读时不判断 distilled 行是否存在或是否新鲜。
  - 返回 `(articles_updated, hashes_updated, conflict_ids)`；`updates` 为空时直接返回 `(0, 0, [])`，不开事务、不执行 SQL。

### 3.3 CLI 命令（`cli/image_origins.py`，已由 `cli/__init__.py` 注册）

新增 helper `run_migrate_legacy_image_paths(pg: Any, storage: Any, apply: bool, batch_size: int = 500, limit: Optional[int] = None) -> dict`：

1. 校验并调用 `storage.list_all_keys("news/")`：
   - 方法缺失 → `RuntimeError("storage 不支持列举对象: <类型名>")`；
   - 抛异常或返回 `None` → `RuntimeError("S3 对象列举失败")`；
   - `build_image_object_dates(keys)` 为空 → `RuntimeError("S3 未发现图片对象")`；
   - 以上都不写数据库、不调用 `apply_legacy_image_updates`。
2. 按 `after_id` 从 0 开始循环；每轮取 `take = batch_size`（`limit is None`）或 `take = min(batch_size, limit - scanned)`（`limit` 非空且 `scanned < limit`）；`scanned >= limit` 时结束；`rows = pg.get_legacy_image_articles(after_id, take)`，空则结束；每批处理：
   - 对每篇文章调用 `rewrite_legacy_image_paths`，累计 `scanned`、`unresolved_refs`；
   - `new_content != content` 时构造更新项 `(id, content, new_content, url, old_hash, new_hash)`：`url` 取该行原 url；若 `url` 非空，`old_hash = sha256(content[:4000].encode("utf-8")).hexdigest()`、`new_hash = sha256(new_content[:4000].encode("utf-8")).hexdigest()`，仅当 `new_hash != old_hash` 时填 `old_hash/new_hash`，否则两者置 `None`；`url` 为空或 hash 不变时两个 hash 字段置 `None`；
   - 若 `apply=False`：`changed_articles += len(updates)`、`rewritten_refs += rewritten`、`hash_updates += sum(1 for u in updates if u[4] is not None)`、不调用写库方法、`conflicts = 0`；
   - 若 `apply=True` 且本批有更新：调用 `pg.apply_legacy_image_updates(updates)` 得到 `(articles_updated, hashes_updated, conflict_ids)`；`changed_articles += articles_updated`、`hash_updates += hashes_updated`、`conflicts += len(conflict_ids)`；`rewritten_refs` 只累加不在 `conflict_ids` 中的文章的 `rewritten` 数（冲突文章未写入，不计入已改写）；
   - `after_id = rows[-1][0]`。
3. 返回 `{"scanned": int, "changed_articles": int, "rewritten_refs": int, "unresolved_refs": int, "hash_updates": int, "conflicts": int, "applied": bool}`。

新增 Typer 命令 `migrate-legacy-image-paths`：

- `--apply`（`bool`，默认 `False`）：不传为演练，传了才写库；
- `--batch-size`（`int`，默认 `500`，`min=1`）：每批读取/提交行数；
- `--limit`（`Optional[int]`，默认 `None`，`min=1`）：只扫描前 N 篇文章用于小批量验证。
- 流程：`load_config("config/config.yaml")` → 构造 `S3Storage(cfg.get("storage", {}).get("resource", {}))`，失败打印错误并 `typer.Exit(code=1)`（此时不构造 PG）→ 构造 `PostgreSQL(cfg.get("postgresql", {}))` → `pg.connect()` → `pg.init_schema()` → `run_migrate_legacy_image_paths(pg, storage, apply=apply, batch_size=batch_size, limit=limit)` → 异常打印错误并 `typer.Exit(code=1)` → `finally: pg.close()`。
- 成功输出（`scanned` 是 `content LIKE '%images/%'` 的超集口径，包含已带日期路径、远程 URL 等文章；改写/未解析只统计旧裸图片目标）：
  - dry-run：`[LegacyImagePaths] 演练：扫描 {scanned} 篇（LIKE 超集），待改写 {changed_articles} 篇，共 {rewritten_refs} 处，未解析 {unresolved_refs} 处，将尝试更新提炼 hash {hash_updates} 条（仅命中当前 hash 匹配的提炼行）（未写库，加 --apply 执行）`
  - apply：`[LegacyImagePaths] 已迁移：扫描 {scanned} 篇（LIKE 超集），改写 {changed_articles} 篇，共 {rewritten_refs} 处，未解析 {unresolved_refs} 处，实际更新提炼 hash {hash_updates} 行`
  - 若 apply 的 `conflicts > 0`，在上一行后再打印一行 `[LegacyImagePaths] 并发冲突 {conflicts} 篇，未覆盖新正文；可重跑补齐`；退出码仍为 0（未发生数据覆盖，重跑幂等）

## 4. 备选与取舍

| 方案 | 说明 | 结论 |
|---|---|---|
| **B. 全量改写旧裸路径为带日期路径（选定）** | 一次迁移 74,939 篇/约 24.6 万处；统一格式，彻底去掉对 `updated_at` 的依赖 | **主人已定**（2026-12-23） |
| A. 只修当前 404 的 2,363 篇 | 改动面最小，但大量旧裸路径仍在，未来 `updated_at` 变化仍可能复发 | 主人选 B |
| C. 只改渲染层兜底 | 每次看图做 S3 存在性检查/额外索引，渲染变慢且长期复杂 | 主人否决 |

实现取舍（我的 call）：

- 用一次 S3 全量 LIST 构建 `filename -> dates` 内存索引，不用旧 `rewrite_article_image_content`（它会对每张图发 `exists()` HEAD 且候选日期不含 ±1 天）。
- CLI 命令名 `migrate-legacy-image-paths`；默认 dry-run，显式 `--apply` 写库；`--batch-size` 默认 500、`--limit` 可选，批内单事务提交。
- CLI 输出字段与文案按 §3.3 写死，方便断言。

## 5. 技术上下文

- 详情页渲染：`web/news.py:60-101` 的 `_resolve_image_paths`；迁移后的 `news/YYYY-MM-DD/images/...` 会被它转成 `/media/news/YYYY-MM-DD/images/...`。
- 新图片映射链路：`docs/specs/2026-12-22-image-origin-map.md`；`image_origins` 只登记远程 URL，旧正文的裸路径不参与。
- 需要刷新 hash 的口径：`storage/postgres.py:224-225`、`238-239` 的 `_DISTILLED_FRESH_JOIN` 用 `encode(sha256(convert_to(left(a.content, 4000), 'UTF8')), 'hex')`；历史 `apply_image_updates`（`storage/postgres.py:3597-3676`）已在图片回写时同步 `news_distilled.content_hash`。
- S3 全量列举：`storage/files.py:139-141` 的 `S3Storage.list_all_keys(prefix)` 委托 `storage/s3.py` 的 `list_all_objects`（失败返回 `None`，异常记录后不抛）；本任务直接复用。
- CLI 注册：`cli/__init__.py:16` 已导入 `cli.image_origins`；现有命令模式可参照 `cli/image_origins.py` 的 `backfill-image-origins` / `reconcile-image-origins`。
- `news_articles.content` 上有两个 GIN 表达式索引（`idx_fulltext` 约 1.34 GB、`idx_fulltext_trgm` 约 1.45 GB），全量更新会触发索引维护；`news_articles` 表本体约 168 MB、总关系约 3.5 GB。

## 6. 边界与错误处理

| 场景 | 预期行为 |
|---|---|
| S3 `list_all_keys` 不存在 | 抛 `RuntimeError("storage 不支持列举对象: ...")`；CLI 退出码 1，不写 DB |
| `list_all_keys` 返回 `None` 或抛异常 | 抛 `RuntimeError("S3 对象列举失败")`；CLI 退出码 1，不写 DB |
| 列举成功但没有任何匹配 `news/.../images/...` 的 key | 抛 `RuntimeError("S3 未发现图片对象")`；CLI 退出码 1，不写 DB |
| article.content 无旧裸图片目标 | 不产生更新，不计入 `changed_articles`，`scanned` 照常累计 |
| 同一图片在正文中重复出现 | 每处都改写并计入 `rewritten_refs`；都基于同一日期选择 |
| 文件名在多个日期目录存在 | 按 §2 固定优先级选择；6 个 ±1 天并列样本的文件 size/ETag 相同，选 `created_at - 1` 无内容歧义 |
| `updated_at` 命中但 `created_at` 也在其他日期 | 优先 `updated_at`，保持页面当前显示不变；同名多目录不同 ETag 的碰撞取舍见 §7（主人已定保持 `updated_at` 优先） |
| 图片在 S3 任何日期都不存在（当前 5 处/2 篇） | 保持原裸路径，`unresolved_refs` 累计，退出码仍为 0（已知数据问题，报告可见） |
| `created_at` / `updated_at` 为 NULL | 两列均 `TIMESTAMPTZ NOT NULL`（`storage/postgres.sql:29-30`），不做 NULL 分支 |
| 提炼行 hash 原本新鲜 | SQL `WHERE content_hash = old_hash` 命中，更新为新正文 hash，保持新鲜 |
| 提炼行原本已 stale（存储 hash != old_hash） | `UPDATE ... WHERE content_hash = old_hash` 不命中（rowcount 0），保持 stale，不伪装新鲜 |
| dry-run | 只查询/计算，不执行任何 UPDATE/DELETE/INSERT |
| 读取后、UPDATE 前文章被 crawler/同步改写 | `UPDATE ... WHERE id=%s AND content=%s` 命中 0 行；跳过该文章与其 hash 更新，`conflicts` 加一，在输出显式打印冲突数；不覆盖新正文 |
| `--apply` 中途某批 DB 异常 | 该批事务回滚，前面批次已提交；命令退出码 1；重跑跳过已改写处、从剩余未改写继续，最终幂等 |
| 重复执行 `--apply` | 已带日期路径不再被改写；`content LIKE '%images/%'` 仍会扫到它们，`scanned` 不为 0，但 `changed_articles` 与 `hash_updates` 为 0，`unresolved_refs` 为 5 |
| 读取后并发 distill backfill 以旧正文写 hash | 迁移不做读时预检；迁移的 hash UPDATE 若在其后仍按 `content_hash = old_hash` 命中则刷新；若 backfill 在迁移提交后才回写旧 hash，该行变 stale，可被后续重提炼自愈（§7） |
| S3 配置缺失 / `S3Storage` 构造失败 | 打印错误，退出码 1，不构造/连接 PostgreSQL |
| 数据库连接/查询异常 | 打印错误，退出码 1，`pg.close()` 仍执行 |

## 7. 风险与遗留

- **数据库写入成本未实测**：更新 74,939 行（约占表 42%）会触发两个全量正文表达式 GIN 索引维护，并产生表膨胀和 WAL；实际耗时在首次执行前以小批量 `--limit` 观察。
- **备份与回滚是 `--apply` 硬前置（未满足不得执行；主人 2026-12-23 已确认）**：
  1. 执行前必须完成两表备份并验证可恢复：
     `pg_dump -h <host> -p <port> -U newsradar -d newsradar -Fc -t news_articles -t news_distilled -f /path/newsradar-image-migration-YYYYMMDD.dump`；
     用 `pg_restore -l <dump>` 确认包含两张表，并恢复到临时库验证：`createdb newsradar_restore`、`pg_restore -h <host> -p <port> -U newsradar -d newsradar_restore -t news_articles -t news_distilled <dump>`，核对 `newsradar_restore.news_articles` / `news_distilled` 行数；确认磁盘余量足够（dump + WAL/表膨胀，预留 GB 级）。
  2. 建议离峰并暂停 daemon 或确认无抓取/同步写入；首次 `--apply` 先带 `--limit 500`（或更小）小批量验证计数与抽查页面，再全量执行。
  3. 回滚：暂停写入方；把备份恢复到 `newsradar_restore`（或临时表）；只对迁移窗口内受影响文章按 `id` 从备份回填 `content`（受影响 id 来源：备份库与线上 `news_articles` 按 `id` join 后 `content` 不同且 `updated_at` 与备份相同的行；不按文本反写，否则会误伤 577 篇原生带日期文章与其它格式），并把这些行对应 url 的 `news_distilled.content_hash` 恢复为备份值。回滚前需确认无并发写入或已暂停 daemon。
- **干跑数字与真跑核对**：设计文档中的 74,941 / 74,939 / 246,045 / 17,590 / 5 / 7,724 / 7,660 是 2026-12-23 只读模拟结果；真实执行前先跑 dry-run 核对当前计数，差异可能来自 dry-run 以来新文章/变更。
- **同名文件跨日期碰撞（主人 2026-12-23 已决定保持页面现状优先）**：只读核对规则 1 选中 `updated_at` 日期 ≠ `created_at` 日期且同名多目录不同 ETag：884 处 / 696 篇 / 209 个文件名；其中 `created_at` 日期对象存在且 ETag 不同：812 处 / 655 篇 / 177 个文件名（东方财富 475、爱范儿 165、环球时报 144 等）。主人复议决定保持 `updated_at` 优先，这 812 处继续显示当前页面已解析到的对象，接受同名碰撞风险并记录在案。未覆盖：另 6 个 ±1 天并列样本 ETag 相同。
- **`data-src` 双属性与代码块已知残留**：当前存量同一 `<img>` 同时含 `data-src` 与 `src` 的标签 0 个（0 篇），保留 `\bsrc=` 与渲染层一致；若未来出现同时含两个属性的标签，单趟正则可能只改第一个属性、另一个保持裸路径，属已知限制，须改渲染正则与迁移正则同步。渲染与迁移都不跳过 fenced code block，代码块里的 `![x](images/a.jpg)` 也会被改写（与渲染层现状一致）。
- **并发 hash 竞态残余窗口**：迁移不做读时预检；并发 distill backfill 若在迁移提交之后才以旧正文 hash 回写，该行会变 stale，需要后续重提炼自愈；不会把 stale 行伪装新鲜。
- **5 处永久缺失图片**：本次保留裸路径；原远程 URL 已不可恢复，如需补图另行重抓那 2 篇源文章。
- **旧文章原始 URL 映射仍缺失**：本任务只改本地路径格式，不补 `image_origins`；如果未来 S3 老对象丢失，仍没有原 URL 可重下，作为后续独立问题。
- **跨来源同 URL 共享 `news_distilled` 行**：只读统计 376 组/752 篇重复 URL 文章，其中 682 篇有裸图片目标；仅 1 组有 distilled 行。若两组同 URL 都迁移，第二篇的 hash UPDATE 因 `content_hash = old_hash` 不再命中；记录为已知限制（存量极小）。
- **其他旧本地路径**：`/img/...`、`data:` 等非 `images/` 路径本次不处理（不属于该 pipeline 的图片对象）。

## 8. 验证与验收要点

1. 单元测试覆盖：S3 key 索引只收 `news/YYYY-MM-DD/images/<name>`；日期优先级（`updated_at` > `created_at` > `created_at - 1` > `created_at + 1` > 未命中）；锚定改写不碰远程 URL、普通正文、已带日期路径；Markdown title 和 HTML 引号保留；重复引用计数；缺失路径保留；无 NULL 日期分支。
2. 迁移 helper 测试：dry-run 不调用写库方法且 `hash_updates` 为计划条数；apply 传所有变更文章的 hash 候选（不读时预检），由 `content_hash = old_hash` 守卫实际命中；stale 不命中；`--limit` 截断扫描、`--batch-size` 控制批次；分页按 `after_id` 覆盖全部批次；并发冲突（`apply_legacy_image_updates` 返回冲突 id）时该文章写入与改写数不计入、冲突数计入并显式输出；S3 列举失败/无方法/空图片索引时不写库并抛错。
3. PostgreSQL 方法测试：`get_legacy_image_articles` SQL 含主键条件、`LIKE`、`ORDER BY id`、`LIMIT`（不含 `LEFT JOIN news_distilled`）；`apply_legacy_image_updates` 的文章 UPDATE 带 `WHERE id = %s AND content = %s` 且不含 `updated_at`，仅当文章 `rowcount == 1` 才执行 hash UPDATE；hash 更新带 `content_hash = old_hash` 条件；冲突（文章 `rowcount == 0`）不更新 hash 并把 id 放入返回冲突列表；事务内返回三项结果。
4. CLI 测试：`migrate-legacy-image-paths` 默认 dry-run、`--apply` 写库、`--limit`/`--batch-size` 透传；`connect → init_schema → run → close` 顺序；S3 缺配置退出码 1 且不构造 PG；S3 列举失败退出码 1 且 `close` 被调用；输出含既定计数文案；`--help` 含 `--apply`/`--limit`/`--batch-size` 说明。
5. 真实验收（实施完成后由协调者执行）：先 dry-run 与只读统计核对；**执行 `--apply` 前把 812 处同名碰撞明细（文章 id、文件名、created/updated 日期、ETag）只读导出存档成文件**（改写后无法再识别，保留主人“保持现状”决定的可回查依据；CLI 不加功能，核对脚本重定向输出即可）；**完成并验证两表备份后**先 `--limit 500 --apply` 再全量 `--apply`；验证：独立 SQL 正则（不走 `rewrite_legacy_image_paths`）扫描裸图片目标与当次 dry-run 的 `unresolved_refs` 一致（当前基准 5 处/2 篇）；受影响文章 `updated_at` 未变；新鲜 `news_distilled` 行的 hash 与新正文一致；抽查至少 2 篇原 404 文章详情页图片 `/media/news/...` 返回 200；再次 dry-run `changed_articles == 0`（`scanned` 仍为非 0，因 LIKE 超集）。
