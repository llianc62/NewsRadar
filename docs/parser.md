# Parser — HTML 内容提取

将各新闻源的 HTML 页面转为统一的 Markdown + 元数据结构。

## 架构

```
news/parser/
├── __init__.py          # 导出 registry 单例
├── parser.py            # HtmlParser 基类
├── quality.py           # 质量评估纯函数（assess_parse_quality / is_valid_media_url 等）
├── registry.py          # Registry — source_id/hostname 路由
└── sites/               # 站点特定解析器
    ├── __init__.py      # 注册所有站点解析器
    ├── wallstreetcn.py  # 华尔街见闻（~261 行）
    ├── thepaper.py      # 澎湃新闻（~257 行）
    ├── zaobao.py        # 早报（~192 行）
    ├── cls.py           # 财联社（~206 行）
    ├── ithome.py        # IT之家（~118 行）
    ├── cankaoxiaoxi.py  # 参考消息（~88 行）
    ├── ifeng.py         # 凤凰网
    ├── fastbull.py      # Fastbull（~32 行）
    ├── sspai.py         # 少数派（~9 行）
    └── juejin.py        # 掘金（~9 行）
```

## 提取流水线

`HtmlParser.parse(html, url)` 按以下顺序执行（顺序固定）：

```
_extract(html, url)                    # 1. 站点可覆写的自定义提取（SPA/JSON）
    ↓ 空片段返回 None
_preprocess(content_html, url)         # 2. 站点可覆写的 DOM 清理
_resolve_lazy_images(content_html)     # 3. 汇合点统一懒加载修复（幂等）
metadata = _extract_metadata(...)      # 4. trafilatura 元数据（仅标量非空覆盖；tags 键存在即覆盖）
_readability_extract(content_html)     # 5. readability-lxml
    ├─ 成功 → markdownify(_normalize_media_tags(readable_html))
    │         · 媒体保留改道：片段含合法媒体、产出合法媒体 == 0 且可见文本 <100 → 改走 content_html 直转
    └─ 失败 → markdownify(_normalize_media_tags(content_html))
              · 内容门不通过 → _fallback(content_html) 产出回流（媒体保留）
_format_markdown(markdown)
assess_parse_quality(markdown)         # 6. 质量评估（净化前！）
_sanitize_markdown_media(markdown)     # 7. 输出净化（非法图片引用剔除，跳过 code fence）
内容门 / _build_result(quality=...)    # 8. hard_fail 优先返回；内容门不认 [视频](url) 时由合法媒体救援
```

`_build_result()` 生成统一 dict：
```python
{"markdown": str, "title": str, "author": str,
 "published_at": str, "summary": str, "category": str, "tags": list[str],
 "quality": {"hard_fail": bool, "kind": "parse_low_quality" | "", "flags": list[str]}}
```

### 媒体规范化与输出净化

- 懒加载：`_resolve_lazy_images` 支持 `data-src`/`data-original`/`data-srcset`/`data-lazy-src`/`data-url`，无 `src` 或 `src` 为 `data:` 占位时插入 `src`；幂等。
- `<video src poster>` → `<a href="src">视频</a><br><img src="poster">`；`<video><source src>` → `<a href="src">视频</a>`；白名单 iframe（纯 host `v.qq.com`/`youku.com`/`bilibili.com`/`ixigua.com`/`youtube.com`，youtube 需 `/embed` 路径）→ `<a href="src">视频</a>`，其余 iframe 整体移除；不下载视频文件。
- `_sanitize_markdown_media`：fenced code block 内原样保留；非法目标（空、`data:`、占位符、根相对）的 markdown 图片与 HTML `<img>` 剔除，alt 非空保留为纯文本；合法目标仅 `http(s)://`、`//`。
- 质量门（`quality.py`）：`is_valid_media_url` / `visible_text_len` / `count_valid_media` / `strip_fenced_blocks` / `fragment_has_valid_media` / `assess_parse_quality`。
- IfengParser：v.ifeng.com 视频页从 JSON-LD VideoObject 生成「标题 + [视频](contentUrl) + 缩略图」（keywords 作 tags）；含 `<article>` 的新版页面只取第一个 `<article>` 节点；无 `<article>` 回落整页。

### 质量门（保守版）

`assess_parse_quality(markdown, media_mode="parser_output")` 为纯函数，硬失败（`hard_fail=True`、`kind="parse_low_quality"`）仅三类：

1. `media_only_invalid` — 存在媒体引用但全部非法/为空，且可见文本 <30；
2. `template_noise` — 跳过 fence 后出现 ≥3 处 CSS 规则、或 `var _hmt`/`document.createElement` 等 JS 片段（裸 `<script>/<style>` 标签 ≥2 兜底），**不受无合法媒体约束**；
3. `footer_only_noise` — 可见文本 <100、无合法媒体，且 ≥60% 非空行命中 boilerplate（强词整行命中；弱词需同行 ≥2 个独立弱词且归约后剩余 <5 字符）。

诊断 flags（不硬失败）：`too_short`（可见文本 <50 且无媒体）、`no_image`、`suspect_noise`。`media_mode="stored_content"` 额外把已本地化路径（`news/YYYY-MM-DD/images/`、裸 `images/`、`/media/`）算合法媒体，仅供 `parser-audit` 扫存量正文。

## 两个扩展钩子

站点解析器继承 `HtmlParser`，只需覆写：

- **`_preprocess(html, url) → html`** — DOM 清理（删除广告 div、无关 script 等）
- **`_extract(html, url) → dict | None`** — 自定义提取（SPA 的 `__NEXT_DATA__`、JSON-LD 等）；返回 `None` 则走默认 readability 链

## Registry 路由

`registry.parse(source_id, html, url)` 三级路由：

1. **source_id 精确匹配** — `"thepaper"` → `ThepaperParser`
2. **URL hostname 域名匹配** — `wallstreetcn.com` → `WallstreetcnParser`（含父域名回退：`www.wallstreetcn.com` → `wallstreetcn.com`）
3. **默认兜底** — `HtmlParser` 基类实例

注册在 `sites/__init__.py` 中集中完成，模块导入时自动填充全局 `registry` 单例。

## readability 路径细节

`_readability_extract(content_html, url)`:
1. `readability-lxml` 提取正文 HTML（`Document.summary()`）
2. 若原片段含合法媒体而 readable markdown 合法媒体为 0 且可见文本 <100（纯图/视频主导页），改走 `content_html` 直转
3. `markdownify` 转 Markdown（ATX 标题，script/style 由 converter 整块丢弃），转换前先过 `_normalize_media_tags`
4. `trafilatura.extract_metadata()` 提取作者/日期/摘要/分类/tags（标量仅非空覆盖；`tags` 站点返回即覆盖）
5. `_beautify_markdown_formatting()` — 规范化 `**bold**` 标记 + 去除澎湃新闻 `- +1` 点赞噪音

## Fallback 路径

当 readability 失败且 node markdown 内容门不通过时：在预处理后的 `content_html` 片段上正则剥离 `<script>/<style>/<nav>/<header>/<footer>/<aside>` → `_normalize_media_tags` → `<a href>视频</a>` 转 `[视频](url)` → 所有带 `src` 的 `<img>` 转 `![alt](src)`（非法与否交净化）→ 块级标签断行、去标签、`html.unescape` → 返回 `(markdown, meta)`（meta 含 title/author/summary/published_at）。**不再按长度丢行、不再早返回**：产出回流 `parse()` 统一走格式化 → 质量评估 → 净化 → 内容门；无任何文本与媒体时返回 `("", meta)`。

## 添加新站点解析器

1. 创建 `news/parser/sites/<site>.py`，继承 `HtmlParser`
2. 覆写 `_extract()` 和/或 `_preprocess()`
3. 在 `news/parser/sites/__init__.py` 中注册：
   ```python
   registry.register("source_id", SiteParser(), domains=["example.com"])
   ```
4. 在 `tests/parser_sites/` 添加真实 HTML fixture 测试

## 关键文件

| 文件 | 用途 |
|------|------|
| `news/parser/parser.py` | HtmlParser 基类 — 完整提取流水线、媒体规范化与输出净化 |
| `news/parser/quality.py` | 质量评估纯函数（`assess_parse_quality` / 合法媒体判定 / boilerplate 行判据） |
| `news/parser/registry.py` | 三级路由 + 全局 registry 单例 + `describe()` 只读查询 |
| `news/parser/sites/__init__.py` | 所有站点解析器注册 |
| `tests/test_parser_*.py` | 解析器单元测试（媒体/质量/fallback/edge cases 等） |
| `tests/parser_sites/` | 站点解析器 fixture 测试（含 coverage fixtures） |
