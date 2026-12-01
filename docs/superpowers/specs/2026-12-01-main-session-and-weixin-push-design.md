# 主会话架构与微信推送（终版设计）

日期：2026-12-01
状态：待主人终审
关联：item 5「定时新闻推送」；改动追加进 PR #3（主人已定：这版一步到位，bug 后续版本慢慢修）
前置：docs/superpowers/specs/2026-12-01-scheduled-weixin-news-push-design.md（推送初版，已实现）、docs/superpowers/specs/2026-12-01-notifier-unification-design.md（v1–v3 演进史，本篇取代其作为实施依据）

## 意图

把"会话"从各通道各管各的，统一为**一条主会话**：daemon 启动即存在、跨 web/微信/推送三端共享、常驻一个主 agent（默认助手）。微信定时推送就是在主会话里跑一轮 agent 报告——主人收到推送后直接在微信里回复即续聊，web 上也能看到同一段对话。用户主动新建会话时旧主会话归档（title 按内容自动设）、新会话升主。归档会话可恢复续聊。frequency_words 增设特别关注区（邮件置顶、微信报告开篇）。

## 已定决策（主人 chat 2026-12-01）

- 这版一步到位：会话架构 + 推送 agent 轮 + notifier 归并 + frequency_words 特别关注，全部在 PR #3；有 bug 后续版本慢慢修。
- 主会话标记存 PG，三端可见；daemon 重启**恢复**原主会话（查标记，没有才建），仅用户主动新建才切换。
- 会话以 `session_id` + 记忆 + 角色对应即可恢复；agent 实例内存态、activate 重载历史（现状不变）。
- 并行上限 2：主会话+主 agent 常驻 1；归档恢复会话同时至多 1。
- 隔天/超时自动切会话**不做**（已知取舍：主会话长期复用，依赖现有窗口压缩 + 记忆提炼机制；后续观察到实际问题再加规则）。
- 推送走方案 B：代码圈窗口/黑名单/特别关注词，agent 成文（三段式报告），可自行调 MCP 工具补细节。
- 归档触发点 = web"新建会话"动作（现状并无"关闭会话"动作，此语义为本版新定义）。
- 微信入口直接使用主会话（allow_from 现状即主人本人；未来加人再议，记为已知限制）。

## 目标

微信推送报告（agent 生成、三段式）：

```
【早报 · 周五20:00–周一9:00 · 18条】
◆ 特别关注
（frequency_words 特别关注词组命中的新闻总结）
◆ 增量总览
（这段时间都发生了什么——窗口内全部增量新闻按主题归纳）
◆ 总结看法
（观点层：趋势、关联、值得盯的点）
```

- 推送报告作为一轮对话落进主会话历史；微信回复 / web 打开主会话都能续聊。
- web 新建会话 → 旧主会话归档（title = 最早聊天内容截断）→ 新会话升主。
- 归档会话点开续聊 = 恢复（懒建 agent + activate 注入历史），不影响主会话。
- 窗口/黑名单/特别关注词由代码确定性圈定；文风与观点归 agent。

## 非目标

- 邮件报告 agent 化（保持关键词分组 HTML，仅加特别关注置顶）。
- 不动 CI workflow / cron / env。
- 不做微信多用户分发、微信端工具审批 UI（报告轮 running_mode="normal"，同现有微信路径）。
- 不做自动日切/超时切（见已定决策）。
- 词表内容选择是主人的偏好数据——交付格式与机制 + 注释示例，主人自行维护。

## 设计

### A. 会话架构

**A1. 主会话标记（PG）**

- `agent_sessions` 表加列 `is_main boolean DEFAULT false`（migration），同一时刻至多一行 true。
- daemon 启动：`SELECT id FROM agent_sessions WHERE is_main`——有则复用；无则 `create_agent_session("主会话")` 并置 true。
- 兜底语义统一为："任何需要主会话的时刻发现没有 → 建一个"（web 删除主会话后，下次入口/推送自动重建，无需前端特判）。

**A2. 常驻主 agent**

- daemon 启动构建默认助手 defn 的 agent 实例并 `activate(主会话)`，常驻内存。
- 三端共用：web 打开主会话的默认角色轮、微信 `_handle_message` 的默认角色轮、推送报告轮，都用这**同一个实例**（v3 担心的"报告落库但内存 ctx 缺报告"从根上消失）。
- bridge 的 account.json `agent_sessions`（per-sender 会话映射）退役：微信入口的默认角色轮直接定位主会话。`/agent` 角色切换机制保留（角色缓存照旧，切回默认回到主 agent）。
- web 侧主会话的 ChatSession：default key 指向注入的主 agent 实例，不自建。

**A3. 跨入口轮次锁**

- 主会话一把 `asyncio.Lock`，daemon 创建并注入三处：web `_start_chat`（主会话时）、bridge 默认角色轮、推送报告轮。同一时间主会话只能有一轮对话在跑。
- 恢复会话（归档）各自独立锁（沿用 web 现有 per-session 防重入语义即可，实现时统一到同一套锁结构）。

**A4. 归档与恢复**

- 归档触发：web `create_session`（新建会话动作）→ ① 当前主会话 `is_main=false`，title 改为最早一条非空消息文本截断（约 30 字，代码生成不调 LLM）；② 新会话 `is_main=true`。
- 恢复：web 打开归档会话发消息 → 现有 `get_session` 懒建 ChatSession → agent 懒构建 + `activate` 注入历史 → 正常聊天。切换到另一个归档会话时 destroy 前一个恢复会话的运行时（上限 2 生效点）。
- 主会话不可被"恢复"逻辑覆盖（它常驻）；删除会话行为照旧（删主会话走 A1 兜底）。

### B. 推送（主 agent 报告轮）

**B1. 流程**（`WeixinNewsNotifier.run`，零参、返回 success/summary）

1. 工作日判断、`notify_window`、`get_news_in_window(start, end, max_items, source_id_blacklist, include_distilled=True)`——沿用现状。
2. `load_frequency_words` 取特别关注组词 → 报告指令素材（无 `[SPECIAL_GROUPS]` 区则省略该节）。
3. 组装报告指令：报告头（时段+条数）、三段式结构与各段要求、原料清单（标题/来源/tier/热度/提炼摘要+关键事实，无提炼则标题+summary）、长度约束 ≤ `max_message_chars*0.9`。
4. 主会话报告轮（持锁）：调用方先落 user 指令消息 → 主 agent `chat_stream(指令, session_id=主会话, model_name=weixin.notifier.model)` → assistant 落库沿用 executor 语义 → `_split_message` 分片 `notify_text` 发微信（无 context_token）→ `memory_extractor.poke("weixin", 主会话)`。
5. 失败分流：收流后检测 `[Executor 错误]` 前缀（executor 吞异常的现状，见实现要点 1）→ 降级代码渲染的标题列表直发（不进会话，summary 注明降级）；`IlinkError`（发送失败）→ `success: False` 不重试；窗口零条目静默。

**B2. 降级列表**：报告头 + 标题·来源·热度 单行列表，代码渲染。

### C. 模块归并

- `news/weixin.py` 删除，`notify_window` / `WeixinNewsNotifier` / 降级列表渲染搬入 `news/notifier.py`；自研 LLM 汇总（ModelHub 直调、汇总 prompt、长度预算切分）退役。
- `main.py`：`_register_weixin_notify` 改 import `news.notifier`；报告轮所需的 主agent/主会话/锁 由 daemon 注入 notifier。
- 邮件侧函数保持原签名与行为。

### D. frequency_words `[SPECIAL_GROUPS]`

- 新区段（语法同 `[WORD_GROUPS]`），位置约定 `[GLOBAL_FILTER]` 之后；解析器加区段状态切换（现状 `[WORD_GROUPS]` 只是被丢弃的空组标记）；`load_frequency_words` 返回结构加 `special` 标记，`match_and_group` 不变。
- `[GLOBAL_FILTER]` 对特别关注同样生效。
- 邮件：`run_notifier` 按 special 组名把 `grouped` 重排（模板按 dict 顺序遍历，不改模板结构）→ 特别关注置顶。
- 微信：特别关注词注入报告指令。
- 兼容：文件无该区 → 邮件与现状完全一致；微信报告省略特别关注节。
- 已知语义：`match_title` 首个命中组归属，special 组解析顺序在前时，同命中普通组的条目归特别关注（邮件不丢条目）。

### E. 配置

- `weixin.notifier` 不加新键（enabled/times/weekdays_only/model/max_items 沿用；model=报告轮 model_name）。
- frequency_words 路径与 `keyword_limit_news` 复用 `notification` 段。
- 会话架构无新配置（主会话标记在 PG，无需 yaml 键）。

## 实现要点与取舍（builder check v3 遗产 + 阿梁的调用）

1. **executor 吞异常**（builder check 修正：错误文本只是 yield 出流、**不落库**）：LLM/工具异常以 `[Executor 错误] ...` 文本流出（不冒泡），报告轮收流后检测前缀走降级；降级列表不落会话，但调用方预先落库的报告指令留在会话里——接受，summary 注明降级。
2. **主 agent 常驻后**，v3 的"实例缓存错配"问题自然消失；`/agent` 切换走 bridge 现有 freeze/activate 语义。
3. **不加外层超时**：与对话路径一致，靠 LLM/MCP 既有超时兜底。
4. **报告轮角色**：主 agent = 默认助手，不跟随 `/agent` 临时切换（产品行为）。`weixin.agent_id` 若非空，微信默认轮照旧走该角色，但**推送报告轮始终用主 agent**。
5. **特别关注受 max_items 截断**：原料池 = 窗口热度 Top `max_items`，池外的特别关注命中不进报告——已知局限，接受。
6. **记忆提炼污染**：报告指令以 user 消息落库，可能被误抽为"用户原话"——续聊上下文的一体两面，接受、观察。
7. **主会话 title**："主会话"固定（非"新会话"，绕开 save_agent_message 的自动改名哨兵）；归档时才改写。
8. **恢复会话的 web 前端**：会话列表交互微调（归档会话点开即恢复），改动控制在模板最小面。

**终版补充（builder check 后定死，阿梁的调用）**：

9. **锁的覆盖面**（builder 指出仅包 agent 轮不够——归档/删除/切换会在锁外 activate 重置水位，造成 assistant 重复落库）：主会话锁覆盖**全部写操作**——agent 轮（`_drive` 任务内取锁，不阻塞 WS 收包；user 落库挪进锁内）、`_switch_agent`、`create_session` 的归档切换、`delete_session` 删主会话。推送轮持锁期间 web/微信新消息**排队等待**（前端 isGenerating 暂不感知锁内排队，短延迟接受，前端优化留后续版本）。
10. **主会话允许角色轮**（主人已要求两端都支持 /agent）：角色轮用 ChatSession/bridge 各自的 per-role agent 缓存（照旧），不碰主 agent；**切回默认必须 `activate(主会话)`** 同步主 agent（bridge `_apply_switch` 对缓存分支已有此语义，web `_switch_agent` 对齐）；不做每轮 activate 兜底（会重复 user 落库）。
11. **主会话行变化时重建主 agent 实例**（不改 `DefaultAgent.activate`——它不重置压缩摘要水位，改它影响面大）：归档升主、删除重建后，daemon `build + activate(新主会话)` 换新实例；新实例摘要水位天然归零。同时 `destroy_session(旧主会话)` 清掉 web 侧旧 ChatSession（防"用户消息落旧会话、assistant 落新会话"的劈叉），web `_start_chat` 对主会话校验 `current_agent` 与主 agent 实例一致。
12. **ensure_main 的挂点**：daemon 启动；`delete_session` 删到主会话后**立即重建**（前端刷新即见新主会话）；推送/微信入口发现无主会话即建。web 前端 `init()` 改为**优先打开主会话**（`list_sessions` 返回 `is_main` 字段）。
13. **恢复会话驱逐语义**：按最近一次 `_start_chat` LRU=1；新消息进归档会话 B 时销毁其他非主 ChatSession 的**空闲**运行时——**在跑的轮不取消**（与现有"WS 断开不取消任务"一致），标记待清、任务完成回调里清。
14. **归档 title 与推送指令**：报告指令落库时带固定前缀（如「【定时报告】」代码常量）；归档 title 取最早一条**不带该前缀**的 user 消息截断——全是报告没有真人消息时，title 退化为首条报告的时段头截断。
15. **is_main 加列**照 `_init_agent_schema` 现有 `DO $$ ... ALTER TABLE ... END $$` 模式，无需版本化 migration。

## 测试

- **会话架构**：主会话标记（启动无标记→建、有→复用；删主会话→兜底重建）；归档切换（新建→旧行 is_main=false + title 按非报告 user 消息改写 + 新行升主 + 主 agent 重建绑定 + 旧 ChatSession 销毁）；锁覆盖全部写操作（并发两轮只串行进一轮；推送持锁时 web 消息排队；锁外无 activate/删除路径）；恢复上限（切到第二归档会话时第一恢复运行时空闲销毁、在跑不取消）。
- **推送**：报告轮进主会话历史（user 指令 + assistant 报告落库、续聊可见）；`[Executor 错误]` → 降级列表直发不落会话；发送失败 success=False；零条目静默；会话复用（两次推送同 session_id）。
- **frequency_words**：`[SPECIAL_GROUPS]` 解析与 special 标记；无该区行为不变；邮件置顶渲染；微信指令含特别关注词。
- **回归**：邮件 `run_notifier` 不破；`/agent` 切换、web 会话列表/删除、微信对话路径回归。
- 夹具注意：`_config()` 需显式提供临时词表文件，避免落到仓库真实词表。

## 留给实施者

- 报告指令三段式的具体措辞与长度声明。
- 归档 title 截断长度与脱敏（openid 等不进 title，沿用 `_session_title` 前缀语义「微信 · 」仅用于微信首建，主会话首建 title 固定「主会话」）。
- `news/notifier.py` 内部函数排布；web 模板改动面控制。

## 修订记录

- 本篇为终版，取代 notifier-unification-design.md（v1 自研流水线 → v2 只留特别关注 → v3 agent 会话轮）作为实施依据；演进过程中的机制核查结论（executor 吞异常、实例缓存、并发锁、落库点）已并入「实现要点与取舍」。
