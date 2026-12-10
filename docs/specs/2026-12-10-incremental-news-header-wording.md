# get_incremental_news 材料抬头改「今日汇总」（短设计，含实施）

- 日期：2026-12-10 · 状态：CTO 已过（msg_5c78fbb5330e）、主人已批准（e578，含 CLAUDE.md 描述顺手改）
- 范围：一行代码 + 四处测试期望串 + 一处文档描述。设计与实施合一，CTO 一评、主人批准后直接派 worker。

## 背景

材料首行硬编码（`agent/mcp/news_server.py:334`）：

```python
header = f"【定时报告】原料 · {start} – {end} · 共 {len(items)} 条"
```

普通对话轮调用 `get_incremental_news` 时，模型照抄材料抬头给自己的报告起名，把临时汇总也命名为「定时报告」（2026-12-10 15:28 主会话实例：主人请模型「汇总今天的全部新闻」，回复首行成了「# 定时报告 · …」）。定时轮不受此影响（其报告头由 `weixin_report.md` 指令另定），问题只在普通轮被抬头带偏。

## 改动（主人 2026-12-10 选定方案 A）

1. `agent/mcp/news_server.py:334` 改为：

   ```python
   # shortcut: 「今日」在跨天窗口（周一早轮、跨多日临时请求）下不准，主人已知；要准确时改含起点的区间式
   header = f"【今日汇总】原料 · 截止 {end} · 共 {len(items)} 条"
   ```

   - 删去 `{start}`：定时轮指令自带 `{start} {end}`，N 取「共 {N} 条」不变（`weixin_report.md`：N 取材料首部的条数），无消费方依赖材料里的起点。
   - 截断后缀 `（已按热度取前 {kept} 条）` 的拼接逻辑与位置不变。

2. `tests/test_mcp_news_server.py` 四处期望串同步（611、643、659 为完整串；680 为 `startswith`，改前缀「【今日汇总】原料」）。

3. `CLAUDE.md:283` 工具描述同步（CTO 提议、主人 2026-12-10 批准）：「`get_incremental_news` 为定时报告拉料工具」改为「`get_incremental_news` 为定时报告/今日汇总拉料工具」。

## 不改动（边界）

- `weixin_report.md` 定时轮指令与微信推送报告头【定时报告】{label} 不动。
- `data.py:253` `session_title="定时报告"` 死字段、`get_first_user_message` 的 `exclude_prefix` 死参数不动——已另立小任务。

## 已知边界

「今日」字样在跨天窗口下失准：周一早轮窗口为 [周五 20:00, 周一 09:00)，跨多日的临时请求同理。定时轮报告头由指令另定、不体现材料抬头，故仅材料标注失真，主人已接受。

## 验证

- `pytest tests/test_mcp_news_server.py` 全绿。
- `grep -rn '【定时报告】' agent/` 确认生产代码仅剩 weixin_report.md 指令一处（属定时轮，不动）。

## anti-goal

不顺手重构 header 构造与截断预算逻辑；不清理死字段/死参数；不改 weixin_report.md。
