# 主会话架构与微信推送 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 主会话（PG 标记 + 常驻主 agent + 三端轮次锁 + 归档/恢复）统一 web/微信/推送的对话，微信定时推送改为主会话里的 agent 报告轮（三段式），notifier 归并，frequency_words 增设特别关注区。

**Architecture:** `agent_sessions.is_main` 标记主会话；`agent/main_session.py` 的 `MainSessionRuntime` 持有主 agent/主会话/锁并供三端注入；推送报告轮 = 代码圈窗口/黑名单/特别关注词 + 主 agent `chat_stream` 成文；`news/weixin.py` 并入 `news/notifier.py`，自研 LLM 汇总退役。

**Tech Stack:** Python 3.13 / asyncio / PostgreSQL(psycopg2) / LangChain client / pytest（PG 测试 mock-cursor + capture_sql 模式，不起真库）。

**Spec:** `docs/superpowers/specs/2026-12-01-main-session-and-weixin-push-design.md`（终版设计，两份都读；含「实现要点与取舍」15 条，全部是硬约束）

## Global Constraints

- TaskScheduler interval 契约不动；times 模式/notify_window/get_news_in_window 已实现，不重写。
- 主会话**一把锁覆盖全部写操作**：agent 轮（`_drive` 任务内取锁）、`_switch_agent`、`create_session` 归档、`delete_session` 删主会话、微信默认轮、推送报告轮。
- 主 agent = 默认助手实例，三端共用；归档/升主/重建时**重建实例**（build + activate），不改 `DefaultAgent.activate` 语义。
- `REPORT_PREFIX = "【定时报告】"`（agent/main_session.py 常量）：推送指令落库的 user 消息带此前缀，归档 title 生成排除带前缀消息。
- 切回默认角色必须 `activate(主会话)` 同步主 agent；不做每轮 activate 兜底。
- 恢复会话 LRU=1：驱逐只清**空闲**运行时，在跑轮不取消（标记待清、完成回调里清）。
- `match_and_group` 契约不变；`load_frequency_words` 只加解析与 `special` 标记。
- 邮件 CI workflow/cron/env 不动；`run_notifier` 行为仅加特别关注置顶。
- 推送/微信/web 全部无外层超时（靠 LLM/MCP 既有超时）。
- 测试夹具显式给临时 frequency_words 文件，不落仓库真实词表。
- `weixin.notifier` 不加新配置键；会话架构无新配置。

## Review Focus

1. **推送持锁时 web 发消息** → 排队等锁，串行进主会话，user 消息无重复落库 — Task 4（`test_start_chat_waits_for_main_lock`）+ Task 7（`test_push_and_chat_serialize`）。
2. **归档/切角色发生在推送轮运行中** → 归档等锁后才 activate，无 assistant 重复落库 — Task 4（`test_switch_agent_waits_for_main_lock`、`test_archive_waits_for_running_turn`）。
3. **删除主会话** → 删除路由内立即 ensure_main 重建，后续轮写入有效会话行 — Task 4（`test_delete_main_rebuilds_immediately`）。
4. **微信切回默认角色** → activate 同步主 agent，追问能看到主会话报告 — Task 6（`test_switch_back_default_reactivates_main_agent`）。
5. **恢复会话有轮在跑时被驱逐** → 不取消，完成后才清运行时 — Task 4（`test_evict_running_session_waits_for_turn`）。
6. **归档 title** → 跳过【定时报告】指令，取最早真人消息截 30 字 — Task 2（`test_archive_title_skips_report_prefix`）。
7. **词表无 [SPECIAL_GROUPS] 区** → 邮件与微信行为与现状完全一致 — Task 3（`test_no_special_zone_email_unchanged`）+ Task 7（`test_push_without_special_words_omits_section`）。
8. **executor 吞异常** → 报告轮检测 `[Executor 错误]` 前缀走降级列表，错误文本不落会话 — Task 7（`test_executor_error_falls_back`）。

---

### Task 1: PG 层——is_main 列与主会话方法

**Files:**
- Modify: `storage/postgres.py`（`_init_agent_schema` 加列；新增 4 个方法）
- Test: `tests/test_postgres_agent_roles.py`（沿用同文件 mock-cursor/capture_sql 模式）

**Interfaces:**
- Produces: `get_main_session(self) -> Optional[Dict]`（`SELECT id, title FROM agent_sessions WHERE is_main LIMIT 1`）。
- Produces: `set_main_session(self, session_id: int) -> None`（单 UPDATE：`SET is_main = (id = %s)`，全表归一）。
- Produces: `update_session_title(self, session_id: int, title: str) -> bool`。
- Produces: `get_first_user_message(self, session_id: int, exclude_prefix: str = "") -> Optional[str]`（按 id ASC 最早一条 role='user' 的 content；exclude_prefix 非空时 SQL 排除 `content LIKE %s` 前缀匹配）。
- is_main 列：照 `_init_agent_schema` 现有 `DO $$ ... ALTER TABLE ... END $$` 模式加 `is_main boolean DEFAULT false`。

- [ ] **Step 1: 写失败测试**：`TestMainSession` 类——`test_get_main_session_sql`（WHERE is_main）、`test_set_main_session_single_update`（一条 UPDATE、`is_main = (id = %s)`）、`test_update_session_title`、`test_first_user_message_asc_and_exclusion`（ORDER BY id ASC、exclude_prefix 时 NOT LIKE 传参）。
- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_postgres_agent_roles.py -v -k main_session`。
- [ ] **Step 3: 实现** 4 方法 + 加列。
- [ ] **Step 4: 跑测试确认通过** — 同上全 PASS。
- [ ] **Step 5: Commit** — `git commit -m "feat(storage): agent_sessions.is_main 主会话标记与查询方法"`

### Task 2: agent/main_session.py——MainSessionRuntime

**Files:**
- Create: `agent/main_session.py`
- Test: `tests/test_main_session.py`（新建，fake db / fake factory，参照 test_weixin.py 的 Fake 模式）

**Interfaces:**
- Produces: `REPORT_PREFIX = "【定时报告】"`
- Produces: `@dataclass class MainSessionRuntime: db: Any; agent_factory: Any; session_id: int = 0; agent: Any = None; lock: asyncio.Lock`（field default_factory）。
- Produces: `async def ensure_main(rt) -> int`（`db.get_main_session()` 命中→更新 rt.session_id 并在 agent 为 None 或 session 变化时 `rebuild_agent`；未命中→`db.create_agent_session("主会话")` + `set_main_session`，再 rebuild）。
- Produces: `async def rebuild_agent(rt) -> None`（旧 agent `freeze()`（忽略异常）→ `agent_factory.build(default_assistant_definition())` → `await agent.activate(str(rt.session_id))` → 挂 rt.agent）。
- Produces: `async def archive_main(rt, new_session_id: int) -> None`（title=archive_title → `db.update_session_title(旧id, title)` → `db.set_main_session(new_id)` → rt.session_id=new → rebuild_agent）。
- Produces: `def archive_title(db, session_id: int) -> str`（`get_first_user_message(sid, exclude_prefix=REPORT_PREFIX)` 截 30 字；空 → `get_first_user_message(sid)` 截 30 字；仍空 → `"已归档"`）。
- Consumes: Task 1 的 4 个 PG 方法。

- [ ] **Step 1: 写失败测试**：`test_ensure_main_creates_when_missing`（fake db 无主会话→create 调用 + set_main + build/activate 一次）；`test_ensure_main_reuses_existing`（有→不 create，agent None 时 rebuild）；`test_rebuild_agent_freezes_old_and_activates_new`；`test_archive_main_full_flow`（title 更新+置主+重建）；`test_archive_title_skips_report_prefix`（fake db：首条 user 为 REPORT_PREFIX 开头、第二条真人消息 → title 取第二条截断）；`test_archive_title_all_reports_falls_back`。
- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_main_session.py -v`。
- [ ] **Step 3: 实现**（freeze 容错：`try: await old.freeze() except Exception: pass`）。
- [ ] **Step 4: 跑测试确认通过**。
- [ ] **Step 5: Commit** — `git commit -m "feat(agent): MainSessionRuntime 主会话标记/重建/归档运行时"`

### Task 3: frequency_words [SPECIAL_GROUPS] + 邮件置顶

**Files:**
- Modify: `news/keywords.py`（解析状态机 + special 标记）
- Modify: `news/notifier.py`（run_notifier 渲染前重排）
- Modify: `config/frequency_words.txt`（新区段 + 注释示例组，全部注释掉）
- Test: `tests/test_frequency_words.py`、`tests/test_notifier_run.py`

**Interfaces:**
- Produces: `load_frequency_words` 返回的组 dict 增加 `"special": bool` 键（默认 False）；区段状态机：`[GLOBAL_FILTER]` → `[SPECIAL_GROUPS]` → `[WORD_GROUPS]` 互为边界（`[WORD_GROUPS]` 仍不产生组）。
- Produces: `run_notifier` 在 `build_html_report` 前按 special 组名把 `grouped` dict 重排（special 组在前、其余保持原序）。
- Consumes: 无新依赖。

- [ ] **Step 1: 写失败测试**：`test_special_groups_parsed_and_flagged`（临时词表文件：GLOBAL_FILTER + SPECIAL_GROUPS 一组 + WORD_GROUPS 一组 → special 标记正确）；`test_no_special_zone_defaults_false`（无区段文件 → 全 False，解析行为与现状一致——既有用例不破即证）；`test_special_groups_between_sections`（区段顺序错落时的边界切换）；`test_run_notifier_orders_special_first`（mock 渲染，断言传给 build_html_report 的 grouped 顺序 special 在首）。
- [ ] **Step 2: 跑测试确认失败**。
- [ ] **Step 3: 实现**（解析器加 `current_special: bool` 状态；`match_and_group` 不动）。
- [ ] **Step 4: 跑测试确认通过**（含 test_frequency_words 既有用例全绿）。
- [ ] **Step 5: frequency_words.txt 加 [SPECIAL_GROUPS] 区段头与注释示例组**（说明语法与两通道行为）。
- [ ] **Step 6: Commit** — `git commit -m "feat(news): frequency_words 特别关注区 + 邮件报告置顶"`

### Task 4: web 后端主会话化 + daemon 装配

**Files:**
- Modify: `web/app.py`（create_app 增 `main_rt` 参数并挂 `app.state.main_rt`）
- Modify: `web/agent.py`（_start_chat/_drive/_switch_agent/create_session/delete_session/list_sessions/恢复驱逐）
- Modify: `main.py`（daemon 启动 ensure_main、构建 runtime、注入 create_app）
- Test: 新建 `tests/test_web_main_session.py`（fake app_state/db/agent，模式参照 test_web_routes.py）

**Interfaces:**
- Consumes: Task 2 的 `MainSessionRuntime / ensure_main / archive_main / archive_title`。
- Produces: `create_app(..., main_rt: MainSessionRuntime)`（新参数，main.py 传入）。
- Produces: web 内部 helper `def _main_rt(app_state) -> MainSessionRuntime`。
- Produces: ChatSession 增字段 `pending_destroy: bool = False`；驱逐函数 `def _evict_other_resumed(app_state, keep_session_id: int) -> None`（销毁空闲非主 ChatSession；在跑置 pending_destroy，轮完成钩子里销毁）。
- 主会话判定：`sid == rt.session_id`；主会话 ChatSession 的 default-key build_fn 返回 `rt.agent`。
- `_start_chat`：主会话时 `_drive` 内 `async with rt.lock`，**user 落库挪进锁内**；非主会话先 `_evict_other_resumed`。
- `_switch_agent`：主会话时 `async with rt.lock`。
- `create_session`：`async with rt.lock` → `archive_main(rt, 新id)` → `destroy_session(旧sid)`（web 侧旧 ChatSession 清理）。
- `delete_session`：删的是 rt.session_id → 路由内 `await ensure_main(rt)`。
- `list_sessions`：返回行加 `is_main`。

- [ ] **Step 1: 写失败测试**：`test_start_chat_waits_for_main_lock`（锁被占时第二轮排队、无并发进入；fake agent 记录调用序）；`test_main_session_uses_rt_agent`；`test_switch_agent_waits_for_main_lock`；`test_archive_waits_for_running_turn`；`test_create_session_archives_old_main`（is_main 转移 + title 更新 + rt.session_id 更新 + rebuild + 旧 ChatSession 销毁）；`test_delete_main_rebuilds_immediately`；`test_evict_running_session_waits_for_turn`（在跑轮不 cancel，完成后清）；`test_evict_idle_session_destroys_now`；`test_list_sessions_returns_is_main`。
- [ ] **Step 2: 跑测试确认失败**。
- [ ] **Step 3: 实现**（`_drive` 取锁不阻塞 WS 收包；user 落库进锁内防 activate 重复；轮完成钩子挂在 ChatTask 完成处，清 pending_destroy 的 ChatSession）。
- [ ] **Step 4: 跑测试确认通过** + 既有 web 回归（`pytest tests/test_web_routes.py -q`）。
- [ ] **Step 5: Commit** — `git commit -m "feat(web): 主会话运行时注入/跨端锁/归档升主/恢复驱逐"`

### Task 5: web 前端——主会话优先打开

**Files:**
- Modify: `web/templates/pages/agent_chat.html`（init 逻辑与会话列表）

**Interfaces:**
- Consumes: `list_sessions` 的 `is_main` 字段（Task 4）。

- [ ] **Step 1: 前端 init 改为优先选中 is_main 的会话**（无主会话回退现状首条逻辑）；会话列表主会话项加标识（小徽标即可）。手工验证：模板改动由 Task 8 回归时人工过一眼渲染。
- [ ] **Step 2: Commit** — `git commit -m "feat(web): 前端默认打开主会话并标识"`

### Task 6: bridge 主会话化

**Files:**
- Modify: `agent/weixin.py`（WeixinBridge 构造增 main_rt；默认轮改造；agent_sessions 映射退役）
- Modify: `main.py`（WeixinBridge(...) 传 main_rt）
- Test: `tests/test_weixin.py`

**Interfaces:**
- Consumes: Task 2 的 runtime；`default_assistant_definition`。
- Produces: `WeixinBridge(config, db, agent_factory, agent_config, main_rt)`（新末参；None 时保持旧 per-sender 行为不崩——过渡容错，测试里恒传）。
- 默认角色轮：`async with rt.lock` → `db.save_agent_message(rt.session_id, "user", text, agent_id=DEFAULT_ASSISTANT_ID)` → `rt.agent.running_mode = "normal"` → `chat_stream(text, session_id=str(rt.session_id), model_name=weixin.model)` → `_split_message` 分片 send → `extractor.poke("weixin", rt.session_id)`。
- `/agent` 切换：per-role 缓存 `sender|defn` 保留，角色轮 session = rt.session_id；切回默认：`await rt.agent.activate(str(rt.session_id))`（对齐 web 语义）。
- account.json `agent_sessions` 映射不再读写（seen_message_ids/in_progress_message_id 去重机制不动）。

- [ ] **Step 1: 写失败测试**：`test_default_turn_uses_main_session`（消息走 rt.session_id + rt.agent，锁持有）；`test_switch_back_default_reactivates_main_agent`；`test_role_turn_same_session`（角色轮仍写主会话）；`test_no_main_rt_fallback_legacy`（main_rt=None 不崩，走旧 per-sender 路径——保留一版过渡）。
- [ ] **Step 2: 跑测试确认失败**。
- [ ] **Step 3: 实现**。
- [ ] **Step 4: 跑测试确认通过** + 既有 test_weixin 回归。
- [ ] **Step 5: Commit** — `git commit -m "feat(weixin): 微信默认轮接入主会话/主 agent/跨端锁"`

### Task 7: 推送报告轮 + notifier 归并

**Files:**
- Modify: `news/notifier.py`（接收 news/weixin.py 全部内容并重写 WeixinNewsNotifier）
- Delete: `news/weixin.py`
- Modify: `main.py`（`_register_weixin_notify` 改 import + 注入 rt）
- Test: `tests/test_news_weixin.py` → 改名/改写为 `tests/test_notifier_weixin.py`

**Interfaces:**
- Consumes: Task 2（REPORT_PREFIX / runtime / lock）、Task 3（load_frequency_words special 标记）、Task 6（bridge.notify_text）、既有 `notify_window` / `get_news_in_window`。
- Produces: `class WeixinNewsNotifier(config, db, send, main_rt)`，`async def run(self) -> dict`。
- 报告指令（`_build_report_prompt(items, special_words, start, end, max_chars) -> str`）：开头 `REPORT_PREFIX`；报告头（时段+条数）；三段式要求（特别关注词列表可空→省略该节指令）/增量总览/总结看法；原料行（`_render_item` 现有格式）；长度 ≤ max_chars。
- 报告轮：`async with rt.lock` → save user 指令 → `rt.agent.running_mode = "normal"` → `chat_stream(指令, session_id, model_name=notifier["model"])` 收流 → `_plain_text` 合并 → `[Executor 错误]` 前缀检测 → 正常分片 `send(text)`；降级 `_fallback_list(items, header)` 直发（不落会话）；`extractor.poke("weixin", rt.session_id)`。
- 退役：`_summarize` / ModelHub 直调 / `_LLM_TIMEOUT_SECONDS`（不加外层超时）。
- 降级/发送失败/零条目/周末语义照设计 §B1。

- [ ] **Step 1: 写失败测试**（fake rt/fake agent/fake send/fake db，词表临时文件）：`test_prompt_contains_sections_and_prefix`（三段式 + REPORT_PREFIX + 特别关注词）；`test_push_without_special_words_omits_section`；`test_report_turn_saves_user_and_streams_agent`（指令落主会话、model=notifier.model、锁内）；`test_push_and_chat_serialize`（web/推送并发只串行）；`test_executor_error_falls_back`（流首块 `[Executor 错误] boom` → 降级列表 send、会话只有 user 指令无 assistant）；`test_send_failure_returns_false`；`test_zero_items_silent`；`test_weekend_skips`（既有跟随）；`test_notify_window_cases`（既有 compute_window 用例改名跟随）。
- [ ] **Step 2: 跑测试确认失败**。
- [ ] **Step 3: 实现**（`[Executor 错误]` 检测以合并文本 `startswith` 为准；指令落库带 REPORT_PREFIX，agent_id=DEFAULT_ASSISTANT_ID）。
- [ ] **Step 4: 跑测试确认通过** + `pytest tests/test_news_weixin.py` 删除、import 全局 grep 确认无 `news.weixin` / `news.push` 残留。
- [ ] **Step 5: Commit** — `git commit -m "feat(news): 推送改走主会话 agent 报告轮，weixin 流水线并入 notifier"`

### Task 8: 回归、配置样例与收尾

**Files:**
- Modify: `config/config.yaml`（weixin.notifier 注释更新：报告由 agent 生成，model 为报告轮档位）
- Test: 全量回归

- [ ] **Step 1: config.yaml 注释更新**（不改键）。
- [ ] **Step 2: 全量回归** — `pytest tests/ -x -q`，预期全 PASS、无新增 skip；重点复跑 test_weixin / test_web_routes / test_main_daemon / test_notifier_* / test_frequency_words。
- [ ] **Step 3: 文档提交** — spec 两份 + plan 两份（工作区 docs/superpowers/ 下的四份文件）一并 commit。
- [ ] **Step 4: 汇报**——列出：做了什么、测试证据（全量结果摘要）、已知取舍清单（隔天不自动切、特别关注受 max_items 截断、记忆提炼可能误抽报告指令、前端锁内排队暂无感知提示、weixin 多用户走同一主会话的已知限制）、待主人验收项（微信端触发 `scheduler.trigger("WeixinNotify")` 看报告与续聊；web 端主会话/归档/恢复走一遍）。
