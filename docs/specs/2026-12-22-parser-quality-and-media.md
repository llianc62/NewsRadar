# 正文解析质量门、媒体正文与图片 URL 治理（item 74）

- 日期：2026-12-22
- 对应 Item：item 74（正文解析质量校验、站点 parser 覆盖与丢图/脏 URL 修复）
- 类型：项目级（多模块：parser / crawler / 图片管线 / CLI / 测试）

## 1. 背景与痛点

item 66 已修 ClsParser 的 `<100` 长度门槛（PR #18），item 75 已建立最小质量判据（`parse_empty`）与 `error_kind` 统计。但 2026-12-22 现状核查（代码 + PG 近 3–7 天数据）仍有六类问题：

1. **`_fallback` 无条件丢媒体**：`news/parser/parser.py:270-306` 用正则剥掉全部标签，`<img>/<video>/<iframe>` 全部消失；且段落过滤是死代码（空白先被折叠成空格，再 `split('\n')` 只剩一个元素），最终只认 `len(text)>100`。
2. **纯图/纯视频页处理不稳定**：`_readability_extract` 只看"去标签后文本非空"（`parser.py:222-224`），纯图 node 必判失败；随后 `markdownify(content_html)`（默认 parser 的 content_html 是整页）会把导航/页脚一起转出。本地探测：`<img data-src=...>`（无 `src`）经内容门判 `None`（markdownify 输出空目标 `![]()` 后被拒）；`<img src="data:...">` 输出占位假图；`<video><source>` 转不出内容；`<video src+poster>` 现状转成 `[![](poster)](video_src)`（链接包图，无视频语义、poster 是否合法不校验）；`<iframe>`（腾讯/优酷类嵌入）完全丢弃；CSS 背景图 / `<canvas>` 丢弃。
3. **脏图片 URL 落库**：近 3 天 38 篇文章、139 处空目标图片 `![]()`（huxiu 12 篇 55 处、juejin 5 篇 18 处、thepaper 5 篇、cls 6 篇 33 处）；`people` 有根相对 `/img/2020wbc/imgs/logo.png`。`crawler._is_candidate_image_url`（`news/crawler.py:1378`）故意让占位符/相对路径进下载队列记 `invalid_url`；`_extract_image_urls`（`crawler.py:1280`）的 HTML `<img src>` 正则不跳过 fenced code block，模板代码示例里的 `<img src>` 会被当真实图片。
4. **质量维度缺失**：`_markdown_has_content`（`parser.py:162-175`）按原始 markdown 字符数 `>50` 判定（含 URL/标记/导航文字）；item 66 已让它认"任意非空图片目标"为媒体，但 `![](data:...)` 占位假图也算通过，且没有可见文本长度、视频、媒体合法性、模板噪音维度。huxiu 多篇只剩 65 字文末声明（"本内容由作者授权发布…"）也因 >50 通过落库；thepaper 一篇正文只有 35 字空图片引用。
5. **站点覆盖不全且无评估手段**：配置 38 个 source（enabled 25），28 个 source_id 有专用 parser；活跃但走默认 `HtmlParser` 的有 `yicai-news`(132/3d)、`people`(120)、`jiemian-finance`(24)、`chinacdc`(2)、`nea`(1)、`ndrc`(1)。实测 yicai/jiemian/chinacdc/nea 默认链路正文干净；`people` 的 `leaders.people.com.cn` / `liuyan.people.com.cn` 有 2–3 篇整页 CSS/JS 噪音（单篇 17k 字，含 `var _hmt`、`.channel .col-1-2{...}`）；`ndrc` 只抽到 90–100 字元数据表格（PDF 附件属 item 21，不在本稿）。专用 parser 中 `csrc`、`gelonghui`、`huanqiu`、`ifanr` 没有 fixture 测试。
6. **关键词式噪音判据不可靠**：近 3 天 `扫码/免责声明` 命中大多是正常新闻正文（"手机扫码登录"等），全局词黑名单会误杀；真正的坏输出是 footer-only、纯坏图片引用、模板 CSS/JS 泄漏这类**结构信号**。

### 主人已定（本稿继承）

- **保守版质量门**（主人 2026-12-22 定）：短文本、无图**不作为硬失败**，只作诊断指标；硬失败只留给"无可用正文 / 纯坏媒体 / 明显模板噪音"。
- `_fallback` 不再无条件丢 `<img>`（item 74 Done means）。
- 占位符 URL（如 `article.coverUrl`）在进 Markdown/下载前被过滤（Done means）。
- 未注册站点（如 jiemian）走默认链路并验证通过（Done means，不强制新增站点 parser）。
- **不做"全站切 crawl4ai 替换 parser"**：主人 2026-12-22 确认 crawl4ai 不能保证干净正文、成本过高；crawl4ai 仍只作 WAF browser 升级通道（现用法）。

## 2. 目标 / 非目标 / anti-goals

### 目标（Done means）

- 解析结果有质量校验，并有 **`parse_empty`（抽取失败）vs `parse_low_quality`（解析质量不合格）** 两类失败分类，进入 `failed_tasks.error_kind` 与 `fetch-stats` 统计。
- 纯图/纯视频/短文页面：有效 `<img>`/`<video>`/视频链接算合法正文，不再因可见文字少而失败；`_fallback` 保留图片。
- 输出 Markdown 中不再出现空目标/占位符/根相对图片引用（fenced code block 内的代码示例原样保留，不当图片处理）。
- 图片下载管线不再为非法 URL 记 `invalid_url` 重试；既有 pending 的非法 URL 任务收敛。
- 未注册的活跃默认链路源（jiemian、yicai、people 正常页、chinacdc/nea）与缺 fixture 的专用 parser（csrc/gelonghui/huanqiu/ifanr）补真实 HTML fixture 测试并跑通。
- 新增只读 `python -m cli parser-audit --days N`（我的建议，见 §5.6）按源输出 parser 类型与质量指标。

### 非目标

- 不做 ndrc PDF 附件（item 21 已排期）；不新增 people 专用 parser（噪音页先由质量门拦下并进 `parser-audit` 观察，后续单独决策）。
- 不改 RSS/NewsNow 源接口层、不改 item 75 升级协议结构（只新增一种可升级 `error_kind`）。
- 不改 RSS inline 绕过 registry 的旁路（量小，记录为已知问题）。
- 不下载视频文件、不做 OCR、不做正文 LLM 清洗。
- 不手工清洗存量 DB 正文（旧 `![]()` 行随新抓取自然稀释；非法 URL 的既有 pending 任务按 §5.5 收敛）。

### Anti-goals（测试全绿也算失败）

- item 66 回归：445471 / 431456 类纯图稿再次丢图或被长度门槛拒掉。
- 短讯误杀：<100 字的真实短讯（新华社快讯、华尔街见闻 chart 短评）被判 `parse_low_quality` 失败。
- 升级协议回归：主批次/`enrich_content` 出现锁内 submit、pending 泄漏或死锁。
- juejin 代码教程正文（含 CSS/JS 代码块）被模板噪音判据误杀。

## 3. 总体技术结构

```
Downloader(resp.html)
   ↓
Crawler._parse_with_quality(source_id, html, url)
   ↓ registry 路由（不变）
HtmlParser.parse:
   _extract → _preprocess(新增统一媒体规范化)
   → readability
   → [新增] 媒体保留检查（readability 丢媒体且文本短时改走 content_html 直转）
   → markdownify(readable_html 或 content_html)
   → 内容不足时 _fallback（保媒体改造，产出 markdown **不再早返回**）
   ↓  readability 与 _fallback 两条产出的 markdown 汇合，统一走：
   _format_markdown
   → [新增] quality.assess_parse_quality(净化前 markdown)  # 纯函数，parser 内调用
   → [新增] 输出净化（非法图片引用剔除，跳过 code fence）
   → 内容门（见 §5.3.1，hard_fail 判定覆盖 fallback 产出）
   → _build_result（新增 quality 字段）
   ↓
Crawler._parse_with_quality（缺 quality 键按通过）
   ├─ quality.hard_fail → (None, "parse_low_quality", error)   # 先判
   ├─ result 为 None / markdown 空 → parse_empty（不变）         # 后判
   └─ 通过（可带诊断 flags，不落库）
   ↓
_apply_parse_result → analyze → persist（不变）
   ↓
update_images 管线：
   _extract_image_urls（跳过 code fence + URL 校验）
   _is_candidate_image_url（拒绝非法 URL）
   → 下载/回写（不变）
```

新增模块与改动面：

| 模块 | 改动 |
|---|---|
| `news/parser/parser.py` | 媒体规范化助手、`_fallback` 保媒体、`_markdown_has_content` **保持现有实现**（净化在内容门之前执行，残余只含合法媒体，其图片子句等效"媒体感知"，不改其正则）、输出净化、元数据空值覆盖修复 |
| `news/parser/quality.py`（新） | `assess_parse_quality(markdown) -> QualityReport` 纯函数 |
| `news/crawler.py` | `_parse_with_quality` 接质量门（三元组契约）；`_should_escalate` 增加 `parse_low_quality`；`_record_content_fetch_failure` 可选 `quality_flags`；图片管线 URL 校验与 code fence 跳过 |
| `news/parser/registry.py` | 新增公开查询（如 `describe(source_id) -> parser 类名/是否默认`），CLI 不摸私有 `_resolve`/`_parsers` |
| `storage/postgres.py` | 新增只读 `list_articles_for_audit(days)`（窗口内 `source_id/content/created_at`），`fetch-stats` 的 `list_failure_records` 不够用 |
| `cli/parser_audit.py`（新） | 只读按源质量审计命令 |
| `tests/` | 回归 + fixture |

## 4. 备选与取舍

| 方案 | 内容 | 取舍 |
|---|---|---|
| **A（选定）** | 保守质量门 + parser 内统一媒体规范化 + 输出净化 | 覆盖 Done means 且不误杀；改动集中在 parser/crawler，风险可控 |
| B | 激进硬门：`<100 字无图` 即拒 | 近 7 天 <120 字文章 125 篇，大多是真短讯/图表短评（wallstreetcn 51–64 字、新华社 59 字），会大面积误杀 —— **否决** |
| C | 全站切 crawl4ai `fit_markdown` 替换 parser | `PruningContentFilter` 与 readability 同类启发式，同样会丢短段/图片；JSON 直取源（cls `__NEXT_DATA__`、wallstreetcn `__SSR__`）质量下降；browser lane 每 host 串行 +3s 节流撑不住全量 —— **主人已否决**（2026-12-22 讨论） |

方案 A 为主人已定（保守版质量门）+ 本稿建议项（各处标注）。

## 5. 设计细节

### 5.1 媒体规范化（`HtmlParser` 基类，我的建议）

1. **懒加载修复统一放在 `parse()` 汇合点（CTO 终审修正）**：`parse()` 在 `_preprocess` 返回后（`parser.py:78` 附近，所有子类必经）统一调用 `_resolve_lazy_images`（扩展支持 `data-lazy-src`、`data-url`；`src="data:..."` 占位被 `data-*` 真实 URL 替换）。该函数幂等，cls/thepaper/zaobao 已自行处理的重复调用无害；不改基类 `_preprocess` 默认行为，18 个覆写 `_preprocess` 的站点无需逐个核对自调。
2. **`<img>` 校验规则**（共享助手 `is_valid_media_url(url)`）：仅接受 `http://`、`https://`、`//` 开头（协议相对）；拒绝空、`data:`、`article.coverUrl` 类占位符、根相对 `/img/...`、其它非 URL 字符串。已本地化的 `images/...`、`news/.../images/...`、`/media/...` 目标不在 parser 输出阶段出现（本地化发生在图片管线回写），不参与本判定。
3. **`<video>` / `<iframe>` 语义（我的建议，CTO 终审修正闭合纯视频页）**：
   - `<video src=... poster=...>` → `[视频](video_url)` + 独立一行 `![](poster_url)`；
   - `<video><source src=...>` → `[视频](source_url)`；
   - `<iframe src=...>` **仅限已知视频嵌入 host 白名单（存纯 host：`v.qq.com`、`youku.com`、`bilibili.com`、`ixigua.com`、`youtube.com`——youtube 额外要求路径以 `/embed` 开头，host+路径合判）** → `[视频](iframe_src)`；广告/统计/组件类 iframe 维持现状（丢弃），避免噪音链接混入正文。
   - 质量门把**链接文本精确等于 `视频` 且目标为合法媒体 URL（`http(s)://`/`//`，直链视频文件也算）**的 `[视频](...)` 算合法媒体——直链 `<video src>` 不在 iframe 白名单内也必须计数，否则纯视频页落空；markdownify 会把正文里普通的 `<a>视频</a>` 也转成 `[视频](url)`，这种碰撞按"误放不误杀"的保守方向接受。
   - **不下载视频文件**；poster 按 `<img>` 规则进入图片管线。
4. **`_fallback` 保媒体且产出回流入统一管线（CTO 终审补充契约）**：
   - **媒体转换限定在预处理后的 `content_html` 片段上**（与 readability 同输入），不在原始整页 HTML 上扫 `<img>`——避免整页 body 区侧栏图被当合法媒体转出；
   - 剥标签前把片段内**所有带 `src` 属性的 `<img>`（含空/占位/`data:`）转 `![alt](src)`**——非法与否不在 fallback 判，交净化后的 `_sanitize_markdown_media` 剔，保证 `media_only_invalid` 在评估时可见"曾有媒体引用"；`<video>/<iframe>` 按上条转链接，`<a href>视频</a>` 在剥标签前转 `[视频](url)`；**死代码段落过滤直接移除**（不再按 <80 字丢行，保留换行结构——残余噪音由质量门兜底，短行/图注/纯媒体行不再被误丢）；
   - **`_fallback` 返回 `(markdown, meta)`**：meta（title/author/summary/published_at）非空值并入 `parse()` 的 metadata（不清空已有值，与 §5.4 同规则）；`tests/test_parser_fallback.py` 现有断言随返回形态调整；
   - **`_fallback` 不再在 `parse():94-95` 早返回**——markdown 回到 `parse()` 与 readability 路径汇合，统一走 `_format_markdown → assess → 净化 → 内容门`；`hard_fail` 判定同样覆盖 fallback 产出（footer-only / 纯坏媒体页不会逃过质量门，也不会被笼统记成 `parse_empty`）；
   - 新增断言：fallback 回流结果带 `quality`、不夹带整页杂图（侧栏 `<img>` 不出现在输出）。
5. **媒体保留检查（readability 成功分支）**：`_readability_extract` 成功后，若原 `content_html` 含合法媒体而 readable markdown 全部丢失、且可见文本 <100 字（图片/视频主导页），改走 `content_html` 直转 markdown 路径（不进 `_fallback`）。长文丢一两张图不触发（避免整页噪音回灌）。

### 5.2 输出净化（我的建议）

`parse()` 在 `_format_markdown` 后、构建结果前执行两步，**顺序固定**（质量评估必须在净化前，否则"纯坏媒体"页会被提前剥成 `parse_empty`，见 §5.3.1）：

```
formatted = _format_markdown(markdown)
quality   = assess_parse_quality(formatted)          # ① 先评估（净化前）
markdown  = _sanitize_markdown_media(formatted)      # ② 再净化
```

`_sanitize_markdown_media(markdown)`：

- **跳过 fenced code block**（``` 围栏内原样保留，juejin 模板示例不动）；
- Markdown 图片 `![alt](invalid)`：目标是非法 URL 时剔除整个图片引用，`alt` 非空则保留为纯文本；
- 残留 HTML `<img src="invalid">` 同样剔除（保留 alt）；
- 合法 `http(s)://`、`//` 目标不动。

`_fallback` 与 readability 路径共用该函数。

### 5.3 质量门与失败分类（`news/parser/quality.py` 新增）

`assess_parse_quality(markdown: str, media_mode: str = "parser_output") -> dict`（纯函数，无 IO）：

```python
{"hard_fail": bool, "kind": "parse_low_quality" | "",
 "flags": ["media_only_invalid", "template_noise", "footer_only_noise",
           "too_short", "no_image", "suspect_noise", ...]}
```

`media_mode` 两种取值（我的建议）：

- `"parser_output"`（默认）：合法媒体 = `http(s)://`、`//` 图片 + parser 产出的 `[视频](...)` 链接；
- `"stored_content"`：**额外把已本地化路径**（`news/YYYY-MM-DD/images/...`、裸 `images/...`、`/media/...`）算合法媒体 —— 仅供 `parser-audit` 扫存量正文用，避免已下载图片被判成无媒体（否则审计指标系统性失真）。

**硬失败（`parse_low_quality`）判据（保守；三条中仅 1、3 要求无合法媒体，2 不受该约束——people 整页噪音含站标图也必须拦下）：**

1. `media_only_invalid`（要求无合法媒体）：markdown 可见文本（剥离 markdown 标记/图片/链接/空白后）< 30 字，且**存在媒体引用但全部非法/为空**（纯空页面无任何媒体引用时不算，走 `parse_empty`）；
2. `template_noise`（**不要求**无合法媒体）：跳过 code fence 后仍出现强模板泄漏。主判据是**文本形态**：CSS 规则行（`{...:...;}` 形态）≥3 处、或 `var _hmt` / `document.createElement` 类 JS 片段——`markdownify` 的 `strip=["script","style"]` 只剥标签、内容照样漏进 markdown（CTO 实测：`var _hmt = [];`、`.channel .col-1-2{color:red;}` 原文出现），所以文本判据才是有效的；"裸 `<script>/<style>` 标签 ≥2" 仅作兜底子句（正常输出里基本不出现）。juejin 正文代码块在 fence 内，不受影响；people `leaders/liuyan` 整页转出的 17k 字噪音即使含合法协议相对站标图，也按本条硬判；
3. `footer_only_noise`（要求无合法媒体）：可见文本 <100 字、无合法媒体，且 ≥60% 非空行判定为 boilerplate 行。**行判定两档分明**：强词（免责声明、版权所有、未经允许、不得转载、展开更多按字面子串，"不代表…立场"按 `不代表.*立场` 模式匹配任意站点名、不得往词表加站点名）命中即整行命中、**不做残余检查**（huxiu 单行 65 字 footer-only 剥掉强词后仍剩约 40 字，做残余检查就漏判）；弱词（来源：、扫码、客服、关注我们、点击关注、责任编辑）才做整行归约——剥掉弱词片段后剩余可见字符 <5、且同行 ≥2 个独立弱词才判该行命中（`来源：新华社）`这类短讯尾注所在行剥掉后还剩正文句子、单弱词也不计，不算命中）。huxiu 65 字 footer-only 整篇命中；"<100 字含'（来源：新华社）'的真实短讯"不命中（anti-goal 负例，进 `test_parser_quality.py`）。

**诊断 flags（不硬失败）**：`too_short`（可见文本 <50 且无媒体）、`no_image`（全无图片，多数文本源正常）、`suspect_noise`（命中 boilerplate 但文本 ≥100 或有媒体）。

#### 5.3.1 质量评估在 parser 内，结果携带 `quality` 字段（我的建议，builder check + CTO 终审修正）

质量评估放在 `HtmlParser.parse()` 内（净化前），`_build_result` 增加 `quality` 键；**内容门顺序（hard_fail 判定优先于内容门与空串判定）**：

1. `assess_parse_quality` 算出 `hard_fail=True`（无论 `template_noise`/`footer_only_noise`/`media_only_invalid`）→ **直接返回 result**（markdown 为净化后残余，可为极短甚至空串），`quality.hard_fail=True` —— crawler 依此归 `parse_low_quality`，huxiu footer-only 与 people 噪音页不会当正常正文入库，也不会被空串分支吞成 `parse_empty`；
2. `hard_fail=False` 且 `_markdown_has_content(markdown)` 通过 → 正常返回，`quality` 原样附带（诊断 flags）；
3. `hard_fail=False` 且内容门失败 → **先查合法媒体计数（`quality.count_valid_media(markdown) >= 1` 则返回 result——纯视频页 `[视频](url)` 过不了 `_markdown_has_content` 但算合法媒体，Done means 的"纯视频页不因文字少而失败"由此闭合；`_markdown_has_content` 本身仍不改）**，无合法媒体才返回 `None`（`parse_empty`）。

**分类接线（crawler，我的建议）：**

- **`_parse_with_quality` 判定顺序固定**：先 `quality.hard_fail` → 返回低质量失败；再 `result is None / 空 markdown` → `parse_empty`。缺 `quality` 键（FakeParser 等测试替身）按通过处理，统一用 `(result.get("quality") or {}).get("hard_fail")`，不得直接下标访问；
- **返回契约为三元组 `(result, error_kind, error)`**：`error` 形如 `"Low quality content (flags: template_noise)"`，三个调用点消费 `error_kind` 与 `error`，不再硬编码 `"parse_empty"`/固定文案 —— 调用点为 `_fetch_parse_item`（`crawler.py:422/:425`）、`_on_main_download_done`（`:796/:799/:801/:804/:806`）、`enrich_content` 的 `on_done`（`:1061/:1068`），现状三处全部丢弃返回值；不改则 `parse_low_quality` 全部记成 `parse_empty`，新分类形同虚设；
- `_record_content_fetch_failure`（`crawler.py:1298-1318`）增加可选参数携带首次 `quality_flags` 进 context；重试路径 `mark_failure_retried(task_id, error, error_kind)` 不改签名，flags 随 `error` 字符串保留（仅首次 context 有 `quality_flags`，重试不补）；
- `hard_fail` 时内容**不落库**（与 `parse_empty` 同样持久化元数据空正文行 + 记 `failed_tasks(content_fetch, error_kind="parse_low_quality")`）；
- `_should_escalate`（`crawler.py:377-382`）新增 `parse_low_quality`：HTTP 时先升级一次 browser（不学 host），browser 仍低质量才记失败 —— 与 `parse_empty` 同语义，复用 item 75 五步协议，不改锁序；
- `error_kind` 枚举增加 `parse_low_quality`，`fetch-stats` / 文档（`docs/crawler.md`、`docs/storage.md`、CLAUDE.md）同步；
- RSS inline（`rss.py:532`）只取 `markdown`，忽略新增 `quality` 键，行为不变。

### 5.4 元数据空值覆盖修复（我的建议，CTO 终审修正）

`parse()` 的 `metadata.update(extracted_meta)`（`parser.py:83`）改为**仅对标量字段做非空覆盖**：站点 parser 返回 `author=""`/`summary=""`/`published_at=""` 时不再清空 trafilatura 已提取的值；title 空值仍由第 7 步兜底。**tags 保持现状"站点返回即覆盖（含空列表）"**——kr36/huxiu/juejin/sspai/fastbull/stcn/samrdprc 故意用剔除 meta keywords 后的空 tags 覆盖 trafilatura 的站点全局 SEO 词（kr36.py:19-26 注释原话"否则站点标识会污染 tags"），`test_kr36.py:22-27` 等断言 `tags == []` 必须保持通过；仅当 `extracted_meta` 不含 `tags` 键时保留 trafilatura tags。

### 5.5 图片下载管线过滤（crawler）

1. `_extract_image_urls`：先剥离 fenced code block 再跑两条正则；HTML `<img src>` 捕获结果过 `is_valid_media_url`。
2. `_is_candidate_image_url`：非法 URL（无 scheme、占位符、根相对）返回 `False`，不再进下载队列、不再记 `invalid_url` 失败；本地化前缀（`images/`、`/media/`、`news/`）与 `data:`、`mailto:` 拒绝行为不变。
3. 既有 pending 的 `image_download` 任务若 URL 非法：`update_images` 认领到期任务时直接 `mark_failure_completed`（我的建议），不再无限退避重试。
4. 测试更新：`tests/test_image_update.py:352-366`（`test_update_images_invalid_placeholder_url_records_failure`，占位符记失败）改为断言**不下载、不记失败**；`:369-387`（`test_update_images_due_task_invalid_url_marks_retried_with_error`，到期非法任务标 retried）改为断言 `completed`。

### 5.6 覆盖评估：`parser-audit` CLI + fixture（我的建议）

**`cli/parser_audit.py`**（Typer 命令 `parser-audit`，只读，风格同 `fetch-stats`）：

- 输入 `--days N`（clamp 到 `failure_retention_days`）；
- 按 source 输出：parser 类名（专用 / 默认 `HtmlParser`，经 registry 公开查询）、文章数、均长/中位长度、`too_short`/`no_image`/空图片引用/模板噪音计数（复用 `quality.assess_parse_quality(markdown, media_mode="stored_content")` 的 flags，对存量 content 只读计算，数据经 `PostgreSQL.list_articles_for_audit(days)`）、`parse_empty`/`parse_low_quality` 的 unresolved/completed；
- **口径（我的建议，builder check 修正）**：
  - "活跃" = config 中 enabled 且窗口内 `news_articles` 有 ≥1 行；
  - 空正文行（content 为空/NULL，`parse_empty`/`parse_low_quality` 失败时持久化的元数据行）**不计入**长度/flags 指标，单独输出 `empty_content` 计数列；
  - "有 parser 无 fixture"用 source_id → fixture 测试的**显式映射表**判定（命名不一致无法自动推导，如 `36kr-news`→`test_kr36`；`csrc-news` 目前无 fixture 测试，属 §5.6 补齐清单，映射表在 `cli/parser_audit.py` 内维护）。

**fixture 补齐**（worker 抓取各源近期一条真实文章 HTML 存 `tests/parser_sites/fixtures/`，断言 title、关键正文片段、图片保留）：

- 默认链路：`jiemian-finance`、`yicai-news`、`people`（正常页）、`chinacdc` 或 `nea`；
- 专用 parser 缺测试：`csrc`、`gelonghui`、`huanqiu`、`ifanr`；
- 抓取失败/WAF 不可达的源：允许退化为最小合成 fixture（同 `test_thepaper.py` 的 JSON fixture 风格），但 **jiemian 必须用真实页面**（Done means 点名），且退化情况在 PR 报告中如实列出（我的建议）。

### 5.7 受影响测试面

- 新增：`tests/test_parser_media.py`（懒加载/占位 src/video/iframe/fallback 保媒体/净化/幂等）、`tests/test_parser_quality.py`（三类硬失败 + 负例——"<100 字含'（来源：新华社）'短讯不硬失败"与 wallstreetcn 51 字图表短评 + `media_mode="stored_content"` 本地化路径判定）、`tests/test_parser_audit.py`（聚合纯函数，含空正文行排除与 fixture 映射表口径）；
- 更新：`tests/test_parser_fallback.py`（保图断言 + `(markdown, meta)` 返回形态 + fallback 产出走统一评估/净化/内容门 + "回流结果带 quality、不夹带整页杂图"断言）、`tests/test_image_update.py`（§5.5 两处语义反转）、`tests/test_crawler_escalation.py`（`parse_low_quality` 升级/不学 host/失败记录；**既有二元组断言 `:155` 附近改为三元组 `(result, error_kind, error)`**）、`tests/test_crawler_content_pipeline.py`（三个调用点消费返回 error_kind——`parse_low_quality` 在主批次/`enrich_content`/`fetch` 路径各自断言 `failed_tasks` 记的是 `parse_low_quality` 而非 `parse_empty`，且首次 context 带 `quality_flags`；FakeParser 无 `quality` 键不触发硬失败、短 markdown `**md**` 仅 `too_short` 诊断，现有用例应全绿）；
- 既有图稿回归（item 66 的 cls 短图稿用例）必须保持通过。

## 6. 技术上下文（衔接点）

- `news/parser/parser.py:54-111`（parse 流水线）、`:144-158`（`_resolve_lazy_images`）、`:162-175`（`_markdown_has_content`）、`:204-226`（readability 文本判定）、`:270-306`（`_fallback`）；
- `news/parser/registry.py:47-89`（三级路由，不变）；
- `news/crawler.py:369-382`（`_parse_with_quality` / `_should_escalate`）、`:762-821`（主批次 continuation，锁序不变）、`:850-884`（失败记录）、`:1280-1295`（`_extract_image_urls`）、`:1378-1388`（`_is_candidate_image_url`）、`:1482-1740`（`update_images`）；
- `storage/postgres.py:69`（`rewrite_article_image_content`，不改）、`mark_failure_retried`/`mark_failure_completed` 复用；
- `cli/fetch_stats.py`（`parser-audit` 的样式参照）、`cli/__init__.py`（命令注册）；
- crawl4ai browser lane（`news/downloader.py:420-490`）不动。

## 7. 边界与错误处理

- **停止语义**：质量门是纯函数，不新增等待点；`parse_low_quality` 升级复用 item 75 五步协议（cond 内状态、锁外 submit、finally pending−1），`_stopping`/cancel 检查点不变。
- **browser 仍低质量**：记 `failed_tasks(error_kind="parse_low_quality", error="Low quality content (flags: ...)", context.quality_flags=[...])` 并持久化元数据空正文行；重试批次走同一结算契约（`mark_failure_retried` 只合并 error/error_kind，flags 随 error 字符串保留，不改 storage 签名）。
- **图片管线**：非法 URL 剔除后 `scanned/downloaded/failed` 计数下降属预期；`apply_image_updates` 回写逻辑不变。
- **存量数据**：不批量清洗旧 `![]()` 正文；旧非法 `image_download` pending 按 §5.5.3 标 completed；旧 `content_fetch` pending 由既有退避自愈（不手工删行，沿用 item 75/78 原则）。
- **RSS inline**：`rss.py:532` 绕过 registry 的旁路保持不变，`parser-audit` 不统计该路径。

## 8. 风险与遗留

1. **启发式硬判的误杀风险**：`template_noise` / `footer_only_noise` 词表与阈值基于近 3–7 天样本；实施后先观察 `parser-audit` 与 `fetch-stats` 一周，误杀明显再调参（实施时定：词表与 60% 比例可调常量）。
2. **懒加载修复挪到 `parse()` 汇合点后**：所有 parser 输出统一经过该步，影响面从"逐站点核对"收敛为"全量 fixture 回归 + 幂等性确认"；站点内已有的重复处理无害（实施时定：幂等用例断言重复调用不改变输出）。
3. **readability 丢媒体的改道**：仅在"原 content_html 有合法媒体 + 结果无媒体 + 可见文本 <100"触发，长文不受影响；改道后可能带整页噪音，由质量门兜底。
4. **视频语义是新约定**：`[视频](url)` 链接在 Web/通知端只是普通链接，无内嵌播放器；后续若要播放器体验需另立项。
5. **people `leaders/liuyan` 噪音页**：本轮由 `template_noise` 硬判 + `parser-audit` 标出，不写专用 parser；持续高频出现再单独立项。
6. **实施时定**：boilerplate 词表具体词条、`is_valid_media_url` 的具体实现位置（parser.py 内或 `news/parser/media.py` 新文件）、fixture 抓取的具体样本 URL。

## 9. 验收（部署后人工核验）

- `python -m cli parser-audit --days 3` 输出各源指标，huxiu footer-only 类文章落 `parse_low_quality` 而非干净正文入库；
- 抓取 yicai/jiemian/people 各一篇含图文章，正文保留合法图片、无 `![]()`；
- `fetch-stats --days 1` 中 `image_download` 不再新增 `invalid_url`；
- item 66 的 445471/431456 图稿语义不回归（正文含图入库）。
