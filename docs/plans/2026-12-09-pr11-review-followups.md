# PR #11 评审问题 1-4 小修 — 实施文档

**Goal:** 修复 PR #11 评审发现的问题 1-4（不阻塞已合并主线，本 PR 单独收口）。

**Architecture:** 四个独立小修，各自带测试；无跨任务接口——四个任务的 Produces 互不依赖，可任意顺序。

**Spec（短设计，主人已批准"跟进小修 + 开 PR"）:** 问题与修法来自 PR #11 评审结论（已存 item 43）：
1.【中】`storage/postgres.py` search_news：`total` 取水合过滤前候选数（:2026 附近），`items` 却从过滤后列表切片（:2055）→ total 虚高、next_offset 可指向空页。修法：total 改为过滤后计数。
2.【中低】`agent/mcp/news_server.py` entity 通道（:135-140）静默丢弃 event_type/start/end → 改为**显式拒绝**：entity 非空且传了这三个参数之一时抛 `ValueError`，错误信息指明"entity 模式仅支持 days/limit/offset，组合过滤请不传 entity"。
3.【低】`agent/factory.py` build（:305 附近）重复装配 runner → 按 `spec.name` 防重：已注册同名 task 时 `logger.warning` 并跳过，不影响 agent 重建本身。
4.【低】`storage/postgres.py` 向量通道（:1958-1965）：窗口条件在 `days==0` 时拼接在 `JOIN ... ON` 后（碰巧语义等价）→ SQL 以 `WHERE 1=1` 基底起步，所有条件一律 `AND` 拼接。

**全局约束:** 测试先行、每任务一个 commit；全部用例进 `uv run pytest -q` 零失败；不扩大范围、不动无关代码；本 PR 不引入新功能。

**Review Focus（各任务测试必须钉住）:**
- total 与 next_offset 边界恰好相等时（offset+limit == total）next_offset 必须为 None——这是翻页协议正确性的判据（任务 1 钉）。
- entity 组合参数的报错必须能让 LLM 知道怎么改道（任务 2 钉错误信息内容）。
- WHERE 1=1 基底后 days>0 与 days==0 两条拼接路径都要有 SQL 形态断言（任务 4 钉，防只测一条）。

---

### Task 0: 准备

把本文件从主 checkout（`/Users/llianc62/ws/NewsRadar/docs/plans/2026-12-09-pr11-review-followups.md`）复制进你的 worktree，作为首个 commit；跑 `uv run pytest -q` 记基线（应为 1389 passed / 70 deselected）。

### Task 1: search_news total 改过滤后计数

**Files:** Modify `storage/postgres.py`（search_news 方法 total/next_offset 段，:2026/:2055 附近）；Test `tests/test_postgres_query_filters.py`（TestSearchRouting 附近新增用例，沿用 `(db, mock_cursor)` 夹具模式——先读该文件现有用例怎么 mock execute/fetchall 与断言）。

**Interfaces:** Consumes 现有 `search_news(query, query_embedding, days, start, end, event_type, limit, offset)` 签名不变；Produces 返回 dict 中 `total` 语义变为"过滤后命中数"，`next_offset` 计算沿用 `offset + limit < total` 判据。

- [ ] **Step 1: 写失败测试**：构造水合过滤淘汰部分候选的场景（如 event_type 过滤使 items 少于候选数），断言 `result["total"] == len(过滤后 items)`；另写边界用例：offset+limit == total 时 `next_offset is None`；offset+limit < total 时 `next_offset == offset+limit`。
- [ ] **Step 2:** `uv run pytest -q tests/test_postgres_query_filters.py -k total` → 确认新用例 FAIL（total 仍是旧语义）。
- [ ] **Step 3:** 实现：水合+过滤得到最终列表后，`total = len(最终列表)`，`items = 最终列表[offset:offset+limit]`，next_offset 判据不变。
- [ ] **Step 4:** 同命令 PASS；然后 `uv run pytest -q` 全量零失败（翻页相关旧用例如 tests/test_mcp_news_server.py:253-302 若有依赖旧语义的断言，按新语义修正并说明）。
- [ ] **Step 5:** commit `fix(db): search_news total 按过滤后计数，翻页元数据不再虚高`。

### Task 2: entity 通道显式拒绝组合参数

**Files:** Modify `agent/mcp/news_server.py`（search_news 的 entity 分支，:135-140）；Test `tests/test_mcp_news_server.py`（`test_entity_channel_hits`/`test_entity_zero_hits_falls_back_with_mode_prefix` 所在类，:490-528 附近）。

**Interfaces:** Consumes `search_news(query, entity, days, start, end, event_type, limit, offset)`；Produces：`entity` 非空且 `event_type`/`start`/`end` 任一非空 → `ValueError`；docstring 同步注明。

- [ ] **Step 1: 写失败测试**：`entity="阿里巴巴", event_type="policy"` 与 `entity="阿里巴巴", start="2026-12-08 09:00"` 两个用例断言 `pytest.raises(ValueError)` 且报错文本含"days/limit/offset"与"不传 entity"提示；纯 entity 用例回归不变。
- [ ] **Step 2:** 跑确认 FAIL；**Step 3:** 实现参数检查 + docstring 注明；**Step 4:** 全量 PASS；**Step 5:** commit `fix(mcp): entity 通道显式拒绝 event_type/start/end 组合`。

### Task 3: factory.build 按 spec.name 防重 runner

**Files:** Modify `agent/factory.py`（build 的 runner 装配段，:305 附近）；Test `tests/test_agent_factory.py`（`test_build_assembles_task_runners` :540 附近新增）。

**Interfaces:** Consumes `AgentDefinition.tasks: list[AgentTaskSpec]`；Produces：同名 task 第二次 build 只 warning 跳过，`self._task_runners` 不重复。

- [ ] **Step 1: 写失败测试**：同一带 tasks 的 defn 连续 build 两次，断言 runner 数量不变且 caplog 有 warning；不同名 task 各自装配。
- [ ] **Step 2-5:** FAIL → 实现（已注册 spec.name 集合判重）→ 全量 PASS → commit `fix(factory): task runner 按 spec.name 防重`。

### Task 4: 向量通道 WHERE 1=1 基底

**Files:** Modify `storage/postgres.py`（search_news 向量通道 SQL，:1958-1965）；Test `tests/test_postgres_query_filters.py`（`test_cjk_search_uses_ilike` 的 SQL 形态断言模式）。

**Interfaces:** 无签名变化；Produces：days>0 与 days==0 两条路径的 SQL 都含 `WHERE 1=1` 基底、条件一律 `AND` 拼接。

- [ ] **Step 1: 写失败测试**：days=0 + start/end 用例断言生成 SQL 含 `WHERE 1=1` 且窗口条件以 `AND` 接在 WHERE 后；days>0 用例回归（条件同样 AND 到基底）。
- [ ] **Step 2-5:** FAIL → 实现 → 全量 PASS → commit `fix(db): search_news 向量通道 SQL 改 WHERE 1=1 基底`。

### 收尾

- [ ] `uv run pytest -q` 全量零失败；`git grep -n "JOIN.*ON.*COALESCE"` 确认向量通道不再有条件接在 ON 后。
- [ ] feature 分支开 PR，描述列四个修复与验证；你拥有 PR 直到可合并。报告按主人编码准则格式（commit、测试结果、未验证项、遗留风险）。db 测试为 mock 层、不执行真实 SQL——此项作为"未验证项"如实披露。
