# 微信定时推送 agent 内部自动化重构 — 技术设计文档

> **历史文档**：已被 `docs/specs/2026-12-09-agent-automation-task-weixin-mcp.md` 取代（item 42 → item 45），本文件仅作历史记录。


日期：2026-12-09 · item 42 · 状态：主人已批准范围（五块）

## 1. 背景与痛点

现状链路：`TaskScheduler` 定点触发 → `WeixinNewsNotifier.run`（news/notifier.py:569）把最多 500 条原料拼进巨型 prompt → 以 user 角色落库主会话（pre-save，notifier.py:604）→ 主会话常驻 `default_agent.chat_stream` 报告轮 → `channel.notify_text` 发送。

痛点（均为实测/核查结论）：

1. 报告指令以 user 身份落库，聊天室出现 60k–264k 字符的"用户输入"（DB 实测 msg 350 = 264,323 字符）；作为 raw turn 每轮重复计费（item 38），记忆提炼把新闻原料当"用户:"材料总结。
2. 报告轮持 `factory.default_lock` 约 1 分钟，web/微信轮次排队。
3. 报告轮跑在主会话 64k–90k token 前缀上；且"相关记忆"块在历史之前每轮变化，DeepSeek 缓存前缀必 miss。
4. 发送失败静默：`run` 把异常包成 `success=False` 返回，定时路径无人消费，唯一痕迹是终端 print（item 41 的 -2 连败数日无告警）。

根因定性（主人已定）：定时任务在 agent 外部，外部对 `chat` 的调用一律被当成用户输入，才导致调用链纠缠。应做成 agent 内部自动化任务。

## 2. 目标与非目标

**目标**

1. 定时推送成为 agent 的功能：任务 spec 挂在 `AgentDefinition` 上，agent 拉起时加载定时组件；`TaskScheduler` 退回 app 粘合剂（crawl/sync 留在那）。
2. 报告 agent 专属：轻量前缀、专属"定时报告"会话、工具白名单、不占跨端锁。
3. 原料以 tool result 身份进上下文：不落库、不进聊天室、完成后被已完成轮投影自然丢弃。
4. 工具层升级（见第 6 节）：`get_incremental_news` 薄工具、`search_news` 升级并吞并 `get_entity_news`、`_flatten_items` 保真、Agent.md 优化。

**非目标（本期不做，已向主人声明）**

- 后台管理面板、spec 存 DB、错过触发的补跑（本期 spec 先来自 config；面板是后续加的前端）。
- 不动 TaskScheduler 的 crawl/sync；不动邮箱推送；不动 weixin 收发传输链路（item 41 的 sendmessage -2 另行处理）。
- 不清理主会话存量报告 user 行（新报告不再产生即可）。

## 3. 总体结构

```mermaid
sequenceDiagram
  participant T as AgentTaskRunner (agent/tasks.py)
  participant A as 报告 agent (专属)
  participant M as MCP news_server
  participant W as push_weixin_text (builtin)
  T->>T: 定点醒 (times 来自 config weixin.notifier)
  T->>T: 周末跳过 + notify_window 算窗口 (代码)
  T->>A: 渲染一行任务指令 (含 start/end)
  A->>M: get_incremental_news(start, end)
  M-->>A: 预渲染纯文本原料 (服务端 _render_item 同款)
  A->>A: 汇总报告 (两段式)
  A->>W: push_weixin_text(报告文本)
  W-->>A: 成功/失败文本 (轮内可见)
  A-->>T: 最终回复 (assistant 消息落"定时报告"会话)
```

组件归属：

- `agent/data.py`：新增 `AgentTaskSpec` dataclass；`AgentDefinition.tasks: list[AgentTaskSpec]`。
- `agent/tasks.py`（新模块）：`AgentTaskRunner`——定时循环（复用 `daemon.py` 挪来的 `next_trigger`/`_parse_times` 纯函数）、忙时跳过、fire 时代码算窗口并渲染指令。
- `agent/factory.py`：报告 agent 内置定义（tools 白名单 `["get_incremental_news", "push_weixin_text"]`）；`build()` 装配 tasks 非空的 agent。
- `agent/mcp/news_server.py`：新增 `get_incremental_news`；`search_news` 升级；删 `get_entity_news` 工具。
- `agent/tools/`：新增 `push_weixin_text`（包 `channel.notify_text`，分片在内）。
- `agent/executor.py`：`_flatten_items` 保真 + `MAX_LEN` 16384→24576。
- `agent/Agent.md` 优化；新增报告 agent 专属 system prompt。
- 删除：`main.py` 的 `_register_weixin_notify`（:71-89）；`WeixinNewsNotifier.run`/`_build_report_prompt`/pre-save（news/notifier.py:522-681 主体）。保留复用：`notify_window`（:476）、`_report_header`（:499）、`_render_item`（:504）。

## 4. 备选与取舍（全部主人已定，除标注外）

1. 最小修补（删 pre-save + 收尾删 ctx user 行）vs 结构重构 → 选重构：补丁路线留着只是备选。
2. 报告轮跑主会话常驻 agent vs 专属报告 agent → 专属：主会话前缀多步重复计费（约 3 倍）、锁竞争、主会话污染全部消失。
3. 定时留在 TaskScheduler vs agent 自有组件 → 自有组件：TaskScheduler 是功能粘合剂，不是功能设计。
4. `get_incremental_news` 独立 vs 并入 search_news（query 为空的窗口全量模式）→ 独立：查询形态（全量 heat 序 vs 相关度）、返回形态（预渲染纯文本 vs JSON 行）、归属（报告 agent 白名单 vs 普通助手）三处不同；且报告分页有重传爆炸（10 页累计约 145 万字符，且上下文守卫第 3-4 页即拒）。
5. `search_news` 与 `get_entity_news` 合并 → 做：同返回形态、同意图族、零命中自动降级语义通道（mode 标注），真减一个工具。
6. 展平全局放宽 vs 保真 + 可见条数 → 保真：新闻条目补 key_facts/event_type、summary 截断 300→500、`MAX_LEN` 16k→24k；兜底语义与截断标记不变。

## 5. 边界与错误处理

- fire 时 channel 未就绪：`push_weixin_text` 返回错误文本，agent 轮内可见；runner 侧落 `logging.warning`（不再静默）。
- 窗口无增量：指令明确"说明后跳过，不推送"。
- runner 忙时跳过本次触发（与 TaskScheduler 锁语义一致）；错过不补跑，窗口按上一定点回溯天然不丢新闻。
- agent freeze/rebuild 时取消定时任务协程、重建重挂。
- 超大窗口（跨周末 500 条）：`get_incremental_news` 材料预算——预渲染行 + max_items=500 + 报告 agent 专用工具结果上限 120k 字符（预算公式天然再收窄到约 90k），超预算按 heat 截断并在尾注注明"共 X 条，已按热度取前 Y 条全量材料"。
- LLM 中途失败：无降级纯列表直发（主人已接受），失败在报告会话与日志可见，下个定点窗口自动回溯。
- 归档判空边界：报告轮不再进主会话，主会话归档逻辑（agent/agent.py:300）不动；报告会话轮转走现有"新建会话"归档路径。
- 翻页重传边界（跨轮天然安全，已核实）：`_build_llm_messages` 对已完成轮投影丢弃 tool result（executor.py:285），现有 load-more 协议即此模式；报告单发不翻页。

## 6. 工具层设计

**get_incremental_news(start, end, max_items=500)**（新增，news_server.py）
包 `db.get_news_in_window`（storage/postgres.py:1679，黑名单下推/LIMIT/heat 序/提炼水合全现成）；服务端用 `_render_item` 同款格式预渲染纯文本（未提炼条目仅标题行），尾注"共 X 条"；超预算按 heat 截断注明覆盖度。纯文本不是合法 JSON，绕过 `_flatten_items` 字段剥离；整体截断由报告 agent 专用上限（120k）承接。只在报告 agent 白名单注册，普通助手不可见。

**search_news 升级**（MCP + db）
- limit 默认 10→30，钳制 50→100（db 层钳制 + MCP 层钳制 + 向量通道 SQL 硬编码 LIMIT 50 三处同步放开）。
- 新增 `offset` 翻页：返回加 `total` + `next_offset`（形态对齐 get_hot_topics）。
- 新增 `start`/`end`（`YYYY-MM-DD HH:MM`，hour/minute 粒度）时间窗：双通道 SQL 与水合统一加窗口条件，与 days 并存（都传时取交集）。
- 新增 `entity` 参数：非空走实体索引通道（`db.get_entity_news`，INNER 提炼表精确召回）；零命中自动降级语义双通道，`mode` 标注（如 `"entity-fallback-semantic"`）。
- 删除独立 `get_entity_news` MCP 工具（db 方法保留为实体通道实现）。

**_flatten_items / _normalize_tool_result 保真**（executor.py:78/:695）
- 新闻条目补 `key_facts` 一行（"；"连接）与 `event_type` 行内标注；无该字段的条目走原逻辑。
- summary/description 截断 300→500。
- `MAX_LEN = 16384 → 24576`（保真后每条约 850 字符，16k 只见约 19 条，24k 约 28 条；预算感知公式仍按剩余 token 收口）。

**Agent.md 优化（四点，范围已定）**
1. get_entity_news 场景指引改写为 search_news 的 entity 参数用法（具体公司/人物传规范实体名，零命中自动降级）；get_market_summary 补一句场景。
2. 截断标记应对纪律：见 `[截断: …]` 必须收窄（days/event_type/start/end）或翻页（offset），禁止假装完整。
3. search_news 宽泛词纪律：宽泛话题先收窄或改用 get_hot_topics，不要顶格拉。
4. 「必须先搜索再回答」改为「时效性/事实性问题必须先检索，纯常识或观点问题可直接回答」。
报告 agent 的 system prompt 独立新文件（不走 Agent.md）：两段式报告要求、纯文本无 markdown、长度上限由指令传入、首行报告头格式、无增量说明后结束、推送失败如实说明。

## 7. 风险与遗留

- channel 注入顺序：`WeixinChannel` 构造需要 `agent_factory`，而报告 agent 的 push 工具需要 channel——用 `factory.set_weixin_channel(channel)` 后置注入 + 工具闭包调用时读取，None 时返回明确错误（实施时定：注入点在 main 启动序 channel 创建之后、首个定点之前）。
- 报告会话历史积累：会话内压缩机制已有；轮转策略（何时归档重建）实施时定，先不轮转（观察压缩水位）。
- `MAX_LEN` 提高影响所有工具结果的可见条数：全量测试覆盖；截断标记自愈纪律已写入提示词。
- 两套调度并存的边界已写清：TaskScheduler=app 粘合剂（crawl/sync），AgentTaskRunner=agent 功能；`_parse_times`/`next_trigger` 搬到 agent/tasks.py 后 daemon.py 反向引用，单一实现。
- 提示词具体措辞：实施时定稿（范围与要点已定）。

## 8. 决策标注

第 4 节六项取舍、第 2 节目标与非目标、第 6 节工具层全部规格：主人已定（2026-12-08/09 chat 讨论定稿，见 item 42 评论链）。第 7 节四项标注"实施时定"。
