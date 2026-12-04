# 实施文档：微信推送汇总改造（全量增量 + 删特别关注）

## 目标

一句话：微信增量推送改为「窗口内全部新闻」喂给 agent（提炼过带摘要、未提炼带标题），提示词删「特别关注」、改「大事件 / 全局视角」两段。

方案参考：`docs/specs/2026-12-04-weixin-push-summary.md`（两份文档一起交付）。

## 全局约束（逐条照做）

- 推送时间表不变：`times: ["09:00", "12:00", "20:00"]`、`weekdays_only: true` 不变。
- 不加全天日报。
- 只删微信推送的「特别关注」；`frequency_words` 功能、邮箱推送一律不动。
- 取数改「全量」：`max_items` 从 30 改成安全上限 500；`ORDER BY heat_score DESC` 排序保留。
- 未提炼条目照旧：`_render_item` 已处理（无 `distill_summary` 时只出标题+来源+档位），不要改 `_render_item`。

## 任务分解

### 任务 1：改 config 的 max_items

文件：`config/config.yaml`，`weixin.notifier` 下这一行：

```
    max_items: 30                # 送入报告的条数上限（窗口内按热度降序截断，SQL 内完成）
```

改成：

```
    max_items: 500               # 送入报告的条数安全上限（窗口内按热度降序，全量时几乎不触发截断）
```

### 任务 2：改 _build_report_prompt

文件：`news/notifier.py`，约 546-568 行。

当前（删 `special_lines` 参数、删特别关注分支，改两段式 + 开头指令）：

```python
def _build_report_prompt(items: List[dict], special_lines: List[str],
                          start: datetime, end: datetime,
                          max_chars: int) -> str:
    """报告指令：REPORT_PREFIX + 报告头 + 三段式要求 + 原料清单。"""
    from agent.agent import REPORT_PREFIX

    header = _report_header(start, end, len(items))
    sections: List[str] = []
    if special_lines:
        sections.append(
            "◆ 特别关注\n（总结原料中命中以下特别关注词组的新闻，无命中则省略本段）")
        sections.extend(special_lines)
    sections.append("◆ 增量总览\n（这段时间都发生了什么：按主题归纳窗口内全部增量新闻）")
    sections.append("◆ 总结看法\n（观点层：趋势、关联、值得盯的点）")
    material = "\n".join(_render_item(i + 1, it) for i, it in enumerate(items))
    return (
        f"{REPORT_PREFIX}{header}\n\n"
        "请基于下面的新闻原料生成这份微信定时推送报告，纯文本、"
        "不要 markdown、不要自拟标题行（报告头由系统生成）。\n\n"
        + "\n\n".join(sections)
        + f"\n\n要求：总长度不超过 {max_chars} 字；原料按热度降序。\n\n"
        f"新闻原料：\n{material}"
    )
```

改成：

```python
def _build_report_prompt(items: List[dict], start: datetime, end: datetime,
                          max_chars: int) -> str:
    """报告指令：REPORT_PREFIX + 报告头 + 两段式要求 + 原料清单。"""
    from agent.agent import REPORT_PREFIX

    header = _report_header(start, end, len(items))
    sections: List[str] = [
        "◆ 大事件\n（按主题归纳这段时间内所有值得关注的新闻，覆盖各主要方向，不要只挑热度最高的几条）",
        "◆ 全局视角\n（趋势、关联、值得盯的点）",
    ]
    material = "\n".join(_render_item(i + 1, it) for i, it in enumerate(items))
    return (
        f"{REPORT_PREFIX}{header}\n\n"
        "请基于下面的新闻原料，用简短的文字汇总这段时间发生的所有大事件，"
        "最后用全局视角做一段总结。纯文本、不要 markdown、"
        "不要自拟标题行（报告头由系统生成）。\n\n"
        + "\n\n".join(sections)
        + f"\n\n要求：总长度不超过 {max_chars} 字；原料按热度降序。\n\n"
        f"新闻原料：\n{material}"
    )
```

### 任务 3：改 run() 里对 _build_report_prompt 的调用

文件：`news/notifier.py`，`run()` 方法约 622-628 行。删 `freq_path` 两行和 `_special_word_lines(freq_path)` 参数。

当前：

```python
    header = _report_header(start, end, len(items))
    max_chars = int(self._config["weixin"].get("max_message_chars", 3000)
                    * 0.9)  # 预留分片余量
    freq_path = self._config["notification"].get(
        "frequency_words", "config/frequency_words.txt")
    prompt = _build_report_prompt(
        items, _special_word_lines(freq_path), start, end, max_chars)
```

改成：

```python
    header = _report_header(start, end, len(items))
    max_chars = int(self._config["weixin"].get("max_message_chars", 3000)
                    * 0.9)  # 预留分片余量
    prompt = _build_report_prompt(items, start, end, max_chars)
```

### 任务 4：删 _special_word_lines 函数

文件：`news/notifier.py`，约 522-543 行整个 `def _special_word_lines(freq_path):` 函数。

先 `grep -rn "_special_word_lines" --include="*.py" .` 确认改完任务 3 后无任何调用方（应只剩定义处），然后整段删除。

### 任务 5：更新测试

文件：`tests/test_notifier_weixin.py`

1. 删 helper `_special_words_file`（约 287-290 行；删完下面两个用例后无引用）。
2. 删用例 `test_push_without_special_words_omits_section`（约 311-317 行；特别关注段已不存在）。
3. 改 `_config` helper（约 144-163 行）：去掉 `freq_path` 参数和 `"frequency_words": freq_path` 那一行，其余（`times`/`weekdays_only`/`black_list`/`max_items`）保留不变。
4. 改用例 `test_prompt_contains_sections_and_prefix`（约 293-308 行）：
   - 删 `freq = _special_words_file(...)` 那几行，把 `_config(freq_path=freq)` 改成 `_config()`。
   - 断言片段列表从 `("特别关注", "持仓", "茅台", "增量总览", "总结看法", "标题1", "财联社", "一句话摘要", "事实A")` 改成 `("大事件", "全局视角", "标题1", "财联社", "一句话摘要", "事实A")`。
5. 文件顶部 docstring（第 3 行）「报告轮 = 代码圈窗口/黑名单/特别关注词 + 主 agent 三段式成文」改成「…主 agent 两段式成文」（去掉「特别关注词」「三段式」）。

### 任务 6：验证 + 提交

1. `cd /Users/llianc62/ws/NewsRadar && .venv/bin/python -m pytest tests/test_notifier_weixin.py -q` 全绿、无 skip。
2. `.venv/bin/python -m pytest -q` 全量跑一遍。注意：`tests/test_agent_tools.py` 有 2 个既有失败（MCP stdio 用例因 shell PATH 无 `python` 抛 `FileNotFoundError`），与本次改动无关、在未改动 master 上同样失败——报告里照实说明，不要当成回归。
3. 提交到你的 workspace 分支，commit message 说明改动。不要开 PR、不要合并，把 diff 和测试结果报回来。

## 交付自查

- 每条全局约束都有对应任务（时间表不变、不加日报、只删微信特别关注、全量取数、不改 `_render_item`）。
- `_special_word_lines` 确认无调用方后删除。
- 测试没有 skip、没有被注释掉、断言不是恒真。
