# 报告轮不落库（weixin-report ephemeral）实施计划

> **给执行 worker**：按 checkbox 逐任务推进，每个任务自带测试循环与 commit。两份文档一起读：本计划与 spec（下方路径），计划从 spec 论证。分支上工作、不碰 master、不自行合并；完成后报告，收口方式（PR / 本地合并）由主人届时定。

**Goal:** 微信定时报告轮（weixin-report）不再向主会话 agent_messages 写任何行（指令、中间回复、确认、全文皆不落库），唯一输出是微信推送。

**Architecture:** `chat`/`chat_stream` 增加 `persist` 开关透传进 ctx（复用路径同步刷新）；`ShortTermMemory.save` 对 `persist=False` 的轮跳写但推进水位；`AgentTaskRunner._fire` 删指令预存、传 `persist=False`；`REPORT_PREFIX` 及其消费分支成死代码连删。

**Tech Stack:** Python 3.13, asyncio, pytest（`uv run pytest -q`）。

**Spec:** `docs/specs/2026-12-10-report-round-ephemeral.md`（已过 CTO 评审并获主人批准，含承诺对照与 CTO 补充的复用路径刷新要求）。

## 全局约束（每个任务隐含继承）

- **anti-goal：真人轮（web/微信路径）任何持久化行为变化即失败。** `chat`/`chat_stream` 默认 `persist=True`，不传参时行为与现状完全一致。
- **anti-goal：报告轮泄漏任何行进 agent_messages（含推送失败轮、LLM 异常轮）。**
- 不改：spec 文件（agent/weixin_report.md）、MCP weixin_notify、定点循环与 notify_window、default_lock 排队、锁内 `running_mode = "normal"` 重置、busy 标志、主会话未激活跳过。
- agent/news_server.py:334 的"【定时报告】原料"字面量是 MCP 工具返回头，与本改造无关，**不动**。
- 测试不得 skip；报"全绿"前确认无 skip、无注释掉的用例。

## Review Focus（spec 隐含、最可能咬人的失败模式，均已钉进所属任务）

1. **persist=False 经复用 ctx 泄漏给下一真人轮**（真人回复静默不落库）→ Task 1 复用刷新测试钉住。
2. **水位不推进 → 下一真人轮把报告轮 assistant 行当 delta 补写** → Task 2 delta 泄漏测试钉住。
3. **LLM 异常轮/推送失败轮落行** → Task 3 BoomAgent 测试钉住。
4. **activate() 重置 ctx 后 persist 未回默认** → Task 1 activate 断言钉住。
5. **真人轮（web/微信）持久化回归** → Task 5 全量回归钉住。

---

### Task 1: ctx.persist 开关（Context 字段 + chat/chat_stream 透传 + 复用路径刷新）

**Files:**
- Modify: `agent/data.py:119`（Context 输入区）
- Modify: `agent/agent.py:114-156`（`_make_ctx` / `_get_or_create_ctx`）
- Modify: `agent/agent.py:211-243`（`chat` / `chat_stream`）
- Test: `tests/test_agent_agent.py`

**Interfaces:**
- Produces: `Context.persist: bool = True`（dataclass 字段，输入区）；
  `async def chat(self, user_input: str, session_id: str = "", model_name: str = "", persist: bool = True) -> AgentResult`；
  `async def chat_stream(self, user_input: str, session_id: str = "", model_name: str = "", persist: bool = True) -> AsyncIterator[str]`；
  `_get_or_create_ctx` 复用分支新增 `ctx.persist = persist` 刷新（spec 改动点 2，CTO 补充的命门）。

- [ ] **Step 1: 写失败测试**（加到 tests/test_agent_agent.py，用现有 `_make_agent` helper）

```python
@pytest.mark.asyncio
async def test_ctx_persist_flag_refreshed_on_reuse(monkeypatch):
    """persist 经 chat_stream 透传；复用 ctx 时按本轮参数刷新，不继承上一轮。"""
    agent = _make_agent(monkeypatch)
    [_ async for _ in agent.chat_stream("报告轮", session_id="1", persist=False)]
    assert agent._ctx.persist is False
    [_ async for _ in agent.chat_stream("真人轮", session_id="1")]   # 复用分支
    assert agent._ctx.persist is True
    await agent.activate("1")                                        # 重置 ctx 后回默认
    assert agent._ctx.persist is True
```

（`chat_stream` 是 async generator，必须 `async for` 消费，不能 `await`。）

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_agent_agent.py::test_ctx_persist_flag_refreshed_on_reuse`
Expected: FAIL（`chat_stream() got an unexpected keyword argument 'persist'`）

- [ ] **Step 3: 实现**

`agent/data.py` Context 输入区加 `persist: bool = True`（带一行注释：False = 本轮零落库，水位仍推进）。`agent/agent.py`：`chat`/`chat_stream` 加 `persist: bool = True` 形参，传入 `_get_or_create_ctx`；`_make_ctx` 里 `Context(..., persist=persist)`；复用分支（agent.py:143-148）加 `ctx.persist = persist`。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest -q tests/test_agent_agent.py`
Expected: PASS（含既有用例，默认 persist=True 不改任何现有行为）

- [ ] **Step 5: Commit**

```bash
git add agent/data.py agent/agent.py tests/test_agent_agent.py
git commit -m "feat(agent): chat/chat_stream persist 开关，ctx 复用路径同步刷新"
```

### Task 2: ShortTermMemory.save 跳写但推进水位

**Files:**
- Modify: `agent/memory.py:198-219`
- Test: `tests/test_agent_memory.py`

**Interfaces:**
- Consumes: `Context.persist`（Task 1 产出）。
- Produces: `ShortTermMemory.save` 新语义——`ctx.persist` 为 False 时零 DB 写、`_saved_up_to` 仍推进到 `len(ctx.messages)`。

- [ ] **Step 1: 写失败测试**（自足 fake db，不依赖文件内既有 fixture）

```python
class _RecDB:
    def __init__(self):
        self.saved = []
    def save_agent_message(self, session_id, role, content, agent_id="0"):
        self.saved.append((session_id, role, content, agent_id))

@pytest.mark.asyncio
async def test_save_skips_write_but_advances_watermark():
    """persist=False：零 DB 写但水位推进；其后真人轮不补写报告轮行。"""
    from agent.data import Context, Message
    mem = ShortTermMemory(_RecDB())
    ctx = Context(session_id="1", persist=False, messages=[
        Message(role="user", content="指令"),
        Message(role="assistant", content="报告"),
    ])
    written = await mem.save(ctx)
    assert written == 0 and mem._db.saved == []
    assert mem._saved_up_to == 2                    # 水位必须推进
    ctx.persist = True                              # 下一真人轮
    ctx.messages.append(Message(role="assistant", content="真人回复"))
    written = await mem.save(ctx)
    assert written == 1
    assert [c for _, _, c, _ in mem._db.saved] == ["真人回复"]  # 只写新增行，不补 delta
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_agent_memory.py::test_save_skips_write_but_advances_watermark`
Expected: FAIL（现实现无条件写 assistant 行，`mem._db.saved == []` 断言不过）

- [ ] **Step 3: 实现**

`save()` 循环体（memory.py:210-218）：写库条件加 `and getattr(ctx, "persist", True)`；`self._saved_up_to = i + 1` 的推进保持在所有分支上不变。一行注释说明为什么水位必须推进（否则下一轮补写 delta）。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest -q tests/test_agent_memory.py`
Expected: PASS（含既有用例）

- [ ] **Step 5: Commit**

```bash
git add agent/memory.py tests/test_agent_memory.py
git commit -m "feat(memory): save 对 persist=False 轮跳写但推进水位"
```

### Task 3: 报告轮接线——删指令预存、传 persist=False

**Files:**
- Modify: `agent/tasks.py:69-76`（`__init__` 去 db 形参）、`agent/tasks.py:126-146`（`_fire`）
- Modify: `agent/factory.py:316`（装配调用同步）
- Test: `tests/test_agent_tasks.py`

**Interfaces:**
- Consumes: `chat_stream(..., persist: bool = True)`（Task 1 签名）。
- Produces: `_fire` 调用 `agent.chat_stream(instruction, session_id=str(sid), model_name=self.spec.model, persist=False)`，全函数不再出现 `save_agent_message`；`AgentTaskRunner.__init__(self, spec, factory, timezone)`（**db 形参删除**——删预存后 tasks.py 不再触达 DB，零落库由结构保证；factory.py:316 装配调用同步去掉 `self._db` 实参，不留无注明用途的死参数）。

- [ ] **Step 1: 改测试**

`FakeAgent.chat_stream` 签名加 `persist=True` 并记录进 `chat_calls`；`BoomAgent` 的 `chat_stream` override 签名同步加 `persist=True`（否则 fire 传 persist=False 时 TypeError）。改写 `test_fire_resets_running_mode_and_presaves_with_prefix` 为 `test_fire_resets_running_mode_and_persists_nothing`：fire 后 `agent.running_mode == "normal"`、`agent.chat_calls[0]` 的 message 是原指令（含"早报"与窗口时间，无任何前缀）、`persist` 收到 False。新增失败轮用例（用既有 `BoomAgent`）：`await runner._fire()` 正常返回不抛异常（LLM 异常被 `_fire` 吞掉、下一定点继续的现语义不变），且 runner 已无 DB 引用、结构上不可能落行。`_runner` helper 与用例随 `__init__` 去 db 而去掉 db 实参（`FakeDB` 若再无使用者一并删；`test_fire_skips_when_main_session_not_activated` 的 `db.saved == []` 断言改为 `agent.chat_calls == []`——runner 不持有 DB 后，零落库由结构保证）。

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_agent_tasks.py`
Expected: FAIL（现实现预存指令行且不传 persist）

- [ ] **Step 3: 实现**

删除 `agent/tasks.py:139-142` 的 `await asyncio.to_thread(self._db.save_agent_message, ...)` 块及 `REPORT_PREFIX` f-string 拼接（连同只为它 import 的 `DEFAULT_ASSISTANT_ID`、`REPORT_PREFIX`，若无其他使用）；`chat_stream` 调用（agent/tasks.py:143-145）加 `persist=False`；`AgentTaskRunner.__init__` 删 `db` 形参与 `self._db`，`agent/factory.py:316` 装配调用同步去掉 `self._db` 实参。`logger.warning("[%s] 推送失败: ..."` 的 `[Error]` 检查保留不动。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest -q tests/test_agent_tasks.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add agent/tasks.py tests/test_agent_tasks.py
git commit -m "feat(tasks): 报告轮零落库——删指令预存，chat_stream 传 persist=False"
```

### Task 4: REPORT_PREFIX 死代码清理

**Files:**
- Modify: `agent/agent.py:249-253`（常量与注释）、`agent/agent.py:318-326`（`archive_title` 排除分支）
- Test: `tests/test_default_agent.py`（删 `REPORT_PREFIX` import 与两个用例）、`tests/test_agent_tasks.py`（Task 3 已清）

**Interfaces:**
- Consumes: Task 3 之后 `REPORT_PREFIX` 全仓无生产者（CTO 已 grep 核实：生产消费方仅 tasks.py:132,141、agent.py:251,323；memory.py 已不 import）。
- Produces: `archive_title(db, session_id: int) -> str` 语义简化为"首条 user 消息截 30 字"，无排除分支。

- [ ] **Step 1: 更新测试**

`tests/test_default_agent.py`：删 `REPORT_PREFIX` import、删 `test_archive_title_skips_report_prefix` 与 `test_archive_title_all_reports_falls_back`，新增 `test_archive_title_first_user_message_plain`（首条 user 消息截 30 字，无任何前缀排除）。

- [ ] **Step 2: 实现删除**

删 `agent/agent.py:249-251` 的 `REPORT_PREFIX` 常量及其注释；`archive_title`（agent/agent.py:318-326）删 exclude_prefix 分支与 fallback，函数体收敛为取首条 user 消息截 `_ARCHIVE_TITLE_LEN`，docstring 同步改写。

- [ ] **Step 3: 跑测试确认通过 + 残留核查**

Run: `uv run pytest -q tests/test_default_agent.py tests/test_agent_tasks.py`
Expected: PASS
Run: `git grep -n "REPORT_PREFIX" -- '*.py' '*.md' | grep -v docs/specs | grep -v docs/plans`
Expected: 无输出（历史 spec/plan 文档里的提及保留）

- [ ] **Step 4: Commit**

```bash
git add agent/agent.py tests/test_default_agent.py
git commit -m "chore(agent): 删除 REPORT_PREFIX 死代码与 archive_title 排除分支"
```

### Task 5: 全量回归 + 文档同步

**Files:**
- Modify: `docs/specs/2026-12-09-agent-automation-task-weixin-mcp.md`
- Modify: `CLAUDE.md`（定时推送 bullet，约 :426）

**Interfaces:**
- Consumes: 前四个任务的全部产出。

- [ ] **Step 1: 全量回归**

Run: `uv run pytest -q`
Expected: 全绿，零 skip；数字与报告里的总用例数一致（约 1415+，新增用例计入）。

- [ ] **Step 2: 同步 12-09 spec 三处条目与 CLAUDE.md 定时推送 bullet**

CLAUDE.md 定时推送 bullet 两处假话同步：`以【定时报告】前缀预存指令行` 改为 `指令不预存、以临时上下文进模型（persist=False，报告轮零落库）`；句尾 `报告轮随正常对话进记忆提炼（item 49 撤销了报告轮过滤）` 改为 `报告轮零行落库、无可提炼（不进记忆）`。

按本改造更新：第 1 节"任务轮在主会话执行、web 聊天室都可见"改为"任务轮在主会话执行（default agent 实例 + default_lock），**会话与聊天室零可见、零落库，唯一输出微信推送**（2026-12-10 主人定）"；第 3 节"指令先以 REPORT_PREFIX 前缀的 user 消息落库"条目改为"指令不落库、以临时上下文进模型"；第 8 节边界 10"失败轮孤儿行属预期"改为"失败轮零行，痕迹仅在 daemon 日志"。

- [ ] **Step 3: Commit**

```bash
git add docs/specs/2026-12-09-agent-automation-task-weixin-mcp.md
git commit -m "docs: 同步报告轮零落库改造到 12-09 spec"
```
