# 微信定时推送重构（default agent 自动化任务 + weixin_notify MCP 工具）实施文档

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把微信定时推送从"独立报告 agent + config 硬拼"重构为"spec 文件驱动的 default agent 主会话自动化任务"，`weixin_notify` 落地为新 `weixin_server` MCP 子进程工具，同时修 `get_incremental_news` 被 24k 截断的问题。

**Architecture:** `agent/weixin_report.md`（YAML frontmatter + 多行指令正文）由 factory 解析为 `AgentTaskSpec` 挂到 default agent；`AgentTaskRunner` 定点在主会话 fire（持 `default_lock`、重置 `running_mode`、预存指令行）。推送走新 `agent/mcp/weixin_server.py` 子进程的 `weixin_notify` 工具，底层与程序调用共用 `push_text_to_owner`。executor 在 `_execute_tool_calls` 处按工具名查 per-tool 结果上限。

**Tech Stack:** Python 3 异步 daemon（asyncio）、FastMCP（SSE 子进程）、psycopg2 PostgreSQL、pytest。

**Spec:** `docs/specs/2026-12-09-agent-automation-task-weixin-mcp.md`（与本文档一起读；两份都是你的输入）。

## Global Constraints

- 新 MCP 工具名 **`weixin_notify`**；承载于新子进程 `agent/mcp/weixin_server.py`，独立端口（默认 8002）。
- 退场（不得留任何引用）：`report_assistant_definition`、`report_task_from_config`、`REPORT_TASK_INSTRUCTION`、`REPORT_ASSISTANT_ID`、`_load_report_prompt`、`_full_prompt` 的 `REPORT_ASSISTANT_ID` 特判（agent/factory.py:378-379）、`agent/ReportAgent.md`、`agent/tools/tools.py` 的 `make_push_tool`、factory 的 `set_weixin_channel` 与 `weixin_channel` property、`_resolve_tools` 里 `push_weixin_text` 特判（agent/factory.py:396-403）、`main.py` 的 `_setup_report_agent`、config 的 `_load_weixin_notifier_config`/`_validate_weixin_notifier`。
- spec 文件 `agent/weixin_report.md`：frontmatter `name/enabled/times/weekdays_only/model`，正文多行指令；占位只有 `{label}`/`{start}`/`{end}`，渲染**用具名替换，禁止 `str.format`**（正文可能出现其他花括号）。
- per-tool 上限映射 `TOOL_RESULT_CAPS = {"get_incremental_news": 120_000}`，落点在 `_execute_tool_calls` 的 cap 计算（executor.py:561-565）；executor.py:473 的 `cap is None` 兜底分支**不改**。
- 材料覆盖度在**首部**：首行 `【定时报告】原料 · {start} – {end} · 共 {total} 条`，截断时追加 `（已按热度取前 {kept} 条）`；不再有尾注。超预算条目**整条丢弃**，不以标题形式保留——文案与实现严格一致。
- 两个 MCP server 的 host 默认 **`127.0.0.1`**（config 归一化 + CLI `--host` + 启动参数传 host + 启动日志打实际绑定地址）。
- config 新段 `mcp_weixin: {enabled, host, port}`，`enabled` 缺省跟 `weixin.enabled`；`mcp_server.enabled` 只管 news_server，两段独立。
- `LEVEL_MAP` 加 `"weixin_notify": 1`；`get_incremental_news` 维持 `2`。
- 报告轮 fire：现取 `factory.default_agent`/`factory.default_session_id`；持 `factory.default_lock`；锁内 `agent.running_mode = "normal"`；指令以 `REPORT_PREFIX`（"【定时报告】"，agent/agent.py:249）前缀用 `db.save_agent_message(sid, "user", ...)` 预存。
- MemoryExtractor 跳过 `REPORT_PREFIX` 起的整轮（user 行起、到下一条非报告 user 行止）。
- spec 解析在 factory 侧（有 `_models_config` 校验 model 档位）；`default_assistant_definition()` 保持**无参纯函数**；解析结果 build 时缓存，rebuild 沿用缓存不重读文件；`AgentTaskSpec.session_title` 不再设置（死字段，dataclass 保留）。
- 推送函数读 `weixin.enabled`（false 抛错）、account file **每次现读**、调 `_plain_text` 剥 markdown；MCP 工具层捕获转 `[Error]` 文本不 raise。
- 注释只写代码看不出的 why，一行；提交用 conventional commits（`feat:`/`fix:`/`test:`/`docs:`/`refactor:`），每个任务一个 commit。
- 测试命令统一 `python -m pytest <路径> -v`；任何任务做完跑全量 `python -m pytest -x -q` 不得出现新失败。

## Review Focus

（spec 隐含、最可能咬人的五类输入/失败模式；钉住它们的测试在所属任务里。）

1. spec 正文含 JSON 花括号示例 → 具名替换不得 KeyError（Task 2 测试）。
2. 主会话未激活（`default_session_id == 0` 或 default_agent 为 None）→ fire 不跑、日志跳过，下一定点再来（Task 2）。
3. 预算已满时工具不执行、回填 `_CONTEXT_CAP_RESULT` 停手提示的现有行为不回归（Task 4）。
4. account 文件缺失/未登录/`weixin.enabled: false` → `weixin_notify` 返回 `[Error]` 文本，不 raise、不假装成功（Task 6/7）。
5. 单个 MCP server 注册失败 → 显式 RuntimeError 拒启，不做失败降级启动（Task 9）。

---

### Task 1: spec 文件解析器

**Files:**
- Modify: `agent/factory.py`（模块级新增函数，放在 `REPORT_ASSISTANT_ID` 定义附近）
- Test: `tests/test_agent_factory.py`

**Interfaces:**
- Consumes: `AgentTaskSpec`（agent/data.py:244，dataclass 字段 name/times/instruction/weekdays_only/model）。
- Produces: `parse_task_spec_file(path: Path, models: dict) -> AgentTaskSpec | None`——后续 Task 3 的 factory 装配调用它。

- [ ] **Step 1: 写失败测试**

```python
import yaml

def test_parse_task_spec_file_full(tmp_path):
    f = tmp_path / "weixin_report.md"
    f.write_text(
        "---\n"
        "name: weixin-report\n"
        "enabled: true\n"
        'times: ["09:00", "12:00", "20:00"]\n'
        "weekdays_only: true\n"
        "model: distill\n"
        "---\n"
        "执行微信定时推送（{label}）：时间窗 {start} – {end}。\n"
        "调用 get_incremental_news 后用 weixin_notify 推送。\n"
        "示例 {\"a\": 1} 花括号原样保留。\n",
        encoding="utf-8")
    spec = parse_task_spec_file(f, {"distill": {}, "quick": {}})
    assert spec.name == "weixin-report"
    assert spec.times == ["09:00", "12:00", "20:00"]
    assert spec.weekdays_only is True
    assert spec.model == "distill"
    assert "示例 {\"a\": 1}" in spec.instruction
    assert spec.session_title == "定时报告"  # 死字段，走 dataclass 默认

def test_parse_task_spec_file_missing_returns_none(tmp_path):
    assert parse_task_spec_file(tmp_path / "nope.md", {"distill": {}}) is None

def test_parse_task_spec_file_disabled_returns_none(tmp_path):
    # frontmatter enabled: false → None（安全停用语义）

def test_parse_task_spec_file_bad_times_raises(tmp_path):
    # times 含 "9:00"（非 HH:MM）→ pytest.raises(ValueError)

def test_parse_task_spec_file_bad_model_raises(tmp_path):
    # model: "nope" 不在 models → pytest.raises(ValueError)

def test_parse_task_spec_file_empty_times_raises(tmp_path):
    # times: [] → pytest.raises(ValueError)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `python -m pytest tests/test_agent_factory.py -k parse_task_spec -v`
Expected: FAIL with "cannot import name"（函数不存在）。

- [ ] **Step 3: 实现 `parse_task_spec_file`**

用 `yaml.safe_load` 解析 frontmatter（`---` 分隔，取第一个与第二个 `---` 之间）；正文为余下全部内容 `strip()`。文件不存在返回 None 并 `logger.info`；`enabled: false` 返回 None；times 用现成正则 `^([01]\d|2[0-3]):[0-5]\d$` 逐个校验（非法或空列表 `raise ValueError`，文案中文）；model 不在 models `raise ValueError`。返回 `AgentTaskSpec(name=..., times=..., instruction=..., weekdays_only=..., model=...)`——不传 session_title。

- [ ] **Step 4: 跑测试确认通过**

Run: `python -m pytest tests/test_agent_factory.py -k parse_task_spec -v`
Expected: PASS 全绿。

- [ ] **Step 5: Commit**

```bash
git add agent/factory.py tests/test_agent_factory.py
git commit -m "feat(factory): 解析 agent 任务 spec 文件为 AgentTaskSpec"
```

### Task 2: AgentTaskRunner 主会话模式

**Files:**
- Modify: `agent/tasks.py`（`AgentTaskRunner.__init__`、`_fire`，约 :59-148）
- Test: `tests/test_agent_tasks.py`

**Interfaces:**
- Consumes: `parse_task_spec_file` 产物 `AgentTaskSpec`；`factory.default_agent`、`factory.default_session_id`、`factory.default_lock`（agent/factory.py:200-201）；`db.save_agent_message(session_id, "user", text, agent_id=DEFAULT_ASSISTANT_ID)`（DEFAULT_ASSISTANT_ID 从 agent.factory import）；`notify_window`（news/notifier.py:472）。
- Produces: `AgentTaskRunner(spec, factory, db, timezone=None)`——构造签名变更，factory 取代原 agent_getter（Task 3 装配处同步改）；模块级 `_render_instruction(template: str, label: str, start: str, end: str) -> str`。

- [ ] **Step 1: 写失败测试**

```python
def test_render_instruction_named_placeholders():
    tpl = "推送（{label}）窗口 {start} – {end}，示例 {\"k\": 1} 不动"
    out = _render_instruction(tpl, "早报", "2026-12-09 00:00", "2026-12-09 09:00")
    assert out == ("推送（早报）窗口 2026-12-09 00:00 – 2026-12-09 09:00，"
                   "示例 {\"k\": 1} 不动")

def test_fire_skips_when_main_session_not_activated():
    # fake factory: default_session_id=0, default_agent=None
    # 跑 _fire() 后断言 db.save_agent_message 未被调用、chat_stream 未被调用

def test_fire_resets_running_mode_and_presaves_with_prefix():
    # fake factory + fake db：agent.running_mode 预置 "strict"
    # 跑 _fire() 后断言 running_mode=="normal"、
    # save_agent_message 收到以 "【定时报告】" 开头的 user 消息、
    # chat_stream 以该会话 id 调用且 model_name==spec.model

def test_fire_holds_default_lock():
    # fake factory.default_lock 预先锁住 → _fire() 在锁内执行（可用
    # 在 lock 内设置标记、fire 后断言标记被读到的方式验证）
```

- [ ] **Step 2: 跑测试确认失败**

Run: `python -m pytest tests/test_agent_tasks.py -v`
Expected: FAIL（签名/行为不存在）。

- [ ] **Step 3: 实现主会话 `_fire`**

`_render_instruction`：只做三次 `template.replace("{label}", label)` 等具名替换。`__init__` 收 factory 存 `self._factory`。`_fire` 流程：busy 检查与周末判定照旧；`start, end = notify_window(...)`；`instruction = _render_instruction(spec.instruction, _period_label(now), start.strftime(...), end.strftime(...))`；`sid = self._factory.default_session_id`，`agent = self._factory.default_agent`，两者任一无效（sid<1 或 agent None）→ `logger.info` 后 return；`from .agent import REPORT_PREFIX`（函数级导入避循环）；`async with self._factory.default_lock:` 内：`agent.running_mode = "normal"`；`await asyncio.to_thread(self._db.save_agent_message, sid, "user", f"{REPORT_PREFIX}{instruction}", agent_id=DEFAULT_ASSISTANT_ID)`；`async for token in agent.chat_stream(instruction, session_id=str(sid), model_name=self.spec.model)` 收尾。`[Error]` 日志与异常吞掉语义照旧。

- [ ] **Step 4: 跑测试确认通过**（同 Step 2 命令，Expected: PASS）

- [ ] **Step 5: Commit**

```bash
git add agent/tasks.py tests/test_agent_tasks.py
git commit -m "refactor(tasks): 任务 runner 改主会话模式（锁内重置 running_mode + 指令预存）"
```

### Task 3: factory 装配 spec 到 default agent（缓存语义）

**Files:**
- Modify: `agent/factory.py`（`AgentFactory.__init__`/`start`/`build`，:159-314 区域）
- Test: `tests/test_agent_factory.py`

**Interfaces:**
- Consumes: Task 1 的 `parse_task_spec_file`；Task 2 的 `AgentTaskRunner(spec, factory, db, timezone)`。
- Produces: `self._main_task_specs: list[AgentTaskSpec]`（start() 时填充、build() 消费）；default agent 的 `AgentDefinition.tasks` 非空时装配 runner（现有 :304-313 逻辑复用，改传 factory）。

- [ ] **Step 1: 写失败测试**

```python
def test_build_default_agent_attaches_spec_tasks(tmp_path, ...):
    # 写一个合法 spec 文件，factory.start() 后 build(default_assistant_definition())
    # 断言 defn.tasks 含该 spec（或 factory._task_runners 注册了该 spec.name）

def test_rebuild_uses_cached_specs(tmp_path, ...):
    # start() 后改写 spec 文件内容（换 times）→ 再次 build()
    # 断言装配的仍是缓存里的旧 times（重启才生效）

def test_non_default_definition_gets_no_tasks(...):
    # 任一非 DEFAULT_ASSISTANT_ID 的 defn build 后不挂任务
```

- [ ] **Step 2: 跑测试确认失败**（`python -m pytest tests/test_agent_factory.py -v`）

- [ ] **Step 3: 实现装配与缓存**

`start()` 里（现 :236-246 区域）追加：`self._main_task_specs = []`；对 `Path(__file__).parent / "weixin_report.md"` 调 `parse_task_spec_file(path, self._models_config)`，非 None 则 append。`build()` 里在装配 runner 前：`if defn.id == DEFAULT_ASSISTANT_ID and self._main_task_specs: defn = replace(defn, tasks=self._main_task_specs)`（`dataclasses.replace`，不改原 defn 对象）。装配处把 `AgentTaskRunner(spec, lambda: agent, ...)` 改为 `AgentTaskRunner(spec, self, self._db, self._timezone)`。`start_task_runners` 启动日志改为打每个 spec 的 times（原 `_setup_report_agent` 的启动日志角色移到这里）。

- [ ] **Step 4: 跑测试确认通过**（含 Task 2 回归）

- [ ] **Step 5: Commit**

```bash
git add agent/factory.py tests/test_agent_factory.py
git commit -m "feat(factory): default agent 启动装载 spec 任务并缓存"
```

### Task 4: executor per-tool 结果上限

**Files:**
- Modify: `agent/executor.py`（模块常量区 + `_execute_tool_calls`，:549-566）
- Test: `tests/test_agent_executor.py`

**Interfaces:**
- Consumes: 现有 `MAX_LEN = 24576`（executor.py:41）、`_CONTEXT_CAP_RESULT`、`_normalize_tool_result(result, cap)`。
- Produces: `TOOL_RESULT_CAPS: dict[str, int] = {"get_incremental_news": 120_000}`（模块级）。

- [ ] **Step 1: 写失败测试**

```python
def test_incremental_news_result_exceeds_24k_through_tool_calls():
    # 构造 executor + 注册假工具 get_incremental_news，返回 60_000 字符文本
    # 走 _execute_tool_calls（真实路径，ctx.last_input_tokens 设小值）
    # 断言 tool 消息 content 长度 > 24576 且 <= 120_000
    # 对照组：同名假工具 get_hot_topics 返回 60_000 → content 长度 <= 24576

def test_budget_exhausted_still_backfills_cap_result():
    # ctx.last_input_tokens >= budget → 工具不执行，
    # 回填 _CONTEXT_CAP_RESULT（现有行为回归钉住）
```

- [ ] **Step 2: 跑测试确认失败**（`python -m pytest tests/test_agent_executor.py -k caps -v` 或对应测试名）

- [ ] **Step 3: 实现**

`_execute_tool_calls` 的 cap 计算处（:561-565）：`base = TOOL_RESULT_CAPS.get(tc["name"], MAX_LEN)`；预算分支用 `cap = min(base, max(0, budget - ctx.last_input_tokens - added))`，无预算时 `cap = base`。executor.py:473 的兜底分支一行不动。

- [ ] **Step 4: 跑测试确认通过** + 全量回归 `python -m pytest tests/test_agent_executor.py -v`

- [ ] **Step 5: Commit**

```bash
git add agent/executor.py tests/test_agent_executor.py
git commit -m "fix(executor): per-tool 结果上限，get_incremental_news 不再被 24k 截断"
```

### Task 5: get_incremental_news 覆盖度移到首部

**Files:**
- Modify: `agent/mcp/news_server.py`（`get_incremental_news`，:310-350）
- Test: `tests/test_mcp_news_server.py`

**Interfaces:**
- Consumes: 现有 `_render_item`、`_INCREMENTAL_BUDGET = 120_000`、`_db.get_news_in_window`。
- Produces: 返回文本首行含条数与覆盖度，无尾注。

- [ ] **Step 1: 写失败测试**

```python
def test_incremental_header_carries_counts(...):
    # 全量：首行 == "【定时报告】原料 · {start} – {end} · 共 N 条"
    # 且不含尾注行（返回文本不以条数结尾）

def test_incremental_header_carries_truncation_coverage(...):
    # 构造超预算材料 → 首行含 "已按热度取前 K 条"
    # 且截断后首行仍完整存在（覆盖度不丢）
```

- [ ] **Step 2: 跑测试确认失败**

- [ ] **Step 3: 实现**

先算 kept 与 truncated（现有循环保留），再拼首行：全量时 `f"【定时报告】原料 · {start} – {end} · 共 {len(items)} 条"`；截断时追加 `（已按热度取前 {kept} 条）`——超预算条目整条丢弃，**不得**写"其余未提炼仅标题"（旧 footer 文案与实现不符，一并纠正）；返回 `"\n".join([header] + rendered[:kept])`，删掉 footer。

- [ ] **Step 4: 跑测试确认通过**（并跑 `python -m pytest tests/test_mcp_news_server.py -v` 无其他失败）

- [ ] **Step 5: Commit**

```bash
git add agent/mcp/news_server.py tests/test_mcp_news_server.py
git commit -m "refactor(mcp): 增量材料覆盖度前移首行，截断不再丢尾注"
```

### Task 6: 共享推送函数 push_text_to_owner

**Files:**
- Modify: `agent/weixin.py`（模块级新增，放在 `IlinkClient` 定义之后）
- Test: `tests/test_weixin.py`

**Interfaces:**
- Consumes: `load_account`/`account_path`（weixin.py:81,86）、`IlinkClient`（:137）、`ILINK_BASE_URL`（:40）、`_plain_text`、`_split_message`。
- Produces: `async def push_text_to_owner(weixin_cfg: dict, text: str) -> int`——Task 7 的 MCP 工具与程序调用共用；返回发送分片数。

- [ ] **Step 1: 写失败测试**

```python
def test_push_text_to_owner_disabled_raises():
    # weixin_cfg={"enabled": False} → pytest.raises(IlinkError)

def test_push_text_to_owner_no_account_raises(tmp_path):
    # enabled=True、account_file 指向不存在文件 → IlinkError

def test_push_text_to_owner_strips_markdown_and_chunks(monkeypatch):
    # 假 IlinkClient（monkeypatch 记录 send_text 调用）
    # 文本含 "**加粗**" → 发送内容已剥为纯文本；
    # 超过 max_message_chars 的文本 → 分片数 > 1 且逐片 <= max_chars
```

- [ ] **Step 2: 跑测试确认失败**（`python -m pytest tests/test_weixin.py -k push_text_to_owner -v`）

- [ ] **Step 3: 实现**

`weixin_cfg.get("enabled")` 为假 → `raise IlinkError("微信通道已停用")`；`account = load_account(account_path(weixin_cfg["account_file"]))`，为空 → `raise IlinkError("微信通道未就绪（未登录或账号缺失）")`；`client = IlinkClient(base_url=account.get("base_url") or ILINK_BASE_URL, token=account["token"])`；`reply = _plain_text(text)`；按 `max(200, int(weixin_cfg.get("max_message_chars", 3000)))` 分片，逐片 `await client.send_text(recipient=str(account["owner_user_id"]), text=chunk)`，计数；`finally: await client.close()`。`WeixinChannel.notify_text` 保留不动（channel 自身仍用）。每次调用现读 account file——注释一行写明 why（与 daemon 轮询共用账号，login 后下次生效）。

- [ ] **Step 4: 跑测试确认通过**

- [ ] **Step 5: Commit**

```bash
git add agent/weixin.py tests/test_weixin.py
git commit -m "feat(weixin): 模块级 push_text_to_owner，MCP 工具与程序调用共用"
```

### Task 7: weixin_server.py 新 MCP 子进程

**Files:**
- Create: `agent/mcp/weixin_server.py`
- Test: `tests/test_mcp_weixin_server.py`（新建）

**Interfaces:**
- Consumes: Task 6 的 `push_text_to_owner`；`config.load_config`（仿 news_server.py:49-58 的 init 模式）。
- Produces: MCP 工具 `weixin_notify(text: str) -> str`；`main()` 支持 `--transport/--host/--port`（默认 host 127.0.0.1、port 8002）。

- [ ] **Step 1: 写失败测试**

```python
def test_weixin_notify_pushes(monkeypatch):
    # init 全局 weixin cfg 后 monkeypatch push_text_to_owner 记调用
    # 调 weixin_notify("报告全文") → 返回 "已推送（分片自动处理）"

def test_weixin_notify_error_returns_error_text(monkeypatch):
    # monkeypatch push_text_to_owner 抛 IlinkError("微信通道已停用")
    # 返回以 "[Error]" 开头的文本，不 raise

def test_weixin_notify_disabled_returns_error():
    # 全局 weixin cfg enabled=False → "[Error] 微信通道已停用"（不触达 push）
```

- [ ] **Step 2: 跑测试确认失败**（`python -m pytest tests/test_mcp_weixin_server.py -v`）

- [ ] **Step 3: 实现**

仿 news_server 结构：模块级 `mcp = FastMCP("NewsRadar 微信通道", host="127.0.0.1", port=8002, sse_path="/sse")`；`init_db` 同款函数改存全局 `_weixin_cfg = cfg["weixin"]`；`@mcp.tool()` 注册 `weixin_notify(text: str) -> str`：`_weixin_cfg.get("enabled")` 为假直接返回 `"[Error] 微信通道已停用"`；否则 try `await push_text_to_owner(_weixin_cfg, text)` 返回 `"已推送（分片自动处理）"`，except Exception 返回 `f"[Error] 发送失败: {exc}"`；`main()`：`--transport/--host/--port` 参数，SSE 分支 `mcp.settings.host = args.host; mcp.settings.port = args.port`，启动日志打印**实际绑定** `http://{args.host}:{args.port}/sse`。

- [ ] **Step 4: 跑测试确认通过**

- [ ] **Step 5: Commit**

```bash
git add agent/mcp/weixin_server.py tests/test_mcp_weixin_server.py
git commit -m "feat(mcp): weixin_server 子进程承载 weixin_notify 工具"
```

### Task 8: config 新段与退场

**Files:**
- Modify: `config.py`（:299-316 `_load_mcp_server_config`、新增 `_load_mcp_weixin_config`、删 :351-392 notifier 两个函数、`_load_weixin_config` 去掉 notifier 键）、`config/config.yaml`（删 `weixin.notifier` 子段、加 `mcp_weixin` 段、`mcp_server.host` 改 `127.0.0.1`）
- Test: `tests/test_config.py`

**Interfaces:**
- Consumes: `weixin.enabled`（归一化后的键）。
- Produces: `config["mcp_weixin"] = {"enabled": bool, "transport": "sse", "host": "127.0.0.1", "port": 8002}`（enabled 缺省 = `weixin.enabled`）；`config["mcp_server"]["host"]` 默认 `127.0.0.1`（原 `0.0.0.0`）；`config["weixin"]` 不再有 `notifier` 键。Task 9 的 factory/main 消费这两段。

- [ ] **Step 1: 写失败测试**

```python
def test_mcp_weixin_defaults_follow_weixin_enabled():
    # config 无 mcp_weixin 段且 weixin.enabled=true → mcp_weixin.enabled is True
    # weixin.enabled=false → mcp_weixin.enabled is False；显式写 mcp_weixin.enabled 以显式值为准

def test_mcp_server_host_defaults_localhost():
    # 未写 host → "127.0.0.1"

def test_weixin_notifier_section_gone():
    # 归一化后 "notifier" not in config["weixin"]
```

- [ ] **Step 2: 跑测试确认失败**（`python -m pytest tests/test_config.py -v`，同时现有 notifier 校验测试应被移除而非保留改绿）

- [ ] **Step 3: 实现**

按 Produces 写归一化；`config.yaml`：`mcp_server` 下 host 改 `127.0.0.1`（加一行注释 why：无鉴权默认只听本地，远程客户端显式配）；新增：

```yaml
mcp_weixin:
  enabled: true            # 缺省跟 weixin.enabled；false 时子进程不拉、工具不注册
  host: "127.0.0.1"
  port: 8002
```

删除 `weixin.notifier` 子段及其两行注释。删除 `_load_weixin_notifier_config`、`_validate_weixin_notifier` 与 load_config 主体里对校验的调用。

- [ ] **Step 4: 跑测试确认通过** + 修/删现有 notifier 相关测试（显式列出删了哪些，不许静默 skip）

- [ ] **Step 5: Commit**

```bash
git add config.py config/config.yaml tests/test_config.py
git commit -m "feat(config): mcp_weixin 段与 host 收紧，weixin.notifier 退场"
```

### Task 9: supervisor 多进程 + factory 双 server 注册

**Files:**
- Modify: `agent/mcp/supervisor.py`（:19-29 单 cfg 构造改列表）、`agent/factory.py`（`start_mcp_server` :471-477、`start` :236-246、`close` :245-257、`LEVEL_MAP` :40-47、`REPORT_ONLY_MCP_TOOLS` :51、`_mcp_tool` :410、`_resolve_tools` :396-403）、`main.py:46`（supervisor 构造行随新签名改）
- Test: `tests/test_agent_factory.py`、`tests/test_agent_tools.py`、`tests/test_mcp_supervisor.py`（:36,:115 现按单 dict 构造，随新签名改写）

**Interfaces:**
- Consumes: Task 7 的 `agent.mcp.weixin_server` 模块入口；Task 8 产出的 `mcp_server` 与 `mcp_weixin` 两段。
- Produces: `start_mcp_server(module: str, mcp_cfg: dict) -> subprocess`（模块名与 host 参数化）；`MCPSupervisor(cfgs: list[dict])`；`AgentFactory.start()` 注册两个 server 的工具；`self._mcp_clients: list`（双连接）。

- [ ] **Step 1: 写失败测试**

```python
def test_start_mcp_server_passes_host_and_module(...):
    # monkeypatch create_subprocess_exec 记录参数
    # 调 start_mcp_server("agent.mcp.weixin_server", {"transport": "sse",
    #    "host": "127.0.0.1", "port": 8002})
    # 断言命令行含 "-m", "agent.mcp.weixin_server", "--host", "127.0.0.1"

def test_weixin_notify_in_level_map_and_registry(...):
    # LEVEL_MAP["weixin_notify"] == 1；共享注册表含 get_incremental_news（排除已删）

def test_register_failure_raises_not_degrades(...):
    # _register_mcp_tools 返回 None（3 次失败）→ factory.start() 抛
    # RuntimeError，不做降级启动

def test_supervisor_accepts_cfg_list(...):
    # MCPSupervisor([{...news...}, {...weixin...}]) 构造与 start()/stop() 不炸
```

- [ ] **Step 2: 跑测试确认失败**

- [ ] **Step 3: 实现**

`start_mcp_server` 增加 `module` 与 `--host` 参数（现硬编码 `-m agent.mcp.news_server`、只传 transport/port，factory.py:473）；`MCPSupervisor.__init__(cfgs: list[dict])`（每项含 module/host/port/enabled），start/watchdog/stop 对列表循环，日志带模块名区分；factory `start()`：news 段注册（`exclude` 改为不排除——`REPORT_ONLY_MCP_TOOLS` 集合与 `_mcp_tool`、`_resolve_tools` 的 push 特判一并删除）；`mcp_weixin.enabled` 为真再注册 weixin server（enabled 缺省已在 config 层归一化为跟 `weixin.enabled`）；任一注册返回 None → `raise RuntimeError`（沿用 :239-242 语义，两段独立失败独立报错）；`self._mcp_client` 改为 `self._mcp_clients` 列表，`close()` 逐个关。`LEVEL_MAP` 加 `"weixin_notify": 1`。**同一步内**把 `main.py:46` 的 `MCPSupervisor(self.config.get("mcp_server", {}))` 改为按两段 enabled 过滤出 cfgs 列表（每项含 module/host/port）——保证本任务 commit 后 daemon 可启动，Task 10 只做剩余接线。

- [ ] **Step 4: 跑测试确认通过** + `python -m pytest tests/test_agent_factory.py tests/test_agent_tools.py tests/test_mcp_supervisor.py -v`

- [ ] **Step 5: Commit**

```bash
git add agent/mcp/supervisor.py agent/factory.py main.py tests/test_agent_factory.py tests/test_agent_tools.py tests/test_mcp_supervisor.py
git commit -m "feat(mcp): supervisor 多进程化，双 server 注册与显式失败"
```

### Task 10: main.py 剩余接线与三档启动行为

**Files:**
- Modify: `main.py`（删 :71-84 `_setup_report_agent`、:161 `set_weixin_channel`；run() 装配段 :140-170）
- Test: `tests/test_main_daemon.py`

**Interfaces:**
- Consumes: Task 9 已完成的 supervisor cfgs 构造（三档过滤行为在本任务钉测试）。
- Produces: daemon 启动日志一次报出拉起的 MCP server 与任务 runner times。

- [ ] **Step 1: 写失败测试**

```python
def test_supervisor_gets_both_server_cfgs(...):
    # weixin.enabled=true → supervisor 收到 news + weixin 两段
    # weixin.enabled=false → 只收到 news 段（weixin server 不拉）
    # mcp_server.enabled=false、mcp_weixin.enabled=true → 只收到 weixin 段
```

- [ ] **Step 2: 跑测试确认失败**

- [ ] **Step 3: 实现**

删除 `set_weixin_channel(channel)` 与 `_setup_report_agent()` 调用及函数本体；`WeixinChannel` 构建与轮询 task 保留（收发通道不变）；启动日志改由 `start_task_runners` 打（Task 3 已做）；supervisor 构造与三档过滤已在 Task 9 落地，此处只删死接线。

- [ ] **Step 4: 跑测试确认通过**

- [ ] **Step 5: Commit**

```bash
git add main.py tests/test_main_daemon.py
git commit -m "refactor(main): 双 MCP server 装配，报告 agent 接线退场"
```

### Task 11: MemoryExtractor 报告轮整段过滤

**Files:**
- Modify: `agent/memory.py`（提炼消费循环 :730-750 区域，`get_session_messages_since` 取回 rows 之后）
- Test: `tests/test_agent_memory.py`

**Interfaces:**
- Consumes: `REPORT_PREFIX`（agent/agent.py:249，模块级 import）。
- Produces: 过滤后的 rows 进 `_split_batches`——报告轮（指令 user 行起、到下一条非报告 user 行止）不进提炼。

- [ ] **Step 1: 写失败测试**

```python
def test_report_turns_excluded_from_extraction():
    # rows: 普通 user 轮 + 【定时报告】前缀 user 行 + assistant 报告 + 普通新 user 轮
    # 过滤后只剩两个普通轮；REPORT_PREFIX 行与报告 assistant 行都被剔除

def test_all_report_rows_removed():
    # 全部为报告轮 → 过滤后 rows 为空：不调 LLM，但游标仍提交推进
    # （沿用 memory.py 零记录也提交只推游标的既有原则，避免每轮重读）
```

- [ ] **Step 2: 跑测试确认失败**（`python -m pytest tests/test_agent_memory.py -k report -v`）

- [ ] **Step 3: 实现**

在 rows 循环消费处新增纯函数 `_drop_report_turns(rows) -> list`：遍历，遇 `role=="user" and content.startswith(REPORT_PREFIX)` 进入跳过态直到下一条不以该前缀开头的 user 行；跳过态中所有行丢弃。接入提炼消费点；过滤后 rows 为空 → **仍提交游标**（records=[]，与零记录也推游标的既有语义一致），不调 LLM。

- [ ] **Step 4: 跑测试确认通过**

- [ ] **Step 5: Commit**

```bash
git add agent/memory.py tests/test_agent_memory.py
git commit -m "feat(memory): 提炼跳过定时报告整轮，新闻报告不进长期记忆"
```

### Task 12: spec 文案落盘 + 全量退场清理 + 文档同步

**Files:**
- Create: `agent/weixin_report.md`（内容用下面 Step 3 的已批准文案，一字不改）
- Modify: `agent/factory.py`、`agent/tools/tools.py`、`CLAUDE.md`、`docs/` 下涉及旧机制的段落
- Test: 全量回归

**Interfaces:**
- Consumes: 前面全部任务。
- Produces: 仓库里不存在任何报告 agent 残留引用。

- [ ] **Step 1: 全仓 grep 确认残留清单**

Run: `grep -rn "report_assistant_definition\|REPORT_TASK_INSTRUCTION\|REPORT_ASSISTANT_ID\|_load_report_prompt\|make_push_tool\|set_weixin_channel\|weixin_channel\|_setup_report_agent\|_load_weixin_notifier_config\|_validate_weixin_notifier\|push_weixin_text\|ReportAgent\|REPORT_ONLY_MCP_TOOLS" --include='*.py' --include='*.md' .`
Expected: 仅 tests 里待删用例与文档待改段落命中；生产代码零命中（`push_weixin_text` 特判、`build_push_weixin_text` 字样、factory 的 `weixin_channel` property/`_weixin_channel` 字段不残留）。

- [ ] **Step 2: 删除残留生产代码与对应测试**

删 `agent/factory.py` 的 `report_assistant_definition`/`report_task_from_config`/`REPORT_TASK_INSTRUCTION`/`REPORT_ASSISTANT_ID`/`_load_report_prompt`/`_full_prompt` 特判两行；删 `agent/tools/tools.py` 的 `make_push_tool`；删 `agent/ReportAgent.md` 文件；tests 里仅测旧机制的用例逐个删除（在 commit message 里列出名字）。禁止 skip 代替删除。

- [ ] **Step 3: 落盘已批准的 weixin_report.md**

```markdown
---
name: weixin-report
enabled: true
times: ["09:00", "12:00", "20:00"]
weekdays_only: true
model: distill
---

执行微信定时推送（{label}）：时间窗 {start} – {end}。

工作流程固定三步，最多两次工具调用：
1. 调用 get_incremental_news(start, end) 拉取窗口增量原料（只拉一次，不要重复拉取）。
2. 基于原料汇总成报告，用 weixin_notify 推送报告全文（只推一次）。
3. 收尾简短确认。

报告成文要求：
- 两段式正文：先按主题方向（宏观政策、市场行情、行业公司、海外要闻等）归纳窗口内主要事件，覆盖原料的主要方向、不逐条罗列；末尾一两句全局视角总结，讲清窗口内的趋势、关联或值得盯的点。
- 首行报告头（必须）：【定时报告】{label} · {start} – {end} · N 条；label/start/end 用本指令给出的时段标签与时间窗，N 取材料首部的条数。
- 纯文本输出：不要 markdown、不要列表符号、不要自拟额外标题行。全文控制在 2500 字以内；原料很多时只保留最重要的内容。
- 材料首部注明已按热度截断时，如实按截断后的材料汇总，并在归纳里说明覆盖度。
- 窗口内无增量：不调用推送工具，简短说明"本时段无新增新闻"后结束。
- weixin_notify 返回 [Error] 时：如实说明推送失败及原因，不要重试、不要假装已推送成功。

纪律：
- 只依据原料与工具返回成文，不编造新闻；材料里没有的不写。
- 报告是给主人看的微信消息，语句紧凑、信息密度高，不要寒暄。
```

- [ ] **Step 4: 文档同步**

更新 `CLAUDE.md` 与 `docs/` 里描述"报告 agent / weixin.notifier / 推送装配路径"的段落为新机制（spec 文件、weixin_server、三档开关）；grep 确认旧描述零残留。

- [ ] **Step 5: 全量回归 + 启动冒烟**

Run: `python -m pytest -x -q`
Expected: 全绿，无 skip 新增。若项目有本地启动冒烟方式（README/Makefile），按其跑一次 daemon 启动，确认启动日志打出 MCP server 实际绑定 127.0.0.1 与任务 runner times；没有就不做，报告里注明未验证。

- [ ] **Step 6: Commit**

```bash
git add agent/weixin_report.md agent/factory.py agent/tools/tools.py CLAUDE.md docs/ tests/
git rm agent/ReportAgent.md
git commit -m "refactor: 报告 agent 全量退场，spec 文案落盘，文档同步"
```

---

## 执行注意（worker 必读）

- 你在一个独立 workspace 的分支上做；全部任务完成后开 PR（标题 `refactor: 微信定时推送重构——default agent 自动化任务 + weixin_notify MCP 工具`），PR 描述引用 spec 与本 plan 路径。你拥有这个 PR 直到可合并：盯 checks、回应评审、修完再报。
- 测试遇到需要 DB 的用例时按 `tests/conftest_db.py` 的既有 fixture 走，不新造数据库 harness。
- 旧机制用例的归属：哪个任务改动让旧用例过不了，就由那个任务改写或删除该用例（例如 test_agent_tasks.py 里按旧 runner 签名构造的用例归 Task 2，test_mcp_supervisor.py 的旧 dict 构造归 Task 9）；Task 12 的 grep 只兜底。禁止把该删的旧用例改成绿来"保平安"。
- 发现 plan 与代码对不上（行号漂移正常，语义对不上才算）：停下，在报告里写明差异，不要自行改设计。
