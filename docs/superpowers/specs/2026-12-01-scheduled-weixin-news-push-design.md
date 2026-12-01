# 定时微信新闻推送（weixin.notifier）设计

日期：2026-12-01
状态：待主人确认（已完成 builder check，三处含糊已修正，见文末记录）
关联：item 5「定时新闻推送」

## 意图

每个工作日 9:00 / 12:00 / 20:00（Asia/Shanghai），通过个人微信（iLink 通道）向主人推送该时段的**增量新闻汇总报告**——让主人在早/午/晚三个时间点不主动查询也能扫到当段要闻，报告是"汇总"而非标题堆砌。

## 目标

- 定点时刻调度：工作日 9:00、12:00、20:00 触发（时区沿用 `app.timezone`）。
- 增量语义：**固定窗口**——9 点报覆盖昨 20:00→今 9:00，12 点报覆盖 9:00→12:00，20 点报覆盖 12:00→20:00。
- 报告生成：代码负责窗口、过滤、排序、截断（确定性），LLM 负责汇总成文（≤ 微信单条上限）；LLM 失败回退纯标题列表。
- 配置落在 `config.yaml` 的 `weixin.notifier` 子段。

## 非目标

- 群聊、图片/媒体消息（iLink 通道第一版只支持文字私聊）。
- 法定节假日日历——只做周一~周五判断，节假日照推（局限，见边界）。
- 多收件人——推送对象固定为 `owner_user_id`（扫码本人）。
- 邮件通知（`news/notifier.py`）改造——两条通知路径互不影响。
- 补推机制——停机错过的推送点直接跳过。

## 反目标

- 推送轰炸：发送失败不重试，不做"错过后补发"。
- 让 LLM 决定选哪些新闻：入选集合必须由代码确定性产出。

## 约束

- iLink `send_text` 只发纯文本；单条上限 `weixin.max_message_chars`（默认 3000），超长用现有 `_split_message` 分片。
- 推送依赖微信通道已登录（`account.json` 有效 + bridge 已起）；未登录时记日志跳过。
- `TaskScheduler.register(name, job, interval_min)` 现有契约不能破坏（Crawl/Sync 在用）。
- 汇总模型用 `agent.models` 现有档位之一，默认 `distill`。
- shortcut: 窗口边界按 `app.timezone` 计算，而 `postgres.py` 的时间解析偏移硬编码 +08:00（`_timezone_offset`）；两者在 Asia/Shanghai 下一致，若改时区需同步排查该硬编码。

## 方案（已拍板）

三个决策主人均选推荐方案（2026-12-01，Home Chat）：

| 决策 | 选定 | 落选方案与原因 |
|------|------|----------------|
| 定时机制 | A：扩展 TaskScheduler 支持定点时刻列表 | B（WeixinBridge 内独立协程）：绕开统一调度器，防重入/优雅关闭要自己再写一遍 |
| 报告生成 | A：代码筛选排序 + LLM 汇总，失败回退纯列表 | B（纯规则列表）：最稳但不是"汇总报告"，与意图不符 |
| 增量窗口 | A：固定窗口，无状态 | B（动态窗口=距上次成功推送）：需持久化 last_push，多一份状态，收益仅是停机补齐时段 |

配置子段名 `notifier`（主人指定，不用 `push`）。

## 设计

### 1. 配置

```yaml
weixin:
  # ...现有字段不动...
  notifier:
    enabled: false
    times: ["09:00", "12:00", "20:00"]   # HH:MM 列表，空 = 不注册任务
    weekdays_only: true                   # false 则每天推
    model: "distill"                      # agent.models 档位
    max_items: 30                         # 送入 LLM 的条数上限
```

`config.py` 的 `_load_weixin_config` 需扩展：归一化 `notifier` 子段（times 校验为 `HH:MM` 列表、model 必须是 `agent.models` 已有档位、数值字段给默认值）。现有字段与 env 覆盖逻辑不动；notifier 子段暂不加 env 覆盖。

`weixin.notifier.enabled` 只在 `weixin.enabled` 也为 true 时生效。

### 2. 调度扩展（`daemon.py`）

`register` 增加可选参数 `times: list[str] | None = None`：

- `interval_min` 与 `times` 互斥，都传（或都不传）报 `ValueError`。
- interval 模式行为完全不变。
- times 模式：timer 每轮计算"下一个触发时刻"（此刻之后列表中最早的；今天都过了取明天第一个），`_sleep_or_shutdown` 睡到那一刻再 put。**只管时刻，不管星期**——工作日判断不放调度器。
- lock 持有期间跳过本次 put，与现有防重入语义一致。

### 3. 推送流水线（新模块 `news/push.py`）

类 `WeixinPushNotifier(config, db, send)`：

- `db`：PostgreSQL 实例（daemon 已持有）。
- `send`：`async (text: str) -> None`，由 main.py 用 WeixinBridge 提供——模块不依赖 iLink 细节，便于测试。
- `async def run() -> dict`：job 体（零参，与 scheduler 现有 `await job()` 调用一致），内部自取 now；返回 `{"success", "summary"}` 给 scheduler。

流程：

1. **工作日判断**：`weekdays_only` 且周六/日 → 直接返回。调度器不跳周末（timer 周末照常唤醒，job 判断后空转返回，无副作用）——保持调度器纯粹"只管时刻"。
2. **窗口计算**：起点 = `times` 列表中**日历上早于 now 的最近一个触发点**（跨天回溯昨日的点；不关心该点是否真的推送过——周末被 job 跳过的点也按日历算，周一 9:00 的窗口自动是 [周日 20:00, 周一 9:00)）；终点 = **now**。不引入"计划触发时刻"参数：timer 晚醒几分钟只是窗口自然延到 now，手动触发（`scheduler.trigger`）拿到的是截至此刻的最新增量，两种情况语义都正确。
3. **查询**：`postgres.py` 新增 `get_news_in_window(start_ts, end_ts, limit)`——按 `COALESCE(crawled_at, created_at)` 过滤，`heat_score DESC` 排序，返回现有列 + LEFT JOIN `news_distilled`（summary/key_facts/event_type，给 LLM 更好的原料）。不复用 `get_recent_news`：其日期过滤是 `::date` 天粒度且被 web 在用，改语义有回归风险。
4. **过滤**：复用 `notification.black_list`（源黑名单，与邮件报告同一份配置）。
5. **零增量**：静默返回，不发"无新增"。
6. **截断**：`max_items` 条。
7. **LLM 汇总**：模型 client 经 `agent/model_hub.py` 的协议分派构建（openai/anthropic 协议档位都可用，**不要**照搬 `news/analyzer/agent.py` 硬编码的 OpenAIClient——notifier.model 允许配任意档位）；输入为每条的 标题/来源/tier/热度/摘要(key_facts)，要求输出带时段头（如「早报 · 昨20:00–今9:00 · N 条」）的纯文本汇总，长度 ≤ `max_message_chars * 0.9`（预留分片余量）。
8. **回退**：LLM 异常/超时/超长 → 纯标题列表（标题 · 来源 · 热度），保证按时推送。
9. **发送**：`send(text)`；分片由 bridge 侧 `_split_message` 处理。
10. 失败（发送异常、未登录）记日志返回 `success: false`，不重试。

### 4. 接线（`main.py`）

- WeixinBridge 启动后，若 `weixin.notifier.enabled` 且配置有效：`scheduler.register("WeixinPush", job, times=[...])`。job 为闭包，捕获 bridge/db/config，调 `notifier.run(now)`。
- `WeixinBridge` 新增 `async def push_text(text: str) -> None`：内部用 `self.client.send_text(owner_user_id, ...)`；client 未就绪（未登录/通道未起）抛错，由 job 捕获记日志。
- 手动触发一次推送走现有 `scheduler.trigger("WeixinPush")`（web/调试复用现有机制）。

### 5. 边界行为（默认值已与主人对齐）

| 情形 | 行为 |
|------|------|
| 周末 | 静默跳过（节假日不识别，照推） |
| 窗口内 0 条 | 静默跳过 |
| 停机错过触发点 | 跳过，不补推（下一个点正常） |
| 微信未登录/发送失败 | 记日志 `success: false`，不重试 |
| daemon 卡点重启 | timer 从"现在"算下一触发点，不会立即补触发 |

## 测试与验证

- **单测**（pytest，沿用 tests/ 现有风格）：
  - times 模式下一触发点计算：今日下一个 / 今日已过取明日（调度器不跳周末，周五 20:00 后取周六 9:00）。
  - 窗口计算：起点 = 日历上早于 now 的最近触发点（12:00 触发 → [09:00, now)；周一 9:00 触发 → [周日 20:00, now)；now 早于当日首点 → 回溯昨日末点）。
  - job 的工作日判断：周末触发直接返回、不查库不发消息。
  - `register` 互斥参数校验。
  - 流水线：fake db + fake send，LLM mock 成功 → 汇总文本；mock 失败 → 回退列表格式；0 条 → 不调 send。
  - `_load_weixin_config` 的 notifier 归一化（缺字段默认值、非法 times 报错）。
- **验收**（主人参与）：daemon 起来后 `scheduler.trigger("WeixinPush")` 手动触发一次，真发一条到微信确认格式与分片。

## 留给实施者的细节

- `get_news_in_window` 的具体 SQL（列清单对齐 `get_recent_news`，JOIN distilled 取哪些字段）。
- LLM prompt 文案与汇总的具体版式（含报告头格式）。
- 回退列表的排版细节。
- 日志用 print 还是 logger（对齐 daemon 现有风格）。

## 修订记录

- 2026-12-01 builder check 后修正三处：
  1. 调度器不跳周末（原文测试清单"周五后取周一"与"调度器不管星期"矛盾）——统一为 job 内判断。
  2. 窗口终点从"当前触发时刻"改为 **now**、起点为日历上早于 now 的最近触发点——消除对"计划触发时刻传参"的依赖（scheduler 是零参调用），晚醒与手动触发语义自然正确。
  3. LLM client 构建改走 `model_hub` 协议分派——原文"参考 analyzer/agent.py"会被其硬编码的 OpenAIClient 坑到（anthropic 协议档位会挂）。
