# 短设计：报告轮不落库（weixin-report ephemeral）

2026-12-10 · item 53 · 规模：小改（短设计，无 builder check）

## 意图（主人已定 2026-12-10）

微信定时报告轮（09:00/12:00/20:00，weixin-report）**不进主会话、不落库，唯一输出是微信推送**。指令、中间回复、确认、报告全文都不产生任何 agent_messages 行。

现状与意图的差距：指令以 `REPORT_PREFIX` 前缀的 user 消息落库（agent/tasks.py:139-142）；assistant 回复经 MemoryHook 落库（agent/memory.py:198-219，executor.py:500 `_finalize` 调 `memory.save`）——主会话对话记录被机器轮刷屏。

**承诺对照（反转点，主人点名）**：2026-12-09 spec（docs/specs/2026-12-09-agent-automation-task-weixin-mcp.md）曾定"任务轮在主会话执行、web 聊天室都可见""指令以 user 消息落库"。本次主人明确推翻该呈现方式；"任务轮用 default agent 实例、持 default_lock 排队"的执行架构不变。

## 非目标 / anti-goals

- 不改推送链路：spec 文件（agent/weixin_report.md）、MCP weixin_notify、定点循环、notify_window 均不动。
- 不改 web/微信真人轮的持久化行为（anti-goal：真人轮任何持久化行为变化即失败）。
- anti-goal：报告轮泄漏任何行进 agent_messages（含失败轮）。

## 方案（改动点，每项含陷阱说明）

1. **删指令落库**：删除 agent/tasks.py:139-142 的 `save_agent_message(user)` 调用。`chat_stream(instruction)` 原样传指令——ctx 内存内有 user 轮，模型可见，不进 DB。
2. **persist 开关**：`chat`/`chat_stream`（agent/agent.py:211/229）增加关键字参数 `persist: bool = True`，透传进 ctx；`_fire` 调 `chat_stream` 时传 `persist=False`。**ctx 复用路径必须同步刷新 persist（CTO 评审补充）**：default agent 是跨轮复用同一 ctx 的常驻实例，而 `_get_or_create_ctx` 复用分支（agent/agent.py:143-148）现只刷新 user_input/model_name/running_mode 三个字段——若只在首次创建时设置，报告轮把 ctx.persist 置 False 后，下一个真人轮复用 ctx 继承 False，真人回复静默不落库，正中 anti-goal；且新建 agent 的测试不走复用路径，很难抓到。
3. **MemoryHook.save 跳写但推进水位（关键陷阱）**：agent/memory.py:198 `save()` 在 `ctx.persist=False` 时跳过 `save_agent_message`，**但 `_saved_up_to` 水位必须照常推进到 len(ctx.messages)**——若只跳写不推进，下一真人轮的 save 会把报告轮的 assistant 行当 delta 补写进库，改造失效。
4. **REPORT_PREFIX 死代码清理**：指令行不再产生后，`REPORT_PREFIX`（agent/agent.py:251）无生产者；`archive_title` 的 exclude_prefix 分支（agent/agent.py:322-325）随之死亡。选边：连常量、排除分支、tasks.py 里的前缀拼接一起删（与 get_session_by_title 死代码删除同款纪律），相关用例同步删除。
5. **失败轮留痕**：`_fire` 对 merged 含 `[Error]` 的 logger.warning 保留（daemon 日志可查）；报告内容不落底、失败即失——主人已知的边界，接受。
6. **记忆提炼零改动**：无报告行落库后，"报告轮进长期记忆"议题自然消失（item 49 的"不过滤"决策随本轮失效）；提炼逻辑不动。

## 不变项

ephemeral 轮仍持 `factory.default_lock` 与真人轮排队；锁内仍重置 `running_mode = "normal"`；runner busy 标志、主会话未激活跳过、时区/窗口计算全部不变。

**内存语义说明（CTO 评审补充，防误读）**：ctx 跨轮复用，报告轮的指令与材料会留在内存 ctx.messages 里、由 compress 收口带入后续真人轮——这是 12-09 已接受的上下文成本现状。"不落库"指 agent_messages 零新增行，不等于"轮后内存即无痕"。

## 测试意图

- 报告轮 fire 完成后，主会话 agent_messages 零新增行（user/assistant 皆无）。
- 报告轮之后紧跟一真人轮，真人轮的 save 不补写报告轮的任何行（钉住水位推进，防 delta 泄漏）。
- **同一 agent 实例先跑 ephemeral 报告轮、再跑真人轮，真人轮 user/assistant 行都正常落库（钉住复用路径的 persist 刷新，防标志继承泄漏）。**
- `archive_title` 在无前缀消息的会话上行为不变；REPORT_PREFIX 及排除分支删除后相关测试同步。
- web/微信真人轮持久化回归不变（现有用例全绿）。

## 文档同步

docs/specs/2026-12-09-agent-automation-task-weixin-mcp.md 中"聊天室可见""指令预存（REPORT_PREFIX user 落库）""失败轮孤儿行属预期"三条随本改造更新。
