# hot-news 卡片来源名 chip 按 Tier 四色区分

日期：2026-12-03 ｜ 状态：主人已定稿（本文档为定稿记录）

## 背景与痛点

hot-news 页新闻卡片的来源名 chip（`.card-source`）底色其实在隐式表达 tier，但配色残缺且与设置页冲突：

- 现状 `app.css`：T1 无 class（默认橙）、T2 琥珀、T3 蓝、T4 无专属色（也是默认橙）——T1/T4 无法区分，且不点开源码看不出是分级；
- 设置页「新闻源管理」tier badge（`settings.css` `.source-tier-badge`）：T1 橙 / T2 蓝 / T3 绿 / T4 灰——与卡片的 T2 琥珀、T3 蓝互相矛盾，全站两套语言。

## 目标

新闻卡片来源名 chip 直接按 tier 四色区分：**T1 橙 / T2 蓝 / T3 绿 / T4 紫**，与设置页 badge 的 T1–T3 配色对齐；T4 在两处统一改为紫色。

## 非目标

- 不加 T1–T4 文字标签（主人定稿时明确否决了标签方案）；
- 不改后端（`web/news.py` 已传 `tier_class`，t2/t3/t4 class 均就位，T1 走默认橙）；
- 不改 email 报告的 tier 配色（`news/constants.py` 的 T4 仍是灰，若要同步另议）；
- 不动 `TIER_COLORS_CSS`（全项目无人引用的死代码）。

## 方案与取舍（主人已定）

讨论过三条路：A 加 T1–T4 小标签（hover 全称）、B 直接显示中文全称、C 来源名 chip 四色。主人选 **C**：颜色即分级，视觉最轻，且卡片顶部不再增加元素。

## 技术上下文（改动点）

1. `web/static/css/app.css:528-529`：`.card-source.t2` 琥珀→蓝、`.card-source.t3` 蓝→绿；其后新增 `.card-source.t4` 紫。默认 `.card-source`（橙）即 T1，不动。
2. `web/static/css/settings.css:479-481`：`.source-tier-badge.t4` 灰→紫，配色风格沿用该文件 t1–t3 的 rgba 底 + 纯色字。

页面数据链路无需改动：`web/news.py:360-365` 组装卡片时 `tier_class = f"t{article_tier}"`（tier≥2），模板 `news_card_item.html:3` 已输出该 class。

## 边界与错误处理

- tier 缺失的文章后端按 `or 4` 兜底为 T4，紫色 chip 正常显示，无新增路径；
- 纯 CSS 改动，无数据、无接口、无构建步骤，浏览器刷新即生效。

## 风险与遗留

- 纯颜色编码无可访问性兜底（色弱用户区分困难）；本次接受，主人定稿。
- 遗留（不属本次范围）：email 报告 T4 灰色、`TIER_COLORS_CSS` 死代码，待后续清理时一并考虑。
