# 微信定时推送 agent 内部自动化重构 — 实施文档

> **历史文档**：已被 `docs/specs/2026-12-09-agent-automation-task-weixin-mcp.md` 取代（item 42 → item 45），本文件仅作历史记录。


一句话目标：把微信定时推送从"外部拼巨型 prompt 调 chat"重构为"agent 内部定时任务 + 工具调用"，报告 prompt 不再以 user 身份落库。方案与取舍全文见 `docs/specs/2026-12-09-weixin-notify-agent-task.md`（两份文档一起读，以设计文档为准）。

## 全局约束（逐条照抄，不得偏离）

- 报告指令与原料**不落库、不进聊天室、不以 user 类型保存**：原料以 tool result 身份进上下文，报告回复作为 assistant 消息落专属"定时报告"会话。
- 确定性逻辑全在代码：定点计算、周末跳过、窗口计算、LIMIT、黑名单、材料预算、分片。模型只做汇总与成文。
- `TaskScheduler` 不动（crawl/sync 留存）；`main.py` 的 `_register_weixin_notify` 整段删除；`WeixinNewsNotifier.run`/`_build_report_prompt`/pre-save 删除；`notify_window`、`_report_header`、`_render_item` 保留。
- `search_news`：limit 默认 30、上限 100（db 钳制 + MCP 钳制 + 向量通道 SQL 三处同步）、新增 offset/total/next_offset、新增 start/end（hour 粒度）、新增 entity 通道（零命中自动降级语义，mode 标注）；独立 `get_entity_news` MCP 工具删除，db 方法保留。
- `get_incremental_news(start, end, max_items=500)`：预渲染纯文本（`_render_item` 同款），尾注"共 X 条"，预算截断注明覆盖度；只在报告 agent 白名单注册。
- `push_weixin_text(text)`：builtin 工具，包 `channel.notify_text`（分片在内）；channel 未注入时返回明确错误文本。
- `_flatten_items`：新闻条目补 key_facts（"；"连接）与 event_type 标注，summary 截断 300→500；`MAX_LEN` 16384→24576。
- 报告 agent：内置定义、tools 白名单 `["get_incremental_news", "push_weixin_text"]`、model `quick`、专属"定时报告"会话、不占 `default_lock`、不触发记忆提炼（不 poke extractor）。
- Agent.md 四点优化 + 报告 agent 独立 system prompt（内容要求见设计文档第 6 节）。
- 每任务一个 commit（测试先行：写失败测试→跑→最小实现→跑过→commit）；全程不使用 `--model` 指定；完成后开 PR 并自行跟进 checks 与评审意见。

## 任务分解

### T0 准备

1. 把 `docs/specs/2026-12-09-weixin-notify-agent-task.md` 与本文件从主 checkout（`/Users/llianc62/ws/NewsRadar/docs/`）复制进你的 worktree，作为首个 commit（沿用 de5e448 模式）。
2. 跑 `uv run pytest -q` 记录基线（记录失败/通过数）。

### T1 定时纯函数搬家（agent/tasks.py）

1. 新建 `agent/tasks.py`：把 `daemon.py:47` 的 `_parse_times` 与 `next_trigger` 原样挪入（含 docstring），daemon.py 改为 `from agent.tasks import _parse_times, next_trigger`，行为零变化。
2. 测试：把 daemon 测试里对这两个函数的用例改指向 `agent/tasks.py`（或加等价新用例），跑 `uv run pytest -q tests/test_daemon.py`（文件名以仓库实际为准，先 `ls tests/` 确认）。commit。

### T2 AgentTaskSpec 与 AgentDefinition.tasks（agent/data.py）

1. `agent/data.py` 新增：

```python
@dataclass
class AgentTaskSpec:
    name: str
    times: list[str]                # ["09:00", "12:00", "20:00"]
    instruction: str                 # 模板，含 {label} {start} {end} 占位
    weekdays_only: bool = True
    model: str = "quick"
    session_title: str = "定时报告"
```

2. `AgentDefinition` 增加字段 `tasks: list[AgentTaskSpec] = field(default_factory=list)`。
3. 测试：构造带 tasks 的 AgentDefinition 断言字段；默认定义 tasks 为空不触发装配。commit。

### T3 AgentTaskRunner（agent/tasks.py）

1. 实现 `AgentTaskRunner(spec, agent_getter, db, timezone)`：
   - `async def start()`：循环 `next_trigger(get_configured_time(tz), spec.times)` 睡到定点，`shutdown_event` 可打断；忙标志置位期间跳过本次。
   - `async def _fire()`：`weekdays_only and now.weekday() >= 5` 直接返回；`start, end = notify_window(now, spec.times, spec.weekdays_only)`（`from news.notifier import notify_window`，注释：当前唯一消费者是报告任务，多任务时再抽公共层）；`instruction = spec.instruction.format(label=…, start=start.strftime("%Y-%m-%d %H:%M"), end=…)`；`await agent.chat_stream(instruction, session_id=str(sid), model_name=spec.model)` 全量消费，异常 `logger.exception` 后吞掉（下一定点继续）。
   - 会话定位：`ensure_task_session(db, title)`——按 title 查现有会话（新增 db 方法 `get_session_by_title`，精确匹配、取最新一条），无则 `create_agent_session(title)`。查不到命中多行取 `id` 最大。
   - 不 poke extractor、不持 `factory.default_lock`。
2. 装配：`agent/factory.py` 的 `build()` 里 `if defn.tasks: for spec in defn.tasks: runner = AgentTaskRunner(...); self._task_runners.append(runner)`；factory 增加 `async def start_task_runners()` 与 `async def stop_task_runners()`（freeze/rebuild 路径调用 stop）。agent 冻结钩子接 stop：`rebuild_default_agent` 只管默认助手，报告 agent 的 runner 由 factory 持有并在 `stop_task_runners` 统一取消——报告 agent 不走 rebuild，常驻即可。
3. 测试：fake agent/db 下 fire 渲染出的指令含正确窗口字符串；weekend 跳过；忙时跳过；连续两次 fire 会话复用同一 id。commit。

### T4 报告 agent 定义 + push 工具 + main 接线

1. `agent/factory.py` 新增内置定义 `report_assistant_definition()`：`AgentDefinition(id="report-assistant", name="定时报告", system_prompt=<读 agent/ReportAgent.md>, tools=["get_incremental_news", "push_weixin_text"], tasks=[<由 config 生成>])`；`from_config(cfg)` 生成 `AgentTaskSpec`：times 取 `cfg["weixin"]["notifier"]["times"]`，weekdays_only、model（`cfg["weixin"]["notifier"]["model"]`）照 config，instruction 模板：

```
执行微信定时推送（{label}）：时间窗 {start} – {end}。
调用 get_incremental_news 拉取该窗口增量原料，按你的系统提示词要求汇总成报告，
再用 push_weixin_text 推送最终报告全文。窗口内无增量则简短说明后结束，不要推送。
```

label 由 runner 按 `times` 中的当前定点生成（"早报/午报/晚报"按 09:00/12:00/20:00 映射，其他定点用 `HH:MM 推送`）。
2. `push_weixin_text`：在 factory 侧构造（需要 channel 引用）：`factory.set_weixin_channel(channel)` 存引用；工具实现读 `factory.weixin_channel`，None 时返回 `[Error] 微信通道未注入`；正常 `await channel.notify_text(text)` 后返回 `已推送（分片自动处理）`；IlinkError 等异常返回 `[Error] 发送失败: {exc}`（不 raise，让 agent 轮内可见）。工具注册进 builtin registry（agent/tools/tools.py 的 setup_builtin_tools 增加一个工厂函数 `make_push_tool(channel_getter)`，由 factory 在 build 报告 agent 时注入 registry 或直接挂 tools——以 registry 现有模式为准，保持与 get_weather 等一致的结构）。
3. `main.py`：删除 `_register_weixin_notify`（:71-89）及其调用点；在 weixin channel 创建完成后调用 `agent_factory.set_weixin_channel(channel)`；启动序列中 factory 构建报告 agent（若 `cfg weixin.notifier enabled and times` 才构建）并 `await agent_factory.start_task_runners()`；shutdown 路径 `stop_task_runners()`。
4. `agent/ReportAgent.md` 新建（system prompt）：按设计文档第 6 节写全：两段式（大事件归纳覆盖各主要方向 + 全局视角总结）、纯文本无 markdown、不超指令给出的长度上限、首行报告头 `【定时报告】{label} · {start} – {end} · N 条`（N 取原料尾注条数）、无增量简短说明、推送失败如实说明、单轮内最多两次工具调用（拉料一次、推送一次）。
5. 测试：definition from_config 生成正确 spec；push 工具 channel 未注入/注入/异常三态；main 启动序用现有 test_main_daemon 模式改写（断言 task runner 装配，替代原 WeixinNotify 注册断言 :184-229）。commit（可拆两个）。

### T5 get_incremental_news（agent/mcp/news_server.py）

1. 新增 `@mcp.tool()` `get_incremental_news(start: str, end: str, max_items: int = 500) -> str`：`_db.get_news_in_window(start, end, min(max_items, 500), source_id_blacklist=config 读取 notification.black_list, include_distilled=True)`（黑名单从 config 读，news_server 已有 init_db/config 路径，若无则加 `load_config` 惰性读取）。渲染：`from news.notifier import _render_item` 逐条拼行；头两行 `【定时报告】原料 · {start} – {end}`；尾注 `共 {len(items)} 条`；字符预算 120_000，超出时按 heat 顺序截断并改尾注 `共 X 条，已按热度取前 Y 条全量材料，其余未提炼仅标题`（未提炼仅标题行本来就短，截断只发生在蒸馏条目过多时）。返回纯文本（非 JSON）。
2. 测试：mock db 返回构造 items，断言纯文本格式、条数尾注、预算截断行为（超预算样本）、max_items 钳制。commit。

### T6 search_news 升级 + 删 get_entity_news 工具

1. `storage/postgres.py` `search_news`：签名加 `offset: int = 0`；limit 钳 `max(1, min(limit, 100))`；向量通道 SQL `LIMIT 50` → `LIMIT 100`；词面通道同放开；返回 `{"mode":…, "total": len(候选集), "next_offset": offset+limit if offset+limit < total else None, "items": …}`。窗口参数 `start`/`end`（`YYYY-MM-DD HH:MM` 字符串）：双通道 SQL 加 `COALESCE(a.published_at, a.created_at) >= %s AND < %s`（空串不加），与 days 并存取交集。
2. `get_entity_news`（db 方法）签名扩展：`days, limit≤100, offset`，返回结构对齐（items + total + next_offset）。
3. `agent/mcp/news_server.py` `search_news`：新参数 `entity: str = "", start: str = "", end: str = "", limit: int = 30, offset: int = 0`；entity 非空 → 调 `db.get_entity_news`（entity.strip()），items 为空 → 继续语义双通道并在 `mode` 前缀 `entity-fallback-`；entity 为空 → 原行为。删除 `@mcp.tool() get_entity_news` 整个工具（db 方法保留）。
4. `agent/factory.py` LEVEL_MAP 删除 `get_entity_news` 条目。
5. 测试：offset/total/next_offset；entity 通道命中/零命中降级 mode 标注；start/end 窗口条件；limit 钳 100；get_entity_news 工具从 MCP 清单消失。commit。

### T7 _flatten_items 保真 + MAX_LEN（agent/executor.py）

1. `_flatten_items`：summary/description 截断 `[:300]` → `[:500]`；条目含 `key_facts`（非空 list）时追加一行 `   关键事实: {'；'.join(str(f) for f in item['key_facts'][:6])}`（超 400 字符截断）；条目含 `event_type` 时在标题行尾追加 `（{event_type}）`。无这些字段的条目输出与旧版一致。
2. `MAX_LEN = 16384` → `24576`（executor.py:40）。
3. 测试：含 key_facts 条目断言新行；500 截断断言；无字段条目回归断言；_normalize_tool_result 截断标记用例里若硬编码 16384 同步改 24576。commit。

### T8 Agent.md 优化

按设计文档第 6 节四点改写 `agent/Agent.md`：
1. 工作流程段并入 entity 参数用法（"问具体公司/人物传 entity 规范名，零命中自动降级语义搜索"）与 get_market_summary 一句场景。
2. 新增小节"截断应对"：见 `[截断: …]` 必须收窄或 offset 翻页，禁止假装完整。
3. search_news 段加宽泛词纪律一句。
4. 核心原则 2 改为"时效性/事实性问题必须先检索，纯常识或观点问题可直接回答"。
commit。

### T9 清理与全量验证

1. 删除 `news/notifier.py` 的 `WeixinNewsNotifier`、`_build_report_prompt`、`_EXECUTOR_ERROR_PREFIX` 相关分支（保留 `notify_window`/`_report_header`/`_render_item`/`_fallback_list` 若 T5 复用则保留 `_fallback_list` 否则删）；同步 docstring。
2. 重写 `tests/test_notifier_weixin.py`：WeixinNewsNotifier 用例删除，改为保留函数（notify_window/_render_item）的用例 + T5 工具用例（若放这里）+ runner 用例（若放这里，文件名可拆 `tests/test_agent_tasks.py`）。
3. `uv run pytest -q` 全量通过；与 T0 基线对照，说明差异。
4. `uv run python -c "import main"` 冒烟（或项目等价冒烟方式）；`git grep -n "WeixinNotify\|_register_weixin_notify\|WeixinNewsNotifier"` 确认无残留引用（测试文件里允许作为历史命名出现的话需同步改名）。
5. commit + 开 PR（feature 分支），描述里列五块改动与验证结果。报告要求：列出每个任务的 commit、全量测试结果、冒烟结果、未验证项与遗留风险（按主人编码准则的交付格式）。

## 执行中疑问处理

与本清单类型/签名对不上的地方（如 db 层现有签名与上文不符、registry 注入模式不同）：按设计文档意图选最小改动方案并在 PR 描述里标注"实施时定"点；拿不准的用 `orchestration send --to dispatch:<自己id>` 问协调者，不要自行扩大范围。
