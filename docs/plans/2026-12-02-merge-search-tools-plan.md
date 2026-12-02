# 实施文档：合并 MCP 搜索工具为单一 search_news

一句话目标：MCP 只保留一个 `search_news` 工具，内部用语义双通道引擎（向量+词面 RRF），删掉弱的基础版路径和 `search_news_semantic` 工具。

方案：DB 层把 `search_news_semantic`（postgres.py:1926）改名/改造为 `search_news` 并让 `days=0` 表示不限时间；删除基础版 `search_news`（postgres.py:1715）；MCP 层重写 `search_news` 工具、删除 `search_news_semantic`；agent 提示词与适配点小改。技术设计文档：`docs/specs/2026-12-02-merge-search-tools-spec.md`（两份文档一起入库）。

## 全局约束（主人已定，精确值原样照抄）

- 工具签名：`search_news(query: str, days: int = 0, event_type: str = "", limit: int = 10)`；`days=0` 或负数 → 不加时间条件；`limit` 上限 50（`limit = max(1, min(limit, 50))`）。
- 返回结构：`{"mode": "vector+keyword"|"keyword-only", "items": [...]}`（items 字段沿用现语义版水合行的全部字段）。
- `event_type` 过滤：保留现状 `AND d.event_type = %s`（无提炼行的 NULL 行被排除）。
- embedding 可用则查词向量传入；不可用/失败则 `query_vec=None`、mode=keyword-only（现状逻辑照搬）。
- 基础版 DB 方法删除后不留别名；`search_news_semantic` MCP 工具删除不留别名。
- 每个任务先写/改失败测试 → 跑它确认失败 → 最小实现 → 跑它确认通过 → 提交。
- 提交信息与 PR 描述末尾加归属行（Co-Authored-By / Generated with）。

## 任务 1：DB 层方法统一

**文件**：`storage/postgres.py`。

1. 改造 `search_news_semantic`（1926 行）：
   - 改名 `search_news`，签名 `search_news(self, query, query_embedding=None, days=0, event_type="", limit=10)`；
   - `days` 条件改为：`days > 0` 时才加 `COALESCE(published_at, created_at) >= NOW() - make_interval(days => %s)`，`days <= 0` 不加；
   - limit 上限 50。
2. 删除基础版 `search_news`（1715 行起整方法），删除前 `grep -rn "\.search_news(" --include="*.py"` 确认除测试与 MCP 工具外无调用方。
3. 测试：`tests/test_news_distill_db.py` 中基础版 search_news 的用例改写到新方法（同名，参数变）；新增断言：`days=0` 返回不限时间的命中（造一篇 created_at 较早的数据）、`days=1` 只返回窗口内。

验证：`uv run pytest tests/test_news_distill_db.py -x -q`

## 任务 2：MCP 工具层

**文件**：`agent/mcp/news_server.py`。

1. 重写 `search_news` 工具（102 行）：
   ```python
   @mcp.tool()
   def search_news(query: str, days: int = 0, event_type: str = "",
                   limit: int = 10) -> dict:
   ```
   docstring 面向 agent 写清：自然语言查询；days=近 N 天（默认 0=不限时间）；event_type 可选（market|policy|funding|product|person|tech|macro|other，只返回有该类提炼行的文章）；limit≤50。实现体 = 现 `search_news_semantic` 工具的实现照搬（embed 降级 + 调 DB 新方法）。
2. 删除 `search_news_semantic` 工具（270-304 行）。
3. 测试：`tests/test_mcp_news_server.py`——工具清单不含 search_news_semantic；search_news 默认 days=0 走 DB 新签名；返回 dict 带 mode/items。

验证：`uv run pytest tests/test_mcp_news_server.py -x -q`

## 任务 3：agent 侧适配点

1. `agent/factory.py:41` 权重表：确认 `search_news` 条目保留；若表中有 `search_news_semantic` 条目则删除。
2. `agent/executor.py:82`：`search_news` 从"顶层 list 返回适配"名单移到 dict 处理（返回结构已是 dict）；`get_source_stats` 保持 list 适配不变。
3. `agent/Agent.md:11、20`：更新为——收到问题先用 `search_news` 搜索（自然语言即可，语义+关键词双通道）；问近期行情/动态时传 `days`（如 3、7）；要按事件类型筛（如只要政策类）时传 `event_type`；不明确需要就不传参。
4. `cli/agent.py`：grep 到的那处 search_news 引用改到新签名/新返回结构（先读上下文再改，若只是示例 docstring 则同步措辞）。
5. 测试：`tests/test_agent_factory.py`、`tests/test_agent_tools.py`、`tests/test_agent_executor.py` 中涉及 search_news 返回结构的用例改到 dict 结构。

验证：`uv run pytest tests/test_agent_factory.py tests/test_agent_tools.py tests/test_agent_executor.py -x -q`

## 任务 4：全量验证 + 文档 + PR

1. 全量：`uv run pytest -q`（无 skip、无失败才继续）。
2. 把 `docs/specs/2026-12-02-merge-search-tools-spec.md` 与本文件（`docs/plans/2026-12-02-merge-search-tools-plan.md`）原样拷入 worktree 对应路径一并提交。
3. 分支 `feat/merge-search-tools`；PR 标题 `feat: 合并 MCP 搜索工具为单一 search_news（双通道引擎）`。
4. 你拥有这个 PR 直到可合并：盯 checks，失败就修，修完汇报。若与"提炼黑名单"PR（item 11，同碰 storage/postgres.py 不同函数）出现合并冲突，rebase 解决即可。

## 验证口径

- 全量 `uv run pytest -q` 通过，无 skip。
- MCP 工具清单只含一个搜索工具 search_news；旧名 search_news_semantic 调用返回 tool not found。
- search_news 不传参 → 全量历史可搜（含无提炼行文章，字段降级）；days=7 → 只返回 7 天窗；event_type="policy" → 只返回有政策类提炼行的文章。
- embedding 服务不可用时正常降级 keyword-only（现有降级路径不动）。
