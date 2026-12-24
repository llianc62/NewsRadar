# 详情页视频组件 / 外链 Referer / 图片映射 key 碰撞修复 设计文档

- 日期：2026-12-25
- 状态：CTO 设计评审通过（2026-12-25，2 条建议已折入）/ 主人已确认方案（"1-3 按你说的来"）/ 实施文档待 CTO 评审
- 关联 Item：#97
- 关联文档：`docs/specs/2026-12-22-image-origin-map.md`（本任务修改其 §非目标 第 38 条"不改文件名生成规则"）、`docs/plans/2026-12-22-image-origin-map.md`

## 1. 背景与痛点

三个线上可见问题，都已只读核对：

1. **视频组件不生效**：`web/config.py:115` `_video_cards` 已实现把独立视频链接转成 `<video>` 播放器，但 `_VIDEO_BLOCK_RE`（`web/config.py:71`）只匹配"两个独立 `<p>` + `<figure>`"形态。环球网视频稿正文是 `[视频](...mp4)  \n![](poster.jpg)`（Markdown 行尾两空格硬换行），mistune 渲染成同一个段落：
   ```html
   <p><a href=".../v.f100830.mp4">视频</a><br />
   <img src=".../sampleSnapshot/sampleSnapshot_10_0.jpg" /></p>
   ```
   正则匹配不到，文章 542338、593320 等仍显示"视频"链接 + 封面图。实测 `_markdown_filter` 对两篇 `has video card: False`。
2. **外链图 403**：未下载进 S3 的远程图在详情页保留原始外链，浏览器请求会带 `Referer: http://127.0.0.1:8000/news/<id>`。虎嗅图片 CDN 拒绝非虎嗅 Referer（实测同一张图：本地 Referer → 403，不带 Referer 或 `https://www.huxiu.com/` → 200）；页面只能跑出"图片加载失败"占位（190848、133829 等）。环球网图/视频 CDN 测过带不带 Referer 都 206。
3. **`image_origins` storage_key 碰撞**：下载远程图存 S3 时 key 只用 `news/{日期}/images/{URL 文件名}`，同一天不同 URL 同文件名会指向同一个 key。12-25 快照已有 6 组碰撞：21 个 URL → 6 个 key，涉及 17 篇文章（huanqiu 11、people 6）。其中 `sampleSnapshot_10_0.jpg`（12-23 5 个 URL、12-24 7 个 URL）和 `sampleSnapshot_10_6.jpg`（12-23 2 个 URL）是不同视频封面，会显示成同一张图；`c.gif` / `logo_share_ap.jpg` 是同资源不同 id/host，无显示影响。示例：`/news/542338` 页面 3 张 `<img>` 全是 `/media/news/2026-12-23/images/sampleSnapshot_10_0.jpg`。新文章每天还在产生新碰撞。

## 2. 目标 / 非目标 / anti-goals

### 目标

1. `_video_cards` 支持"同一 `<p>` 内 `<a>视频</a>` + 可选 `<br />` + 可选 `<img>`"形态，整段替换为现有 `<figure class="article-video">` 播放器；原有两个独立 `<p>`+`<figure>` 形态保持可用。
2. 外链图片不再被目标站 referer 规则拒绝：在 `web/config.py` `_markdown_filter` 后处理给外链 `<img>` 加 `referrerpolicy="no-referrer"`（主人 2026-12-25 定：不要全局页加 meta，只在 image 渲染时改）。
3. `image_origins` 远程图下载的 S3 key 加入 URL hash 前缀：`news/{下载日}/images/{image_url_hash(original_url)[:12]}_{_image_filename(url, content_type)}`；并把现有 6 组碰撞（21 行）回刷到新 key。

### 非目标

- 不改 `news_articles.content`（迁移产生的 `news/YYYY-MM-DD/images/<文件名>` 旧 key 原样有效，不重写）。
- 不改 `loading="lazy"`、不改图片下载时机（仍由 60 分钟图片更新 job 懒下载）、不改未映射外链直接直连的现有策略。
- 不批量回填 89 篇 absent 老文章的远程图（另项）。
- 不删除旧 6 个共享 S3 对象也可以工作（清理可作为回刷后的可选收尾）。
- 不改 `fetch_with_local_images` 那条旧链路写入正文用的 `news/{日期}/images/{文件名}` key（正文直接引用它）。
- 不加页面级 `<meta name="referrer">`（主人 2026-12-25 明确不要在全局页加）；不给 `<video>`/`<source>` 加 referrer 属性。

### anti-goals

- 542338/593320 这类视频稿渲染后仍不是 `<video>` 播放器；或普通 `[视频](https://example.com/page)` 非 mp4 链接被误变成播放器。
- 详情页仍有外链图因为本地 Referer 被 403 拒绝而显示占位。
- 新下载的远程图仍可能因为文件名相同撞 key。
- 改动影响同源 `/media/` 图片或既有图注/灯箱/懒加载行为。

## 3. 方案与取舍

### 3.1 视频组件（已定）

- 改 `web/config.py` 的 `_VIDEO_BLOCK_RE`（及其替换函数），让同一段落内的 `<p>\s*<a href="...">视频</a>\s*(?:<br\s*/?>\s*)?(?:<img\b[^>]*>)?\s*</p>` 也能匹配；poster 取里面 `<img src>`（无则无 poster），整段替换成 `article-video` figure，不再残留链接/图片。
- 备选：改 parser/正文加空行 —— 会被"正文不碰"否决，且要重抓全部存量视频稿；否决。
- 已有测试 `tests/test_news_detail_rendering.py` 的两段形态与无缩略图/非视频链接保护保持通过；新增 `<br />` 同段落用例（含无图、带 alt、带 `/media/` poster）。

### 3.2 外链 Referer（主人 2026-12-25 定：不要全局页加 meta，只在 image 渲染时改）

- 在 `web/config.py` 的 `_markdown_filter` 后处理里新增一步：给外链 `<img>`（`src` 以 `http://`、`https://` 或 `//` 开头）加 `referrerpolicy="no-referrer"`；已有 `referrerpolicy=` 的不重复加；相对/同源 `src`（`/media/...`、`/static/...`、`images/...` 等）不加。
- 作用域：只影响 `| markdown` 渲染出的图片标签（详情页正文），不往页面 `<head>` 加 meta，不改外部跳转链接的 Referer 行为；`/media/`、`/static/` 同源请求不依赖 Referer；不改变 cookie/CORS/缓存。
- 不给 `<video>`/`<source>` 加 referrer 属性（HTML 标准不支持该属性）；实测环球网图/视频 CDN 带不带本地 Referer 都 206，虎嗅问题只在图片；视频封面 poster 若是外链图需关注时另议。
- 已实测目标站：虎嗅图片 CDN 带本地 Referer → 403，不带 Referer → 200；环球网 CDN 无/本地 Referer → 206。若个别站点只认特定 Referer，此前带我们的本地 Referer 同样会 403，不会更坏。
- 备选：页面级 `<meta name="referrer" content="no-referrer">` —— 影响整页（含外部跳转），主人已明确否决。

### 3.3 image_origins key 加 hash（主人已同意；明确反转旧 spec §非目标 第 38 条）

- **只改 `image_origins` 下载链路，且落点在调用点而非 `_image_filename`**：`_save_image_response(self, storage, resp, target_dir, url, filename_prefix: str = "")` 增加可选 `filename_prefix` 参数；函数内 `filename = f"{filename_prefix}{_image_filename(url, content_type)}"`。`_on_image_download_done`（调用点约 :1547）传 `entry["hash"][:12] + "_"`；`_localize_item_images`（约 :530，旧链路写正文 `images/<filename>`）保持不传参数。`_image_filename` 本身不改，避免两条链路同时带 hash。
- 前缀直接取 `entry["hash"][:12]`（即 `image_origins.original_url_hash` 前 12 位，表里的 sha256 列；`original_url` 已归一化，与重新计算 `image_url_hash(original_url)[:12]` 等价），不重算 sha256。最终文件名形如 `9d964fc55001_sampleSnapshot_10_0.jpg`。
- 冲突概率：12 位 hex（48 bit）做前缀足够；同一 URL 的 hash 恒定，天然去重；不同 URL 即使 basename 相同也不撞。
- `set_image_origin_storage_key` 的撞 key warning 保留作为防线。
- 现有已 mapped 的旧行（`storage_key` 不带 hash 前缀）不强制改；只在回刷碰撞组时更新。详情页按行内 `storage_key` 渲染，兼容新旧。
- **6 组碰撞回刷（合并后由阿梁执行，worker 不连真实库）**：代码合并后，按只读 SQL 现场确认的碰撞组（`storage_key IS NOT NULL GROUP BY storage_key HAVING COUNT(*) > 1`）先 dry-run 列出 `(hash, original_url, storage_key)`，再把这 21 行 `storage_key` 置 NULL；下一轮图片更新 job（或手动触发一次 `update_images`）按新命名重新下载写入。回刷后核对所有旧碰撞行 `storage_key` 都带 12 位 hash 前缀且 S3 对象存在，旧 6 个共享 S3 对象在新 key 全部写入后删除。
- 备选：key 完全改成 `news/{日期}/images/{hash}{ext}` —— 可读性差、排错难；否决。key 加完整 64 位 hash —— 路径太长无必要；否决。

## 4. 技术上下文与衔接点

- 视频：`web/config.py:71` `_VIDEO_BLOCK_RE`、`:115` `_video_cards`、`:142` `_markdown_filter`；测试 `tests/test_news_detail_rendering.py`。
- Referer：`web/config.py:92` `_add_lazy_loading`、`:142` `_markdown_filter`（现有 img 后处理先例）；测试 `tests/test_news_detail_rendering.py`（`test_special_characters_in_alt_are_escaped` 目前断言 `set(img_attrs) == {"src", "alt", "loading"}`，需随外链 img 新增 `referrerpolicy` 更新）。
- 图片 key：`news/crawler.py:108` `_image_filename`、`:501` `_localize_item_images`（旧链路调用点约 :530）、`:1496` `_save_image_response`、`:1547` `_on_image_download_done` 调用点（image_origins 链路）、`:1520+` `update_images`、`storage/postgres.py:3456` `set_image_origin_storage_key`。行号以合并时当前 master 为准，worker 先用 grep 定位函数名。
- 碰撞清单获取：12-25 只读 SQL 识别出 6 组 21 行（对应 `image_origins` 表）。

## 5. 边界与错误处理

- 视频块后面紧跟正文/多个视频：每个视频块各自独立替换；不跨段落吞掉正文。
- 视频链接不是 mp4/webm/ogg（或带非视频后缀）不替换（现有 `_video_mime` 已保证）。
- 视频 poster 是本地 `/media/...` 或外链均可，属性转义沿用现有 `_tag_attr`；无 `alt` 时 aria-label 回退 `视频`。
- `<p>` 里既有 `<a>视频</a>` 又有其他正文文字时（非独立视频块）不替换。
- `referrerpolicy="no-referrer"` 只加在外链 `<img>` 上（http/https/协议相对 src），已有属性不重复；`/media/` 等同源 img 不加；页面不加 meta；图片加载失败占位与视频 fallback 逻辑保留。
- 回刷只针对已确认碰撞 key，不做全表重写；重复执行幂等（已新 key 的行不在碰撞集合）。
- `_save_image_response` 新增的 `filename_prefix` 默认空串，旧链路行为完全不变（`_localize_item_images` 写 `images/<filename>` 的内容与 S3 key 都不带 hash）。
- 碰撞行里 people 的 `c.gif` / `logo_share_ap.jpg` 同资源，回刷只是统一换 key，无显示变化；huanqiu `sampleSnapshot_*` 重下后各自恢复正确封面。

## 6. 风险与遗留

- 外链 `<img>` 不再发送 Referer，对只认 Referer 的极少数外站图可能受限（此前带我们的本地 Referer 同样会被拒，不会更坏）。
- 碰撞行重新下载依赖源站仍可访问；失败的继续 pending，不影响其他行。
- 190848 这类 refetch 后 pending 的虎嗅图片：本次外链 img no-referrer 修复让外链能立即显示，等下载到 S3 后自动切 `/media/`。
- 旧 spec `2026-12-22-image-origin-map.md` 的非目标第 38 条被本任务反转（不改文件名生成规则 → image_origins 链路改为加 hash 前缀）；原因：线上实际出现 6 组串图，主人已同意修。CTO 设计评审（2026-12-25）通过，2 条建议已折入本稿：`_save_image_response` 加可选 `filename_prefix` 参数（不改 `_image_filename`）、前缀复用 `entry["hash"][:12]` 不重算 sha256。2026-12-25 主人改口：不全局页加 meta，改为 image 渲染时给外链 `<img>` 加 `referrerpolicy="no-referrer"`（§3.2 已改，需 CTO 快速复审）。

## 7. 承诺对照（2026-12-22-image-origin-map.md）

| 旧稿承诺 | 本任务处理 |
|---|---|
| "不改文件名生成规则，不处理同名覆盖碰撞（映射表如实记录两行指向同一 storage_key 并告警）" | **变更**：image_origins 下载 key 加 URL hash 前缀；历史 6 组碰撞回刷。主人 2026-12-25 已确认 |
| "详情页渲染时按映射表把远程图片 URL 替换为 `/media/{storage_key}`；未命中则保留远程 URL 直连" | 继承，不改 |
| "不改正文内容" | 继承，不改 |
