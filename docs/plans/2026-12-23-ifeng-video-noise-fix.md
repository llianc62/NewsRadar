# 凤凰网视频页正文噪音修复 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修掉 markdownify `strip` 参数导致的 script/style 内容泄漏，给 `IfengParser` 加视频页 JSON-LD 与新版 `<article>` 提取；合并重启后重抓凤凰网 9 条存量噪音文章。

**Architecture:** 根因是 `HtmlParser._to_markdown`（`news/parser/parser.py:395-403`）调用 markdownify 时传了 `strip=["script", "style"]`，markdownify 1.2.2 下该参数绕过 `convert_script`/`convert_style`，把脚本文本当正文输出；去掉该参数即可让 markdownify 自带 converter 整块丢弃。`IfengParser._extract` 改为先用 lxml 解析：`v.ifeng.com` 页面优先从 JSON-LD `VideoObject` 生成「标题 + 视频链接 + 缩略图」干净片段，其它含 `<article>` 的凤凰网新版页面只取第一个 `<article>` 节点，无 `<article>` 回落原整页。存量 9 条在合并上线后走现有 refetch 接口重抓，不新增代码。

**Tech Stack:** Python >=3.12、lxml、markdownify 1.2.2、trafilatura、pytest（`uv run pytest`）。

**Spec:** `docs/specs/2026-12-23-ifeng-video-noise-fix.md`

## Global Constraints

- 不改 `news/parser/quality.py`、`web/` 前端、数据库 schema、CLI 命令；不新增依赖。
- 不改 `IfengParser._preprocess` 现有噪声 xpath 与懒加载图逻辑。
- 旧版 `tests/parser_sites/fixtures/ifeng.html`（无 `<article>`）解析结果不得变化。
- 全部测试通过：`uv run pytest -q`（现有 1788 passed 基线不得减少或跳过）。
- 所有新逻辑用测试钉死；测试断言写在下面的步骤代码块里，不得弱化。

## Review Focus

1. 正常文章正文里的 `<script>` 字面文本（如代码教程经 HTML 转义成 `&lt;script&gt;`）——必须以正文文本保留，不能被当 script 节点删掉。
2. `v.ifeng.com` 页面 JSON-LD 非法、缺 `VideoObject` 或缺 `contentUrl`——不抛异常，回落到 `<article>`/整页提取。
3. 非 `v.ifeng.com` 页面即使带 `VideoObject` JSON-LD——不走视频分支，不丢文章正文。
4. 页面无 `<article>` 或 `<article>` 去空白后为空——回落整页解析，旧版 fixture 行为不变。
5. `VideoObject` 的 `keywords` 缺失/非列表，或 `description` 与 `name` 相同——tags 退为空列表，不重复输出标题文本。

---

### Task 1: `_to_markdown` 去掉 `strip` 参数，停止泄漏 script/style 文本

**Files:**
- Modify: `news/parser/parser.py:395-403`
- Test: `tests/test_parser_edge_cases.py`（文件末尾追加新测试类）

**Interfaces:**
- Consumes: 无。
- Produces: `HtmlParser._to_markdown(html: str) -> str` 签名不变；行为改为 script/style 内容整块丢弃。

- [ ] **Step 1: 写失败测试**

在 `tests/test_parser_edge_cases.py` 末尾追加：

```python
class TestToMarkdownDropsScript:
    """markdownify must drop <script>/<style> content, not leak it as text."""

    def test_script_and_style_content_not_leaked(self):
        html = (
            '<div><script>var bj_config = {x: 1};</script>'
            '<style>.a{color:red;}</style>'
            '<p>正文内容</p></div>'
        )
        markdown = HtmlParser()._to_markdown(html)
        assert "正文内容" in markdown
        assert "bj_config" not in markdown
        assert "color:red" not in markdown

    def test_escaped_script_literal_stays_in_text(self):
        # HTML 转义的 <script> 是正文文本，不是 script 节点，必须保留
        html = "<p>示例：&lt;script&gt;alert(1)&lt;/script&gt; 是这样写的。</p>"
        markdown = HtmlParser()._to_markdown(html)
        assert "<script>alert(1)</script>" in markdown
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_parser_edge_cases.py::TestToMarkdownDropsScript -v`
Expected: `test_script_and_style_content_not_leaked` FAIL（`bj_config` 出现在 markdown 里）；`test_escaped_script_literal_stays_in_text` PASS。

- [ ] **Step 3: 修改 `_to_markdown`**

`news/parser/parser.py:397-403` 的 `markdownify(...)` 调用中删掉 `strip=["script", "style"],` 这一行，其余参数不变：

```python
    def _to_markdown(self, html: str) -> str:
        """HTML → Markdown 转换。"""
        return markdownify(
            html,
            heading_style="ATX",
            escape_asterisks=False,
            escape_underscores=False,
        )
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_parser_edge_cases.py::TestToMarkdownDropsScript tests/test_parser_edge_cases.py tests/test_parser_fallback.py tests/test_parser_media.py tests/test_parser_quality.py -q`
Expected: 全部 PASS。

- [ ] **Step 5: Commit**

```bash
git add news/parser/parser.py tests/test_parser_edge_cases.py
git commit -m "fix(parser): drop script/style content via markdownify converters instead of strip"
```

---

### Task 2: `IfengParser` 视频页从 JSON-LD `VideoObject` 生成干净正文

**Files:**
- Modify: `news/parser/sites/ifeng.py`（imports 1-10；`_extract` 37-41；追加两个 helper 方法）
- Test: `tests/parser_sites/test_ifeng.py`（文件末尾追加新测试类）

**Interfaces:**
- Consumes: `news.parser.parser.split_keyword_tags(tags: List[str]) -> List[str]`；`lxml.html`（`lxml_html` 已 import）。
- Produces:
  - `IfengParser._video_object(tree: lxml_html.HtmlElement) -> Optional[dict]`：返回第一个 `@type == "VideoObject"` 且 `contentUrl` 为非空 [http:// 或 https://] 字符串的 JSON-LD 节点，否则 `None`。
  - `IfengParser._video_fragment(video: dict) -> str`：返回干净 `<article>…</article>` HTML 片段。
  - `IfengParser._extract(html: str, url: str = "") -> tuple[str, dict]`：`v.ifeng.com` host 且 `_video_object` 命中时返回 `(_video_fragment(video), {"tags": ...})`。

- [ ] **Step 1: 写失败测试**

在 `tests/parser_sites/test_ifeng.py` 末尾追加（顶部已有 `from news.parser.sites.ifeng import IfengParser`）：

```python
VIDEO_PAGE_HTML = """<!doctype html><html><head>
<title>测试视频_凤凰网视频_凤凰网</title>
<meta name="description" content="测试视频">
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"VideoObject","name":"测试视频","description":"测试视频","contentUrl":"https://video19.ifeng.com/video09/2026/12/22/p1.mp4","thumbnailUrl":"https://x0.ifengimg.com/thumb.jpg","duration":"PT27S","keywords":["法军","视频测试"],"uploadDate":"2026-12-22T20:36:39+08:00"}]}</script>
<script>var bj_config = {x: 1};</script>
</head><body><nav><a href="//www.ifeng.com/">首页</a></nav>
<main><article><h1>测试视频</h1><img src="https://x0.ifengimg.com/thumb.jpg" alt="测试视频"><p>00:27</p></article></main>
<footer>凤凰新媒体介绍</footer></body></html>"""


class TestIfengParserVideoPage:
    """v.ifeng.com video pages extract JSON-LD VideoObject into clean markdown."""

    def test_video_page_builds_clean_markdown(self):
        result = IfengParser().parse(
            VIDEO_PAGE_HTML, url="https://v.ifeng.com/c/8z3eKbkyG6Q"
        )
        assert result is not None
        md = result["markdown"]
        assert "# 测试视频" in md
        assert "[视频](https://video19.ifeng.com/video09/2026/12/22/p1.mp4)" in md
        assert "![测试视频](https://x0.ifengimg.com/thumb.jpg)" in md
        assert "bj_config" not in md
        assert "@context" not in md
        assert "首页" not in md
        assert "凤凰新媒体介绍" not in md
        assert result["tags"] == ["法军", "视频测试"]
        assert result["quality"]["hard_fail"] is False

    def test_video_description_included_when_different_from_name(self):
        html = VIDEO_PAGE_HTML.replace(
            '"description":"测试视频"', '"description":"一段视频简介"'
        )
        result = IfengParser().parse(html, url="https://v.ifeng.com/c/8z3eKbkyG6Q")
        assert result is not None
        assert "一段视频简介" in result["markdown"]

    def test_video_without_content_url_falls_back(self):
        html = VIDEO_PAGE_HTML.replace(
            '"contentUrl":"https://video19.ifeng.com/video09/2026/12/22/p1.mp4",', ""
        )
        result = IfengParser().parse(html, url="https://v.ifeng.com/c/8z3eKbkyG6Q")
        assert result is not None
        assert "测试视频" in result["markdown"]
        assert "bj_config" not in result["markdown"]

    def test_video_keywords_missing_or_not_list_gives_empty_tags(self):
        html = VIDEO_PAGE_HTML.replace('"keywords":["法军","视频测试"],', "")
        result = IfengParser().parse(html, url="https://v.ifeng.com/c/8z3eKbkyG6Q")
        assert result is not None
        assert "[视频](https://video19.ifeng.com/video09/2026/12/22/p1.mp4)" in result["markdown"]
        assert result["tags"] == []

    def test_video_object_ignored_on_non_vifeng_host(self):
        result = IfengParser().parse(
            VIDEO_PAGE_HTML, url="https://news.ifeng.com/c/8yeurMwjtdd"
        )
        assert result is not None
        assert "# 测试视频" in result["markdown"]
        assert "video19.ifeng.com" not in result["markdown"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/parser_sites/test_ifeng.py::TestIfengParserVideoPage -v`
Expected: FAIL（`测试视频` 的 JSON-LD 文本/`bj_config` 泄漏或 `[视频](...)` 缺失，`tags` 为空）。

- [ ] **Step 3: 实现 helper 与 `_extract` 视频分支**

`news/parser/sites/ifeng.py` 顶部 import 改为包含：

```python
import html as html_lib
import json
from urllib.parse import urlparse

from lxml import html as lxml_html

from news.parser.parser import HtmlParser, split_keyword_tags
```

`_extract` 改为（Task 3 稍后在同一方法里加 article 分支，此处先完成视频分支与整页回落）：

```python
    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        try:
            tree = lxml_html.fromstring(html)
        except Exception:
            return html, {"tags": tags}

        host = (urlparse(url).hostname or "").lower()
        if host == "v.ifeng.com" or host.endswith(".v.ifeng.com"):
            video = self._video_object(tree)
            if video is not None:
                keywords = video.get("keywords")
                kw_tags = (
                    split_keyword_tags(keywords)
                    if isinstance(keywords, list)
                    else []
                )
                return self._video_fragment(video), {"tags": kw_tags}

        return html, {"tags": tags}
```

在 `_extract` 之后追加两个 helper（照实现即可，规则如下）：

- `_video_object(cls, tree)`：遍历 `tree.xpath("//script")`，只处理 `(s.get("type") or "").lower()` 含 `"ld+json"` 的 `<script>`；`json.loads(s.text_content() or "")` 异常则跳过；顶层为 dict 时取 `data.get("@graph", [data])`，否则直接用（若结果仍是 dict 包成单元素列表）；遍历节点，第一个 dict 且 `n.get("@type") == "VideoObject"` 且 `contentUrl = n.get("contentUrl")` 是字符串且 `.strip()` 以 `http://` 或 `https://` 开头即返回该节点；找不到返回 `None`。
- `_video_fragment(video)`：
  - `name = (video.get("name") or "").strip()`；`desc = (video.get("description") or "").strip()`；`url = video["contentUrl"].strip()`；`thumb = video.get("thumbnailUrl") if isinstance(video.get("thumbnailUrl"), str) else ""`，再 `.strip()`。
  - `parts = [f"<h1>{html_lib.escape(name)}</h1>"]`；`desc` 非空且 `desc != name` 时追加 `<p>{escape(desc)}</p>`；追加 `<p><a href="{escape(url)}">视频</a></p>`；`thumb` 非空时追加 `<p><img src="{escape(thumb)}" alt="{escape(name)}"></p>`；返回 `"<article>" + "".join(parts) + "</article>"`。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/parser_sites/test_ifeng.py -q`
Expected: 全部 PASS（含原有 `TestIfengParserPreprocess`、`TestIfengParserFixtures`）。

- [ ] **Step 5: Commit**

```bash
git add news/parser/sites/ifeng.py tests/parser_sites/test_ifeng.py
git commit -m "feat(parser): extract ifeng video pages from JSON-LD VideoObject"
```

---

### Task 3: `IfengParser` 新版页面只提取 `<article>` 容器

**Files:**
- Modify: `news/parser/sites/ifeng.py`（`_extract` 返回值前）
- Test: `tests/parser_sites/test_ifeng.py`（文件末尾追加新测试类）

**Interfaces:**
- Consumes: Task 2 的 `IfengParser._extract(html: str, url: str = "") -> tuple[str, dict]`。
- Produces: 同一 `_extract` 签名；视频分支之后新增 `<article>` 分支。

- [ ] **Step 1: 写失败测试**

在 `tests/parser_sites/test_ifeng.py` 末尾追加：

```python
NEW_ARTICLE_HTML = """<html><head><title>新版文章_凤凰网</title>
<meta name="description" content="摘要"></head>
<body><nav><a href="//www.ifeng.com/">首页</a><a href="//news.ifeng.com/">资讯</a></nav>
<main><article><h1 class="index_topic_x">新版文章标题</h1>
<section><p>第一段正文，内容足够长，用于验证只提取 article 容器。</p>
<p>第二段正文，内容也足够长。</p></section></article></main>
<footer>凤凰新媒体介绍 版权所有</footer></body></html>"""


class TestIfengParserArticleContainer:
    """New-style ifeng pages extract only the <article> node."""

    def test_extracts_article_without_nav_or_footer(self):
        result = IfengParser().parse(
            NEW_ARTICLE_HTML, url="https://news.ifeng.com/c/8yeurMwjtdd"
        )
        assert result is not None
        md = result["markdown"]
        assert "新版文章标题" in md
        assert "第一段正文" in md
        assert "首页" not in md
        assert "凤凰新媒体介绍" not in md

    def test_empty_article_falls_back_to_full_page(self):
        html = (
            "<html><head><title>空容器</title></head><body>"
            "<nav>导航栏</nav><article>   </article>"
            "<div id='body'><p>" + "正文段落内容。" * 20 + "</p></div>"
            "</body></html>"
        )
        result = IfengParser().parse(html, url="https://news.ifeng.com/c/x")
        assert result is not None
        assert "正文段落内容" in result["markdown"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/parser_sites/test_ifeng.py::TestIfengParserArticleContainer -v`
Expected: `test_extracts_article_without_nav_or_footer` FAIL（`首页` 出现在 markdown）；`test_empty_article_falls_back_to_full_page` PASS。

- [ ] **Step 3: 在 `_extract` 中加入 `<article>` 分支**

把 `_extract` 末尾的 `return html, {"tags": tags}` 替换为：

```python
        articles = tree.xpath("//article")
        if articles and articles[0].text_content().strip():
            return (
                lxml_html.tostring(articles[0], encoding="unicode"),
                {"tags": tags},
            )
        return html, {"tags": tags}
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/parser_sites/test_ifeng.py -q`
Expected: 全部 PASS（含旧版 `ifeng.html` fixture 测试）。

- [ ] **Step 5: Commit**

```bash
git add news/parser/sites/ifeng.py tests/parser_sites/test_ifeng.py
git commit -m "feat(parser): scope new-style ifeng pages to the article element"
```

---

### Task 4: 同步文档并跑全量测试

**Files:**
- Modify: `docs/parser.md:21`（ifeng 行数注解按实际改为不带行数即可）、`docs/parser.md:94`（markdownify 说明）、`docs/parser.md` 媒体规范化小节（补 IfengParser 行为说明）

**Interfaces:**
- Consumes: Task 1-3 完成后的行为。
- Produces: 无代码接口变化。

- [ ] **Step 1: 更新 `docs/parser.md`**

- 第 94 行 `markdownify` 说明从 `markdownify 转 Markdown（ATX 标题，strip script/style），转换前先过 _normalize_media_tags` 改为 `markdownify 转 Markdown（ATX 标题，script/style 由 converter 整块丢弃），转换前先过 _normalize_media_tags`。
- 在该行所在小节末尾加一句：`IfengParser：v.ifeng.com 视频页从 JSON-LD VideoObject 生成「标题 + [视频](contentUrl) + 缩略图」（keywords 作 tags）；含 <article> 的新版页面只取第一个 <article> 节点；无 <article> 回落整页。`
- 第 21 行 `ifeng.py # 凤凰网（~79 行）` 改为 `ifeng.py # 凤凰网`。

- [ ] **Step 2: 全量测试**

Run: `uv run pytest -q`
Expected: 全绿（`passed` 数不少于 1788，`failed 0`，无新增 skip）。

- [ ] **Step 3: Commit**

```bash
git add docs/parser.md
git commit -m "docs: sync parser notes for script dropping and ifeng extraction"
```

---

### Task 5: 合并上线后清理 9 条存量（阿梁执行，worker 不做）

**Files:** 无代码改动。

**Interfaces:**
- Consumes: Task 1-3 合并到 master，服务已重启。
- Produces: 9 条 `news_articles` 行干净正文。

- [ ] **Step 1: 合并并重启服务**

```bash
launchctl kickstart -k gui/$(id -u)/com.newsradar.daemon
```

确认新 pid 与 `/news/523799` 返回 200。

- [ ] **Step 2: 逐条触发 refetch**

对 id 523799、523798、519232、495485、432643、431608、427134、423070、422859 依次执行：

```bash
curl -s -X POST http://127.0.0.1:8000/api/news/523799/refetch
```

确认每条返回 `{"ok":true,...}`，等待后台任务完成（`GET /api/notifications` 状态为 completed；失败的任务单独记录，不静默算完成）。

- [ ] **Step 3: 查库验收**

```sql
SELECT id, length(content), tags,
       content ~ '(bj_config|window\.onerror|@context|凤凰新媒体介绍|\* \[首页\])' AS noisy,
       content ~ '\[视频\]\(https://video' AS has_video
FROM news_articles WHERE id IN (523799,523798,519232,495485,432643,431608,427134,423070,422859);
```

Expected：9 行 `noisy = false`；8 条 `v.ifeng.com` 行 `has_video = true` 且 `length(content) < 1000`；423070 含 `新华社记者6日` 且不含 `首页` 导航。另在清理前记录这 9 条之外最新 `updated_at`，清理后确认其它文章未变。

- [ ] **Step 4: 页面验收**

`curl -s http://127.0.0.1:8000/news/523799` 正文区只含标题、视频链接、缩略图；`/news/423070` 只含文章正文。
