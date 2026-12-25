# Hide Generic Image Caption Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 独立图片的 alt 为通用占位词时不再输出 `<figcaption>`。

**Architecture:** 在 `web/config.py` 增加小写通用 alt 集合常量，`_figure_standalone_images` 生成 figcaption 前过滤；`img` 标签本身不变。

**Tech Stack:** Python 3.13 / pytest / FastAPI TestClient（现有测试）。

**Spec:** `docs/specs/2026-12-25-hide-generic-image-caption.md`

## Global Constraints

- 不改数据库 `news_articles.content`、不改模板/CSS、不改行内图、不改视频卡 aria-label。
- 只把"通用占位 alt"视为无说明：`image`、`img`、`图片`、`图像`、`image.png`、`photo`、`figure`、`error-img`、`在这里插入图片描述`、`飞书文档 - 图片`（strip + lower 后比较）。
- `img` 的 `alt` 属性保留原样。

## Review Focus

- 真实说明（如 `K图 NVDA_0`、中文说明）必须保留 figcaption。
- 大小写/前后空白不同的 `Image`、` 图片 ` 也必须判为通用。
- HTML 原始 `<p><img alt="image" ...></p>`（非 Markdown）走同一路径，同样不生成 figcaption。

---

### Task 1: 过滤通用 alt 图注

**Files:**
- Modify: `web/config.py:63`（新增常量）、`web/config.py:122-133`（`_figure_standalone_images`）
- Test: `tests/test_news_detail_rendering.py`

**Interfaces:**
- Consumes: 现有 `_markdown_filter`（`web/config.py`），测试侧通过 `_markdown_filter` 渲染 markdown。
- Produces: `_GENERIC_CAPTION_ALTS: frozenset[str]`（小写）；`_figure_standalone_images(html: str) -> str` 签名不变，仅过滤 caption。

- [ ] **Step 1: Write the failing tests**

```python
def test_generic_alt_image_has_no_figcaption():
    for alt in ("image", "Image", "图片", " 图片 ", "image.png", "img", "error-img", "在这里插入图片描述"):
        html = _markdown_filter(f"![{alt}](https://example.com/a.jpg)")
        assert "article-figure" in html
        assert "<figcaption>" not in html
        assert f'alt="{alt}"' in html

def test_real_alt_image_keeps_figcaption():
    html = _markdown_filter("![K图 NVDA_0](https://example.com/a.jpg)")
    assert "<figcaption>K图 NVDA_0</figcaption>" in html

def test_html_img_with_generic_alt_has_no_figcaption():
    html = _markdown_filter('<p><img src="https://example.com/a.jpg" alt="image" /></p>')
    assert "article-figure" in html
    assert "<figcaption>" not in html
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_news_detail_rendering.py -q -k 'generic_alt or real_alt or html_img_with_generic'`
Expected: FAIL（当前生成 `<figcaption>image</figcaption>` 等）

- [ ] **Step 3: Implement in `web/config.py`**

新增模块级 `_GENERIC_CAPTION_ALTS = frozenset({"image", "img", "图片", "图像", "image.png", "photo", "figure", "error-img", "在这里插入图片描述", "飞书文档 - 图片"})`；`_figure_standalone_images` 中：
```python
alt_text = alt.group(1).strip() if alt else ""
if alt_text and alt_text.lower() not in _GENERIC_CAPTION_ALTS:
    caption = f"<figcaption>{alt_text}</figcaption>"
```
（注意 `alt_text` 只用于判断与 caption，原 tag 不动。）

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_news_detail_rendering.py -q`
Expected: 全部通过。

- [ ] **Step 5: Commit**

```bash
git add web/config.py tests/test_news_detail_rendering.py
git commit -m "fix(web): hide generic placeholder image captions"
```
