# Phase 2：记忆功能

> **2026-12-27 变更（记忆系统重构）**：本文描述的 session 游标提炼、旧 `agent_memories` 注入与上一会话小结/相关记忆注入已被 P0/P1 重构取代。现行实现为对话记录（完整 user/assistant/tool/reasoning）+ canonical facts + 按需 `search_history`/`read_history` 检索；当前行为以 [memory.md](memory.md) 与 [2026-12-27-agent-context-memory-redesign.md](../specs/2026-12-27-agent-context-memory-redesign.md) 为准。  
> **父文档**: [index.md](index.md)  
> **产出**: 跨会话记忆  
> **可验证**: 关页重开，问"我之前说过什么？"能回忆起

---

## 1. 核心概念

记忆系统负责**跨会话的长期事实留存**，与上下文管理（会话内的短期工作记忆）正交：

```
会话内：ContextManager（滑动窗口 + 摘要）  ← 短期
会话间：MemoryManager（提取 + 合并 + 检索） ← 长期
```

## 2. 记忆生命周期（实现现状：session 游标 + 两层归属）

> 早期草案（每条消息后异步 ADD/UPDATE/DELETE 合并）未采纳。当前实现见
> `agent/memory.py` 记忆提炼区节：`MemoryExtractor` 由会话生命周期事件驱动
> （open=新建会话 / switch=WS 切换 / close=WS 断开，统一 `poke(reason, ...)`），
> fire-and-forget 在后台按 session 游标增量提炼，不在请求路径同步等待。

```
会话事件触发（open / switch / close）
  │
  ▼
1. 发现（Discover）
   agent_messages 按 session 聚合 MAX(id)，与 memory_extract_cursor 比较
   → 有新消息的 session 列表（含当前游标）
  │
  ▼
2. 提取（Extract，session 粒度）
   读该 session 游标之后的全部消息（不过滤 agent_id，单轮上限 200 条，
   按字符预算在消息边界切子批，单条消息头尾各封顶 2000）
   整段转写带说话人标记：用户: / [助手]: / [角色名]:
   每子批一次 LLM（temperature=0，固定 few-shot 模板）输出严格 JSON，
   同时产出两层 fact 与一条 session_summary：
   {"memories": [{"scope": "user" | "角色名", "content": "..."}],
    "session_summary": {"scope": "...", "content": "..."}}
  │
  ▼
3. 归属（Scope）
   scope=user      → memory_id=__user__（全局用户画像，所有角色共享）
   scope=角色名    → memory_id=角色定义 id（角色独立记忆）
   session_summary → memory_type='summary'（下次 load 注入「上一会话小结」）
   → embedding 同批计算（服务不可用则 NULL，每次触发回填 50 行）
  │
  ▼
4. 存储（Store，单事务）
   INSERT agent_memories ... ON CONFLICT (memory_id, content) DO NOTHING
   + UPSERT memory_extract_cursor（GREATEST 防倒退）
   零 fact / 解析失败也推进游标——宁可丢一批，不能永久重跑
  │
  ▼
下一次消息发送时（加载注入）
  │
  ▼
5. 检索（Retrieve）
   load() 注入「用户画像」(最近 3 条) + 「上一会话小结」
   load_turn() 每轮按用户输入做 pgvector 余弦检索 top-5
   （范围 = __user__ ∪ 当前角色；embedding 不可用/空结果 → 词面兜底）
```

**设计要点**：
- 提炼上下文是**整段会话**而非单个 agent 的轮次——同一 session 可混多个角色，
  只按 agent_id 切片会丢指代上下文
- 记忆两层：用户本人的稳定事实全局共享；离开该角色无意义的互动事实归角色
- 提炼与游标同事务；LLM 抛异常的 session 游标不动，下轮重试，其余 session 不受影响

---

## 3. PgVector 安装

记忆系统依赖 pgvector 扩展。在 Phase 2 实施前，需要在 PostgreSQL 中安装：

```bash
# 在 Docker / 服务器上安装 pgvector
git clone --branch v0.8.0 https://github.com/pgvector/pgvector.git
cd pgvector && make && make install

# 在数据库中启用
psql -U newsradar -d newsradar -c "CREATE EXTENSION IF NOT EXISTS vector;"
```

---

## 4. 存储设计

> **实现现状**：未单独建 `agent/memory/store.py`；存储落在 `agent/memory.py`
> 的 `PgMemoryStorage` + `storage/postgres.py` 的 `agent_memories` 表
> （含 `embedding vector(N)` 与 `UNIQUE(memory_id, content)`），全局画像用
> `memory_id='__user__'`，不单列 `key` 列。

**文件**: `agent/memory/store.py`

```python
from abc import ABC, abstractmethod

class MemoryStore(ABC):
    @abstractmethod
    def save_memory(self, key: str, content: str) -> None: ...
    @abstractmethod
    def search_memories(self, query: str, top_k: int = 3) -> list[dict]: ...
    @abstractmethod
    def delete_memory(self, key: str) -> None: ...
    @abstractmethod
    def list_memories(self) -> list[dict]: ...

class PgVectorStore(MemoryStore):
    """基于 pgvector 的记忆存储实现。

    复用 NewsRadar 已有的 PostgreSQL 连接池。
    记忆全局共享——所有 session 可检索到相同记忆。

    表结构：
      agent_memories (
        id SERIAL PRIMARY KEY,
        key TEXT UNIQUE NOT NULL,    -- 事实的唯一标识
        content TEXT NOT NULL,       -- 事实文本
        embedding vector(1536),      -- OpenAI embedding 维度
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW()
      )

    需要在数据库中预先安装 pgvector 扩展：
      CREATE EXTENSION IF NOT EXISTS vector;
    """
    ...
```

---

## 5. MemoryManager

**文件**: `agent/memory/manager.py`

```python
class MemoryManager:
    def __init__(self, store: MemoryStore, llm):
        self.store = store
        self.llm = llm

    def load(self, query: str = "") -> str:
        """检索相关记忆，返回注入 system prompt 的文本。"""
        if not query:
            return ""
        memories = self.store.search_memories(query, top_k=3)
        if not memories:
            return ""
        lines = [f"- {m['content']}" for m in memories]
        return "以下是你已知的信息：\n" + "\n".join(lines)

    async def extract_and_merge(self, turns: list[Turn]) -> None:
        """每条消息回复后异步执行：提取 → 批量合并 → 存储。

        设计要点：
        - 记忆全局共享，所有 session 可见
        - 一次 prompt 处理所有新事实，而非每条事实单独调 LLM
        - 不阻塞用户——调用方在后台任务中执行
        - 如果前一次提取尚未完成，跳过本次
        """
        # 1. 提取：LLM 从对话中抽取事实
        facts = await self._extract_facts(turns)
        if not facts:
            return

        # 2. 批量合并：一次 LLM 调用处理所有新事实
        existing = self.store.list_memories()
        actions = await self._batch_decide_actions(facts, existing)
        # actions = [("ADD", fact), ("UPDATE", fact), ("DELETE", key), ("NOOP", None)]

        # 3. 逐条执行
        for action, payload in actions:
            if action == "ADD":
                self.store.save_memory(_key(payload), payload)
            elif action == "UPDATE":
                self.store.save_memory(_key(payload), payload)
            elif action == "DELETE":
                self.store.delete_memory(payload)
            # NOOP → 跳过

    async def _extract_facts(self, turns: list[Turn]) -> list[str]:
        """LLM 从对话中提取值得记的事实。"""
        ...

    async def _batch_decide_actions(
        self, facts: list[str], existing: list[dict]
    ) -> list[tuple[str, str | None]]:
        """一次 LLM 调用，批量决定每条新事实的处理动作。

        输入：所有新事实 + 已有记忆列表
        输出：[(action, payload), ...]
          action: "ADD" | "UPDATE" | "DELETE" | "NOOP"
          payload: fact text (ADD/UPDATE) | key (DELETE) | None (NOOP)
        """
        ...
```

---

## 6. Agent 类更新

```python
class Agent:
    def __init__(self, llm_cfg: LlmConfig, db, session_id: int = 0,
                 window_size: int = 10):
        self.llm = build_llm(llm_cfg)
        self.ctx = ContextManager(window_size=window_size, llm=self.llm)
        store = PgVectorStore(db)
        self.memory = MemoryManager(store, self.llm)
        self.session_id = session_id
        self._memory_task: asyncio.Task | None = None  # 后台记忆提取任务

    async def chat_stream(self, message: str) -> AsyncIterator[str]:
        memory_prefix = self.memory.load(message)
        context = memory_prefix + "\n" + self.ctx.build_context(message)

        full_reply = ""
        async for chunk in self.llm.astream(context):
            content = chunk.content
            if content:
                full_reply += content
                yield content

        self.ctx.add_turn(message, full_reply)

        # 异步触发记忆提取（不阻塞回复）
        self._trigger_memory_extract()

    def _trigger_memory_extract(self) -> None:
        """后台执行记忆提取。如果前一次尚未完成则跳过。"""
        if self._memory_task and not self._memory_task.done():
            return  # 前一次还在跑，跳过
        self._memory_task = asyncio.create_task(
            self.memory.extract_and_merge(self.ctx.history)
        )

    async def close(self):
        """保底触发：等待记忆提取完成 + 强制提取剩余轮次。"""
        if self._memory_task:
            await self._memory_task
        # 再次提取，确保 close 前的最新轮次也被处理
        await self.memory.extract_and_merge(self.ctx.history)
```

---

## 实现检查清单

- [ ] 安装 pgvector 扩展
- [ ] `agent/memory/store.py` → `PgVectorStore`
- [ ] `agent/memory/manager.py` → `MemoryManager`（批量合并）
- [ ] `agent/agent.py` → 集成 MemoryManager（异步提取）
- [ ] 验证：关页重开，问"我之前说过什么？"能回忆起