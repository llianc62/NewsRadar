# 华尔街见闻图表页结尾视频丢失修复（短设计）

- 状态：待 CTO 评审 / 主人 2026-12-26 已确认方案（"可以"，含合并后重抓 charts 存量）
- 规模：小改（短设计，无 builder check）

## 现状与痛点

`/news/646174` 原文是 `https://wallstreetcn.com/charts/41960447`。SSR JSON 在 `.data.chart`，`content` 只有 5 段 144 字，视频在独立的 `videos` 数组：
`{"uri": "https://streaming-wscn.awtmt.com/af60c182-..._hls.m3u8", "cover_img_uri": "https://wpimg-wscn.awtmt.com/b4bfbda1-....jpg", ...}`。

- `WallstreetcnParser._extract`（`news/parser/sites/wallstreetcn.py:24-96`）只读 `article.get("content", "")`（:34），从不读 `videos`，视频被丢弃。
- `_find_article`（:143-161）只认 `.data.article`，chart 页落到 `_find_article_recursive`（:164-190）且要求 `content > 100`（:178）；`_extract` 同样有 `len(content_html.strip()) < 100` 门槛（:35）。短 chart 页会退回整页 HTML 解析，正文变成导航噪音 + m3u8 裸链接。
- 现有详情页视频组件 `web/config.py` `_video_cards`（:139-163）经 `_video_mime`（:86-91）只识别 `.mp4/.webm/.ogg/.ogv`（:69-74），m3u8 不生成播放器。
- 同 UUID 的 `.mp4` 直链实测可用：13/13 返回 200 `video/mp4`，Range 206，CORS `*`，无需 Referer。
- 存量：华尔街见闻 `/charts/` 910 条；抽样 40 条中 35 条含非空 `videos`，估算约 760–800 条丢视频。普通 `/articles/` 抽样 12 条 `videos` 全为空。

## 目标 / 非目标 / anti-goals

- 目标：`_extract` 读取 `videos`，把 m3u8 转成同 UUID 的 mp4，生成 `<video src="{mp4}" poster="{cover_img_uri}">` 追加到正文末尾；`_find_article` 直接识别 `.data.chart`；有视频而正文短/空的 chart 页也能正常入库；详情页沿用现有视频组件渲染播放器。
- 非目标：不改 `web/config.py`、模板、JS；不加 hls.js；不改数据库结构；不改其它站点 parser；不改抓取调度；不改普通文章解析行为。
- anti-goals：
  - 普通 `/articles/`（无 `videos`）的解析输出有任何变化；
  - 已有正文的段落文字/图片顺序被打乱；
  - 不可播的 URL（m3u8 未转换、非视频后缀）被当成播放器输出；
  - 无 `videos` 且 content 不足 100 字符的页面（如现有 `test_returns_none_for_empty_content`）行为改变。

## 方案（主人已定）

1. `_find_article`：在 `.data.article` 之后尝试 `.data.chart`（`isinstance(..., dict)` 即返回）；两者都没有时保留现有递归 fallback。
2. `_extract`：
   - 提取 `videos`：`article.get("videos")` 为 list 时逐项取 dict 的 `uri`（str、strip）；为空跳过。
   - URL 转换：`uri` 以 `_hls.m3u8` 结尾时替换后缀为 `.mp4`；只接受 scheme 为 `http/https` 且 `urlparse(uri).path` 后缀小写属于 `{.mp4, .webm, .ogg, .ogv}` 的链接，其余跳过。
   - 生成 `<video src="{uri}" poster="{cover_img_uri}"></video>`（`cover_img_uri` 为非空 str 才输出 `poster` 属性；属性值 HTML 转义），按顺序拼到 `content_html` 末尾。
   - 长度守卫：`videos` 产生至少一条可用视频时，即使 `content` 短/空也继续（`content_html` 视为 ""）；没有可用视频时维持现有 `len(content_html.strip()) < 100 → return html, {}`。
3. 基类 `_normalize_media_tags`（`news/parser/parser.py:258`）自动把 `<video src poster>` 转为 `[视频](...mp4)` + `<br><img src=poster>`；`_video_cards` 把独立视频链接渲染成 `<figure class="article-video">` 播放器，web 零改动。
4. 存量：合并重启后先 `POST /api/news/646174/refetch` 验证详情页，再分批重抓 910 条 charts；失败条目保留原正文并单独上报。

备选（否决）：
- 前端加 hls.js 播放 m3u8：新增依赖与播放兼容面，且 m3u8 同样不满足现有 `_video_mime`，改动比 parser 大。
- 改调 `api-one-wscn.awtmt.com` 接口抓取：改抓取链路与限流策略，超出本次范围。

## 衔接点、边界与验证

- 修改：`news/parser/sites/wallstreetcn.py:24-96`（`_extract`）、`:143-161`（`_find_article`）。
- 测试：`tests/parser_sites/test_wallstreetcn.py` 新增 chart 用例（内联 `__SSR__` fixture）：
  - chart 页（`.data.chart` + 5 段 144 字正文 + m3u8 `videos`）：走 `parser.parse()` 端到端，markdown 含 5 段正文与 `[视频](https://streaming-wscn.awtmt.com/af60c182-fda7-4e7b-8ba4-40c9d90a1f5c.mp4)` + 封面图，不含 `_hls.m3u8`；同时断言 `_markdown_filter` 渲染出 `<figure class="article-video">`；
  - content 为空但有 videos：仍输出视频 markdown，meta 标题正常；
  - 多个 videos / 缺 poster / 无后缀或非视频 uri：可播的保留，缺 poster 无 `poster` 属性，不可播的被跳过；
  - 现有 `test_returns_none_for_empty_content` 等原用例不改且通过（无 videos 短 content 仍回退 raw HTML）。
- 边界：`videos` 为 None/非 list、元素非 dict、`uri` 非 str 或空 → 跳过；m3u8 以外的非 mp4 URL（http 或非 http）→ 跳过；已有 `_preprocess`/`_sanitize_markdown_media` 不动。
- 验证命令：`uv run pytest tests/parser_sites/test_wallstreetcn.py tests/test_parser_quality.py tests/test_news_detail_rendering.py -q`；真实 41960447 SSR HTML 只读跑 `parser.parse()` 确认输出。
- 风险：mp4 同 UUID 直链是 WSC 存储约定（页面/API 未声明），已实测 13/13 可访问；若未来失效，页面显示封面 + 无法播放兜底，届时再议 HLS。readability 对「正文 + 末尾 `<video>`」的处理由 chart 端到端 parse 测试钉住（144 字正文使 `visible_text_len` ≥ 100，走不到纯媒体分支，必须确认 readability 不丢 video）。
