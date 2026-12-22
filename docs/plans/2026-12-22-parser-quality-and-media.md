# 正文解析质量门、媒体正文与图片 URL 治理实施计划（item 74）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 落地 item 74 设计——保守质量门（`parse_low_quality` 分类）、纯图/纯视频页保媒体、脏图片 URL 输出净化与下载过滤、`parser-audit` 覆盖评估与 fixture 补齐。

**Architecture:** 质量评估是 `news/parser/quality.py` 纯函数，在 `HtmlParser.parse()` 净化前调用、结果挂 `quality` 键；`_fallback` 产出回流统一管线；crawler 用三元组契约消费分类并按 item 75 升级协议处理 `parse_low_quality`；图片管线复用同一 URL 白名单。

**Tech Stack:** Python >=3.12（pyproject 下限）、re、markdownify、readability-lxml、trafilatura、pytest、Typer、psycopg2。

**Spec:** `docs/specs/2026-12-22-parser-quality-and-media.md`（已过 CTO 评审与主人批准，2026-12-22）

## Global Constraints

- 保守质量门：短文本/无图只产生诊断 flags（`too_short`/`no_image`/`suspect_noise`），不拒收；硬失败仅 `media_only_invalid`/`template_noise`/`footer_only_noise` 三类。
- 新 `error_kind = "parse_low_quality"` 加入枚举，与 `parse_empty` 分开统计；`_should_escalate` 对 HTTP + `parse_low_quality` 升级一次 browser，不学 host。
- 懒加载修复在 `parse()` 汇合点统一调用 `_resolve_lazy_images`（扩展 `data-lazy-src`/`data-url`，幂等）；不改任何站点 `_preprocess`。
- 视频语义：`<video src+poster>` → `[视频](src)` + 独立 `![](poster)`；`<video><source>` → `[视频](source)`；`<iframe>` 仅白名单（纯 host `v.qq.com`/`youku.com`/`bilibili.com`/`ixigua.com`/`youtube.com`，youtube 另要求路径以 `/embed` 开头）转 `[视频](src)`，其余丢弃；不下载视频文件；质量门把"文本为 `视频` 且目标为合法媒体 URL"的链接都算媒体（直链视频文件计入，普通"视频"链接碰撞按误放不误杀接受）。
- 合法媒体 URL 仅 `http://`、`https://`、`//`；`media_mode="stored_content"` 额外接受 `news/YYYY-MM-DD/images/`、裸 `images/`、`/media/`（仅供 parser-audit）。
- fenced code block 内的图片引用不净化、不进图片管线。
- `_fallback` 媒体转换限定预处理后 `content_html` 片段；返回 `(markdown, meta)`，meta 标量非空并入；不再早返回，产出走统一 `_format_markdown → assess → 净化 → 内容门`。
- 元数据合并：仅标量字段（title/author/summary/published_at/category）非空覆盖；tags 站点返回即覆盖（含空列表），仅 `extracted_meta` 不含 `tags` 键时保留 trafilatura tags。
- crawler 判定顺序固定：先 `(result.get("quality") or {}).get("hard_fail")` → `parse_low_quality`，再 `result is None / 空 markdown` → `parse_empty`；缺 `quality` 键按通过。返回契约三元组 `(result, error_kind, error)`。
- `parse_low_quality` 的 error 格式固定：`Low quality content (flags: <flag1, flag2>)`；`_record_content_fetch_failure` 加可选 `quality_flags` 参数，仅首次记录进 context；重试路径不改 `mark_failure_retried` 签名。
- 图片管线：非法 URL 不下载、不记 `invalid_url` 失败；既有 pending 非法任务认领时直接 `mark_failure_completed`。
- 阈值/词表全部常量化：`MEDIA_ONLY_INVALID_TEXT=30`、`FOOTER_ONLY_TEXT=100`、`FOOTER_LINE_RATIO=0.6`、`TOO_SHORT_TEXT=50`、`TEMPLATE_CSS_MIN=3`、`TEMPLATE_JS_SNIPPETS`、强弱词表两档；弱词同行 ≥2 独立信号才判 boilerplate 行。
- 不新增依赖、不新建统计表、不批量清洗存量 DB 正文、不改 RSS inline 旁路、不动 crawl4ai browser lane。
- 提交纪律：**禁止 `git add -A` / `git add .`**（主 checkout 的 `config/config.yaml` 本地 `batch_distill.enabled` 改动不得入库）；只 add 本任务点名的文件。
- 不自行合并/推送远端；worker 开 PR 等主人批准。
- 测试命令 `uv run pytest -q ...`；需要 PG/docker 的 integration 按现状 deselected 并如实报告。

## Review Focus

1. "<100 字短讯末尾带（来源：新华社）"不得触发 `footer_only_noise`（弱词单信号、整行归约后剩正文）→ Task 1 `test_short_news_with_source_tail_passes`。
2. juejin 文章 fenced code 内的 `<img src="...">`/`{{...}}` 原样保留，且不被图片管线当真实图片 → Task 2 `test_sanitize_keeps_fenced_code` + Task 6 `test_extract_image_urls_skips_fenced_code`。
3. 测试替身 FakeParser 无 `quality` 键时 crawler 按通过，现有 `test_crawler_content_pipeline.py` 用例全绿 → Task 5 步骤 6。
4. huxiu 65 字 footer-only 硬失败；wallstreetcn 51 字普通短评通过；people 含合法站标图的模板噪音仍硬失败 → Task 1 三个用例。
5. item 66 纯图稿回归：cls 短图稿（无文字、一张合法图）解析通过且不判低质量 → Task 4 步骤 6 跑 `tests/parser_sites/test_cls.py` 保持全绿。

---

### Task 0: 文档入库

**Files:**
- Create: `docs/specs/2026-12-22-parser-quality-and-media.md`（从主 checkout 复制）
- Create: `docs/plans/2026-12-22-parser-quality-and-media.md`（本文件）

- [ ] **Step 1: 复制 spec 与 plan 进当前 worktree 并提交**

```bash
[ -f docs/specs/2026-12-22-parser-quality-and-media.md ] || cp /Users/llianc62/ws/NewsRadar/docs/specs/2026-12-22-parser-quality-and-media.md docs/specs/
[ -f docs/plans/2026-12-22-parser-quality-and-media.md ] || cp /Users/llianc62/ws/NewsRadar/docs/plans/2026-12-22-parser-quality-and-media.md docs/plans/
git add docs/specs/2026-12-22-parser-quality-and-media.md docs/plans/2026-12-22-parser-quality-and-media.md
git commit -m "docs: add item 74 parser quality and media spec/plan"
```

### Task 1: `news/parser/quality.py` 质量评估纯函数

**Files:**
- Create: `news/parser/quality.py`
- Create: `tests/test_parser_quality.py`

**Interfaces:**
- Consumes: 无（首个实现任务）。
- Produces:
  - `is_valid_media_url(url: str, media_mode: str = "parser_output") -> bool`
  - `VIDEO_EMBED_HOSTS: frozenset[str]`（**存纯 host**：`v.qq.com`、`youku.com`、`bilibili.com`、`ixigua.com`、`youtube.com`；youtube 额外要求路径以 `/embed` 开头才当嵌入视频——host+路径合判，`urlparse().hostname` 永远匹配不到"youtube.com/embed"这种写法）
  - `visible_text_len(markdown: str) -> int`（剥 markdown 标记/图片/链接/围栏/空白后的可见字符数）
  - `strip_fenced_blocks(markdown: str) -> str`（整段移除 ``` 围栏内容）
  - `count_valid_media(markdown: str, media_mode: str = "parser_output") -> int`（markdown 层合法媒体计数：合法图片 + 视频链接；供 Task 4 改道判断/内容门救援复用，不得各写一套正则）
  - `fragment_has_valid_media(html: str) -> bool`（HTML 片段层：合法 `<img src>`、`<video src>`/`<source src>`、白名单 iframe src 任一即 True；供 Task 4 `_fragment_has_valid_media` 委托）
  - `assess_parse_quality(markdown: str, media_mode: str = "parser_output") -> Dict[str, Any]`，返回 `{"hard_fail": bool, "kind": "parse_low_quality" | "", "flags": List[str]}`
  - 常量：`STRONG_BOILERPLATE_WORDS`（免责声明、版权所有、未经允许、不得转载、展开更多——字面子串匹配；外加一个模式项 `不代表.*立场`——regex 匹配，命中"不代表虎嗅立场/不代表本平台立场"等任意站点名，**不得往词表里加站点名**）、`WEAK_BOILERPLATE_WORDS`（来源：、扫码、客服、关注我们、点击关注、责任编辑——字面子串）、`MEDIA_ONLY_INVALID_TEXT=30`、`FOOTER_ONLY_TEXT=100`、`FOOTER_LINE_RATIO=0.6`、`TOO_SHORT_TEXT=50`、`TEMPLATE_CSS_MIN=3`、`TEMPLATE_BARE_TAG_MIN=2`

- [ ] **Step 1: 写失败测试**

`tests/test_parser_quality.py` 覆盖（全部用具体字符串断言）：

```python
def test_valid_media_url_modes():
    assert is_valid_media_url("https://x/a.jpg") and is_valid_media_url("http://x/a.jpg") and is_valid_media_url("//x/a.jpg")
    for u in ("", "data:image/gif;base64,R0=", "article.coverUrl", "/img/logo.png", "img/a.jpg"):
        assert not is_valid_media_url(u)
    for u in ("news/2026-12-22/images/a.jpg", "images/a.jpg", "/media/news/a.jpg"):
        assert not is_valid_media_url(u)          # parser_output 模式
        assert is_valid_media_url(u, media_mode="stored_content")

def test_video_link_counts_as_valid_media():
    # 直链视频文件算合法媒体：纯 <video src> 页（无文字无图）不因可见文字少而失败
    md = "[视频](https://cdn.x/v.mp4)"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is False and "media_only_invalid" not in q["flags"]
    assert count_valid_media(md) == 1

def test_video_link_collision_accepted():
    # 正文普通 <a>视频</a> 也被 markdownify 转成 [视频](url)——按"误放不误杀"的保守方向接受碰撞
    assert count_valid_media("[视频](https://www.youtube.com/watch?v=x)") == 1

def test_media_only_invalid_hard_fail():
    md = "![]()\n\n![](data:image/gif;base64,R0=)"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is True and q["kind"] == "parse_low_quality"
    assert "media_only_invalid" in q["flags"]

def test_empty_page_without_media_is_not_low_quality():
    q = assess_parse_quality("   ")
    assert q["hard_fail"] is False        # 无媒体引用，上游走 parse_empty

def test_template_noise_with_valid_image_hard_fail():
    md = "![](https://www.people.com.cn/img/logo.png)\n\n" + "a{color:red;}\nb{margin:0;}\nc{padding:1px;}\n" + "正文" * 30
    q = assess_parse_quality(md)
    assert q["hard_fail"] is True and "template_noise" in q["flags"]   # 不受"无合法媒体"约束

def test_template_noise_ignores_fenced_code():
    md = "```\na{color:red;}\nb{margin:0;}\nc{padding:1px;}\n```\n\n" + "正文" * 40
    assert assess_parse_quality(md)["hard_fail"] is False

def test_footer_only_huxiu_style_hard_fail():
    # 对齐真实观测的单行 footer-only 变体（huxiu 落库正文，65 字、唯一非空行命中强词"不代表…立场"）
    md = "本内容由作者授权发布，观点仅代表作者本人，不代表虎嗅立场。  如对本稿件有异议或投诉，请联系 tougao@huxiu.com。"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is True and "footer_only_noise" in q["flags"]   # 1/1 行命中 ≥ 0.6

def test_short_news_with_source_tail_passes():
    md = "新华社北京12月22日电 我国快递年业务量首次突破2000亿件，中西部寄递网络持续增强。（来源：新华社）"
    assert assess_parse_quality(md)["hard_fail"] is False   # 弱词单信号不命中

def test_wallstreetcn_chart_blurb_passes():
    # 51 字真实图表短评：不断言 too_short（51 ≥ TOO_SHORT_TEXT=50，边界贴阈值不断言），只断不硬失败
    md = "不断有人说大模型已经进入平台期、没什么进步空间了。可每次话音刚落，新模型又冒出来，把这些判断挨个打脸…"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is False

def test_too_short_flag_under_threshold():
    # 明显 <50 的短文才断言 too_short 诊断位
    md = "正文内容不足五十字的短句，仅作诊断标记验证。"
    q = assess_parse_quality(md)
    assert q["hard_fail"] is False and "too_short" in q["flags"]

def test_no_image_diagnostic_only():
    q = assess_parse_quality("正文" * 60)
    assert q["hard_fail"] is False and "no_image" in q["flags"]

def test_stored_content_localized_image_counts_valid():
    md = "说明文字。\n\n![](news/2026-12-22/images/a.jpg)"
    q = assess_parse_quality(md, media_mode="stored_content")
    assert q["hard_fail"] is False and "media_only_invalid" not in q["flags"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_parser_quality.py`
Expected: FAIL（`ModuleNotFoundError: news.parser.quality`）

- [ ] **Step 3: 实现 `news/parser/quality.py`**

实现要点（签名见 Interfaces，算法由测试钉死）：

- `visible_text_len`：先 `strip_fenced_blocks`，再移除 markdown 图片 `![...](...)`、HTML `<img...>`、链接 `[text](url)` 保留 text、行首 `#`/`>`/列表标记、`**`/`_`/反引号，折叠空白后计数。
- 媒体引用统计：markdown 图片目标 + HTML `<img src>`（跳过 fence）；`[视频](url)` 当链接文本精确为 `视频` 且目标过 `is_valid_media_url` 即算合法媒体（直链视频文件也计入——`VIDEO_EMBED_HOSTS` 只约束 parser 侧 iframe 转换，不约束质量门计数；正文普通"视频"链接的碰撞按误放不误杀接受）。
- `template_noise`：对 `strip_fenced_blocks` 后的文本判 CSS 规则行（`re.search(r'\{[^{}]*:[^;{}]*;')`）计数 ≥ `TEMPLATE_CSS_MIN`，或命中 JS 片段表（`var _hmt`、`document.createElement`）；裸 `<script>`/`<style>` 标签 ≥ `TEMPLATE_BARE_TAG_MIN` 仅兜底子句。
- `footer_only_noise` 行判定两档分明：**强词命中即整行命中（不做残余检查**——单行 huxiu 用例剥掉强词后仍剩约 40 字，若做残余检查就到不了 hard_fail；强词中"不代表…立场"按 `不代表.*立场` regex 模式命中，其余按字面子串）；**弱词行才做归约**——剥掉弱词片段后剩余可见字符 < 5 且同行 ≥2 个独立弱词才判命中；命中行占比 ≥ `FOOTER_LINE_RATIO` 且 `visible_text_len < FOOTER_ONLY_TEXT` 且无合法媒体。
- `media_only_invalid`：存在媒体引用、`valid == 0`、`visible_text_len < MEDIA_ONLY_INVALID_TEXT`。
- 诊断 flags：`too_short`（`visible_text_len < TOO_SHORT_TEXT` 且无合法媒体）、`no_image`（无图片引用）、`suspect_noise`（命中 boilerplate 但不满足硬判）。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest -q tests/test_parser_quality.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add news/parser/quality.py tests/test_parser_quality.py
git commit -m "feat(parser): add parse quality assessment pure function (item 74)"
```

### Task 2: 媒体标签规范化与输出净化（HtmlParser 助手）

**Files:**
- Modify: `news/parser/parser.py:144-158`（`_resolve_lazy_images` 扩展）
- Modify: `news/parser/parser.py`（新增 `_normalize_media_tags`、`_sanitize_markdown_media` 静态方法）
- Create: `tests/test_parser_media.py`

**Interfaces:**
- Consumes: `news.parser.quality.is_valid_media_url`、`VIDEO_EMBED_HOSTS`（Task 1）。
- Produces:
  - `HtmlParser._resolve_lazy_images(html: str) -> str`（签名不变；新增 `data-lazy-src`/`data-url` 属性替换；幂等——重复调用输出不变）
  - `HtmlParser._normalize_media_tags(html: str) -> str`（静态）：`<video src=... poster=...>` → `<a href="src">视频</a><br><img src="poster">`（`<br>` 保证 markdownify 后 `[视频](src)` 与 `![](poster)` 各占一行）；`<video><source src=...>` → `<a href="src">视频</a>`；白名单 `<iframe src=...>` → `<a href="src">视频</a>`；非白名单 iframe 标签整体移除
  - `HtmlParser._sanitize_markdown_media(markdown: str) -> str`（静态）：跳过 fence；非法目标 markdown 图片剔除（alt 非空保留为纯文本）；非法 `<img src>` 剔除（保留 alt）

- [ ] **Step 1: 写失败测试**

`tests/test_parser_media.py`：

```python
def test_resolve_lazy_images_extended_attrs_and_idempotent():
    h = '<img data-src="https://x/a.jpg"><img data-lazy-src="https://x/b.jpg"><img data-url="https://x/c.jpg">'
    once = HtmlParser._resolve_lazy_images(h)
    assert 'src="https://x/a.jpg"' in once and 'src="https://x/b.jpg"' in once and 'src="https://x/c.jpg"' in once
    assert HtmlParser._resolve_lazy_images(once) == once

def test_resolve_lazy_images_replaces_data_placeholder():
    h = '<img src="data:image/gif;base64,R0=" data-src="https://x/real.jpg">'
    assert 'src="https://x/real.jpg"' in HtmlParser._resolve_lazy_images(h)

def test_normalize_media_tags_video_and_iframe():
    out = HtmlParser._normalize_media_tags('<video src="https://x/v.mp4" poster="https://x/p.jpg"></video>')
    assert '<a href="https://x/v.mp4">视频</a><br><img src="https://x/p.jpg">' in out   # <br> 保证 markdownify 后两行
    out = HtmlParser._normalize_media_tags('<video controls><source src="https://x/v2.mp4" type="video/mp4"></video>')
    assert '<a href="https://x/v2.mp4">视频</a>' in out
    out = HtmlParser._normalize_media_tags('<iframe src="https://v.qq.com/iframe/player.html?vid=x"></iframe>')
    assert '<a href="https://v.qq.com/iframe/player.html?vid=x">视频</a>' in out
    out = HtmlParser._normalize_media_tags('<iframe src="https://www.youtube.com/embed/abc"></iframe>')
    assert '<a href="https://www.youtube.com/embed/abc">视频</a>' in out   # youtube 按 host+/embed 路径合判
    out = HtmlParser._normalize_media_tags('<iframe src="https://www.youtube.com/watch?v=x"></iframe>')
    assert "youtube.com" not in out                                        # 非 /embed 路径不转换
    out = HtmlParser._normalize_media_tags('<iframe src="https://ads.example.com/frame"></iframe>')
    assert "iframe" not in out and "ads.example.com" not in out

def test_sanitize_removes_invalid_media_keeps_alt():
    out = HtmlParser._sanitize_markdown_media("前文\n\n![封面](article.coverUrl)\n\n![]()\n\n<img src=\"/img/logo.png\" alt=\"站标\">\n\n后文")
    assert "article.coverUrl" not in out and "![]()" not in out and "/img/logo.png" not in out
    assert "封面" in out and "站标" in out and "前文" in out and "后文" in out

def test_sanitize_keeps_valid_and_fenced_code():
    md = "![](https://x/a.jpg)\n\n```html\n<img src=\"article.coverUrl\">\n![x](sku.cover)\n```\n\n![](//x/b.jpg)"
    out = HtmlParser._sanitize_markdown_media(md)
    assert "https://x/a.jpg" in out and "//x/b.jpg" in out
    assert '<img src="article.coverUrl">' in out and "sku.cover" in out   # fence 内原样保留
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_parser_media.py`
Expected: FAIL（`_normalize_media_tags`/`_sanitize_markdown_media` 不存在；扩展属性用例红）

- [ ] **Step 3: 实现三个助手**

- `_resolve_lazy_images`：在现有 `("data-src", "data-original", "data-srcset")` 基础上加 `"data-lazy-src"`、`"data-url"`。**两处现状修正**：① 现有替换串带字面反斜杠（`rf'<img\1 src=\"\2\"\3'` 会输出 `src=\"...\"`），改为 `rf'<img\1 src="\2"\3'`；② 现有两条正则都要求 `<img>` 已有 `src`，无 `src`/空 `src`/`data:` 占位的懒加载图原样漏过——新增第三条正则：`<img` 开标签**无 src 或 src 为空/`data:` 占位**且带 data-* 属性时，插入 `src="<data-值>"`。幂等按"第二次调用输出与第一次逐字节相同"断言（新 src 已存在后第三条正则不再触发）。
- `_normalize_media_tags`：用正则逐形态替换（见 Interfaces）；iframe 判定 `urlparse(src).hostname` 对 `VIDEO_EMBED_HOSTS`（纯 host）做精确或 `.`+host 后缀匹配，`youtube.com` 额外要求 `urlparse(src).path` 以 `/embed` 开头。
- `_sanitize_markdown_media`：按行扫描维护 fence 开关；fence 内行原样输出；fence 外用两条正则替换 markdown 图片与 HTML `<img>`，目标过 `is_valid_media_url`，非法时保留 alt 文本、剔除引用/标签。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest -q tests/test_parser_media.py tests/test_parser_quality.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add news/parser/parser.py tests/test_parser_media.py
git commit -m "feat(parser): normalize media tags and sanitize invalid media refs (item 74)"
```

### Task 3: `_fallback` 保媒体重写

**Files:**
- Modify: `news/parser/parser.py:270-306`（`_fallback`）
- Modify: `news/parser/parser.py:94-95`（`parse()` 的 fallback 调用点——本任务做**最小接线**保持系统绿灯，完整流水线重排在 Task 4）
- Modify: `tests/test_parser_fallback.py`

**Interfaces:**
- Consumes: Task 2 的 `_normalize_media_tags`、`_sanitize_markdown_media`（本任务只改 `_fallback` 自身，parse 接线在 Task 4）。
- Produces: `HtmlParser._fallback(self, html_text: str, url: str = "") -> Tuple[str, Dict[str, Any]]`，返回 `(markdown, meta)`；meta 含 `title/author/summary/published_at`（可为空串）；输入是**预处理后的 content_html 片段**；不再返回 `None`，也不按长度丢行——片段剥完无任何文本与媒体时才返回 `("", meta)`，短文本原样返回交上游内容门判。

- [ ] **Step 1: 更新既有测试并新增保媒体断言**

`tests/test_parser_fallback.py`：既有用例的 `parser._fallback(html, url)` 断言改为解包 `(markdown, meta)`；**段落过滤语义改为"不按长度丢行"**——`test_filters_short_paragraphs` 改名 `test_fallback_keeps_short_paragraphs` 并断言短段保留（残余噪音由质量门兜底），`test_returns_none_for_short_content` 改为断言返回短文本、空与否则交回上游内容门：

```python
def test_fallback_preserves_valid_image():
    fragment = "<p>" + "图注说明。" + "</p><p><img src=\"https://x/a.jpg\" alt=\"长图\"></p>"
    markdown, meta = HtmlParser()._fallback(fragment, "https://e/a")
    assert "![长图](https://x/a.jpg)" in markdown and "图注说明" in markdown   # alt 保留在转换结果里

def test_fallback_fragment_media_only_not_lost():
    markdown, meta = HtmlParser()._fallback('<p><img src="https://x/a.jpg"></p>', "https://e/a")
    assert "![](https://x/a.jpg)" in markdown

def test_fallback_keeps_invalid_img_for_quality_gate():
    # 所有带 src 属性的 <img>（含空/占位/data:）都转 ![alt](src)，非法与否交评估后的 sanitize 剔
    markdown, meta = HtmlParser()._fallback('<p><img src="" alt="x"><img src="article.coverUrl"></p>', "https://e/a")
    assert "![x]()" in markdown and "![](article.coverUrl)" in markdown

def test_fallback_keeps_video_link():
    fragment = '<p><video src="https://x/v.mp4"></video></p>'
    markdown, meta = HtmlParser()._fallback(fragment, "https://e/a")
    assert "[视频](https://x/v.mp4)" in markdown

def test_fallback_keeps_short_paragraphs():
    body = "<p>短。</p>\n<p>也很短。</p>\n<p>" + "长段落内容。" * 20 + "</p>"
    markdown, meta = HtmlParser()._fallback(body, "https://e/a")
    assert "长段落内容" in markdown and "短。" in markdown and "也很短。" in markdown and "\n" in markdown

def test_fallback_short_content_returns_short_text():
    markdown, meta = HtmlParser()._fallback("<p>短。</p>", "https://e/a")
    assert markdown.strip() == "短。"   # fallback 不按长度丢弃；是否可用由上游内容门判

def test_fallback_truly_empty_fragment_returns_empty():
    markdown, meta = HtmlParser()._fallback("<p></p>", "https://e/a")
    assert markdown == ""            # 无任何文本/媒体时返回空串，由上游判 parse_empty
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_parser_fallback.py`
Expected: FAIL（返回值不是二元组、图片被剥掉、短段被过滤）

- [ ] **Step 3: 重写 `_fallback` 并最小接线 `parse():94-95`**

`_fallback` 本体：

- 剥 `script/style/nav/header/footer/aside`（保留现有正则）；
- 片段先过 `_normalize_media_tags`（video/source/白名单 iframe → `<a href>视频</a>` 形态）；
- **所有带 `src` 属性的 `<img>`（含空/占位/`data:`）转 `![alt](src)`**——非法与否不在 fallback 判，交评估后的 `_sanitize_markdown_media` 剔（保证 `media_only_invalid` 在评估时可见"曾有媒体引用"）；
- `<a href="...">视频</a>` 在剥标签前转 `[视频](url)`（否则剥标签后退化成纯文本"视频"，链接丢失）；
- **移除死代码段落过滤**：按块级标签断行/保留 `\n`、`_html.unescape`、行内空白折叠，不按长度丢弃任何行（图注、短句、纯媒体行都必须保留）；
- meta 提取沿用现有 `_extract_title_from_html`/`_extract_meta`；
- 返回 `(markdown, meta)`，片段剥完无任何文本与媒体时返回 `("", meta)`，**不返回 None、不早返回**。

`parse():94-95` 最小接线（本任务只求系统绿灯，完整重排在 Task 4）：把 `return self._fallback(html, url)` 改为

```python
fb_md, _ = self._fallback(content_html, url)
markdown = fb_md
```

（后续沿用既有内容门/格式化/标题兜底/`_build_result`，fallback 输入同步从原始 `html` 换成预处理后 `content_html` 片段。）

- [ ] **Step 4: 跑本任务测试 + parser 站点回归确认通过**

Run: `uv run pytest -q tests/test_parser_fallback.py tests/parser_sites`
Expected: PASS（含 `test_cankaoxiaoxi.py` 的 fallback-None 断言——空片段经内容门仍返回 None）

- [ ] **Step 5: Commit**

```bash
git add news/parser/parser.py tests/test_parser_fallback.py
git commit -m "feat(parser): fallback preserves media, returns (markdown, meta), minimal parse wiring (item 74)"
```

### Task 4: `parse()` 流水线接线 + `quality` 字段 + 元数据合并

**Files:**
- Modify: `news/parser/parser.py:54-111`（`parse`）、`:464-486`（`_build_result`）
- Modify: `tests/parser_sites/test_framework.py`、`tests/test_parser_edge_cases.py`
- Modify: `tests/test_parser_media.py`（追加端到端用例）
- Test（不改，仅回归）: `tests/parser_sites/test_cls.py`

**Interfaces:**
- Consumes: Task 1 `assess_parse_quality`；Task 2 三个助手；Task 3 `_fallback -> (markdown, meta)`。
- Produces:
  - `HtmlParser.parse(html, url) -> Optional[Dict]`：结果 dict 新增 `"quality": {"hard_fail": bool, "kind": str, "flags": List[str]}`
  - `HtmlParser._build_result(markdown, title, author, published_at, summary, category, tags, quality=None) -> Dict`（quality 为 None 时填 `{"hard_fail": False, "kind": "", "flags": []}`）
  - `HtmlParser._merge_metadata(metadata: Dict, extracted_meta: Dict) -> Dict`（静态）：标量键 `title/author/summary/published_at/category` 仅非空覆盖；`tags` 键存在即覆盖（含空列表）
  - `HtmlParser._fragment_has_valid_media(html: str) -> bool`（静态）：直接委托 `quality.fragment_has_valid_media(html)`（Task 1 产出，HTML 片段层判定），parser 内不自写正则

- [ ] **Step 1: 写失败测试（端到端 parse 行为）**

追加到 `tests/test_parser_media.py`：

```python
def test_parse_returns_quality_key_and_hard_fail_footer_only():
    # 与 Task 1 同源：真实观测的单行 65 字 footer-only（唯一非空行命中"不代表.*立场"）
    md_line = "本内容由作者授权发布，观点仅代表作者本人，不代表虎嗅立场。  如对本稿件有异议或投诉，请联系 tougao@huxiu.com。"
    html = "<html><head><title>t</title></head><body><article><p>" + md_line + "</p></article></body></html>"
    result = HtmlParser().parse(html, "https://www.huxiu.com/article/1.html")
    assert result is not None
    assert result["quality"]["hard_fail"] is True
    assert "footer_only_noise" in result["quality"]["flags"]

def test_parse_media_only_invalid_returns_result_not_none():
    html = "<html><body><article><img src=\"\" alt=\"\"></article></body></html>"
    result = HtmlParser().parse(html, "https://e/a")
    assert result is not None and result["quality"]["hard_fail"] is True
    assert "media_only_invalid" in result["quality"]["flags"]
    assert result["markdown"] == ""            # 净化后残余为空也返回，由 crawler 分类

def test_parse_pure_image_page_passes():
    html = "<html><head><title>一图读懂</title></head><body><article><img src=\"https://x/a.jpg\"></article></body></html>"
    result = HtmlParser().parse(html, "https://e/a")
    assert result is not None and "![](https://x/a.jpg)" in result["markdown"]
    assert result["quality"]["hard_fail"] is False

def test_parse_lazy_image_now_extracted():
    html = "<html><body><article><img data-src=\"https://x/real.jpg\"></article></body></html>"
    result = HtmlParser().parse(html, "https://e/a")
    assert result is not None and "https://x/real.jpg" in result["markdown"]

def test_parse_readability_dropped_media_reroutes_to_fragment(monkeypatch):
    # 强制改道：monkeypatch readability 返回无媒体纯文本；站点 _extract 只给 article 片段（不含 nav）
    nav = "<nav>" + "导航栏目链接 " * 30 + "</nav>"
    html = f"<html><head><title>t</title></head><body>{nav}<article><p>说明文字</p><img src=\"https://x/a.jpg\"></article></body></html>"

    class P(HtmlParser):
        def _extract(self, html, url):
            import re
            m = re.search(r"<article>.*?</article>", html, re.DOTALL)
            return (m.group(0), {}) if m else (html, {})

    p = P()
    monkeypatch.setattr(p, "_readability_extract", lambda h, u: "<p>说明文字</p>")
    result = p.parse(html, "https://e/a")
    assert "![](https://x/a.jpg)" in result["markdown"]      # 改道回片段保图
    assert "导航栏目链接" not in result["markdown"]            # 片段本就不含 nav

def test_parse_pure_video_page_passes():
    html = "<html><head><title>视频新闻</title></head><body><article><video src=\"https://cdn.x/v.mp4\"></video></article></body></html>"
    result = HtmlParser().parse(html, "https://e/a")
    assert result is not None
    assert "[视频](https://cdn.x/v.mp4)" in result["markdown"]
    assert result["quality"]["hard_fail"] is False            # 纯视频页不因文字少而失败

def test_parse_metadata_scalar_no_empty_override_and_tags_override_kept():
    class P(HtmlParser):
        def _extract(self, html, url):
            return html, {"author": "", "tags": []}
    # trafilatura 2.0.0 会把不含空格的 author（如"张三"）过滤为 None——fixture 用带空格的英文名
    html = "<html><head><meta name=\"author\" content=\"John Doe\"></head><body><p>" + "正文内容。" * 20 + "</p></body></html>"
    result = P().parse(html, "https://e/a")
    assert result["author"] == "John Doe" and result["tags"] == []
```

同步更新 `tests/parser_sites/test_framework.py::test_build_result`：断言结果含 `quality` 键且默认 `hard_fail=False`。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_parser_media.py tests/parser_sites/test_framework.py`
Expected: FAIL（无 quality 键、懒加载图丢、hard_fail 未返回）

- [ ] **Step 3: 重接 `parse()`（顺序固定）**

```
content_html, extracted_meta = _extract(html, url)          # 空片段仍早退 None
content_html = _preprocess(content_html, url)
content_html = self._resolve_lazy_images(content_html)      # 汇合点统一懒加载（幂等）
metadata = self._extract_metadata(html, url)
metadata = self._merge_metadata(metadata, extracted_meta)
readable_html = self._readability_extract(content_html, url)
fragment_had_media = self._fragment_has_valid_media(content_html)   # 委托 quality.fragment_has_valid_media
if readable_html:
    markdown = self._to_markdown(self._normalize_media_tags(readable_html))
    if fragment_had_media and count_valid_media(markdown) == 0 and visible_text_len(markdown) < 100:
        markdown = self._to_markdown(self._normalize_media_tags(content_html))
else:
    markdown = self._to_markdown(self._normalize_media_tags(content_html))
    if not self._markdown_has_content(markdown):
        fb_md, fb_meta = self._fallback(content_html, url)
        metadata = self._merge_metadata(metadata, fb_meta)
        markdown = fb_md
markdown = self._format_markdown(markdown)
quality = assess_parse_quality(markdown)                    # 净化前评估
markdown = self._sanitize_markdown_media(markdown)
if quality["hard_fail"]:
    return self._build_result(markdown=markdown, quality=quality, **metadata)
if not self._markdown_has_content(markdown):
    if count_valid_media(markdown) >= 1:                     # 纯视频/媒体页救援：内容门不认 [视频](url)，但质量门认
        return self._build_result(markdown=markdown, quality=quality, **metadata)
    return None
return self._build_result(markdown=markdown, quality=quality, **metadata)
```

标题兜底（元数据 title 空 → markdown H1 → 原始 HTML）保持在 hard_fail/通过两条返回前共用。`_markdown_has_content` 保持现有实现不改——内容门在净化之后执行，markdown 只含合法媒体，等效"媒体感知"；不得改其正则。

- [ ] **Step 4: 跑本任务测试确认通过**

Run: `uv run pytest -q tests/test_parser_media.py tests/test_parser_fallback.py tests/parser_sites/test_framework.py tests/test_parser_edge_cases.py`
Expected: PASS

- [ ] **Step 5: 跑 item 66 图稿回归**

Run: `uv run pytest -q tests/parser_sites/test_cls.py`
Expected: PASS（不改该文件；纯图稿语义不得回退）

- [ ] **Step 6: 跑 parser 全家回归**

Run: `uv run pytest -q tests/parser_sites tests/test_parser_fallback.py tests/test_parser_edge_cases.py tests/test_parser_media.py tests/test_parser_quality.py`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add news/parser/parser.py tests/test_parser_media.py tests/parser_sites/test_framework.py tests/test_parser_edge_cases.py
git commit -m "feat(parser): quality-aware pipeline with media retention and sanitize (item 74)"
```

### Task 5: crawler 三元组契约、三调用点消费与 `parse_low_quality` 升级

**Files:**
- Modify: `news/crawler.py:369-382`（`_parse_with_quality`/`_should_escalate`）、`:392-431`（`_fetch_parse_item`）、`:762-821`（`_on_main_download_done`）、`:1000-1075`（`enrich_content` 闭包）、`:850-884`（`_handle_main_failure`）、`:1298-1323`（`_record_content_fetch_failure`）
- Modify: `tests/test_crawler_escalation.py`（`:149-162` 二元组断言改三元组等，全部新增/改写用例都在本文件）
- 回归（不改文件）: `tests/test_crawler_content_pipeline.py`（FakeParser 无 `quality` 键必须全绿，Step 5 跑）

**Interfaces:**
- Consumes: parser 结果 `result["quality"]`（Task 4）。
- Produces:
  - `Crawler._parse_with_quality(self, source_id: str, html: str, url: str) -> Tuple[Optional[dict], str, str]`：成功 `(result, "", "")`；hard_fail `(None, "parse_low_quality", "Low quality content (flags: <逗号空格连接>)")`；空 `(None, "parse_empty", "No content extracted")`；判定顺序先 hard_fail（`(result.get("quality") or {}).get("hard_fail")`）再空串
  - `Crawler._record_content_fetch_failure(self, item, error, error_kind="unknown", quality_flags=None) -> None`（context 仅 `quality_flags` 非 None 时写入）
  - 模块级 `_quality_flags_from_error(error: str) -> List[str]`（从 "Low quality content (flags: a, b)" 提取，其余返回 []）
  - `Crawler._handle_main_failure(self, batch, art, error, error_kind, is_retry, quality_flags=None)`
  - `_should_escalate`：`current_type=="http" and error_kind in ("waf_challenge", "parse_empty", "parse_low_quality")`

- [ ] **Step 1: 写失败测试**

`tests/test_crawler_escalation.py`：

```python
def test_parse_with_quality_low_quality_returns_triple(monkeypatch):
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}})
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>bad</html>": {"markdown": "x",
                             "quality": {"hard_fail": True, "kind": "parse_low_quality",
                                         "flags": ["template_noise", "footer_only_noise"]}},
    }))
    result, kind, error = c._parse_with_quality("s", "<html>bad</html>", "u")
    assert result is None and kind == "parse_low_quality"
    assert error == "Low quality content (flags: template_noise, footer_only_noise)"
    c.stop()
```

并把 `test_parse_with_quality_empty_markdown_and_image_only`（:149-162）改为三元组断言：empty 页 `(None, "parse_empty", "No content extracted")`；图片页 `(result, "", "")`。**`parse_low_quality` 不加进 `test_should_escalate_negative_kinds` 的参数化列表**（该用例对每个 kind 断言 http False）——另写独立断言：`assert c._should_escalate("http", "parse_low_quality") is True`、`assert c._should_escalate("browser", "parse_low_quality") is False`。

新增主批次与 enrich 用例（沿用该文件 `_pg`/`_SyncDL`/`_SeqDL`/`_HtmlParser` helper，`_HtmlParser` 返回 dict 直接带 `quality` 键即可，无需改 fake）：

```python
_LOWQ = {"markdown": "x", "title": "T", "author": "", "published_at": "",
         "summary": "", "category": "", "tags": [],
         "quality": {"hard_fail": True, "kind": "parse_low_quality",
                     "flags": ["template_noise"]}}

def test_main_batch_low_quality_escalates_then_records_with_flags(monkeypatch):
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {"max_workers": 2}, "storage": {}},
                pg_db=pg, host_policy=policy)
    dl = _SyncDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise1</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise2</html>"),
    })

    class SR:
        def fetch_all(self):
            return [NewsItem(title="A", source_id="s", source_type="rss", url="https://e.com/a")]

    monkeypatch.setattr(c, "_get_source_runner", lambda: SR())
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>noise1</html>": _LOWQ, "<html>noise2</html>": _LOWQ}))
    monkeypatch.setattr(c, "_get_analyzer", lambda: None)
    res = c.fetch_all(OutputStyle.POSTGRESQL, with_content=True)
    assert res["persisted"] == 0 and res["failed"] == 1
    assert [r.type for r in dl.requests] == ["http", "browser"]
    pg.record_failure.assert_called_once()
    ctx = pg.record_failure.call_args[0][1]
    assert ctx["error_kind"] == "parse_low_quality"
    assert ctx["error"] == "Low quality content (flags: template_noise)"
    assert ctx["quality_flags"] == ["template_noise"]
    assert policy.is_browser_first("https://e.com/a") is False   # 不学 host
    c.stop()

def test_enrich_low_quality_records_failure_with_flags(monkeypatch):
    import threading
    policy = HostChannelPolicy(seed_domains=set())
    pg = _pg()
    c = Crawler({"app": {"timezone": "Asia/Shanghai"}, "crawler": {}, "storage": {}}, pg_db=pg, host_policy=policy)
    dl = _SeqDL({
        ("https://e.com/a", "http"): DownloadResponse(ok=True, html="<html>noise</html>"),
        ("https://e.com/a", "browser"): DownloadResponse(ok=True, html="<html>noise2</html>"),
    })
    monkeypatch.setattr(c, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(c, "parser", _HtmlParser({
        "<html>noise</html>": _LOWQ, "<html>noise2</html>": _LOWQ}))
    raw = {"url": "https://e.com/a", "source_id": "s", "title": "t"}
    t = threading.Thread(target=lambda: c.enrich_content(raw), daemon=True)
    t.start(); t.join(2)
    assert not t.is_alive(), "enrich 同步回调升级死锁"
    assert "content" not in raw or raw.get("content") == ""
    assert [r.type for r in dl.requests] == ["http", "browser"]
    assert policy.is_browser_first("https://e.com/a") is False
    pg.record_failure.assert_called_once()
    ctx = pg.record_failure.call_args[0][1]
    assert ctx["error_kind"] == "parse_low_quality"
    assert ctx["error"] == "Low quality content (flags: template_noise)"
    assert ctx["quality_flags"] == ["template_noise"]
    c.stop()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_crawler_escalation.py`
Expected: FAIL（`_parse_with_quality` 返回二元组、无 low quality 分支）

- [ ] **Step 3: 实现 crawler 改动**

- `_parse_with_quality` 按 Interfaces 三分支重写。
- `_fetch_parse_item`（:422/:425 附近）：`result, kind, error = ...`；kind 非空时走既有升级/抛错路径，抛错消息**保留既有前缀**：`raise Exception(f"无法提取页面正文内容: {error}")`（`test_fetch_parse_item_parse_empty_does_not_learn_and_raises_after_browser:79` 用 `match="无法提取页面正文内容"`，保前缀即不破）。
- `_on_main_download_done`（:796-806 附近）：解析后 `result, kind, error`；kind 可升级则 `_resubmit_main_browser(batch, art, is_retry, kind)`；不可升级则 `_note_type_failure`（parse_low_quality 无动作）+ `_handle_main_failure(batch, art, error, kind, is_retry, quality_flags=_quality_flags_from_error(error))`。
- `_handle_main_failure` 透传 `quality_flags` 到首次 `_record_content_fetch_failure`（retry 路径 `mark_failure_retried` 不带 flags）。
- `enrich_content` 的 `on_done`/`_deliver_failure`：同样消费三元组，`_deliver_failure(item, raw, error, kind, current_type, quality_flags=None)`，record 时传 flags。
- `_record_content_fetch_failure` 加 `quality_flags=None` 参数，`context["quality_flags"] = quality_flags` 仅非 None 时写。
- `_should_escalate` 增加 `"parse_low_quality"`。
- `_print_failure_kinds` 无需改动（读 `art.error_kind`）。

- [ ] **Step 4: 跑 escalation 测试确认通过**

Run: `uv run pytest -q tests/test_crawler_escalation.py`
Expected: PASS

- [ ] **Step 5: 跑 content pipeline 回归（FakeParser 无 quality 键必须全绿）**

Run: `uv run pytest -q tests/test_crawler_content_pipeline.py tests/test_crawler_crawl4ai.py`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add news/crawler.py tests/test_crawler_escalation.py tests/test_crawler_content_pipeline.py
git commit -m "feat(crawler): parse_low_quality classification, triple contract, escalation (item 74)"
```

### Task 6: 图片管线过滤非法 URL

**Files:**
- Modify: `news/crawler.py:1280-1295`（`_extract_image_urls`）、`:1378-1388`（`_is_candidate_image_url`）、`update_images` 到期任务认领循环（约 `:1520-1545`）
- Modify: `tests/test_image_update.py:352-366`、`:369-387`

**Interfaces:**
- Consumes: `news.parser.quality.is_valid_media_url`、`strip_fenced_blocks`（Task 1）。
- Produces:
  - `_extract_image_urls(markdown: str) -> List[str]`：**加 `@staticmethod`**（现状是实例方法，测试用 `Crawler._extract_image_urls(md)` 类调用）；先 `strip_fenced_blocks` 再跑既有两条正则；HTML `<img src>` 捕获结果逐条过 `is_valid_media_url`
  - `_is_candidate_image_url(url: str) -> bool`（静态）：本地前缀（`images/`、`/media/`、`news/`、`data:`、`mailto:`）仍 False；其余非 `is_valid_media_url` 的返回 **False**（占位符/根相对不再入队）
  - `update_images`：认领到期 `image_download` 任务时 `if not self._is_candidate_image_url(url): pg.mark_failure_completed(task_id); continue`

- [ ] **Step 1: 重写两处测试语义并新增抽取用例**

```python
def test_update_images_invalid_placeholder_url_skipped(monkeypatch):
    pg = FakePg(scan_rows=[(1, "https://e/a", '<img src="article.coverUrl">', None)])
    c = _crawler(pg); fake = FakeImageDownloader({})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=FakeStorage())
    assert res == {"scanned": 0, "downloaded": 0, "failed": 0, "applied": 0}
    assert pg.recorded == [] and fake.requests == []
    c.stop()

def test_update_images_due_task_invalid_url_marks_completed(monkeypatch):
    pg = FakePg(scan_rows=[], due=[{"id": 50, "context": {
        "url": "article.coverUrl", "target_dir": "news/2026-12-12/images",
        "article_url": "https://e/a"}}])
    c = _crawler(pg); fake = FakeImageDownloader({})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=FakeStorage())
    assert res["failed"] == 0 and fake.requests == []
    assert pg.completed == [50] and pg.retried == []
    c.stop()

def test_extract_image_urls_skips_fenced_code_and_invalid():
    md = "![](https://x/b.jpg)\n\n```html\n<img src=\"https://x/a.jpg\">\n```\n\n<img src=\"article.coverUrl\">"
    assert Crawler._extract_image_urls(md) == ["https://x/b.jpg"]
```

（沿用现有 `FakePg.completed` 属性——`tests/test_image_update.py:73-87` 已有，不要重复改 fake。）

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_image_update.py`
Expected: FAIL（占位符仍入队/记失败）

- [ ] **Step 3: 实现三处改动**

按 Interfaces 实现；`strip_fenced_blocks` 从 `news.parser.quality` import（crawler 已 import parser 模块，无循环依赖）。

- [ ] **Step 4: 跑图片与升级回归**

Run: `uv run pytest -q tests/test_image_update.py tests/test_crawler_images.py tests/test_storage_image_updates.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py tests/test_image_update.py
git commit -m "feat(crawler): image pipeline rejects invalid urls and skips fenced code (item 74)"
```

### Task 7: `parser-audit` CLI + registry/storage 只读支撑

**Files:**
- Modify: `news/parser/registry.py`（新增 `describe`）
- Modify: `storage/postgres.py`（新增 `list_articles_for_audit`）
- Create: `cli/parser_audit.py`
- Modify: `cli/__init__.py`（注册命令）
- Create: `tests/test_parser_audit.py`

**Interfaces:**
- Consumes: Task 1 `assess_parse_quality(media_mode="stored_content")`；`PostgreSQL.list_failure_records(days, task_types=("content_fetch",))`。
- Produces:
  - `Registry.describe(source_id: str, url: str = "") -> Dict[str, Any]`：`{"parser": <类名>, "is_default": bool}`；`is_default = type(parser) is HtmlParser`（**不能用 `parser is self._default`**——`yicai-news` 注册的是独立 `HtmlParser()` 实例，身份判断会漏）
  - `PostgreSQL.list_articles_for_audit(self, days: int) -> List[Dict[str, Any]]`：`SELECT source_id, content, created_at FROM news_articles WHERE created_at >= NOW() - make_interval(days => %s) AND COALESCE(url,'') <> ''`（排除 url 为空的 RSS inline 旁路文章，spec §7 明确 audit 不统计该路径；注释写明排除依据），行 dict 三键
  - `cli/parser_audit.py::_enabled_source_ids(config: Dict) -> Set[str]`（纯函数）：newsnow sources 全部 + rss sources 中 `enabled is not False`（rss 有 `enabled=False` 显式关、缺省视为开；newsnow 无 enabled 字段、列入即启用）
  - `cli/parser_audit.py::audit_articles(rows, describe, enabled_ids) -> List[Dict]`（纯函数）：每源聚合 `articles`（content 非空行）、`empty_content`（空/None 行）、`avg_len`、`median_len`、flags 计数（`too_short/no_image/media_only_invalid/template_noise/footer_only_noise`）、`parser`、`is_default`、`active`（enabled_ids 且 articles+empty_content ≥1）
  - `FIXTURE_TEST_MAP: Dict[str, str]`（source_id → 测试模块名，如 `"36kr-news": "test_kr36"`；无映射即缺 fixture）
  - Typer 命令 `parser-audit --days N`：clamp `[1, failure_retention_days]`，读 config/PG，打印各源行 + 末尾两个清单（活跃默认链路源、有 parser 无 fixture 源），失败行按 `list_failure_records` 过滤 `parse_empty`/`parse_low_quality` 计 unresolved/completed

- [ ] **Step 1: 写失败测试**

`tests/test_parser_audit.py`（纯函数 + registry，不连 PG）：

```python
def test_audit_articles_excludes_empty_and_counts_flags():
    rows = [
        {"source_id": "a", "content": "正文" * 100, "created_at": None},
        {"source_id": "a", "content": "", "created_at": None},
        {"source_id": "a", "content": None, "created_at": None},
        {"source_id": "b", "content": "本内容未经允许不得转载。授权事宜请联系 hezuo@huxiu.com。", "created_at": None},
    ]
    out = audit_articles(rows, lambda sid, url="": {"parser": "HtmlParser", "is_default": True}, {"a", "b"})
    a = next(r for r in out if r["source_id"] == "a")
    assert a["articles"] == 1 and a["empty_content"] == 2 and a["active"] is True and a["is_default"] is True
    b = next(r for r in out if r["source_id"] == "b")
    assert b["empty_content"] == 0 and b["footer_only_noise"] == 1

def test_registry_describe_default_and_dedicated():
    d = registry.describe("nonexistent-source", "")
    assert d == {"parser": "HtmlParser", "is_default": True}
    d = registry.describe("thepaper", "")
    assert d["parser"] == "ThepaperParser" and d["is_default"] is False
    assert registry.describe("yicai-news", "")["is_default"] is True   # 独立 HtmlParser 实例也按类型判默认

def test_enabled_source_ids_rule():
    config = {"crawler": {
        "newsnow": {"sources": [{"id": "nw-a"}, {"id": "nw-b"}]},
        "rss": {"sources": [{"id": "r-on"}, {"id": "r-off", "enabled": False},
                             {"id": "r-default"}]},
    }}
    assert _enabled_source_ids(config) == {"nw-a", "nw-b", "r-on", "r-default"}

def test_days_clamped_to_retention():
    assert _clamp_days(999, 7) == 7 and _clamp_days(0, 7) == 1
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_parser_audit.py`
Expected: FAIL（模块/方法不存在）

- [ ] **Step 3: 实现三处**

- `Registry.describe`：复用 `_resolve`，`is_default = type(parser) is HtmlParser`。
- `list_articles_for_audit`：单条 SQL（含 `AND COALESCE(url,'') <> ''`），返回 dict 列表（对齐 `list_failure_records` 风格）。
- `cli/parser_audit.py`：聚合纯函数 + typer 命令（输出格式对齐 `fetch-stats` 的表格式打印；`_clamp_days(days, retention)`）。
- `cli/__init__.py` 注册 `parser_audit`。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest -q tests/test_parser_audit.py tests/test_fetch_stats.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add news/parser/registry.py storage/postgres.py cli/parser_audit.py cli/__init__.py tests/test_parser_audit.py
git commit -m "feat(cli): read-only parser-audit command with registry/storage support (item 74)"
```

### Task 8: fixture 补齐、文档同步与全量回归

**Files:**
- Create: `tests/parser_sites/fixtures/jiemian.html`、`yicai.html`、`people.html`、`chinacdc.html`（或 `nea.html`）、`csrc.html`、`gelonghui.html`、`huanqiu.html`、`ifanr.html`
- Create: `tests/parser_sites/test_coverage_fixtures.py`
- Modify: `docs/parser.md`、`docs/crawler.md`、`docs/storage.md`、`CLAUDE.md`

**Interfaces:**
- Consumes: Task 4 的 parse 行为；spec §5.6 的 fixture 清单与退化规则。
- Produces: 8 个 fixture + 参数化测试；文档四处同步。

- [ ] **Step 1: 抓取样本页面存 fixture**

样本 URL（起版，任一不可达/WAF 时按 spec 退化规则换源内近期 URL 或最小合成 fixture，**jiemian 必须真实**，退化情况记入 PR 报告）：

```
jiemian-finance: https://www.jiemian.com/article/15472460.html
yicai-news:      https://www.yicai.com/news/103501148.html
people:          http://society.people.com.cn/n1/2026/1222/c1008-40855767.html
chinacdc:        https://www.chinacdc.cn/zxyw/202612/t20261221_1843733.html
csrc:            近期 csrc-news 文章 URL（从 RSS feed 或 PG 取一条）
gelonghui:       https://www.gelonghui.com/p/7798927
huanqiu:         https://china.huanqiu.com/article/4UWwbeZvnW
ifanr:           https://www.ifanr.com/1702764
```

用只读方式取原始 HTML（`requests` 直连或项目 Downloader，不得写 DB/存储），超长 fixture 可截断保留正文节点；每文件 <500KB。

- [ ] **Step 2: 写参数化 fixture 测试 + 更新 `FIXTURE_TEST_MAP`**

`tests/parser_sites/test_coverage_fixtures.py`：每源一个用例，**用真实 source_id 路由**（`jiemian-finance`、`yicai-news`、`people`、`chinacdc`、`csrc-news`、`gelonghui-hot`、`huanqiu`、`ifanr`——别用 `csrc`/`gelonghui` 简称，走错 id 会落到默认 parser、专用 parser 覆盖落空），按 `registry.parse(source_id, html, url)` 断言：`result is not None`、`quality["hard_fail"] is False`、正文含该文关键片段（fixture 内摘一句写入断言）、含图页面图片保留（`![](http` 或 `![](//`）。people 用正常页 fixture（噪音页行为已由 Task 1/4 单测覆盖）。

同步更新 `cli/parser_audit.py::FIXTURE_TEST_MAP`：把这 8 个 source_id 映射到 `test_coverage_fixtures`（否则完成后 parser-audit 仍把它们报成"有 parser 无 fixture"）。

- [ ] **Step 3: 跑 fixture 测试 + audit 映射回归**

Run: `uv run pytest -q tests/parser_sites/test_coverage_fixtures.py tests/test_parser_audit.py`
Expected: PASS

- [ ] **Step 4: 文档同步**

- `docs/parser.md`：流水线图更新（汇合点懒加载、video/iframe 语义、fallback 回流、quality 字段、`quality.py` 模块）。
- `docs/crawler.md`：`parse_low_quality` 升级语义与三元组契约。
- `docs/storage.md`：`error_kind` 枚举加 `parse_low_quality`、context `quality_flags` 说明。
- `CLAUDE.md`：`error_kind` 取值列表同步（一处枚举行）。

- [ ] **Step 5: 全量回归**

Run: `uv run pytest -q`
Expected: PASS（integration 按现状 deselected 并在 PR 报告注明数量）

- [ ] **Step 6: Commit 并开 PR**

```bash
git add tests/parser_sites/fixtures tests/parser_sites/test_coverage_fixtures.py cli/parser_audit.py docs/parser.md docs/crawler.md docs/storage.md CLAUDE.md
git commit -m "test(parser): coverage fixtures, audit map and docs for item 74 quality gate"
```

在当前分支开 PR 到 master（不合并），PR 描述引用 item 74 与 spec/plan 路径，报告：commit SHA、PR URL、改动文件、测试命令与结果（含 deselected 数）、fixture 抓取情况（哪些真实/退化）、未验证项。
