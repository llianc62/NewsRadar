# 凤凰网视频页正文噪音修复（script 泄漏根因 + 视频页干净提取 + 存量 9 条清理）

- 日期：2026-12-23
- 状态：待 CTO 评审 / 待主人批准
- 关联 Item：#89
- 规模：小改（短设计）

## 1. 背景与痛点

`/news/523799`（凤凰网视频页 `https://v.ifeng.com/c/8z3eKbkyG6Q`）详情页正文是一堆噪音：入库的 `content` 长 68,446 字符，开头是整段 schema.org JSON-LD，接着是 `var bj_config`、`window.onerror`、广告脚本、整站导航列表与页脚；`tags` 是脏的 `{ifeng, ucms, https, com, url}`。页面原文实际只有一段 27 秒视频（JSON-LD `VideoObject.contentUrl` 为 mp4 地址），没有任何文章文字。

两个根因：

1. **script/style 内容泄漏**：`news/parser/parser.py:395-403` 的 `_to_markdown` 调用 markdownify 时传了 `strip=["script", "style"]`。实测 markdownify 1.2.2 下，传 `strip` 会绕过 `convert_script`/`convert_style`，把 script/style 的**文本内容**当普通文本转进 markdown；不传 `strip` 时这两个 converter 返回空串，整块丢弃。v.ifeng.com 页面 readability 返回 `None`，走 `parser.py:132` 直接对整页 HTML 调 `_to_markdown`，于是脚本、JSON-LD 全部漏进正文；质量门 `quality.py` 的 `TEMPLATE_JS_SNIPPETS` 只认 `var _hmt`/`document.createElement`，没拦住，`hard_fail=False` 正常入库。
2. **凤凰网新版页面没有正文容器 / 视频 JSON-LD 处理**：`news/parser/sites/ifeng.py` 的 `_extract` 原样返回整页 HTML，只靠 `_preprocess` 删旧版 CSS 类（`index_info_` 等）。新版 SSR 页面（`v.ifeng.com` 视频页、`news.ifeng.com/c/...` 文章页）都带 `<article>` 容器，但 readability 对新版 DOM 返回 `None`，整页导航/页脚一起转进正文（去掉 script 后 523799 仍有 1.4KB 导航噪音，423070 文章页仍有 1.3KB 导航噪音）。视频页的真实视频地址只在 JSON-LD 里，现有 `_normalize_media_tags` 只认 `<video>`/白名单 `<iframe>`，拿不到它。

存量范围：凤凰网 9 条（8 条 `v.ifeng.com` 视频页 + 1 条 `news.ifeng.com` 文章页 423070，163KB 噪音；其中 423070 已有 1 条 distilled 与 1 条 embedding 行，8 条视频页未分析）。其它来源同类噪音（华尔街见闻 95 条等）不在本次范围，主人 2026-12-23 只批了凤凰网这 9 条。

## 2. 目标 / 非目标 / anti-goals

### 目标

- `_to_markdown` 不再让 `<script>` / `<style>` 的文本内容进入 markdown（任何页面）。
- `IfengParser` 对 `v.ifeng.com` 视频页从 JSON-LD `VideoObject` 生成干净正文：标题 H1 + `[视频](contentUrl)` + 缩略图 `![title](thumbnailUrl)`；无文章文字时不把导航/页脚/脚本带入。JSON-LD `keywords` 作为 tags（替换当前脏 tags）。
- `IfengParser` 对含 `<article>` 的凤凰网新版页面只提取 `<article>` 节点（覆盖 `news.ifeng.com` 文章页与其它新版页），旧版无 `<article>` 页面行为不变。
- 合并、重启服务后，用现有 refetch 接口重抓 9 条存量凤凰网噪音文章，正文/摘要/tags 干净落库，页面正常展示。

### 非目标

- 不改质量门 `quality.py` 的 hard_fail 判据；不新增全局 script/JSON-LD 检测规则。
- 不清理其它来源（华尔街见闻 95 条、人民日报 9 条、虎嗅 1 条等）的存量噪音。
- 不改前端详情页渲染、不改数据库 schema、不新增 CLI 命令。
- 不改旧版 `ifeng.html` fixture 的行为；不删除 `_preprocess` 现有噪声 xpath。
- 不处理视频文件下载/转码/字幕。

### anti-goals（出现即算失败）

- `/news/523799` 正文仍出现任意 JS 代码、JSON-LD、导航列表、页脚文本。
- 视频页正文只剩标题，丢了 `[视频](<mp4>)` 链接或缩略图。
- 旧版凤凰网文章 fixture 或正常文章（含 `<p>` 正文）解析回归、正文变短或图丢失。
- 正常含代码块的页面（如稀土掘金正文里的 `function`/`var`）被新逻辑误判/清零。
- 9 条存量中任何一条 refetch 失败却被报告"清理完成"，或正文仍含 `bj_config`/`@context`/导航噪音。
- 存量清理改写了除这 9 条以外的文章。

## 3. 总体技术结构

1. **`news/parser/parser.py:_to_markdown`（395-403）**：去掉 markdownify 调用的 `strip=["script", "style"]` 参数（只删这一行参数；其余参数不变）。markdownify 自带 `convert_script`/`convert_style` 返回空串。
2. **`news/parser/sites/ifeng.py:_extract`（37-41）**：
   - 保留现有 tags 提取（`_extract_metadata(self._preprocess(html, url), url)["tags"]`）。
   - 用 lxml 解析原始 HTML（解析失败则原样返回 `(html, {"tags": tags})`）。
   - **视频页分支**：URL host 为 `v.ifeng.com`（`host == "v.ifeng.com"` 或 `host.endswith(".v.ifeng.com")`）时，遍历 `//script` 中 `type` 含 `ld+json`（大小写不敏感）的块，`json.loads` 后找 `@type == "VideoObject"` 的节点（支持顶层 dict、`@graph` 列表）。节点有 http(s) `contentUrl` 时，返回干净 HTML 片段和元数据：
     - 片段：`<article><h1>{name}</h1>` +（`description` 非空且不等于 `name` 时）`<p>{description}</p>` + `<p><a href="{contentUrl}">视频</a></p>` +（`thumbnailUrl` 非空时）`<p><img src="{thumbnailUrl}" alt="{name}"></p></article>`，所有值 `html.escape`。
     - 元数据：`{"tags": split_keyword_tags(list(keywords))}`（`keywords` 为列表时；否则 `[]`）。title/summary/published_at/category 仍由基类 `_extract_metadata` 从原始 HTML 提取（已验证 title/summary/category=视频/published_at=2026-12-22 正确）。
     - 找不到 VideoObject 或缺 `contentUrl` 时不进入该分支，继续走下面第 3 步。
   - **新版文章页分支**：`tree.xpath("//article")` 存在且第一个节点 `text_content().strip()` 非空时，返回 `(lxml_html.tostring(node, encoding="unicode"), {"tags": tags})`；否则原样返回 `(html, {"tags": tags})`（旧版页面无 `<article>`，行为不变）。
3. **存量 9 条清理（合并上线后执行，无新代码）**：合并到 master 并重启 launchd `com.newsradar.daemon` 后，依次 `POST http://127.0.0.1:8000/api/news/{id}/refetch`（id：523799、523798、519232、495485、432643、431608、427134、423070、422859），等后台任务完成后查库核对正文、tags 与页面渲染。refetch 复用 `web/news.py:_run_refetch` → `enrich_content`（新 parser）→ `update_article_full`（覆盖 content/tags/summary 等）。423070 的旧 distilled/embedding 行因 `content_hash` 失配自动失效，由既有 distill backfill 重新生成。

原型验证（本地对真实页面 HTML 模拟上述逻辑，未改仓库文件）：
- 523799 → 243 字符 markdown：`# 标题` + `[视频](https://video19.ifeng.com/...mp4)` + 缩略图 `![](https://x0.ifengimg.com/...jpg)`，tags `['法军']`，无导航/脚本文本。
- 423070 → 324 字符 markdown：只含标题、正文段落、更多报道链接；无导航/页脚。
- 旧版 `tests/parser_sites/fixtures/ifeng.html` 解析结果不变（无 `<article>` 节点）。

## 4. 备选与取舍

| 方案 | 说明 | 结论 |
|---|---|---|
| **根因：去掉 `_to_markdown` 的 `strip` 参数（选定）** | markdownify 1.2.2 自带 `convert_script`/`convert_style` 丢弃整块；一行改动 | **我的建议**：最小改动、修所有走 markdownify 的页面 |
| 根因：自己写正则先删 `<script>/<style>` 块再转换 | 多写代码、重复 markdownify 已有能力 | 否 |
| 根因：在 `_to_markdown` 里传自定义 converter | 过度设计 | 否 |
| **视频页：IfengParser 内按 host `v.ifeng.com` + JSON-LD `VideoObject` 提取（选定）** | 站点特定逻辑放站点 parser，与现有 `sites/` 约定一致；对其它站点零影响 | **我的建议**（主人批准"修视频页"） |
| 视频页：基类 `HtmlParser` 通用 JSON-LD VideoObject 处理 | 影响所有站点、需更多回归测试 | 否（本次不扩到通用层） |
| 视频页：把这类页面交给质量门 hard_fail 丢弃 | 处置"不落库"，视频条目直接消失，且 9 条存量仍要清理 | 否 |
| **文章页 `<article>` 提取（选定）** | 新版凤凰网页面都有 `<article>`；无 `<article>` 的旧版/异常页回落原逻辑 | 我的 call：同时解决 423070 存量（否则只修根因仍剩 1.3KB 导航噪音） |
| 存量清理：合并后用现有 refetch API 重抓 | 零新代码，走已测过的 `enrich_content` + `update_article_full` | 我的 call（主人已批准清理 9 条） |
| 存量清理：写一次性 SQL/脚本手改正文 | 绕过 parser，易与代码口径漂移 | 否 |

## 5. 技术上下文

- `news/parser/parser.py:85-158` `HtmlParser.parse` 流水线；`parser.py:395-403` `_to_markdown`；`parser.py:132` readability 失败后整页 markdownify 路径。
- `news/parser/sites/ifeng.py:12-93` 现有 `IfengParser`（`_extract` / `_preprocess` / 噪声 xpath / 懒加载图）。
- `news/parser/quality.py:23` `TEMPLATE_JS_SNIPPETS`；`assess_parse_quality` 不判定这类 JS 噪音（本次不改）。
- `news/crawler.py:1024-1130` `enrich_content`；`storage/postgres.py:2978-3032` `update_article_full`；`storage/postgres.py:219-240` distilled 新鲜度 JOIN（按 `left(content,4000)` sha256）。
- `web/news.py:645-672` `POST /api/news/{article_id}/refetch`；`web/news.py:218-247` `_run_refetch`。
- `launchctl` job：`com.newsradar.daemon`（`main.py`，监听 8000，既是 web 也是 daemon）。
- 测试位置：`tests/test_parser_fallback.py`（`_to_markdown` 脚本泄漏回归）、`tests/parser_sites/test_ifeng.py`（视频页/文章页/旧 fixture）。
- 文档与 fixture：`tests/parser_sites/fixtures/ifeng.html`（旧版 ifeng 文章页，无 `<article>`）。

## 6. 边界与错误处理

| 场景 | 预期行为 |
|---|---|
| markdownify 输入含 `<script>`/`<style>` | 整块内容不进入 markdown（不依赖标签名大小写） |
| `v.ifeng.com` 页面 JSON-LD 缺失/解析失败/非 VideoObject/无 `contentUrl` | 不报错，回落到 `<article>` 分支或原整页解析（旧行为） |
| VideoObject 的 `description` 等于 `name` 或为空 | 片段只输出 H1 + 视频链接 + 缩略图，不重复标题 |
| VideoObject 无 `thumbnailUrl` | 片段仍输出 H1 + 视频链接，不输出空 `img` |
| VideoObject 的 `keywords` 缺失/非列表 | `tags=[]`，仍覆盖站点脏 tags |
| 非 `v.ifeng.com` 页面即使有 VideoObject JSON-LD | 不走视频分支；只走 `<article>` 分支 |
| 页面无 `<article>` 或 `<article>` 去空白后为空 | 原样返回整页 HTML，旧版 ifeng 行为不变 |
| `<article>` 提取后 readability 仍返回 `None` | 走 `parser.py:132` 直转 markdown；已无脚本泄漏，输出干净文章正文 |
| 存量某条 refetch 下载/解析失败 | `_run_refetch` 保留原正文并置任务 failed；不得计入"已清理"，需单独重试/上报主人 |
| 423070 重抓后 distilled/embedding | 旧行 `content_hash` 失配自动排除，既有 backfill 重新提炼；不手工删行 |
| 布局/HTML 结构变化导致 `<article>` 为空 | 回落整页解析，不抛异常 |

## 7. 验证与验收要点

1. 单测：`_to_markdown('<div><script>var x=1</script><style>.a{color:red}</style><p>正文</p></div>')` 输出只含"正文"，不含 `var x=1` / `color:red`；`HtmlParser().parse` 走 readability 失败路径时同样不泄漏 script 文本。
2. 单测（IfengParser 视频页，内联 HTML fixture 含 `v.ifeng.com` URL + JSON-LD VideoObject）：`markdown` 含 `# 标题`、`[视频](https://...mp4)`、缩略图 `![标题](https://...jpg)`；不含 `bj_config`、JSON-LD 原文、`首页`、`凤凰新媒体`；`tags == ["法军"]`（或 fixture 对应 keywords）；`quality.hard_fail is False`。
3. 单测（IfengParser 新版文章页，内联 HTML 含 `<nav>` 噪音 + `<article>` 正文）：`markdown` 只含 `<article>` 内的标题/正文，不含导航文案；无 `<article>` 的旧版 fixture 解析结果与现在一致。
4. 现有全量测试通过：`uv run pytest -q`。
5. 合并并重启 `com.newsradar.daemon` 后清理 9 条：
   - 9 个 refetch 任务全部 completed；
   - 查库这 9 条 `content` 均不含 `bj_config`、`window.onerror`、`@context`、`凤凰新媒体介绍`、`* [首页]` 等噪音；8 条视频页含 `[视频](https://video` 且 `length(content) < 1000`；423070 含正文"新华社记者6日"且不含"首页"导航；
   - `GET http://127.0.0.1:8000/news/523799` 页面正文区只有标题 + 视频链接 + 缩略图；
   - 其它文章未被改动（清理前后除 9 条外 `updated_at`/content 无变化）。
