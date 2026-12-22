# 图片映射定时对账改为 CLI 手动检查（reconcile-image-origins）设计文档

- 日期：2026-12-23
- 状态：待 CTO 评审 / 待主人批准
- 关联 Item：#87
- 取代范围：`docs/specs/2026-12-22-image-origin-map.md` 中“每轮 60 分钟先做 S3 全量对账自愈”的条款（§3.1、§3.5、§6、§7、§9 相关条目）；其余条款不变。

## 1. 背景与痛点

2026-12-22 上线的 `image_origins` 方案里，每 60 分钟的 `update_images` 完整轮次会先调用 `_reconcile_image_origins`：全量 `LIST` S3 `news/` 下 34.7 万个对象（347 页），与数据库已映射记录比对，缺失的回置 `storage_key=NULL` 重下。

主人 2026-12-23 决定：**自愈不做自动的**，定时任务只负责消费 `storage_key IS NULL` 的待下载队列；自愈改成 CLI 命令，由人判断后手动执行一次，时间范围默认 7 天、可传参数。

## 2. 目标 / 非目标 / anti-goals

### 目标

- `Crawler.update_images` 不再执行任何 S3 列举/对账；定时 60 分钟周期只做原有“取待下载队列 → 下载保存 → 写 `storage_key` / 记失败退避”。
- 新增 CLI 命令 `python -m cli reconcile-image-origins [--days N]`：
  - `--days` 默认 7，最小 1；只检查**已映射（`storage_key IS NOT NULL`）且 `updated_at` 在最近 N 天内**的 `image_origins` 行；
  - **CLI `--days` help 必须写明窗口语义**：过滤的是 `image_origins.updated_at`（最近一次写映射/回置的时间），不是图片首次下载时间；很久前下载的老图默认 7 天查不到，需传更大的 `--days`；
  - 复用 `S3Storage.list_all_keys("news/")` + `list_mapped_image_origins(days)`，对 S3 名单里不存在的行调用 `clear_missing_image_origins`（`storage_key=NULL, updated_at=NOW()`），并打印检查数/缺失数/回置数；
  - 不立即下载，回置的行由下一轮 60 分钟图片任务重新下载。
- `PostgreSQL.list_mapped_image_origins(days: Optional[int] = None)` 增加可选时间过滤：`days is None` 保持返回全部（兼容调用）；传入 `days` 时 SQL 追加 `AND updated_at >= NOW() - make_interval(days => %s)`。

### 非目标

- 不做访问时自愈：`/media/{path}` 路由不加 HEAD 检查、不改成代理读对象、不改前端。
- 不新增定时任务，不改 60 分钟 `ImageUpdate` 周期、不改 `backfill-image-origins` 命令。
- 不改下载队列、失败退避、详情页渲染、正文零改动语义。
- 不删除 `S3Client.list_all_objects` / `S3Storage.list_all_keys`（CLI 复用）。

### anti-goals（出现即算失败）

- 定时 `update_images` 完整轮次仍然列出 S3 对象（哪怕只对部分行）。
- `/media/` 路由增加对象存在性检查或自动重下。
- CLI 默认时间范围不是 7 天，或 `--days` 不能调整、或对超过 N 天的行也做检查/回置。
- CLI 在 S3 列举失败（返回 `None`/异常）或 resource S3 未配置时清空任何 `storage_key` 或返回成功退出码。
- CLI 或定时任务改写 `news_articles` 任何列（`content` / `updated_at` / `content_hash`）。

## 3. 总体技术结构

- `news/crawler.py`：删除 `_reconcile_image_origins` 方法及 `update_images` 中调用它的那一行；其它逻辑不动（`force` 完整轮次忽略日志等保留）。
- `cli/image_origins.py`：新增 helper `run_reconcile_image_origins(pg: Any, storage: Any, days: int) -> dict`：
  - `keys = storage.list_all_keys("news/")`；`keys is None` 或 storage 无该方法 → 返回 `{"error": "..."}` 或抛专用异常（命令据此退出码 1，且不调用 `clear_missing_image_origins`）；
  - `existing = {k for k in keys if "/images/" in k}`；`mapped = pg.list_mapped_image_origins(days)`；`missing = [h for h, k in mapped if k not in existing]`；
  - `missing` 非空时 `cleared = pg.clear_missing_image_origins(missing)`；返回 `{"checked": len(mapped), "missing": len(missing), "cleared": cleared}`。
  - 新增 Typer 命令 `reconcile-image-origins`（`@app.command("reconcile-image-origins")`）：`--days` 默认 7、`min=1`；加载 `config/config.yaml`；构造 `PostgreSQL` 与 `S3Storage(config["storage"]["resource"])`（S3 配置缺失或构造失败打印错误并 `typer.Exit(1)`）；`pg.connect()` → `pg.init_schema()` → `run_reconcile_image_origins` → `finally: pg.close()`；成功打印计数，列举失败打印错误并 `typer.Exit(1)`。
- `storage/postgres.py`：`list_mapped_image_origins(self, days: Optional[int] = None) -> List[Tuple[str, str]]` 按上文加可选过滤。

## 4. 备选与取舍

| 方案 | 说明 | 结论 |
|---|---|---|
| **A. 去掉定时对账 + CLI 手动检查（选定）** | 定时只消费队列；CLI 复用现有 S3 名单列举，默认查最近 7 天 | **主人已定**（2026-12-23） |
| B. 保留定时对账但降频（每天/每 6 小时） | 自动发现丢图，仍有周期性 LIST 成本 | 主人否决：不要自动自愈 |
| C. 访问 `/media/` 时 HEAD 检查缺失即重下 | 无定时成本，但每次看图多一次 HEAD，且丢图被动发现 | 主人否决：自愈不要自动，不做前端/代理改动 |
| D. CLI 逐行 `exists` HEAD 检查 | 不用 S3 名单列举，但 `--days` 放大时请求数线性增长；还要新增逐行方法 | 否：复用已验证的 `list_all_keys` 更省事 |

实现取舍（我的 call）：CLI 命令名 `reconcile-image-origins`；输出字段 `checked`/`missing`/`cleared`；S3 配置缺失与列举失败都按显式错误退出码 1，不静默成功。

## 5. 边界与错误处理

| 场景 | 预期行为 |
|---|---|
| 定时 `update_images` 完整轮次 | 不调用任何 `list_all_keys`/对账；待下载队列照旧下载（含 `force` 完整轮次忽略日志） |
| CLI `--days` 未传 | 默认 7；只查 `storage_key IS NOT NULL AND updated_at >= NOW() - 7 days` |
| CLI `--days 30` | 只查最近 30 天映射行；更早的行不动 |
| S3 列举返回 `None` / 抛异常 | 打印错误、退出码 1、不调用 `clear_missing_image_origins` |
| `resource` S3 未配置 / `S3Storage` 构造失败 | 打印错误、退出码 1，不访问 DB 清理 |
| 检查结果无缺失 | 打印 `missing 0`，退出码 0，不写库 |
| 缺失行 | 调 `clear_missing_image_origins` 将 `storage_key=NULL, updated_at=NOW()`；不立即下载 |
| 数据库异常 | 异常向上抛出，命令非零退出 |
| `--days 0` 或负数 | Typer 参数校验拒绝（`min=1`） |

## 6. 验证与验收要点

1. `update_images` 完整轮次：FakeStorage 不提供 `list_all_keys`（或提供但被断言未调用）时仍正常下载待下载行；现有 update_images 测试去掉 reconciliation 相关断言。
2. `list_mapped_image_origins(days=7)`：SQL 含 `updated_at >= NOW() - make_interval(days => %s)` 且参数为 7；`days=None` 不含该过滤（兼容）。
3. `run_reconcile_image_origins`：mapped 行中缺失 key 的行传给 `clear_missing_image_origins`，健康行不传；`list_all_keys` 返回 `None` 时不调 `clear` 并返回错误；storage 无 `list_all_keys` 同样报错；返回 `checked/missing/cleared` 计数正确。
4. CLI：`CliRunner` mock `load_config`/`PostgreSQL`/`S3Storage`，验证 `--days` 默认 7 传入、显式 `--days 30` 传入、connect/init_schema/close 调用；S3 配置缺失/列举失败时退出码 1。
5. 全量 `uv run pytest -q` 全绿；`docs/crawler.md`、`docs/storage.md`、旧 spec 顶部修订说明已同步（旧 spec 加一行指向本文档）；`grep -rn "_reconcile_image_origins"` 无残留引用/死方法；CLI `--help` 中有 `updated_at` 窗口语义说明。
