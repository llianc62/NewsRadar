# 微信定时推送重构：spec 驱动的 default agent 自动化任务 + push MCP 工具 — 技术设计文档

日期：2026-12-09 · item 45 · 状态：待 CTO 评审 → 主人批准
取代 `docs/specs/2026-12-09-weixin-notify-agent-task.md`（item 42 落地版）：其"独立报告 agent + 专属定时报告会话"路线已被主人 2026-12-09 推翻，本文按新方向重写；该文档中"原料以 tool result 进上下文、agent 内部定时组件"等结论继续有效并被继承。

## 1. 背景与痛点

item 42 落地的现状：`report_assistant_definition`（agent/factory.py:129）构建了独立的"定时报告"agent——专属 ReportAgent.md 提示词、专属 short 记忆、专属"定时报告"会话；任务 spec 由 `report_task_from_config` 从 `config.yaml` 的 `weixin.notifier` 硬拼，指令是写死的 `REPORT_TASK_INSTRUCTION`。

主人 2026-12-09 纠偏（定稿方向）：

1. **agent 即 bot**。唯一常驻的是 default agent（主会话），自动化任务是**指派给 agent 的 spec 数据**——执行时刻/周期 + 工作内容指令。管理后台创建任务、指派 agent 的模型是终态；本期先以 `agent/weixin_report.md` 文件承载首例 spec（管理后台与 agent 定义入库是后续待办，另立 item 46）。
2. **任务轮在主会话执行**，不再有报告 agent 与任务会话：微信推送、web 聊天室都可见，与最初"主会话常驻 default agent 负责推送"的设计一致。
3. **push 一步到位落 MCP tool**：推送工具（现名 `push_weixin_text`，主人 2026-12-09 定稿更名 `weixin_notify`）从 factory 闭包注入改为 MCP 命名空间，任何 agent 可按 spec 调用；同一实现**预留程序调用接口**，daemon/web 代码的通知需求可直调。
4. `config.yaml` 的 `weixin.notifier` 子段退场（增量推送的时刻与指令进 spec）；weixin 通道段保留，转为 MCP server 读取的通道配置。

同时必须修 item 44：`get_incremental_news` 服务端 120k 预算（news_server.py `_INCREMENTAL_BUDGET`）被 executor 全局 `MAX_LEN=24576` 先截掉四分之三——cap 在 `_execute_tool_calls` 循环里计算（executor.py:561-565，`cap = MAX_LEN` 后与预算取 min 传入 `_execute_tool`），09:00 首跑实测只到约 42 条原料、覆盖度尾注丢失。注意 `_execute_tool` 里 `cap is None` 的兜底分支（executor.py:473）**生产路径走不到**（调用方必传 cap），修改不能钉在那儿。

**回到主会话 ≠ 回到 item 42 之前的旧痛。** 旧痛的根因是"外部 notifier 把 264k 原料拼进 prompt、以 user 身份落库"：新架构里指令是装配时渲染的短 user 提示（几行、上限约 2500 字，不是 264k 原料）、原料以 tool result 身份进上下文不落库，旧痛 1/4（巨型 user 输入、发送失败静默）不会复发。旧痛 2/3（报告轮持 default_lock 约 1 分钟、主会话长前缀的缓存成本）随主会话回归而回归，主人已知情并定调为**后续优化项**（见第 7 节）。

## 2. 目标 / 非目标 / anti-goals

**目标**

1. 自动化任务抽象成型：spec = 执行时刻 + 指令模板（含汇总报告提示词）。agent 装配时解析自己的 spec、自建 `AgentTaskRunner`，后台定点执行自己的任务。
2. 首例 spec `agent/weixin_report.md` 驱动微信增量新闻定时推送，任务轮跑在 default agent 的主会话；`REPORT_PREFIX`（agent/agent.py:249）区分报告轮与真人消息的机制复用。
3. `weixin_notify`（新工具名，主人 2026-12-09 定，取代原 push_weixin_text 命名）落地为 MCP tool，承载于新开的 `agent/mcp/weixin_server.py` 子进程（主人已定选 B）；同一实现提供程序调用入口（daemon/web 代码 import 直调）。
4. 材料完整到达模型：`get_incremental_news` 结果上限提升到约 120k（per-tool 结果上限，executor 预算公式仍收口）。
5. 退场清单：`report_assistant_definition`、`report_task_from_config`、`REPORT_TASK_INSTRUCTION`、`REPORT_ASSISTANT_ID`、`_load_report_prompt`、`_full_prompt` 里的 `REPORT_ASSISTANT_ID` 特判（agent/factory.py:378-379）、`agent/ReportAgent.md`（报告格式文案并入 spec，文案需主人过目）、`agent/tools/tools.py` 的 `make_push_tool`、factory 的 `set_weixin_channel` 与 `_resolve_tools` 里 `push_weixin_text` 的特判分支（agent/factory.py:396-403）、`main.py` 的 `_setup_report_agent`、config 的 `_load_weixin_notifier_config`/`_validate_weixin_notifier`；同批更新 CLAUDE.md 与 docs/ 里描述旧机制（报告 agent、weixin.notifier、推送装配路径）的段落。

**非目标（本期不做）**

- 管理后台 web UI/CRUD、agent 定义与 spec 入库（item 46，主人已确认延后）。
- 主会话上下文压力的优化（主人定调后续优化项）。
- 手动触发入口（维持无入口，重启 daemon 生效）。
- 邮箱推送、weixin 收发传输链路的既有问题（item 41 的 -2 排查线另行推进）。

**anti-goals（技术上成立也算失败）**

- 出现第二个常驻 agent 或第二条任务会话。
- spec 仍由代码或 config 硬拼，而不是数据。
- 推送继续走 factory 闭包注入而非 MCP 命名空间。

## 3. 总体技术结构

```mermaid
flowchart LR
    A[agent/weixin_report.md<br/>spec: times + 指令模板] --> B[AgentFactory.build<br/>解析 spec → AgentTaskSpec<br/>挂 default agent]
    B --> C[AgentTaskRunner<br/>定点醒 → notify_window 算窗口<br/>渲染多行任务指令]
    C --> D[default agent<br/>主会话 chat_stream]
    D --> E[get_incremental_news<br/>MCP tool, 120k]
    E --> F[模型按 spec 提示词<br/>汇总成报告]
    F --> G[weixin_notify<br/>MCP tool · weixin_server 子进程]
    G --> H[iLink 发送到主人微信<br/>报告轮留在主会话<br/>web 端可见]
    P[daemon/web 程序代码] -.->|import 直调同一实现| G
```

三个变化点对现有骨架的映射：

- **装配侧换对象**：`AgentTaskRunner` 的定点循环与窗口计算保留，`_fire` 改主会话模式。spec 来源从 config 硬拼改为解析 `agent/weixin_report.md`；fire 时**现取** `factory.default_agent` 与 `factory.default_session_id`（主会话会被归档/重建，build 时闭包会拿到过期引用）；报告轮持 `factory.default_lock`，与 web/微信真人轮排队；**锁内显式设 `agent.running_mode = "normal"`**——default agent 是三端共享实例，web 每轮都改它的 running_mode（可传 strict，web/agent.py:253/257）并覆盖 `executor._approval_callback`（web/agent.py:408），不重置的话主人刚用 strict 聊过、下一个定点报告轮就带着上轮的审批回调以 strict 跑，`get_incremental_news`（level 2）触发审批等超时后被拒，表现为"定点跑了一分多钟但没推送"；指令先以 `REPORT_PREFIX` 前缀的 user 消息落库（web 历史能看到触发语、归档标题排除机制对得上），再跑 `chat_stream`。
- **推送换通道层**：新开 `agent/mcp/weixin_server.py` MCP 子进程（主人已定选 B），进程内注册 `weixin_notify` 工具，复用 agent/weixin.py 的 `IlinkClient`/`load_account`/`_split_message`；实现收敛为 `agent/weixin.py` 的一个推送函数，MCP 工具与程序调用共用。配套：supervisor 多进程管理、MCP client 双 server 注册、weixin_server 独立端口。
- **截断修复换 cap 语义**：executor 的工具结果 cap 从全局常量改为 per-tool 覆盖。MCP 工具元数据（name/description/inputSchema）传不到 daemon 侧，上限只能落在 executor 内的"工具名 → 结果上限"映射（`get_incremental_news` → 120_000，其余默认 24576）。**落点必须在 `_execute_tool_calls` 的 cap 计算处（executor.py:561-565，按 `tc["name"]` 取 per-tool 值再与预算取 min）**——`_execute_tool` 的 `cap is None` 兜底分支（:473）生产路径走不到，映射放那儿等于没修、且单测直调 `_execute_tool` 会假绿（item 44 原事故同款）。长上下文下预算公式天然收窄到约 90k 或更少，**属预期、不是缺陷**。验收用例必须走 `run_stream`/`_execute_tool_calls` 真实路径，断言材料实际长度 > 24576（不是只断言映射存在）；同时 `get_incremental_news` 的覆盖度说明从尾注改到**首部**——实现上先算 kept 条数再拼首行，测试断言首行含总条数、截断后仍在。

## 4. 备选与取舍

**主人已定**（不再列备选）：无报告 agent、主会话执行、push 落 MCP、程序接口预留、weixin.notifier 退场、spec 以文件承载（管理后台后续）。

**我的建议（可改）**：

1. **push 工具的部署位置**。
   - A：并入现有 MCP server 进程（news_server.py 再加一个 `@mcp.tool`）。supervisor 只管一个子进程、配置面不变；工具按 category 标注即可区分语义。
   - B：新开 `agent/mcp/weixin_server.py` 子进程，承载 `weixin_notify` 工具、自读 weixin 段配置。进程职责干净（news server 保持只读），但配套代价要认：supervisor 从单进程扩为多进程管理（start/看门狗/stop 循环化）、MCP client 工具注册从单 server 扩为双 server、weixin_server 占独立端口、config 新增 `mcp_weixin` 段（enabled/host/port，启动条件与三档行为见边界 5）。
   - **主人已定选 B**（2026-12-09）；host 收紧（127.0.0.1）对两个 server 都生效。
2. **截断修复的粒度**。
   - A（推荐）：per-tool 结果上限——只有 `get_incremental_news` 到 120k，其他工具结果仍 24576，影响面最小，普通对话行为零变化。
   - B：per-agent 上限（item 44 原修法）——default agent 的所有工具结果都放大，普通对话的工具结果也跟着变长。
   - C：全局调大 MAX_LEN——影响面最大。
   - 选 A；报告 agent 已不存在，B 的"只影响报告 agent"前提也没了。
3. **spec 文件格式**：YAML frontmatter（name/enabled/times/weekdays_only/model）+ 正文即任务指令（含汇总报告提示词——主人描述 spec 时明说提示词在 spec 里）。正文是**多行 user 提示**而非"一行指令"，配套三个修正：
   - **占位渲染不用 `str.format`**（tasks.py:125 现用 `.format(label=…)`，正文出现其他花括号如 JSON 示例会 KeyError）——改成只替换 `{label}`/`{start}`/`{end}` 三个具名占位。
   - **推送函数调 `_plain_text` 剥 markdown**（agent/weixin.py:797）再分片——notify_text 现在不剥；`_full_prompt` 的 `REPORT_ASSISTANT_ID` 特判（factory.py:378）删除后 default agent 带基座 Agent.md 的 markdown 要求（:42-47），与报告纯文本对冲，剥一道兜底。
   - **markdown 对冲主要靠轮内指令压制**（文案正文明写"纯文本、不要 markdown"），基座要求与报告要求的冲突在报告轮以指令为准。
   管理后台入库时 frontmatter 与正文字段一一对应。
4. **push 的暴露面**。news_server 的 FastMCP 构造里 `host="0.0.0.0"` 是硬编码（agent/mcp/news_server.py:99），`main()` 只覆盖 port、启动日志也写死 0.0.0.0，daemon 拉子进程只传 `--transport/--port`（agent/factory.py:471-477）——**只改 config 默认值是空操作，子进程仍绑 0.0.0.0，安全收紧会静默失效**。push 落进去意味着任何能到端口的东西都能借 bot 给主人发微信。
   - A（推荐，机制必须三层打通）：① news_server CLI 增加 `--host` 参数，`main()` 里 `mcp.settings.host` 覆盖 FastMCP 构造值，启动日志打印实际绑定地址；② `start_mcp_server` 启动参数传 host；③ config 归一化 host 默认 `127.0.0.1`（需要远程 MCP 客户端时显式配置覆盖）。验收：daemon 启动后看日志/`lsof -i :8001` 确认绑定 127.0.0.1。push 工具本身不设白名单——主人已定"任何 agent 有推送需求可直接调用"，本地信任域内全放开。
   - B：push 工具按调用方校验/加开关——MCP SSE 无身份概念，要做就得改协议面，本期不值。
   - 选 A；这是安全边界收紧，默认值变更请主人在批准时留意。
5. **`get_incremental_news` 的挂载**。它现被 `REPORT_ONLY_MCP_TOOLS`（agent/factory.py:51）排除在共享 registry 外，报告 agent 删除后它将无处挂载。
   - A（推荐）：解除排除、进共享 registry——它是只读新闻数据，所有本地 agent 可见无害；`weixin_notify` 也不设排除（同主人意图）。
   - B：default agent 显式白名单加它——多一条特殊装配路径，违背"spec 引用的工具都在共享命名空间"的方向。
   - 选 A。
6. **报告轮与记忆提炼**。报告轮进主会话后，MemoryExtractor 会把指令与报告当材料提炼成长期记忆（item 42 之前的旧痛：新闻原料进"用户材料"）。注意粒度：前缀只在指令那行 user 消息上，报告本体是 assistant 消息、无前缀——**只滤那一行不够**。
   - A（推荐）：过滤粒度是**报告轮整段**——遇到 `REPORT_PREFIX` 前缀的 user 行时，跳过该行到下一条非报告 user 行之前的全部行（指令 + 报告本体 + 将来的中间行），在消费侧（`get_session_messages_since` 之后）按轮切。
   - B：只滤指令行——报告本体照样进提炼批次（提炼提示词明确要求长文本无论出自谁都提炼），目标达不到。
   - 选 A。

## 5. 技术上下文（衔接点）

| 现有件 | 位置 | 变化 |
|---|---|---|
| `AgentTaskSpec` | agent/data.py:244 | 字段保留；`session_title` 成为死字段（解析器不再设置，主会话由 `ensure_default_agent` 定位） |
| `AgentTaskRunner`/`_fire`/`notify_window` | agent/tasks.py | 定点循环/窗口计算不动；`_fire` 改主会话模式：fire 时现取 default agent 与主会话 id、持 default_lock、指令预存（REPORT_PREFIX 前缀） |
| `REPORT_ONLY_MCP_TOOLS` 排除表 | agent/factory.py:51 | 删除 `get_incremental_news` 排除，进共享 registry |
| `default_assistant_definition` | agent/factory.py | 保持无参纯函数（web/agent.py:339 与 agent/weixin.py:674,677 复用）；spec 解析放 factory 侧装配，只有主会话构建装配任务 |
| `report_assistant_definition`/`report_task_from_config`/`REPORT_TASK_INSTRUCTION` | agent/factory.py:97-141 | 删除 |
| `_setup_report_agent`/`set_weixin_channel` 注入 | main.py:71,161 | 删除；启动日志改为任务 runner 拉起时自报 |
| `make_push_tool`/`_resolve_tools` 特判 | agent/tools/tools.py:103、agent/factory.py:396-403 | 删除 |
| `weixin_server.py`（新） | agent/mcp/ | 新 MCP server 子进程：注册 `weixin_notify` 工具，调 `agent/weixin.py` 的推送函数，自读 weixin 段（含 enabled 开关），独立端口，host 默认 127.0.0.1 |
| 推送函数（新） | agent/weixin.py | 从 `WeixinChannel.notify_text` 抽出：现读 account file → 建 `IlinkClient` → `_split_message` 分片发送；MCP 工具与程序调用共用 |
| executor cap | agent/executor.py:561-565（`_execute_tool_calls`） | "工具名 → 结果上限"映射按 `tc["name"]` 取（get_incremental_news → 120_000），`cap = min(该值 or MAX_LEN, 预算公式)`；:473 的兜底分支生产走不到，不改 |
| `get_incremental_news` | agent/mcp/news_server.py:310 | 覆盖度说明从尾注移到首部（先算 kept 再拼首行） |
| supervisor/MCP client | agent/mcp/supervisor.py、factory.py:471-477,179,245-257 | 多进程管理（start/看门狗/stop 循环化）；`start_mcp_server` 模块名参数化（现硬编码 `-m agent.mcp.news_server`，factory.py:473），`--host/--port` 随模块一并传；client 双 server 双连接，`close()` 双关（`self._mcp_client` 现是单连接字段）；每个 server 注册失败沿用显式失败（3 次失败 RuntimeError 拒启，factory.py:239-242），**不做失败降级启动** |
| `REPORT_PREFIX`/`ensure_default_agent` | agent/agent.py:249,:280 | 复用；`_fire` 用它预存指令行 |
| MemoryExtractor | agent/memory.py | 报告轮整段过滤：`REPORT_PREFIX` user 行起到下一条非报告 user 行止 |
| LEVEL_MAP | agent/factory.py:40 | 加 `weixin_notify: 1`（全模式免审批，理由见边界 9） |
| MCP host 三层打通 | news_server.py:99,422、weixin_server.py（新）、factory.py:471-477、config.py | 两个 server 都加 `--host`、`mcp.settings.host` 覆盖、`start_mcp_server` 传参、config 默认 `127.0.0.1`、启动日志打实际绑定 |
| `weixin.notifier` 配置 | config.py:351,385 + config.yaml | 删除子段与校验；weixin 通道段保留（account_file/allow_from/max_message_chars），MCP server 读它 |
| `agent/ReportAgent.md` | agent/ | 删除；报告格式文案并入 weixin_report.md 正文 |

测试面：test_agent_factory（报告 agent 定义删除、make_push_tool/_resolve_tools 特判删除、LEVEL_MAP 新条目、spec 解析在 factory 侧且 model 档位校验、MCP client 双 server 注册）、test_agent_tasks（spec 解析含 enabled/缺失/坏文件、具名占位渲染对正文花括号免疫、主会话 fire、fire 重置 running_mode=normal（strict 轮之后定点仍推送）、rebuild 沿用缓存 spec）、executor per-tool cap（走 `run_stream`/`_execute_tool_calls` 真实路径、断言材料实际长度 > 24576）、test_config（notifier 子段删除、mcp host 默认 127.0.0.1、mcp_weixin 新段与三档启动行为：微信关不拉进程不注册、MCP 层关 weixin_server 照常、双开双注册）、supervisor 多进程管理（weixin_server 启动/崩溃重启/关停）、test_agent_tools（make_push_tool 删除）、test_weixin（推送函数调 `_plain_text` 剥 markdown、读 weixin.enabled）、weixin_notify MCP 工具、MemoryExtractor 报告轮整段过滤、两个 server 的 `--host` 参数与启动日志实际绑定。

## 6. 边界与错误处理

1. **push 失败**：MCP 工具保留现语义——失败不 raise，返回 `[Error]` 文本让 agent 轮内可见、可自行重试；程序调用接口抛异常，由调用方处理。
2. **MCP 子进程与 daemon 并发用同一 iLink 账号**：daemon 的 WeixinChannel 轮询收发，MCP 子进程发推送。MCP 端**每次调用现读 account file、不缓存 token**；token 只在 `python -m cli weixin login` 时写入账号文件（agent/weixin.py:375-385），轮询循环不改它——所以语义是"重新 login 后下一次推送生效"，而不是运行期热更新。**首跑观察清单**：-2 上下文老化风险（item 41 排查线）不因迁移消失；轮询侧若收到 -14（"通道被其他轮询器占用"，agent/weixin.py:576-580）会直接退出 `_poll_loop`、微信通道永久停止——每次推送后检查 daemon 轮询仍在跑；若确认 -14 被推送触发，预案是重登提示或收发/推送串行化。
3. **报告轮与真人轮并发**：任务轮经 default agent 主会话入口，与 web/微信真人轮同持 `factory.default_lock` 排队——定点时主人正在对话，真人轮之后报告轮约 1 分钟内跑完；锁内重置 `running_mode = "normal"`（见第 3 节装配侧——不重置会继承 web 上一轮的 strict 模式与审批回调，验收用例：strict 轮之后定点仍能推送）；runner 自身忙标志保留，防同一任务轮重叠。
4. **主会话未激活**（`ensure_default_agent` 未完成）时 runner 不 fire，记日志跳过，下一定点再来。
5. **spec 文件的开关与运行期语义**：文件缺失 → 不装配任务、info 日志（操作员删文件即安全停用，不挡 daemon 启动）；文件存在但 frontmatter 格式坏或字段非法（times 非法时刻、model 非法档位、`times: []`）→ 启动 fail fast；`enabled: false` → 不装配。**开关层级与 weixin_server 启动条件**：config 新段 `mcp_weixin: {enabled, host(默认 127.0.0.1), port}`，`mcp_weixin.enabled` 缺省跟 `weixin.enabled`；`mcp_server.enabled` 只管 news_server，两段独立。三档行为写死：① 微信关（`weixin.enabled: false`）→ weixin_server 子进程不拉、`weixin_notify` 不注册（spec 任务照常 fire，模型调不到工具返回错误文本、报告轮如实说明失败——操作员关通道就该同时关 spec）；② MCP 层关而微信开（`mcp_server.enabled: false`、`mcp_weixin.enabled: true`）→ news_server 不跑，weixin_server 照常跑、工具注册，推送不受影响（推送不再依赖 news MCP 层）；③ 都开 → 双 server 双注册。`weixin.enabled` 管整条微信通道（收发+推送）；spec `enabled` 只管任务装配，开关彼此独立。**运行期改坏**：主会话归档会触发 rebuild → `factory.build(default_assistant_definition())`（agent/agent.py:300-315），若 rebuild 时重新解析 spec 而文件已坏，归档请求会 500——定义是 **build 缓存启动时已解析的 spec，rebuild 沿用缓存不重读文件**，spec 改动统一"重启 daemon 生效"（与现有配置语义一致）。**解析位置**：spec 解析放 factory 侧（有 `_models_config` 做 model 档位校验；`default_assistant_definition()` 保持无参纯函数——它被 web 非主会话路径（web/agent.py:339）与微信默认/降级路径（agent/weixin.py:674,677）复用，不能塞文件解析；只有主会话构建装配任务）。`AgentTaskSpec.session_title` 随之成为死字段：解析器不再设置、dataclass 字段保留避免破坏性变更，文档写死"主会话由 `ensure_default_agent` 定位，session_title 不再使用"。
6. **材料到达量**：per-tool 上限 120k 会被预算公式按当前上下文进一步收窄（上限约 90k，主会话已很长时更少）——这是预算机制的预期行为；覆盖度说明在材料首部，任何一层截断都不会丢它。
7. **报告轮与记忆提炼**：MemoryExtractor 按**报告轮整段**过滤（备选 6 的 A 方案：从 `REPORT_PREFIX` 前缀的 user 行起、到下一条非报告 user 行止，指令与报告本体都不进提炼），报告不进长期记忆（item 42 之前"记忆提炼把原料当用户材料"的教训不复发）。
8. **push 的暴露面**：两个 MCP server 都无鉴权，host 收紧必须三层打通（备选 4：server `--host` 参数、`start_mcp_server` 传参、config 默认 `127.0.0.1`，news_server 与 weixin_server 都适用），验收看实际绑定地址；要远程 MCP 客户端时显式配置覆盖。
9. **push 工具的审批等级**：MCP 工具等级来自 `LEVEL_MAP`（agent/factory.py:40-47，未命中默认 level=1；level≥threshold 在 web strict 模式弹审批、微信入口拒用）。按主人"任何 agent 有推送需求可直接调用"的定调，`LEVEL_MAP` 给 `weixin_notify` 显式加 `1`（全模式免审批）——与"程序接口也要能随时发"一致。`get_incremental_news` 维持现映射的 `2` 不动。
10. **失败轮的孤儿行**：轮内异常被吞（现语义保留），主会话会留下一条没有回复的【定时报告】指令行——**属预期，不是 bug**，免得日后误查。
11. **错过不补跑、weekdays_only、按 spec.name 注册防重**：语义保留，由 spec 字段控制。
12. **窗口无增量**：指令沿用"简短说明后结束，不推送"。

## 7. 风险与遗留

- **未实测**：MCP 子进程自建 `IlinkClient` 与 daemon 轮询并发的实际行为（边界 2 的缓解是设计推断，第一跑观察验证）。
- **已知接受**：120k 材料进主会话，推送轮后大概率触发 compress、前缀缓存 miss——主人 2026-12-09 定调为后续优化项。粗算供排优先级：约 90k 字符材料折合每步 9-13 万 input token，报告轮多步、每步重发主会话前缀，三个定点各一轮。优化方向届时再议：材料预算调小或压缩策略。
- **后续待办**：agent 定义与 spec 入库 + 管理后台维护接口（item 46）。
- 三个时间点沿用 config 现值 09:00 / 12:00 / 20:00（2026-12-07 决策：定时时间不改），spec 化后改文件即可。
- **文案待过目**：weixin_report.md 的指令正文（含原 ReportAgent.md 的报告格式要求）我拟好后请主人看一眼再定稿。
