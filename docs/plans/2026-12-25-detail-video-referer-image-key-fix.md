# 详情页视频组件 / 外链 Referer / 图片映射 key 碰撞修复 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复视频稿不渲染播放器、未下载外链图被虎嗅 Referer 403、`image_origins` 下载 key 同名碰撞三个线上问题。

**Architecture:** `web/config.py` 的 markdown 后处理支持同段落 `<a>视频</a><br />+<img>`，并给外链 `<img>` 加 `referrerpolicy="no-referrer"`（不加页面级 meta）；`_save_image_response` 增加可选 `filename_prefix`，只有 `image_origins` 下载链路传 `entry["hash"][:12] + "_"`。旧 `_image_filename` 与旧本地化链路不动。

**Tech Stack:** Python 3.13 / FastAPI / Jinja2 / mistune / pytest。

**Spec:** `docs/specs/2026-12-25-detail-video-referer-image-key-fix.md`（同时交给 worker，两份一起读并入库）

## Global Constraints

- 不改 `news_articles.content` / `updated_at` / `news_distilled.content_hash`。
- 不改 `_image_filename`（`news/crawler.py`）；只有 image_origins 下载链路（`_on_image_download_done` 调 `_save_image_response`）传 `filename_prefix=f"{entry['hash'][:12]}_"`；`_localize_item_images` 旧链路不传参数，仍写 `images/<filename>` 且 S3 key 不带 hash。
- 新文件名格式：`{original_url_hash 前 12 位}_{_image_filename(url, content_type)}`，落在原 `target_dir`（`news/{日期}/images`）下。
- 不加页面级 `<meta name="referrer">`（主人 2026-12-25 明确否决）；只在 `_markdown_filter` 后处理给外链 `<img>`（`src` 以 `http://`、`https://`、`//` 开头）加 `referrerpolicy="no-referrer"`；已有 `referrerpolicy=` 不重复；相对/同源 `src`（`/media/...`、`/static/...`、`images/...`）不加；不给 `<video>`/`<source>` 加。
- `_video_cards` 必须同时支持「同段 `<a>视频</a><br />\n<img>`」与现有「两个独立 `<p>` + `<figure>`」，非视频后缀链接、带正文的同段链接保持原样。
- 保留 `loading="lazy"`、图注、灯箱、视频 fallback；`test_special_characters_in_alt_are_escaped` 的 `img` 属性集合按 Task 2 更新为 `{"src", "alt", "loading", "referrerpolicy"}`，其余既有测试保持通过。
- Worker 不连真实 PostgreSQL / S3；6 组碰撞回刷由阿梁合并后执行（见文末 Post-merge）。
- 每 commit 只 `git add` 本任务点名的文件。
- 文档可达：worker 分支首个 commit 复制 `/Users/llianc62/ws/NewsRadar/docs/specs/2026-12-25-detail-video-referer-image-key-fix.md` 与 `/Users/llianc62/ws/NewsRadar/docs/plans/2026-12-25-detail-video-referer-image-key-fix.md` 到仓库对应目录后提交。

## Review Focus

- 同段 `[视频](...mp4)  \n正文`（带说明文字、不是独立视频块）→ 不得变成播放器、不得吞掉正文；保留链接。
- 同段 `[视频](https://example.com/page)  \n![](thumb.jpg)` 非视频后缀 → 不得变成播放器；链接和图片保留。
- 连续两个同段视频块 + 后续正文 → 每个视频各自成一个 `article-video` 卡片，后续正文保留。
- 旧链路 `_save_image_response` 不传 `filename_prefix` 时保存路径与原来逐字符一致（`.../images/<原文件名>`）。
- 同文件名不同 URL 的两行 `image_origins` 同一轮下载 → 得到两个不同 `storage_key`，S3 各存一份，`storage_key_updates` 两行指向不同 key。
- 本机 `/media/...` 与 `images/...` 相对路径图片不加 `referrerpolicy`；标签已有 `referrerpolicy` 不重复添加；详情页 HTML 不含 `<meta name="referrer"`。

---

### Task 1: 视频组件支持同段落硬换行形态

**Files:**
- Modify: `web/config.py`（`_VIDEO_BLOCK_RE`，约 :71-77；`_video_cards` 约 :115-139）
- Test: `tests/test_news_detail_rendering.py`（追加在视频测试区约 :150-180）

**Interfaces:**
- Consumes: 无
- Produces: `_markdown_filter(text: str) -> Markup` 对同段视频块输出 `<figure class="article-video">...`（后续任务不依赖新符号）

- [ ] **Step 1: Write the failing tests**

```python
def test_video_link_with_br_hard_break_and_thumbnail_becomes_card():
    md = (
        "[视频](https://video19.ifeng.com/video09/2026/12/22/p1.mp4)  \n"
        "![测试视频](https://x0.ifengimg.com/thumb.jpg)"
    )
    html = str(_markdown_filter(md))
    assert '<figure class="article-video">' in html
    assert (
        '<video controls preload="none" playsinline '
        'poster="https://x0.ifengimg.com/thumb.jpg" aria-label="测试视频">'
    ) in html
    assert (
        '<source src="https://video19.ifeng.com/video09/2026/12/22/p1.mp4" '
        'type="video/mp4">'
    ) in html
    assert '<figure class="article-figure">' not in html
    assert "<br" not in html
    assert ">视频</a>" not in html


def test_br_video_blocks_multiple_and_following_text_stays():
    md = (
        "[视频](https://cdn.example.com/a.mp4)  \n"
        "![](https://cdn.example.com/a.jpg)\n\n"
        "[视频](https://cdn.example.com/b.mp4)  \n"
        "![](https://cdn.example.com/b.jpg)\n\n"
        "正文结尾"
    )
    html = str(_markdown_filter(md))
    assert html.count('<figure class="article-video">') == 2
    assert 'poster="https://cdn.example.com/a.jpg"' in html
    assert 'poster="https://cdn.example.com/b.jpg"' in html
    assert "<p>正文结尾</p>" in html


def test_br_video_link_with_following_text_not_converted():
    md = "[视频](https://cdn.example.com/a.mp4)  \n这是说明文字"
    html = str(_markdown_filter(md))
    assert "article-video" not in html
    assert '<a href="https://cdn.example.com/a.mp4">视频</a>' in html
    assert "这是说明文字" in html


def test_br_non_video_link_with_thumbnail_not_converted():
    md = "[视频](https://example.com/page)  \n![](https://cdn.example.com/a.jpg)"
    html = str(_markdown_filter(md))
    assert "article-video" not in html
    assert '<a href="https://example.com/page">视频</a>' in html
    assert '<img src="https://cdn.example.com/a.jpg"' in html
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_news_detail_rendering.py -q`
Expected: 新增的 `test_video_link_with_br_hard_break_and_thumbnail_becomes_card` 和 `test_br_video_blocks_multiple_and_following_text_stays` FAIL（`article-video` 不存在）；其余既有视频测试仍 PASS。

- [ ] **Step 3: Implement `_VIDEO_BLOCK_RE` change in `web/config.py`**

让 `_VIDEO_BLOCK_RE` 同时匹配：
- 现有形态：`<p><a href="...">视频</a></p>` + 可选 `<figure class="article-figure"><img ...>...</figure>`；
- 新形态：`<p><a href="...">视频</a><br />\n<img ...></p>` 或 `<p><a href="...">视频</a>\n<img ...></p>`（`<br\s*/?>`、空白、`\n` 均可选；`<img>` 可选）。

新形态整段（含外层 `<p>`）替换为 `_replace` 生成的 `<figure class="article-video">...</figure>`；`<img>` 的 `src` 作为 poster、`alt` 作为 aria-label（无 alt 回退 `视频`），`_video_mime(href)` 不认识的链接原样返回。保留 `_figure_standalone_images` 在 `_video_cards` 之前执行的顺序。注意 `_replace` 里的 `img_tag = m.group(2) or ""` 同步改为 `m.group(2) or m.group(3)`（或命名 group），保证形态 A（`<figure>` 内 img）与形态 B（同段 `<p>` 内 img）都能取到 poster/alt。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_news_detail_rendering.py -q`
Expected: 全部 PASS（含既有 `test_video_link_with_adjacent_thumbnail_becomes_video_card` 等回归）。

- [ ] **Step 5: Commit**

```bash
git add web/config.py tests/test_news_detail_rendering.py
git commit -m "fix(web): render same-paragraph hard-break video blocks as video cards"
```

---

### Task 2: 外链 `<img>` 渲染时加 `referrerpolicy="no-referrer"`

**Files:**
- Modify: `web/config.py`（新增 `_add_no_referrer(html: str) -> str`，接在 `_add_lazy_loading` 旁约 :92-113；`_markdown_filter` 约 :142-148 接线）
- Test: `tests/test_news_detail_rendering.py`（更新 `test_special_characters_in_alt_are_escaped` 约 :68-76；追加）

**Interfaces:**
- Consumes: `_markdown_filter` 中 `html = _add_lazy_loading(_md_renderer(text))` 这一步
- Produces: `_markdown_filter(text: str) -> Markup` 对 `src` 为 `http://`/`https://`/`//` 的 `<img>` 带 `referrerpolicy="no-referrer"`；不加任何 `<meta>`

- [ ] **Step 1: Update existing test and write failing tests**

修改 `tests/test_news_detail_rendering.py::test_special_characters_in_alt_are_escaped`：

```python
    assert set(img_attrs) == {"src", "alt", "loading", "referrerpolicy"}
    assert img_attrs["referrerpolicy"] == "no-referrer"
```

追加：

```python
def test_external_img_gets_referrerpolicy_no_referrer():
    html = str(_markdown_filter("![x](https://cdn.example.com/a.png)"))
    p = _Attrs()
    p.feed(html)
    img = [a for t, a in p.tags if t == "img"][0]
    assert img["referrerpolicy"] == "no-referrer"
    assert img["loading"] == "lazy"


def test_local_and_relative_img_not_given_referrerpolicy():
    html = str(_markdown_filter(
        "![a](/media/news/2026-12-25/images/a.jpg)\n\n"
        "![b](images/legacy.jpg)\n\n"
        "![c](//cdn.example.com/c.png)"))
    tags = {a["src"]: a for t, a in _types(html) if t == "img"}
    assert "referrerpolicy" not in tags["/media/news/2026-12-25/images/a.jpg"]
    assert "referrerpolicy" not in tags["images/legacy.jpg"]
    assert tags["//cdn.example.com/c.png"]["referrerpolicy"] == "no-referrer"


def test_existing_referrerpolicy_attr_not_duplicated():
    html = str(_markdown_filter(
        '<img src="https://cdn/a.png" referrerpolicy="origin">'))
    assert html.count("referrerpolicy=") == 1
    assert 'referrerpolicy="origin"' in html


def test_news_detail_page_marks_external_images_no_referrer():
    db = MagicMock()
    db.get_news_by_id.return_value = _make_article(
        "正文\n\n![配图](https://cdn/a.png)")
    db.get_image_local_keys.return_value = {}
    client = TestClient(create_app(db, {}, agent_config={}))
    resp = client.get("/news/1")
    assert resp.status_code == 200
    assert 'src="https://cdn/a.png"' in resp.text
    assert 'referrerpolicy="no-referrer"' in resp.text
    assert '<meta name="referrer"' not in resp.text
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_news_detail_rendering.py -q`
Expected: `test_special_characters_in_alt_are_escaped`、`test_external_img_gets_referrerpolicy_no_referrer`、`test_news_detail_page_marks_external_images_no_referrer` FAIL（缺 `referrerpolicy`）；`test_local_and_relative_img_not_given_referrerpolicy` 与 `test_existing_referrerpolicy_attr_not_duplicated` PASS（当前恒真，防回归）。

- [ ] **Step 3: Implement `_add_no_referrer` and wire into `_markdown_filter`**

在 `web/config.py` 新增：

```python
def _add_no_referrer(html: str) -> str:
    """Add referrerpolicy="no-referrer" to external <img> tags that lack it."""
```

规则：只处理 `<img\b[^>]*>`；标签已有 `referrerpolicy=`（不区分大小写）原样返回；标签的 `src` 属性值以 `http://`、`https://` 或 `//` 开头才加；加 ` referrerpolicy="no-referrer"` 到 `/>` 或 `>` 前（同 `_add_lazy_loading` 的收尾写法）；单/双引号 `src` 都识别。

`_markdown_filter` 接线顺序：

```python
    html = _add_lazy_loading(_md_renderer(text))
    html = _add_no_referrer(html)
    html = _figure_standalone_images(html)
    return Markup(_video_cards(html))
```

不改任何模板，不加 `<meta>`。

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_news_detail_rendering.py -q`
Expected: 全部 PASS。

- [ ] **Step 5: Commit**

```bash
git add web/config.py tests/test_news_detail_rendering.py
git commit -m "fix(web): set referrerpolicy=no-referrer on external content images"
```

---

### Task 3: image_origins 下载 key 加 URL hash 前缀

**Files:**
- Modify: `news/crawler.py`（`_save_image_response` 约 :1496-1506；`_on_image_download_done` 内调用点约 :1547）
- Modify: `docs/crawler.md:100`（`news/{D}/images/xxx` 处补充 image_origins 链路文件名带 hash 前缀）、`docs/storage.md:79`（同）
- Test: `tests/test_image_update.py`（改 `test_update_images_pending_row_download_success` 约 :230-250；追加新测试）

**Interfaces:**
- Consumes: `_on_image_download_done(self, state, cond, key_results, key, entry, storage, dl_fut)` 的 `entry["hash"]`（= `image_origins.original_url_hash`）
- Produces: `_save_image_response(self, storage, resp, target_dir, url, filename_prefix: str = "") -> Tuple[str, str]`

- [ ] **Step 1: Update existing test and add new failing tests**

修改 `tests/test_image_update.py::test_update_images_pending_row_download_success` 的保存路径断言（hash 为 `"h1"`）：

```python
    assert pg.storage_key_updates == [("h1", saved)]
    assert saved.startswith("news/")
    assert saved.endswith("/images/h1_x.jpg")
```

追加测试：

```python
def test_update_images_same_basename_different_urls_get_distinct_keys(monkeypatch):
    u1 = "https://cdn1/sampleSnapshot_10_0.jpg"
    u2 = "https://cdn2/sampleSnapshot_10_0.jpg"
    h1, h2 = image_url_hash(u1), image_url_hash(u2)
    pg = FakeImagePg(pending=[
        {"original_url_hash": h1, "original_url": u1, "referer": "https://e/1"},
        {"original_url_hash": h2, "original_url": u2, "referer": "https://e/2"},
    ])
    c = _crawler(pg)
    storage = RecordingStorage()
    fake = FakeImageDownloader({u1: _ok(), u2: _ok()})
    monkeypatch.setattr(c, "_get_image_downloader", lambda: fake)
    res = c.update_images(image_storage=storage)
    assert res["applied"] == 2
    keys = dict(pg.storage_key_updates)
    assert keys[h1] != keys[h2]
    assert keys[h1].endswith(f"/images/{h1[:12]}_sampleSnapshot_10_0.jpg")
    assert keys[h2].endswith(f"/images/{h2[:12]}_sampleSnapshot_10_0.jpg")
    assert len(storage.saved) == 2
    c.stop()


def test_save_image_response_default_has_no_prefix():
    c = _crawler(FakeImagePg())
    storage = RecordingStorage()
    resp = DownloadResponse(ok=True, content=b"b", content_type="image/png")
    path, err = c._save_image_response(
        storage, resp, "news/2026-12-25/images", "https://cdn/x.png")
    assert (path, err) == ("news/2026-12-25/images/x.png", "")
    c.stop()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_image_update.py -q`
Expected: `test_update_images_pending_row_download_success` FAIL（实际保存 `.../images/x.jpg`，断言要 `.../images/h1_x.jpg`）；`test_update_images_same_basename_different_urls_get_distinct_keys` FAIL（两个 URL 得到同一个 key）；`test_save_image_response_default_has_no_prefix` PASS。

- [ ] **Step 3: Implement `filename_prefix` in `news/crawler.py`**

`_save_image_response` 签名改为：

```python
    def _save_image_response(
        self, storage: FileStorage, resp: DownloadResponse,
        target_dir: str, url: str, filename_prefix: str = "",
    ) -> Tuple[str, str]:
```

函数内：`filename = f"{filename_prefix}{_image_filename(url, content_type)}"`。`_image_filename` 不改。

`_on_image_download_done` 的调用改为：

```python
                    saved_path, error = self._save_image_response(
                        storage, resp, entry["target_dir"], entry["url"],
                        filename_prefix=f"{entry['hash'][:12]}_")
```

`_localize_item_images` 的调用保持不传 `filename_prefix`。

- [ ] **Step 4: Update docs**

- `docs/crawler.md:100`：在"保存（`news/{D}/images/xxx`"处改为说明 image_origins 链路保存为 `news/{D}/images/{original_url_hash 前 12 位}_{原文件名}`；旧本地化链路仍为原文件名。
- `docs/storage.md:79`：`news/{D}/images/xxx` 同步注明 image_origins 链路带 12 位 URL hash 前缀。

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_image_update.py tests/test_news_detail_rendering.py -q`
Expected: 全部 PASS。

- [ ] **Step 6: Commit**

```bash
git add news/crawler.py tests/test_image_update.py docs/crawler.md docs/storage.md
git commit -m "fix(crawler): prefix image_origins storage keys with URL hash"
```

---

## Post-merge（阿梁执行，worker 不做）

1. 合并并重启 app/daemon（旧进程不会加载新代码）。
2. 真实库只读列出碰撞组（可能比 12-25 的 6 组 21 行多，按当时结果全量处理）：
   ```sql
   SELECT storage_key, original_url_hash, original_url, referer
   FROM image_origins
   WHERE storage_key IN (
     SELECT storage_key FROM image_origins
     WHERE storage_key IS NOT NULL
     GROUP BY storage_key HAVING COUNT(*) > 1)
   ORDER BY storage_key;
   ```
   输出存档（dry-run 清单）。
3. 对这 21 行（及现场新增碰撞行）执行 `UPDATE image_origins SET storage_key = NULL, updated_at = NOW() WHERE storage_key IN (...)`，记录旧 key 列表。
4. 等下一轮图片更新 job（≤60 分钟）或手动触发 `update_images` 重新下载；核对：原碰撞行的 `storage_key` 全部形如 `news/.../images/<12位hash>_<原文件名>`、S3 对象存在、旧 key 不再被任何行引用；随后删除旧共享 S3 对象（可选）。
5. 页面验收：`/news/542338` 渲染 3 个 `<video>` 播放器且 poster 各自不同；`/news/593320` 同理；`/news/190848`（或任意外链图文章）外链 `<img>` 带 `referrerpolicy="no-referrer"` 且图片不再 403/占位，页面不含 `<meta name="referrer"`；同源 `/media/` 图不带属性且正常。记录前后对比到 Item #97。
