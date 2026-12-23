# Huxiu Video Page Noise Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 虎嗅视频页从干净片段生成正文（标题 + 视频/poster + `article__content` 正文），不再整页入库播放器 UI 与站点周边；合并重启后 refetch 存量 8 条。

**Architecture:** `HuxiuParser._extract` 用 lxml 解析页面，命中视频页判据（存在 `article__content` 节点且 `article__top-video` 内存在 `<video>`）时返回 `<article>` 包裹的干净片段；不命中或解析失败走原逻辑。基类 `HtmlParser` 不动，媒体兜底天然只作用于片段。

**Tech Stack:** Python 3.12、lxml、readability-lxml、markdownify、pytest（`uv run pytest`）。

**Spec:** `docs/specs/2026-12-23-huxiu-video-noise-fix.md`

## Global Constraints

- 只改 `news/parser/sites/huxiu.py` 与 `tests/parser_sites/test_huxiu.py`；不改 `news/parser/parser.py`、`quality.py`、前端、DB schema、CLI。
- 判据不看 `article-video-tag`（511276 没有它）。
- 视频页片段：`<article>` 内依次为可选 `<h1>`（来自 `//h1[contains(@class,'article__title')]`，空则第一个非空 `//h1`，仍空则省略）、`article__top-video` 内第一个 `<video>` 原样 HTML、`article__content` 内层内容（保留子元素原样；非空 text/tail 文本节点包成 `<p>`）。
- 不命中判据（无 `article__content`、或 `article__top-video` 缺 `/ 无 <video>`）或 lxml 解析失败：原样返回 `(html, {"tags": tags})`。
- 测试不能断言噪音串出现在最终 `markdown` 中：`PausePlay`、`% buffered`、`清晰度`、`Captions`、`Exit fullscreen`、`虎嗅热文`、`读过本文`、`ICP备`、`正在改变`、`data:image`。
- 存量清理 8 条：511276、511279、511309、515318、517275、545189、555960、45692；只动这 8 条。
- 全量测试：`uv run pytest -q` 全绿。

## Review Focus

1. `article__content` 只有裸文本节点（无 `<p>`、9/21 字短片正文）：片段必须把它包成 `<p>`，markdown 保留该句 — 由 Task 1 `test_short_body_video_page_keeps_sentence` 钉住。
2. `article__content` 内嵌 `data:image/png;base64,...`：最终 markdown 不得含 `data:image`（基类 `_sanitize_markdown_media` 第二道保险）— 由 Task 1 `test_full_video_page_extracts_clean_fragment` 钉住。
3. 普通虎嗅文章页（有 `article__content`、无 `article__top-video`，及有 `article__top-video` 但无 `<video>`）：不得进入视频分支，正文完整 — 由 Task 1 `test_normal_article_page_unchanged` 与 `test_plain_article_without_top_video_unchanged` 钉住。
4. 视频页缺 `article__title` / h1 为空：不抛异常，片段无 `<h1>`，仍输出视频 + 正文 — 由 Task 1 `test_video_page_without_title_still_extracts` 钉住。
5. 页面缺 `article__content`（但有 `article__top-video` 内 `<video>`）：不得进入视频分支，`_extract` 原样返回整页 — 由 Task 1 `test_missing_content_node_falls_back_to_full_html` 钉住。

---

### Task 1: HuxiuParser 视频页片段提取 + 回归测试

**Files:**
- Modify: `news/parser/sites/huxiu.py:3-27`
- Test: `tests/parser_sites/test_huxiu.py`（在末尾追加）

**Interfaces:**
- Consumes: `HtmlParser._extract_metadata(html, url) -> dict`（现有）、`HtmlParser._preprocess(html, url) -> str`（现有）、`HtmlParser.parse(html, url="") -> dict | None`（现有）。
- Produces: `HuxiuParser._video_fragment(self, tree) -> str | None`（`tree` 为 `lxml_html.HtmlElement`；命中视频页判据返回 `<article>...</article>` 片段字符串，否则返回 `None`）；`HuxiuParser._extract(self, html: str, url: str = "") -> tuple[str, dict]` 命中时返回 `(fragment, {"tags": tags})`。

- [ ] **Step 1: 写失败测试**

在文件末尾追加测试（不改 `tests/parser_sites/test_huxiu.py` 顶部现有 import）：

```python
VIDEO_PAGE_HTML = (
    '<html><head><title>绝味鸭脖</title></head><body>'
    '<h1 class="article__title">绝味鸭脖标题</h1>'
    '<div class="article-video-tag">视频</div>'
    '<div class="article__top-video">'
    '<video controls src="https://video.huxiu.com/test.mp4" poster="https://img.huxiu.com/poster.jpg"></video>'
    '<div class="plyr__controls"><button>PausePlay</button><span>% buffered</span>'
    '<span>清晰度</span><span>Captions</span></div>'
    '</div>'
    '<div class="article__content">'
    '<p>内容为转载 热点救得了一时销量，但救不回一个时代。</p>'
    '<img src="data:image/png;base64,iVBORw0KGgo=">'
    '</div>'
    '<div class="article__canonical"><p>文章链接：https://www.huxiu.com/article/555960.html</p></div>'
    '<div class="author-card">大眼论 认证作者 赞赏</div>'
    '<div class="hot-news">虎嗅热文</div>'
    '<div>读过本文，Ta们还读了</div>'
    '<footer>ICP备123456号 正在改变与想要改变世界的人，都在虎嗅APP</footer>'
    '</body></html>'
)

SHORT_BODY_VIDEO_HTML = (
    '<html><head><title>短片</title></head><body>'
    '<h1 class="article__title">短片视频标题</h1>'
    '<div class="article__top-video"><video src="https://video.huxiu.com/short.mp4"></video></div>'
    '<div class="article__content">短正文一句。</div>'
    '</body></html>'
)

NO_TITLE_VIDEO_HTML = (
    '<html><body>'
    '<div class="article__top-video"><video src="https://video.huxiu.com/notitle.mp4"></video></div>'
    '<div class="article__content"><p>无标题正文。</p></div>'
    '</body></html>'
)

NORMAL_ARTICLE_HTML = (
    '<html><head><title>普通文章</title></head><body>'
    '<h1 class="article__title">普通文章标题</h1>'
    '<div class="article__content">'
    + ''.join(
        f'<p>普通文章正文第{i}段，这里是一段足够长的内容用于验证正常文章页不被视频页分支裁剪。</p>'
        for i in range(1, 6)
    )
    + '</div>'
    '<div class="article__top-video"><div class="placeholder">无视频</div></div>'
    '</body></html>'
)

PLAIN_ARTICLE_HTML = (
    '<html><head><title>纯文章</title></head><body>'
    '<h1 class="article__title">纯虎嗅文章标题</h1>'
    '<div class="article__content">'
    + ''.join(
        f'<p>纯文章正文第{i}段，没有视频容器也要完整保留。</p>'
        for i in range(1, 5)
    )
    + '</div>'
    '</body></html>'
)


class TestHuxiuParserVideoPage:
    NOISE_STRINGS = (
        "PausePlay", "% buffered", "清晰度", "Captions", "Exit fullscreen",
        "虎嗅热文", "读过本文", "ICP备", "正在改变", "data:image",
    )

    def test_full_video_page_extracts_clean_fragment(self):
        parser = HuxiuParser()
        result = parser.parse(VIDEO_PAGE_HTML, "https://www.huxiu.com/article/555960.html")
        assert result is not None
        md = result["markdown"]
        assert "# 绝味鸭脖标题" in md
        assert "[视频](https://video.huxiu.com/test.mp4)" in md
        assert "https://img.huxiu.com/poster.jpg" in md
        assert "热点救得了一时销量" in md
        for noise in self.NOISE_STRINGS:
            assert noise not in md
        assert result["quality"]["hard_fail"] is False

    def test_short_body_video_page_keeps_sentence(self):
        parser = HuxiuParser()
        result = parser.parse(SHORT_BODY_VIDEO_HTML, "https://www.huxiu.com/article/545189.html")
        assert result is not None
        md = result["markdown"]
        assert "# 短片视频标题" in md
        assert "[视频](https://video.huxiu.com/short.mp4)" in md
        assert "短正文一句。" in md

    def test_video_page_without_title_still_extracts(self):
        parser = HuxiuParser()
        fragment, _ = parser._extract(NO_TITLE_VIDEO_HTML, "https://www.huxiu.com/article/1.html")
        assert fragment.startswith("<article>")
        assert "<h1>" not in fragment
        result = parser.parse(NO_TITLE_VIDEO_HTML, "https://www.huxiu.com/article/1.html")
        assert result is not None
        md = result["markdown"]
        assert "[视频](https://video.huxiu.com/notitle.mp4)" in md
        assert "无标题正文。" in md

    def test_normal_article_page_unchanged(self):
        parser = HuxiuParser()
        result = parser.parse(NORMAL_ARTICLE_HTML, "https://www.huxiu.com/article/2.html")
        assert result is not None
        md = result["markdown"]
        assert "普通文章标题" in result["title"] or "普通文章标题" in md
        for i in range(1, 6):
            assert f"普通文章正文第{i}段" in md

    def test_plain_article_without_top_video_unchanged(self):
        parser = HuxiuParser()
        result = parser.parse(PLAIN_ARTICLE_HTML, "https://www.huxiu.com/article/4.html")
        assert result is not None
        md = result["markdown"]
        assert "纯虎嗅文章标题" in result["title"] or "纯虎嗅文章标题" in md
        for i in range(1, 5):
            assert f"纯文章正文第{i}段" in md

    def test_missing_content_node_falls_back_to_full_html(self):
        html = (
            '<html><body>'
            '<div class="article__top-video"><video src="https://video.huxiu.com/x.mp4"></video></div>'
            '<div class="article__body"><p>其它正文</p></div>'
            '</body></html>'
        )
        parser = HuxiuParser()
        fragment, meta = parser._extract(html, "https://www.huxiu.com/article/3.html")
        assert fragment == html
        assert "tags" in meta
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/parser_sites/test_huxiu.py -q`
Expected: `TestHuxiuParserVideoPage` 中 `test_full_video_page_extracts_clean_fragment`、`test_short_body_video_page_keeps_sentence`、`test_video_page_without_title_still_extracts` FAIL（整页噪音入库 / 无 `[视频]`）；`test_normal_article_page_unchanged`、`test_plain_article_without_top_video_unchanged` 与 `test_missing_content_node_falls_back_to_full_html` PASS；旧用例全部 PASS。

- [ ] **Step 3: 实现视频页片段提取**

`news/parser/sites/huxiu.py` 顶部 import 改为：

```python
from __future__ import annotations

import html as html_lib
import re

from lxml import html as lxml_html

from news.parser.parser import HtmlParser
```

把 `_extract`（23-27 行）替换为：

```python
    def _extract(self, html: str, url: str = "") -> tuple[str, dict]:
        # 元数据改从原始 HTML 提取后，tags 仍取剔除 meta keywords 的来源，
        # 否则站点标识会污染 tags（_preprocess 的清理不再影响元数据）。
        tags = self._extract_metadata(self._preprocess(html, url), url)["tags"]
        if "article__top-video" not in html:
            return html, {"tags": tags}
        try:
            tree = lxml_html.fromstring(html)
        except Exception:
            return html, {"tags": tags}
        fragment = self._video_fragment(tree)
        if fragment is not None:
            return fragment, {"tags": tags}
        return html, {"tags": tags}

    def _video_fragment(self, tree: lxml_html.HtmlElement) -> str | None:
        """虎嗅视频页 → 「标题 + video 原样 HTML + article__content 内层」片段。"""
        content_el = tree.xpath(
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' article__content ')]"
        )
        video_top = tree.xpath(
            "//*[contains(concat(' ', normalize-space(@class), ' '), ' article__top-video ')]"
        )
        if not content_el or not video_top:
            return None
        videos = video_top[0].xpath(".//video")
        if not videos:
            return None

        parts: list[str] = []
        titles = tree.xpath("//h1[contains(@class, 'article__title')]")
        if not titles:
            titles = [h for h in tree.xpath("//h1") if h.text_content().strip()]
        title = titles[0].text_content().strip() if titles else ""
        if title:
            parts.append(f"<h1>{html_lib.escape(title)}</h1>")
        parts.append(lxml_html.tostring(videos[0], encoding="unicode"))

        el = content_el[0]
        if (el.text or "").strip():
            parts.append(f"<p>{html_lib.escape(el.text.strip())}</p>")
        for child in el:
            parts.append(lxml_html.tostring(child, encoding="unicode"))
            if (child.tail or "").strip():
                parts.append(f"<p>{html_lib.escape(child.tail.strip())}</p>")
        return "<article>" + "".join(parts) + "</article>"
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/parser_sites/test_huxiu.py -q`
Expected: 全部 PASS（含旧 `_preprocess`/`parse` 用例与 6 个新用例）。

- [ ] **Step 5: Commit**

```bash
git add news/parser/sites/huxiu.py tests/parser_sites/test_huxiu.py
git commit -m "feat(parser): extract clean fragment from huxiu video pages"
```

---

### Task 2: 全量测试

**Files:** 无新增改动。

**Interfaces:**
- Consumes: Task 1 完成后的 `huxiu.py` 与测试。
- Produces: 全量测试通过证据。

- [ ] **Step 1: 全量测试**

Run: `uv run pytest -q`
Expected: 全绿（`failed 0`，无新增 skip；记录通过数给协调者）。

- [ ] **Step 2: 确认工作区干净**

Run: `git status --short`
Expected: 只应显示本计划要求的改动已提交；无未跟踪临时文件。

---

### Task 3: 合并上线后清理 8 条存量（阿梁执行，worker 不做）

**Files:** 无代码改动。

**Interfaces:**
- Consumes: Task 1-2 合并到 master，`com.newsradar.daemon` 已重启。
- Produces: 8 条 `news_articles` 行干净正文。

- [ ] **Step 1: 合并并重启服务**

```bash
launchctl kickstart -k gui/$(id -u)/com.newsradar.daemon
```

确认新 pid 与 `GET http://127.0.0.1:8000/news/555960` 返回 200。

- [ ] **Step 2: 清理前记录基线**

查库记录 545189、45692 的现有短正文句（供清理后对照是否丢失），以及 8 条之外文章的最大 `updated_at`。

- [ ] **Step 3: 逐条触发 refetch**

对 id 511276、511279、511309、515318、517275、545189、555960、45692 依次执行：

```bash
curl -s -X POST http://127.0.0.1:8000/api/news/555960/refetch
```

确认每条返回 `{"ok":true,...}`，等待后台任务完成（`GET /api/notifications` 状态为 completed；失败的任务单独记录，不静默算完成）。

- [ ] **Step 4: 查库验收**

```sql
SELECT id, length(content),
       content ~ '(PausePlay|% buffered|清晰度|Captions|Exit fullscreen|虎嗅热文|读过本文|ICP备|正在改变|data:image)' AS noisy,
       content ~ '\[视频\]\(https://' AS has_video
FROM news_articles
WHERE id IN (511276,511279,511309,515318,517275,545189,555960,45692);
```

Expected：8 行 `noisy = false`、`has_video = true`、`length(content) < 1000`；555960 含「热点救得了一时销量」；545189 / 45692 仍含 Step 2 记录的短正文句；8 条之外文章 `updated_at`/content 无变化。

- [ ] **Step 5: 页面验收**

`curl -s http://127.0.0.1:8000/news/555960` 正文区只有标题 + 视频 + 正文句。
