# 隐藏通用占位图片说明文字（短设计）

- 状态：待 CTO 评审 / 主人 2026-12-25 提出（"大部分说明文字是 image/图片…不要显示"）
- 规模：小改（短设计，无 builder check）

## 现状与痛点

`web/config.py:122` `_figure_standalone_images` 把独立图片包成 `<figure class="article-figure">`，并把 `<img alt>` 输出为 `<figcaption>`。全库正文 Markdown 图片 271,020 处：alt 为空 192,487（本来无 caption）；非空 78,533 中通用占位 alt 约 35,600：`image` 16,257、`Image` 9,765、`图片` 7,291、`image.png` 2,280，另有 `img` 92、`error-img` 107、`在这里插入图片描述` 316、`飞书文档 - 图片` 61 等。页面图下显示 "image"/"图片" 无信息量。

## 目标 / 非目标

- 目标：alt 去空白后（小写比较）属于通用占位集合时，不生成 `<figcaption>`；真实描述（如 `K图 NVDA_0`）仍显示；`<img alt>` 属性本身保留（无障碍/裂图文本）。
- 非目标：不改数据库 content；不改前端 CSS/模板；不改行内图（非独立段落）行为；不改视频卡 `aria-label`。
- anti-goal：真实说明文字（非通用词）被误隐藏；`<figure>` 结构与灯箱行为变化。

## 方案（主人已定：不显示通用文字）

`web/config.py` 增加模块级常量 `_GENERIC_CAPTION_ALTS`（小写集合）：`image`、`img`、`图片`、`图像`、`image.png`、`photo`、`figure`、`error-img`、`在这里插入图片描述`、`飞书文档 - 图片`。`_figure_standalone_images` 中：`alt_text = alt.group(1).strip()`，仅当 `alt_text` 非空且 `alt_text.lower() not in _GENERIC_CAPTION_ALTS` 时输出 `<figcaption>`。

- 备选：删掉所有 figcaption —— 会隐藏 `K图 NVDA_0` 等真实说明，否决；清库改正文 —— 违反"正文不碰"，否决。
- 边界：大小写、前后空白按 strip+lower 处理；集合外的新占位词后续追加。

## 衔接点与验证

- 修改：`web/config.py:63` 附近常量、`:122-133` `_figure_standalone_images`；测试：`tests/test_news_detail_rendering.py` 新增 4 个用例（通用 alt 不生成 figcaption 且保留 img alt、真实 alt 保留 figcaption、空白 alt 无 figcaption、HTML `<img alt="image">` 同样处理）。
- 风险：极少数含 `image` 的真实 alt 也会被隐藏（信息价值低，可接受）。
