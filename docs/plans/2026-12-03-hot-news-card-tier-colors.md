# 实施计划：hot-news 卡片来源名 chip 按 Tier 四色区分

目标：hot-news 新闻卡片来源名 chip 按 T1 橙 / T2 蓝 / T3 绿 / T4 紫 四色区分，设置页 T4 badge 同步改紫。纯 CSS 改动，后端零改动。

设计文档：`docs/specs/2026-12-03-hot-news-card-tier-colors.md`（两份一起读）。

## 全局约束

- 只改两个 CSS 文件：`web/static/css/app.css`、`web/static/css/settings.css`。不改任何 .py / .html / 测试文件。
- 配色变量一律使用文件内已有的 CSS 变量（`--blue`、`--green`、`--purple` 及对应 `*-light`），不引入新色值（settings.css 的 rgba 底风格除外，见任务 2）。
- 不做任何顺手清理、不动无关规则。

## 任务 1：app.css 卡片来源 chip 三条规则

文件 `web/static/css/app.css`，当前 528-529 行：

```css
.card-source.t2 { color: #8b6f15; background: var(--amber-light); }
.card-source.t3 { color: var(--blue); background: var(--blue-light); }
```

改为（t2 琥珀→蓝；t3 蓝→绿；紧随其后新增 t4）：

```css
.card-source.t2 { color: var(--blue); background: var(--blue-light); }
.card-source.t3 { color: var(--green); background: var(--green-light); }
.card-source.t4 { color: var(--purple); background: var(--purple-light); }
```

注意：`.card-source` 基础规则（默认橙 = T1）与文件其余部分一律不动。

## 任务 2：settings.css 设置页 T4 badge 改紫

文件 `web/static/css/settings.css`，当前 479-481 行：

```css
.source-tier-badge.t4 {
  background: var(--bg-warm);
  color: var(--text-muted);
}
```

改为（风格对齐同文件 t1–t3 的 rgba 底 + 纯色字）：

```css
.source-tier-badge.t4 {
  background: rgba(124,58,237,0.1);
  color: var(--purple);
}
```

## 任务 3：验证

1. `grep -n "card-source.t" web/static/css/app.css` → 输出且仅输出 t2/t3/t4 三条规则，颜色分别为 blue/green/purple；
2. `uv run pytest tests/test_web_routes.py -q` → 全绿（确认未破坏 Web 路由）；
3. 渲染验证：按仓库 CLAUDE.md/README 启动 web 服务，用浏览器打开 hot-news 页面截图，确认卡片来源名 chip 四色正确（T1 橙 / T2 蓝 / T3 绿 / T4 紫，抽查至少各 1 张卡片）；再打开设置页「新闻源管理」确认 T4 badge 为紫色。若工作区内无法启动浏览器，改用 `curl` 拉取两个 CSS 的静态路由确认新规则已生效，并在报告里注明未做截图验证。

## 任务 4：提交与报告

- 提交到当前分支，commit message：`style: color-code card source chip by tier (T1 orange/T2 blue/T3 green/T4 purple), sync settings T4 badge`，结尾加 Co-Authored-By: Claude Code <noreply@anthropic.com>；
- **不要合并到 master**——合并由协调者负责；
- 报告：改动 diff（两文件共 4 处）、验证结果（截图或 curl 输出）、分支名与 commit SHA。
