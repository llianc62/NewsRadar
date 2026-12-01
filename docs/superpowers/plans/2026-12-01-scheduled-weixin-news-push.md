# 定时微信新闻推送 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 每个工作日 9:00/12:00/20:00 通过微信 iLink 通道向主人推送增量新闻汇总报告。

**Architecture:** TaskScheduler 增加定点时刻（times）模式；新模块 `news/push.py` 承载推送流水线（代码管窗口/过滤/排序，LLM 经 ModelHub 协议分派汇总，失败回退纯列表）；main.py 把 WeixinBridge 的发送能力以闭包注入并注册调度任务。

**Tech Stack:** Python 3.13 / asyncio / PostgreSQL(psycopg2) / LangChain client / pytest（PG 测试走 mock cursor + capture_sql，不起真库）。

**Spec:** `docs/superpowers/specs/2026-12-01-scheduled-weixin-news-push-design.md`（计划从 spec 立论，执行者两份都读）

## Global Constraints

- `TaskScheduler.register(name, job, interval_min)` 现有契约不能破坏——Crawl/Sync 在用，interval 模式行为不变。
- 调度器只管时刻不跳周末；工作日判断在 job 内（`weekdays_only`）。
- 新闻入选集合由代码确定性产出（窗口 + 黑名单 + heat 排序 + max_items 截断）；LLM 只做汇总。
- LLM client 一律经 `agent/model_hub.py` 的 `ModelHub(config["agent"]["models"]).get(name)` 构建协议分派，不得照搬 `news/analyzer/agent.py` 硬编码的 OpenAIClient。
- 推送对象固定 `owner_user_id`；单条上限 `weixin.max_message_chars`（默认 3000），分片用现有 `_split_message`。
- 配置键：`weixin.notifier.{enabled,times,weekdays_only,model,max_items}`，时区沿用 `app.timezone`。
- 失败不重试、停机不补推、窗口零增量静默跳过。
- 测试风格对齐 `tests/` 现有模式（async 测试见 test_daemon_scheduler.py；PG 查询测试见 test_postgres_query_methods.py + tests/conftest_db.py 的 capture_sql）。

## Review Focus

1. **times 乱序/重复**（`["20:00","09:00","12:00"]`）→ 排序后计算下一触发点与窗口，结果正确 — Task 1（`test_next_trigger_sorts_times`）+ Task 4（`test_compute_window_sorts_times`）。
2. **手动触发落在非触发时刻**（如 10:30）→ 窗口为 [09:00, 10:30)，不空窗不报错 — Task 4（`test_compute_window_mid_morning`）。
3. **LLM 返回超长**（超过 max_message_chars×0.9）→ 截断到限额再发，不炸 send — Task 4（`test_llm_output_truncated`）。
4. **微信未登录**（bridge client 为 None）→ push_text 抛错、job 捕获后返回 success=False，不冒泡崩溃 — Task 5（`test_push_text_no_client_raises`））+ Task 4（`test_send_failure_returns_false`）。
5. **times 空列表** → main.py 不注册 WeixinPush 任务，启动不报错 — Task 5（`test_main_skips_register_when_times_empty`）。
6. **周一 9:00 触发** → 窗口起点为周日 20:00（跨周末日历回溯）— Task 4（`test_compute_window_monday_morning`）。

---

### Task 1: TaskScheduler 定点模式

**Files:**
- Modify: `daemon.py`（register 签名与 `_timer`）
- Test: `tests/test_daemon_scheduler.py`

**Interfaces:**
- Produces: `register(self, name: str, job: Callable, interval_min: int | None = None, times: list[str] | None = None) -> None`（interval_min 与 times 互斥，都传或都不传 raise ValueError）。
- Produces: 模块级纯函数 `next_trigger(now: datetime, times: list[str]) -> datetime`（此刻之后列表中最早的触发时刻；今天都过了取明天第一个；times 需先排序/去重处理）。
- Consumes: 无新依赖；`_timer` times 模式循环 = 算 next_trigger → `_sleep_or_shutdown((next - now).total_seconds())` → lock 未持有则 put None。

- [ ] **Step 1: 写失败测试**（追加到 tests/test_daemon_scheduler.py）

```python
def test_register_rejects_both_interval_and_times():
    scheduler = TaskScheduler()
    with pytest.raises(ValueError):
        scheduler.register("x", job, interval_min=60, times=["09:00"])

def test_register_rejects_neither_interval_nor_times():
    with pytest.raises(ValueError):
        scheduler.register("x", job)

def test_next_trigger_today_later():
    # now=08:00, times=[09:00,12:00,20:00] → 今日 09:00
def test_next_trigger_today_all_passed():
    # now=21:00, times=[09:00,12:00,20:00] → 明日 09:00
def test_next_trigger_sorts_times():
    # times=["20:00","09:00","12:00"] 乱序输入，结果与有序一致
```

- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_daemon_scheduler.py -v -k "next_trigger or rejects"`，预期 FAIL（函数不存在 / register 不收 times）。
- [ ] **Step 3: 实现** — daemon.py：`next_trigger` 模块级函数（HH:MM 解析、排序、跨天回溯）；`register` 增 times 参数与互斥校验；`_timer` 按 entry 里有无 times 分支，interval 分支代码不动。
- [ ] **Step 4: 跑测试确认通过** — `pytest tests/test_daemon_scheduler.py -v`，全 PASS（含既有用例，确认 interval 契约未破坏）。
- [ ] **Step 5: Commit** — `git commit -m "feat(daemon): TaskScheduler 支持每日定点时刻注册（times 模式）"`

### Task 2: weixin.notifier 配置归一化

**Files:**
- Modify: `config.py`（`_load_weixin_config` + load_config 主体的 model 校验）
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `config["weixin"]["notifier"]` = `{"enabled": bool, "times": list[str], "weekdays_only": bool, "model": str, "max_items": int}`；默认 `False / [] / True / "distill" / 30`。
- Produces: load_config 主体校验——`notifier.enabled` 为 True 时 `notifier.model` 必须是 `agent.models` 已有档位、`times` 每项匹配 `^([01]\d|2[0-3]):[0-5]\d$`，否则 raise ValueError。

- [ ] **Step 1: 写失败测试**：缺省值正确；`times: ["9:00"]`（非法格式）报错；`model: "不存在档"` 报错；`enabled: false` 时不做 model 校验（允许暂存无效值）。
- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_config.py -v -k notifier`。
- [ ] **Step 3: 实现** — `_load_weixin_config` 透传归一化 notifier 子段（不含 env 覆盖）；档位校验放 load_config 主体（weixin 与 agent 都归一化之后，能拿到 `agent.models`）。
- [ ] **Step 4: 跑测试确认通过** — `pytest tests/test_config.py -v`。
- [ ] **Step 5: Commit** — `git commit -m "feat(config): weixin.notifier 配置段归一化与校验"`

### Task 3: postgres.get_news_in_window

**Files:**
- Modify: `storage/postgres.py`
- Test: `tests/test_postgres_query_methods.py`

**Interfaces:**
- Produces: `get_news_in_window(self, start: str, end: str, limit: int = 30) -> List[Dict]`（start/end 为 `%Y-%m-%d %H:%M:%S` 字符串）。
- SQL 语义：`WHERE COALESCE(crawled_at, created_at) >= %s AND COALESCE(crawled_at, created_at) < %s`，`ORDER BY heat_score DESC NULLS LAST`，`LEFT JOIN news_distilled ON news_articles.url = news_distilled.url`，返回 get_recent_news 同列 + `distill_summary / event_type / key_facts`。
- 不改 `get_recent_news`（web 在用，日期过滤是天粒度，不碰）。

- [ ] **Step 1: 写失败测试**：用 conftest_db 的 capture_sql/mock cursor 模式断言——窗口边界条件出现在 SQL、JOIN 了 news_distilled、排序为 heat_score DESC NULLS LAST、limit 传参正确（参照同文件既有 query 方法的测试写法）。
- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_postgres_query_methods.py -v -k window`。
- [ ] **Step 3: 实现** — 单个新方法，列清单对齐 `get_recent_news` 的 SELECT。
- [ ] **Step 4: 跑测试确认通过** — `pytest tests/test_postgres_query_methods.py -v`。
- [ ] **Step 5: Commit** — `git commit -m "feat(storage): get_news_in_window 增量窗口查询（含 distilled JOIN）"`

### Task 4: 推送流水线 news/push.py

**Files:**
- Create: `news/push.py`
- Test: `tests/test_news_push.py`（新建）

**Interfaces:**
- Produces: 模块级纯函数 `compute_window(now: datetime, times: list[str]) -> tuple[datetime, datetime]`（start = 日历上早于 now 的最近触发点，跨天回溯昨日；end = now）。
- Produces: `class WeixinPushNotifier(config: dict, db, send: Callable[[str], Awaitable[None]])`，`async def run(self) -> dict`（返回 `{"success": bool, "summary": str}`，scheduler 契约）。
- Consumes: Task 3 的 `db.get_news_in_window(start, end, limit)`；`ModelHub(config["agent"]["models"]).get(notifier["model"])` 的 `await client.chat(messages=[...])`；黑名单 `config["notification"]["black_list"]`。
- 内部顺序：weekdays 判断 → compute_window（结果格式化为 `%Y-%m-%d %H:%M:%S` 后传入 get_news_in_window）→ 查询 → 黑名单过滤 → 0 条静默返回 → 截断 max_items → LLM 汇总（prompt 含每条 标题/来源/tier/热度/distill_summary/key_facts，要求输出带时段头纯文本，`max_message_chars * 0.9` 限额内）→ 异常或超长则 `_fallback_list`（标题 · 来源 · 热度）→ `send(text)`。

- [ ] **Step 1: 写失败测试**（fake db / fake send / mock ModelHub，不起真库真模型）：

```python
def test_compute_window_noon():      # now=12:00 → (09:00, 12:00)
def test_compute_window_monday_morning():  # 周一 09:00 → (周日 20:00, 周一 09:00)
def test_compute_window_mid_morning():     # now=10:30（手动触发）→ (09:00, 10:30)
def test_compute_window_before_first_point():  # now=08:00 → (昨日 20:00, 08:00)
def test_compute_window_sorts_times():     # 乱序 times 结果一致

async def test_run_weekend_skips():        # 周六触发：不查库、不 send
async def test_run_zero_items_silent():    # 0 条：不调 send，success=True
async def test_run_llm_success():          # mock chat 返回 → send 收到含时段头的汇总
async def test_run_llm_failure_falls_back():  # chat 抛错 → send 收到纯标题列表
async def test_llm_output_truncated():     # chat 返回超长 → 截断到限额再 send
async def test_send_failure_returns_false():  # send 抛错 → success=False，不冒泡
```

- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_news_push.py -v`。
- [ ] **Step 3: 实现** — `news/push.py`：compute_window + WeixinPushNotifier + `_fallback_list`；LLM 调用包在 try/except + asyncio.wait_for（60s，对齐 distill 超时）；黑名单过滤复用 news/notifier.py 的 `rules_blacklist`。
- [ ] **Step 4: 跑测试确认通过** — `pytest tests/test_news_push.py -v`。
- [ ] **Step 5: Commit** — `git commit -m "feat(news): 微信定时推送流水线（窗口计算 + LLM 汇总 + 回退列表）"`

### Task 5: bridge.push_text 与 main.py 接线

**Files:**
- Modify: `agent/weixin.py`（WeixinBridge.push_text）
- Modify: `main.py`（注册 WeixinPush）
- Test: `tests/test_weixin.py`、`tests/test_main_daemon.py`

**Interfaces:**
- Produces: `WeixinBridge.push_text(self, text: str) -> None`（async；client 为 None 时 raise IlinkError("微信通道未就绪")；否则 `_split_message(text, max_message_chars)` 分片、逐片 `await self.client.send_text(recipient=owner_id, text=片)`）。
- Consumes: Task 4 的 `WeixinPushNotifier`、Task 1 的 `register(..., times=...)`、Task 2 的 `config["weixin"]["notifier"]`。
- main.py 接线：WeixinBridge 启动分支内，notifier["enabled"] 且 notifier["times"] 非空时，构造 `WeixinPushNotifier(config, self.db, bridge.push_text)` 并 `self._scheduler.register("WeixinPush", notifier.run, times=notifier["times"])`。

- [ ] **Step 1: 写失败测试**：push_text 分片数与 send_text 调用次数一致（长文本 7000 字 / 上限 3000 → 3 次）；client 为 None 抛 IlinkError；main 侧——notifier.enabled=False 或 times=[] 时不注册（沿用 test_main_daemon.py 的装配断言模式）。
- [ ] **Step 2: 跑测试确认失败** — `pytest tests/test_weixin.py tests/test_main_daemon.py -v -k "push or weixin_push"`。
- [ ] **Step 3: 实现** — bridge 方法 + main 接线（注意 bridge 在 `weixin.enabled` 分支内创建，notifier 依赖它的实例；push_text 里 client/owner 未就绪统一抛 IlinkError，由 notifier.run 捕获记日志返回 success=False）。
- [ ] **Step 4: 跑测试确认通过** — `pytest tests/test_weixin.py tests/test_main_daemon.py -v`。
- [ ] **Step 5: Commit** — `git commit -m "feat(weixin): push_text 主动推送接口 + daemon 注册 WeixinPush 定时任务"`

### Task 6: 配置样例、回归与收尾

**Files:**
- Modify: `config/config.yaml`（weixin 段加 notifier 示例，enabled: false）、`env.example` 如需
- Test: 全量回归

- [ ] **Step 1: config.yaml 的 weixin 段追加 notifier 示例块（enabled: false，注释说明各键），与 spec §1 一致。**
- [ ] **Step 2: 全量回归** — `pytest tests/ -x -q`，预期全 PASS；确认无 skip 新增、无被注释用例。
- [ ] **Step 3: 手动验收准备**——汇报里写明验收命令：daemon 起来后在 web/调试端 `scheduler.trigger("WeixinPush")` 手动触发一条真实推送到微信，请主人确认格式与分片（worker 无法自己验微信端，这项标注"待主人验收"）。
- [ ] **Step 4: Commit** — `git commit -m "docs(config): weixin.notifier 配置样例 + 定时推送收尾"`（含 spec 与 plan 两个文档文件的首次提交，若前面 Task 未提交它们）。

## Spec Coverage 自查（已跑）

spec §1 配置→Task 2/6；§2 调度→Task 1；§3 流水线→Task 3/4；§4 接线→Task 5；§5 边界表六行→Task 4（周末/零增量/发送失败）、Task 1（晚醒=自然延长）、Task 5（空 times 不注册）、停机不补推=无状态设计本身；§测试清单→各 Task Step 1 + Review Focus 六条。
