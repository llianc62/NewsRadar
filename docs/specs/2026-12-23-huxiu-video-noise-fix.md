# 虎嗅视频页正文噪音修复（HuxiuParser 视频页片段提取 + 存量 8 条清理）

- 日期：2026-12-23
- 状态：已过 CTO 评审，主人 2026-12-24 批准
- 关联 Item：#95
- 规模：小改（短设计）

## 1. 背景与痛点

主人反馈 `/news/555960`（虎嗅 `https://www.huxiu.com/...`，标题《绝味鸭脖，曾经的卤味一哥，如今为啥卖不动了？》，页面标注「频道: 视频」，2026-12-23）详情页正文区有大量噪音。入库正文里真正的文章内容只有一两句（「内容为转载 #前浪往事 热点救得了一时销量，但救不回一个时代；怀旧撑得起上头，撑不起复购。」），主体是视频；其余全是页面周边：

- 视频播放器 UI 文案：`PausePlay`、`% buffered`、`设置`、`Captions`、`清晰度/速度`、`1080p/720p/480p`、`Exit fullscreen`、`在新窗口打开视频`；
- 站点周边：作者卡（`大眼论` / 认证作者 / 赞赏）、评论登录、`虎嗅热文`、`读过本文，Ta们还读了`、ICP 备案号、`正在改变与想要改变世界的人，都在虎嗅APP`；
- 内联 `data:image/png;base64,...` 大图。

根因：

1. **虎嗅视频页没有正文裁剪**：`news/parser/sites/huxiu.py:25-27` 的 `HuxiuParser._extract` 原样返回整页 HTML（只靠 `_preprocess` 删 meta keywords 与 `article__canonical` 卡片），视频页没有任何站点级提取。
2. **item 74 的整页媒体兜底**（`news/parser/parser.py:121-130`）：readability 对视频页只返回 34 字空壳，markdown 无媒体且可见文本 <100，且 `fragment_had_media` 为真（整页有 `<video>`），于是把**预处理后的整页 HTML** 交给 `_to_markdown` —— 播放器 UI、作者卡、推荐区、页脚、base64 图片全量转进正文，质量门未拦（`hard_fail=False`）。

与 item 89 凤凰网视频页（script/style 泄漏 + JSON-LD 视频）不同根因：item 89 的修复对 555960 无效。

存量范围（worker 只读调查，8 条均为同一虎嗅视频页模板：`h1.article__title`、`article-video-tag`、`article__content`、`article__top-video` 内 `video`，8 个 `plyr__controls` 节点，无 `<article>`）：511276、511279、511309、515318、517275、545189、555960、45692。其中：

- 511276 无 `article-video-tag`（片段提取不能依赖它）；
- 545189 / 45692 的 `article__content` 只有 9 / 21 字（片段必须保留其内层 `<p>`，否则 readability 会丢句）；
- 555960 尚未进入微信推送（无 distilled 行、不命中邮件关键词）；其余 6 条已有 distilled 行，实际推送送达无法从本地完全验证。

范围外但已发现、建议另开项（见 §4 备选）：

- **华尔街见闻 4 条**（515279、545174、551247、551268）：根因是 `WallstreetcnParser._extract` 在无 `__SSR__` 时回退整页 raw html，readability 只摘到 75 可见字，整页 6 张合法图触发 item 74 整页回路，入库 2000+ 字导航/页脚；另有 490263 已是 79 字页脚噪音。与虎嗅不同根因，且仅收紧基类回路会把它变成 79 字页脚噪音（仍 `hard_fail=False`），必须另修 `WallstreetcnParser`。
- **软 404 模板噪音**：13 条 CSS/JS 泄漏（12 条虎嗅软 404「该内容找不到或已被删除」+ 1 条 430150 周榜页；item 89 已移除 `strip` 止血，但当前代码对 424575 仍会落 1922 字/17 图软 404 模板）、167 条含 404 文案的存量（155 条 96-179 字旧 fallback + 12 条 CSS 泄漏），与视频页媒体回路不是同一分支。
- 虎嗅 tags 噪声（555960 当前 tags `[previous, 评论, back, menu]`，来自 Jieba 关键词合并）；`published_at` 8 小时时区偏差与 45692 `author` 旧值（`_UPDATE_SET` 不更新 author/published_at）。

## 2. 目标 / 非目标 / anti-goals

### 目标

- `HuxiuParser` 识别虎嗅视频页并从干净片段生成正文：标题 H1 + 视频（`[视频](src)` 与 `poster` 封面）+ `article__content` 内层正文；播放器 UI、作者卡、赞赏、推荐区、评论、ICP 页脚、base64 图片不进入正文/摘要。
- 普通虎嗅文章页（非视频页）行为不变。
- 合并、重启 `com.newsradar.daemon` 后，用现有 refetch 接口重抓 8 条存量虎嗅视频页，正文干净落库并正常展示。
- 为视频页提取与短片正文保留补回归测试。

### 非目标

- 不改 `news/parser/parser.py` 基类的整页媒体兜底逻辑（是否收紧是另一项决策，牵动其它站点与华尔街见闻）。
- 不修华尔街见闻 4 条 + 490263、不清理软 404 模板噪音（12 条虎嗅软 404 / 430150 / 167 条 404 文案存量）。
- 不改虎嗅 tags 生成/Jieba 合并、不改 `published_at`/`author` 更新策略、不改 `quality.py` 质量门、不改前端、不改数据库 schema、不新增 CLI。
- 不下载视频文件、不处理转码/字幕；不对视频页做正文以外的额外润色。

### anti-goals（出现即算失败）

- 8 条中任一条 refetch 后正文仍出现 `PausePlay`、`% buffered`、`清晰度`、`Captions`、`Exit fullscreen`、`虎嗅热文`、`读过本文`、`ICP备`、`正在改变与想要改变世界的人`、`data:image` / base64 大图。
- 545189 / 45692 这类短片正文丢失（正文只剩标题或视频）。
- 视频链接或 poster 封面丢失；或片段生成把视频页变成纯标题无媒体。
- 普通虎嗅文章页被误判为视频页、正文变短或丢图；`tests/parser_sites/test_huxiu.py` 现有用例回归。
- 视频页 fragment 丢失后仍回退整页 HTML、噪音重新入库。
- 存量清理改写到 8 条以外的文章，或某条 refetch 失败却报告「清理完成」。

## 3. 总体技术结构

1. **`news/parser/sites/huxiu.py:HuxiuParser._extract`（25-27）** 增加视频页分支（照 `IfengParser._extract` 的 lxml 模式，解析失败原样返回 `(html, {"tags": tags})`）：
   - 视频页判据：页面同时存在 class 含 `article__content` 的节点，与 `article__top-video` 容器内的 `<video>` 节点（不依赖 `article-video-tag`，511276 没有它）。
   - 合格则返回干净 HTML 片段 + 原 tags：`<article>` 内依次为：
     - `<h1>`：取 `//h1[contains(@class,'article__title')]` 文本（空则取第一个非空 `//h1`；仍空则省略），文本转义；
     - 视频：`article__top-video` 内第一个 `<video>` 节点的原样 HTML（保留 `src`/`poster`/`<source>`，后续基类 `_normalize_media_tags` 会转成 `<a href>视频</a>` + poster 图）；
     - 正文：`article__content` 的内层内容（保留子元素原样 HTML；若正文是元素的直接文本节点则包成 `<p>`），保证 9/21 字短片正文不丢。
   - 不满足判据时沿用现有行为（返回原 html + tags）。
   - 其余流程走基类：`_preprocess` → readability → 若 readability 丢媒体/文本过短则由 `parser.py:125-130` 对**已裁剪的片段**（而非整页）转 Markdown；片段本身无页面周边，因此兜底安全。
2. **测试**（`tests/parser_sites/test_huxiu.py`）：内联 HTML fixture 覆盖三种场景（完整视频页含播放器 UI/作者卡/热文/页脚/base64、短片正文视频页、普通文章页）；断言见 §7。
3. **存量 8 条清理（合并上线后执行，无新代码）**：合并到 master 并重启 `com.newsradar.daemon` 后，依次 `POST http://127.0.0.1:8000/api/news/{id}/refetch`（511276、511279、511309、515318、517275、545189、555960、45692），等后台任务完成后查库核对正文、页面上限噪音串，并确认其它文章未被改动。

原型验证（worker 本地对真实页面 HTML 只读模拟，未改仓库）：555960 按上述片段提取 → 干净 155 字正文；8 条为同模板；511276 无 `article-video-tag`；545189/45692 需保留 `article__content` 内层 `<p>`。

## 4. 备选与取舍

| 方案 | 说明 | 结论 |
|---|---|---|
| **HuxiuParser 视频页片段提取（选定）** | 站点特定逻辑放站点 parser，与 `IfengParser` 一致；只影响虎嗅视频页；覆盖全部 8 条；基类零改动 | **我的建议**（与 item 89 同一模式） |
| 收紧 `parser.py:121-130` 整页媒体兜底为仅已裁剪片段 | 单独不能修 555960（虎嗅仍是整页来源）；会改变华尔街见闻等站点行为（worker 实测仅剩 79 字页脚噪音，仍需另修 `WallstreetcnParser`），并冒其它站点纯图页回归风险 | 否，另开项（华尔街见闻 4 条 + 490263） |
| 把视频页交给质量门 hard_fail 丢弃 | 条目直接消失、存量要删，且主人看到的是不展示 | 否 |
| 修虎嗅 tags / 软 404 / 时区 / author 更新 | 与正文噪音不同根因、不同范围 | 否，建议另开项（主人定） |
| 存量清理：合并后用现有 refetch API 重抓 | 零新代码，复用已测过的 `enrich_content` + `update_article_full` | 我的 call（同 item 89） |
| 存量清理：写一次性 SQL 手改正文 | 绕过 parser，口径漂移 | 否 |

## 5. 技术上下文

- `news/parser/sites/huxiu.py:10-36` 现有 `HuxiuParser`（`_extract` 原样返回、`_preprocess` 删 meta keywords 与 `article__canonical`）。
- `news/parser/sites/ifeng.py:40-106` item 89 的站点片段提取参考模式（lxml 解析、片段 `<article>` 包裹、解析失败回退原 html）。
- `news/parser/parser.py:108-158` 基类流水线；`:121-130` readability 媒体兜底；`:258-273` `_normalize_media_tags` 把 `<video>` 转 `<a href>视频</a>` + poster `<img>`；`:395-403` `_to_markdown`。
- `web/news.py:645-672` `POST /api/news/{article_id}/refetch`；`:218-247` `_run_refetch`。
- 测试：`tests/parser_sites/test_huxiu.py`（现有 `_preprocess`/`parse` 用例，无视频页 fixture）。
- `launchctl` job：`com.newsradar.daemon`（`main.py`，8000 端口，web + daemon）。

## 6. 边界与错误处理

| 场景 | 预期行为 |
|---|---|
| 页面 lxml 解析失败 | 原样返回 `(html, {"tags": tags})`，旧行为，不抛异常 |
| 视频页缺 `article-video-tag`（如 511276） | 仍识别为视频页（判据不看它） |
| `article__content` 只有 9/21 字短片正文（545189 / 45692） | 片段保留内层 `<p>`/文本，正文句不丢；markdown 含该句 |
| 视频页标题为空或没有 `article__title` | 省略 `<h1>`，仍输出视频 + 正文；metadata 标题走基类兜底 |
| `<video>` 无 `src` 且无 `<source>` | 该视频节点由基类 `_normalize_media_tags` 丢弃；片段仍有标题 + 正文，不报错 |
| `article__top-video` 内没有 `<video>`（普通文章页/布局变化） | 不进入视频分支，返回原 html，走旧流程 |
| 视频页 `article__content` 不存在 | 不进入视频分支，返回原 html（避免把未知页裁成只剩标题） |
| 片段经 readability 后丢失视频或文本 <100 | `parser.py:125-130` 对已裁剪片段转 Markdown（仅片段，无页面周边） |
| 存量某条 refetch 下载/解析失败 | 保留原正文并置任务 failed；不计入「已清理」，单独重试/上报主人 |
| 存量条目 tags / author / published_at | 不保证随 refetch 变化（`_UPDATE_SET` 范围）；不在本单验收范围 |
| 555960 等已生成 distilled 的条目 | content 变更后 `content_hash` 失配自动排除，既有 backfill 重新提炼；不手工删行 |

## 7. 验证与验收要点

1. 单测（视频页完整模板，内联 HTML：`h1.article__title` + `article-video-tag` + `article__top-video` 内 `<video src="https://...mp4" poster="https://...jpg">` + `article__content` 正文段 + `plyr__controls` 播放器 UI + 作者卡 + `虎嗅热文`/`读过本文`/ICP 页脚 + `data:image/png;base64,...`）：
   - `markdown` 含 `# 标题`、`[视频](https://...mp4)`、poster 图与正文句；
   - 不含 `PausePlay`、`% buffered`、`清晰度`、`Captions`、`虎嗅热文`、`读过本文`、`ICP备`、`正在改变`、`data:image`；
   - `quality.hard_fail is False`；长度合理（远小于整页噪音版本）。
2. 单测（短片正文视频页，`article__content` 仅 9 字/一句）：`markdown` 仍含该句、标题与 `[视频]`；不丢正文。
3. 单测（`article__top-video` 无 `<video>` 的普通虎嗅文章页）：输出与现有行为一致（正文来自 readability/整页正常文章内容，不被裁成视频片段）。
4. 现有全量测试通过：`uv run pytest -q`。
5. 合并并重启 `com.newsradar.daemon` 后清理 8 条：
   - 8 个 refetch 任务全部 completed；
   - 查库这 8 条 `content` 均不含上述噪音串（`PausePlay`、`% buffered`、`清晰度`、`Captions`、`虎嗅热文`、`读过本文`、`ICP备`、`正在改变`、`data:image`）；每条含 `[视频](http`；555960 含正文句「热点救得了一时销量」；545189 / 45692 含各自短正文句；`length(content)` 显著下降（数百字符量级）；
   - `GET http://127.0.0.1:8000/news/555960` 页面正文区只有标题 + 视频 + 正文句；
   - 清理前后除这 8 条外其它文章 `updated_at`/content 无变化。
