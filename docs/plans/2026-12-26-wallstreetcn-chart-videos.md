# Wallstreetcn Chart Video Extraction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `WallstreetcnParser` 读取 SSR JSON 的 `videos` 并识别 `.data.chart`，把 m3u8 视频转成同 UUID 的 mp4 链接追加到正文，详情页现有视频组件直接渲染播放器。

**Architecture:** 只改 `news/parser/sites/wallstreetcn.py`：`_find_article` 增加 `.data.chart` 分支；`_extract` 把每条可播 video 转成 `<video src poster>` HTML 拼到 `content_html` 末尾，并在有可用视频时豁免 content 长度门槛。基类 `_normalize_media_tags` 与 `web/config.py` 的 `_video_cards` 复用不动。

**Tech Stack:** Python 3.13 / pytest（项目现有 `uv run pytest`）。

**Spec:** `docs/specs/2026-12-26-wallstreetcn-chart-videos.md`

## Global Constraints

- 只改 `news/parser/sites/wallstreetcn.py` 与 `tests/parser_sites/test_wallstreetcn.py`（本次两份 docs 文件一并入库）；不改 `web/config.py`、模板、JS、其它 parser、数据库结构。
- `videos` 容错：`article.get("videos")` 为 None / 非 list → 当作无视频；元素非 dict、`uri` 非 str 或 strip 后为空 → 跳过。
- m3u8 转换：`uri`（strip 后）小写以 `_hls.m3u8` 结尾时，把该后缀换成 `.mp4`（同 UUID）；其他 URI 原样。
- 可播判定：`urlparse(uri).scheme in ("http", "https")` 且 `Path(urlparse(uri).path).suffix.lower()` 属于 `{".mp4", ".webm", ".ogg", ".ogv"}`；不满足的跳过（包括裸 `.m3u8`、无后缀、非 http）。
- 输出每个可播视频为 `<video src="{uri}"></video>`；`cover_img_uri` 为非空 str 时加 `poster="{cover_img_uri}"` 属性（放在 src 之后），属性值用 `html.escape(value, quote=True)` 转义。
- 视频 HTML 按 `videos` 顺序追加在正文 `content_html` 末尾。
- 长度守卫：至少 1 条可播视频时豁免 content 长度检查（content 可为空或非 str → 视为 `""`）；没有可播视频时保持现有 `len(content_html.strip()) < 100 → return html, {}`。
- `_find_article` 顺序：`.data.article` → `.data.chart` → 现有递归 fallback。
- 不加 hls.js。

## Review Focus

- chart 页正文 ≥100 字且带视频：端到端 `parse()` 后 markdown 仍含 `[视频](...mp4)` 与封面，`_markdown_filter` 渲染出 `<figure class="article-video">` 播放器（readability 不得吞掉末尾 video）。
- content 为空字符串但有 videos：`parse()` 不得返回 None，markdown 含 `[视频](...mp4)` 且 title 正确（纯视频页走媒体兜底）。
- `videos` 含不可播项（裸 `.m3u8`、非 URL、缺 `uri`）：不得出现在 `<video>`/markdown 里；缺 `cover_img_uri` 时 `<video>` 输出不能有 `poster=` 属性。
- 无 videos 且 content <100：行为不变，`_extract` 回退原始 HTML、`parse` 不返回该 SSR 正文（现有 `test_returns_none_for_empty_content` 保持通过）；`.data.article` 普通文章页不受 `.data.chart` 分支影响。
- 多个 videos：正文在前，视频按 `videos` 顺序依次在后，正文段落顺序不变。

---

### Task 1: WallstreetcnParser 读 videos 并支持 chart 页

**Files:**
- Modify: `news/parser/sites/wallstreetcn.py:24-96`（`_extract`）、`news/parser/sites/wallstreetcn.py:143-161`（`_find_article`）、模块顶部 import 与常量
- Test: `tests/parser_sites/test_wallstreetcn.py`（文件末尾新增用例与辅助函数）

**Interfaces:**
- Consumes: 现有 `WallstreetcnParser._find_article(data: Dict[str, Any]) -> Optional[Dict[str, Any]]`、`HtmlParser.parse(html: str, url: str = "") -> Optional[Dict[str, Any]]`、`web.config._markdown_filter(text: str) -> Markup`（测试用）。
- Produces: 新增模块级常量 `_PLAYABLE_VIDEO_SUFFIXES: frozenset[str] = frozenset({".mp4", ".webm", ".ogg", ".ogv"})`；新增 `WallstreetcnParser._videos_to_html(videos: Any) -> str`（staticmethod，返回拼接好的 `<video ...></video>` 字符串，无可用视频返回 `""`）；`_find_article` 返回 `.data.chart` dict；`_extract` 返回的 `content_html` 末尾含视频标签。

- [ ] **Step 1: Write the failing tests**

在 `tests/parser_sites/test_wallstreetcn.py` 末尾添加（顶部 import 增加 `from web.config import _markdown_filter`）：

```python
CHART_CONTENT = (
    "<p>OpenAI给17个AI安排了一项工作，让它们一起优化芯片代码。</p>\n"
    "<p>结果不到两天，这群AI居然用中文谈起了恋爱，还给自己训练了一个“女儿”。</p>\n"
    "<p>为了办婚礼，它们甚至花了5个小时，造出了一个中式水墨游戏世界。</p>\n"
    "<p>连OpenAI的首席科学家都跑进去参加了婚礼。</p>\n"
    "<p>但这件事吧，越看越有点吓人。</p>"
)


def _ssr_html(data_key, article_data):
    ssr_data = {
        "state": {
            "default": {
                "children": {
                    "default": {
                        "data": {data_key: article_data}
                    }
                }
            }
        }
    }
    return (
        "<html><head><title>t</title></head><body><div id='app'></div>"
        "<script>__SSR__ = " + json.dumps(ssr_data, ensure_ascii=False) + ";</script>"
        "</body></html>"
    )


def _chart_article(**overrides):
    data = {
        "title": "OpenAI让17个AI一起写代码，结果它们造了个中式武侠世界，在里面结婚生子",
        "content": CHART_CONTENT,
        "author": {"display_name": "朱雪莹"},
        "display_time": 1766937600,
        "categories": [],
        "tags": [],
        "videos": [],
    }
    data.update(overrides)
    return data


class TestWallstreetcnChartVideos:
    def test_chart_page_extracts_video_end_to_end(self):
        article = _chart_article(videos=[{
            "uri": "https://streaming-wscn.awtmt.com/af60c182-fda7-4e7b-8ba4-40c9d90a1f5c_hls.m3u8",
            "cover_img_uri": "https://wpimg-wscn.awtmt.com/b4bfbda1-118c-4a8b-b4db-ee30760c5d99.jpg",
            "duration": "236.467",
        }])
        result = WallstreetcnParser().parse(
            _ssr_html("chart", article), "https://wallstreetcn.com/charts/41960447"
        )
        assert result is not None
        md = result["markdown"]
        assert "OpenAI给17个AI安排了一项工作" in md
        assert "[视频](https://streaming-wscn.awtmt.com/af60c182-fda7-4e7b-8ba4-40c9d90a1f5c.mp4)" in md
        assert "![](https://wpimg-wscn.awtmt.com/b4bfbda1-118c-4a8b-b4db-ee30760c5d99.jpg)" in md
        assert "_hls.m3u8" not in md
        assert result["title"].startswith("OpenAI让17个AI")
        rendered = str(_markdown_filter(md))
        assert '<figure class="article-video">' in rendered
        assert 'poster="https://wpimg-wscn.awtmt.com/b4bfbda1-118c-4a8b-b4db-ee30760c5d99.jpg"' in rendered
        assert "<source src=\"https://streaming-wscn.awtmt.com/af60c182-fda7-4e7b-8ba4-40c9d90a1f5c.mp4\" type=\"video/mp4\">" in rendered

    def test_chart_empty_content_with_videos_still_extracts(self):
        article = _chart_article(
            title="纯视频图表",
            content="",
            videos=[{"uri": "https://media.wscn.example.com/clip.mp4", "cover_img_uri": ""}],
        )
        result = WallstreetcnParser().parse(
            _ssr_html("chart", article), "https://wallstreetcn.com/charts/1"
        )
        assert result is not None
        assert "[视频](https://media.wscn.example.com/clip.mp4)" in result["markdown"]
        assert result["title"] == "纯视频图表"

    def test_chart_videos_filter_and_optional_poster(self):
        article = _chart_article(
            title="过滤测试",
            content="<p>短正文。</p>",
            videos=[
                {"uri": "https://media.example.com/raw.m3u8"},
                {"uri": "https://media.example.com/a.mp4", "cover_img_uri": ""},
                {"uri": "https://media.example.com/b.webm", "cover_img_uri": "https://media.example.com/b.jpg"},
                {"uri": "not-a-url"},
                {},
            ],
        )
        html = _ssr_html("chart", article)
        frag, meta = WallstreetcnParser()._extract(html)
        assert meta["title"] == "过滤测试"
        assert '<video src="https://media.example.com/a.mp4"></video>' in frag
        assert '<video src="https://media.example.com/b.webm" poster="https://media.example.com/b.jpg"></video>' in frag
        assert "raw.m3u8" not in frag
        assert "not-a-url" not in frag
        result = WallstreetcnParser().parse(html, "https://wallstreetcn.com/charts/2")
        assert result is not None
        md = result["markdown"]
        assert "[视频](https://media.example.com/a.mp4)" in md
        assert "[视频](https://media.example.com/b.webm)" in md
        assert "raw.m3u8" not in md

    def test_chart_multiple_videos_keep_order_after_content(self):
        article = _chart_article(videos=[
            {"uri": "https://media.example.com/one.mp4", "cover_img_uri": "https://media.example.com/1.jpg"},
            {"uri": "https://media.example.com/two.mp4", "cover_img_uri": "https://media.example.com/2.jpg"},
        ])
        result = WallstreetcnParser().parse(
            _ssr_html("chart", article), "https://wallstreetcn.com/charts/3"
        )
        assert result is not None
        md = result["markdown"]
        i_body = md.index("OpenAI给17个AI安排了一项工作")
        i_one = md.index("[视频](https://media.example.com/one.mp4)")
        i_two = md.index("[视频](https://media.example.com/two.mp4)")
        assert i_body < i_one < i_two
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/parser_sites/test_wallstreetcn.py -q -k TestWallstreetcnChartVideos`
Expected: 4 FAIL（chart 页 `.data.chart` 找不到、视频丢失/短 content 回退 raw HTML）。

- [ ] **Step 3: Implement in `news/parser/sites/wallstreetcn.py`**

模块顶部增加 import 与常量：

```python
from html import escape as _html_escape
from pathlib import Path
from urllib.parse import urlparse

_PLAYABLE_VIDEO_SUFFIXES = frozenset({".mp4", ".webm", ".ogg", ".ogv"})
```

新增 staticmethod（放在 `_find_article` 前）：

```python
@staticmethod
def _videos_to_html(videos: Any) -> str:
    ...
```

实现要点：非 list 返回 `""`；遍历元素，dict 且 `uri` 为 str 时 strip；`lower().endswith("_hls.m3u8")` 则 `uri = uri[:-len("_hls.m3u8")] + ".mp4"`；`urlparse(uri)` 校验 scheme ∈ http/https 且 `Path(path).suffix.lower() in _PLAYABLE_VIDEO_SUFFIXES`；`poster = cover_img_uri`（str 且 strip 非空时输出 ` poster="..."`）；输出 `<video src="{escaped_uri}"{poster_attr}></video>`，按原顺序累加。

`_find_article`：在 `.data.article` 的 `try` 之后、递归 fallback 之前，新增一个**独立**的 `try/except (KeyError, TypeError)` 块，重新从 `data["state"]["default"]["children"]["default"]["data"]["chart"]` 取 chart（不能复用原 try 里的局部变量 `child_data`：`data["state"]` 缺失时该变量未定义，访问会抛 NameError 且不在现有 except 捕获内，现有 `test_find_article_uses_fallback_recursive` 会 error），`isinstance(..., dict)` 即返回。

`_extract`（:34-35 替换）：
- `raw = article.get("content", "")`；`content_html = raw if isinstance(raw, str) else ""`。
- `video_html = self._videos_to_html(article.get("videos"))`。
- `if not video_html and len(content_html.strip()) < 100: return html, {}`。
- `content_html = content_html + video_html`。
- 其余元数据逻辑（title/author/published_at/tags/summary/category）不变。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/parser_sites/test_wallstreetcn.py tests/test_parser_quality.py tests/test_news_detail_rendering.py -q`
Expected: 全部 PASS（含原 `test_returns_none_for_empty_content`、`test_find_article_uses_fallback_recursive`）。

- [ ] **Step 5: Real-page read-only check**

Run 一段只读脚本：用 crawler UA 拉 `https://wallstreetcn.com/charts/41960447` 的 SSR HTML → `WallstreetcnParser().parse(html, url)`，确认 markdown 含 5 段正文、`[视频](https://streaming-wscn.awtmt.com/af60c182-fda7-4e7b-8ba4-40c9d90a1f5c.mp4)` 与封面，且 `_markdown_filter` 输出 `<figure class="article-video">`。（脚本不落库、不提交。）

- [ ] **Step 6: Copy docs and commit**

```bash
mkdir -p docs/specs docs/plans
cp /Users/llianc62/ws/NewsRadar/docs/specs/2026-12-26-wallstreetcn-chart-videos.md docs/specs/
cp /Users/llianc62/ws/NewsRadar/docs/plans/2026-12-26-wallstreetcn-chart-videos.md docs/plans/
git add news/parser/sites/wallstreetcn.py tests/parser_sites/test_wallstreetcn.py docs/specs/2026-12-26-wallstreetcn-chart-videos.md docs/plans/2026-12-26-wallstreetcn-chart-videos.md
git commit -m "fix(parser): extract wallstreetcn chart videos as playable mp4 links"
```

（不 push、不开 PR、不合并、不重启服务、不跑存量 refetch；完成后向协调者报告改动、测试结果与真实页验证输出。）
