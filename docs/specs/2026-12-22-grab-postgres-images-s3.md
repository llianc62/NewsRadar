# grab-one postgresql 图片下载改走 resource S3（短设计，item 80）

- 日期：2026-12-22
- 对应 Item：item 80
- 类型：小改 / bug fix（短设计）

## 背景与根因

- `cli/grab.py` 的 `grab_one` 无条件执行 `storage = LocalStorage(data_path)`，并在所有 `--images` 分支显式传入：
  - `-o markdown/html --images`：`fetch_with_local_images(..., image_storage=storage)` 存本地，合理；
  - `-o postgresql --images`：先 `fetch()` 落库，再 `update_images(..., image_storage=storage)`，把图存到本地 `output/news/<今天>/images/` 并改写 DB content 为本地路径；而 web `/media/` 只从 resource S3 读 → 图片 404。445471 的图片缺失即此原因。
- `Crawler.update_images` 本身不传 `image_storage` 时默认用 `self._resource_storage`（配置了 `storage.resource` 就是 S3），daemon 走的就是这条路；是 `grab.py` 的显式 LocalStorage 覆盖了它。
- `-o postgresql` 不带 `--images` 时现有行为已是：不下载图片，content 保留远程图片 URL（`fetch()` 不触发图片下载）。

## 主人定的目标行为（2026-12-22）

1. `grab-one -o postgresql` 不传 `--images`：不下载图片，content 引用远程图片 URL（保持现状）。
2. `grab-one -o postgresql --images`：必须已配置 `storage.resource` 四项 S3 配置（`endpoint_url`、`bucket_name`、`access_key_id`、`secret_access_key` 全非空）；图片下载上传到 resource S3，`update_images` 用默认 `_resource_storage`（不显式传 image_storage），DB content 改写为 `news/<今天>/images/...` 相对路径。
3. `-o postgresql --images` 但 S3 未配置（或缺任一项）：在抓取/落库之前明确报错并非零退出，不落本地图片、不写/改 DB。
4. `-o markdown/html --images` 行为不变（本地 output + 相对路径）。
5. 非目标：不改 `Crawler.update_images` 签名与默认行为；不改 `cli/grab.py` 其他输出模式（sqlite 保持现状）；不新增 `--s3` / `--image-storage` 开关（S3 由 `storage.resource` / `RESOURCE_S3_*` 配置决定）；不改 web `/media/`。
6. 本设计**取代** item 73 v8 设计 `docs/specs/2026-12-21-downloader-refactor.md` §3.6.5 中“DB 输出 `update_images(article_urls=[url], force=True, image_storage=LocalStorage)`”的 PostgreSQL grab 图片存储描述（旧 spec 留作历史，不改）；已核对 `CLAUDE.md`、`docs/crawler.md`、`docs/storage.md` 没有复述该旧行为，无需同步。

## 改动点

- `cli/grab.py`：
  - `load_config` 之后、构造 `Crawler` 之前，若 `output_style == OutputStyle.POSTGRESQL and with_image`，检查 `config["storage"]["resource"]` 四个必填键全非空；缺失则 `print("抓取失败: output_style=postgresql 下载图片需要配置 storage.resource S3 ...", file=sys.stderr)` 并 `raise typer.Exit(code=1)`。
  - `update_images` 调用按输出模式分流：`POSTGRESQL` 分支不传 `image_storage`（走 crawler 默认 `_resource_storage` = 已校验的 S3）；其他分支（sqlite）保持传 `LocalStorage`。
  - `LocalStorage` 构造移到需要它的分支或保持构造（仅用在其分支）——保持最小改动：保留 `storage = LocalStorage(data_path)`，但 POSTGRESQL 分支不传它。
- 测试：新增 `tests/test_cli_grab.py`（typer `CliRunner` + monkeypatch `cli.grab.load_config` / `cli.grab.Crawler`）：
  1. postgresql + `--images` + S3 配置齐全：exit 0；`fetch(url, POSTGRESQL, with_content=True)` 调用一次；`update_images(article_urls=[clean_url(url)], force=True)` 被调且 kwargs 中**没有** `image_storage`；`close()` 被调。
  2. postgresql + `--images` + 无 S3 配置：exit 非 0；输出含 `storage.resource`；`Crawler` 未被构造（无 fetch、无落库）。
  3. postgresql + S3 配置只给了一部分（如缺 secret）：同 2 报错退出。
  4. postgresql 不带 `--images`：exit 0；`fetch` 被调；`update_images` 未被调。
  5. markdown + `--images`：`fetch_with_local_images` 被调且 `image_storage` 是 `LocalStorage` 实例；`fetch` 未被调。

## 验证

- 新增：`uv run pytest -q tests/test_cli_grab.py`
- 回归：`uv run pytest -q`（以实际输出为准，不得照抄预填数字；71 integration deselected 为仓库默认）
- 不涉及部署/数据迁移。

## 风险

- `-o postgresql --images` 且 S3 可用时，真实运行依赖 resource S3 的写入权限与 `update_images` 既有下载逻辑；单元测试只 mock 验证调用分流，不验证实网下载。
- sqlite 输出配 `--images` 仍走旧分支（`update_images` 只扫 PG，实际空转），本次不动。
