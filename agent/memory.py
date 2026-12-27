"""Memory module — 记忆系统的 ABC 与内置实现。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

import jieba.analyse
import psycopg2.extras

from .data import Context, MemoryBlock, Message, _chunk_text
from .model_hub import ModelHub

logger = logging.getLogger("agent.memory")

# 全局用户画像的 memory_id（所有角色共享；角色记忆用角色定义 id）
USER_MEMORY_ID = "__user__"

# CJK 字符检测（与 storage/postgres.py 保持一致）
_CJK_RE = re.compile(r"[一-鿿㐀-䶿豈-﫿]")


# ── 加载侧共享 helper（ShortTerm / LongTerm 复用） ─────────────


def _user_profile_block(db, k: int = 3) -> MemoryBlock | None:
    """全局用户画像块（最近 ``k`` 条，旧→新）；无记忆或查询失败返回 None。"""
    if db is None:
        return None
    try:
        mems = db.get_recent_memories(USER_MEMORY_ID, k, "fact")
    except Exception as e:
        logger.warning("user profile load failed: %s", e)
        return None
    if not mems:
        return None
    lines = [f"- {m['content']}" for m in reversed(mems)]  # DB 新→旧
    return MemoryBlock(title="用户画像", content="\n".join(lines),
                       source="memory", order=8)


def _keyword_query(user_input: str) -> str:
    """词面检索关键词：中文走 jieba TF-IDF，英文交给 PG FTS。"""
    cleaned = re.sub(r'[^\w\s一-鿿]', ' ', user_input)
    stripped = cleaned.strip()
    if not stripped:
        return ""
    if _CJK_RE.search(cleaned):
        keywords = jieba.analyse.tfidf(cleaned, topK=10, withWeight=False)
        return ' '.join(keywords) if keywords else stripped
    return stripped


async def _semantic_recall(mem_storage, embedding, user_input: str,
                           top_k: int = 5) -> list[dict]:
    """语义检索优先；embedding 不可用/失败/空结果 → 词面检索兜底。"""
    if mem_storage is None:
        return []
    if embedding is not None and user_input:
        try:
            vectors = await asyncio.to_thread(embedding.embed, [user_input])
            if vectors:
                mems = await mem_storage.semantic_search(vectors[0], top_k=top_k)
                if mems:
                    return mems
        except Exception as e:
            logger.warning("semantic memory recall failed, falling back: %s", e)
    query = _keyword_query(user_input)
    if not query:
        return []
    try:
        return await mem_storage.search(query, top_k=top_k, session_id="")
    except Exception as e:
        logger.warning("lexical memory recall failed: %s", e)
        return []


def _format_memories(memories: list[dict]) -> str:
    """将记忆列表格式化为 bullet 文本（标题由 prompt builder 统一添加）。"""
    return "\n".join(
        f"- [{m.get('memory_type', 'note')}] {m['content']}" for m in memories
    )


def _apply_related_block(ctx, mems: list[dict]) -> None:
    """「相关记忆」块：同题就地替换；本轮为空则撤掉上轮遗留块。"""
    title = "相关记忆"
    if not mems:
        ctx.memories = [b for b in ctx.memories if b.title != title]
        return
    block = MemoryBlock(title=title, source="memory",
                        content=_format_memories(mems), order=10)
    for i, b in enumerate(ctx.memories):
        if b.title == title:
            ctx.memories[i] = block
            return
    ctx.memories.append(block)


# ── Module 层 ──────────────────────────────────────────────────


class Memory(ABC):
    """记忆模块基类 -- executor 在 _prepare/_finalize 调用 load/save。"""

    @abstractmethod
    async def load(self, ctx: "Context") -> None:
        """注入前:加载历史对话 -> ctx.messages(LongTerm 额外填 ctx.memories)。"""

    @abstractmethod
    async def save(self, ctx: "Context") -> None:
        """收尾后:保存当前对话(LongTerm 额外提炼关键信息)。"""

    async def load_turn(self, ctx: "Context") -> None:
        """每轮 LLM 调用前(executor._prepare 调),按本轮输入补充检索块。

        默认 no-op;LongTerm 用于「相关记忆」跨会话检索。
        """

    async def begin_turn(self, ctx: "Context", user_message) -> int | None:
        """每轮开始前登记 turn（默认 no-op；冷记忆实现用）。"""
        return None


class NullMemory(Memory):
    """空记忆 -- 什么都不做,显式关闭记忆。"""
    async def load(self, ctx): pass
    async def save(self, ctx) -> int: return 0


class ShortTermMemory(Memory):
    """短期记忆 -- load 历史对话(agent_messages 表),save 增量落库。

    增量水位 ``_saved_up_to`` 为本模块私有状态,语义"当前服务中的
    ctx.messages 前 N 条已持久化":load 建立基线(入口复位、尾部对齐),
    save 逐条推进。重复调用无 delta 即 no-op,freeze 与 _finalize
    任意并存不重复 INSERT;单条失败时水位停在失败处,重试只补剩余。
    """

    def __init__(self, db, window_size: int = 20, agent_id: str = "0",
                 mem_storage=None, embedding=None, cold_store=None,
                 user_id: str = "owner"):
        if window_size < 1:
            raise ValueError("window_size must be >= 1")
        self._db = db
        self._window_size = window_size
        self._agent_id = agent_id
        self._mem_storage = mem_storage  # 默认助手:绑 USER_MEMORY_ID 的存储
        self._embedding = embedding      # 语义检索查询侧 embedding（可选）
        self._cold_store = cold_store
        self._user_id = user_id or "owner"
        self._saved_up_to = 0

    @property
    def agent_id(self) -> str:
        return self._agent_id

    @property
    def user_id(self) -> str:
        return self._user_id

    @staticmethod
    def _parse_session_id(session_id: str) -> int | None:
        """将 ``ctx.session_id``(str)转为 DB 需要的 int。

        agent 子系统约定 ``session_id`` 为 str(WebSocket 调 ``chat_stream``
        时传 ``str(session_id)``)，而 ``agent_sessions.id`` 是 PG SERIAL
        (int)。直接把 str 传给 ``save_agent_message`` 会在 ``session_id < 1``
        处抛 TypeError，被 executor._finalize 吞掉，导致消息不落库、会话
        title 永远停留在"新会话"。

        非数字或非正整数返回 None，调用方据此降级(不调 DB)。
        """
        try:
            sid = int(session_id)
        except (TypeError, ValueError):
            return None
        return sid if sid >= 1 else None

    async def load(self, ctx):
        self._saved_up_to = 0  # 入口复位:ctx 即将整体重建,旧水位作废
        # 全局用户画像（默认助手也读；无角色记忆/上一会话小结块）
        block = await asyncio.to_thread(_user_profile_block, self._db)
        if block is not None:
            ctx.memories.append(block)
        if not ctx.session_id or not self._db:
            return
        sid = self._parse_session_id(ctx.session_id)
        if sid is None:
            return
        msgs = await asyncio.to_thread(
            self._db.get_agent_messages, sid, None
        )
        ctx.messages = [
            Message(role=m["role"], content=m["content"])
            for m in msgs if m.get("role") in ("user", "assistant")
        ]
        self._saved_up_to = len(ctx.messages)  # 已加载 = 已在库,建立基线

    async def begin_turn(self, ctx, user_message) -> int | None:
        if self._cold_store is None:
            return None
        return await self._cold_store.begin_turn(ctx, user_message)

    async def load_turn(self, ctx) -> None:
        """每轮补充「相关记忆」（范围仅全局画像，词面兜底）。"""
        if not ctx.user_input or self._mem_storage is None:
            return
        mems = await _semantic_recall(
            self._mem_storage, self._embedding, ctx.user_input
        )
        _apply_related_block(ctx, mems)

    async def save(self, ctx) -> int:
        """收尾落库。

        有 cold_store 时整轮（user/assistant/tool/reasoning）交 ColdStore 持久化；
        无 cold_store 时保留旧的 assistant 增量水位逻辑。
        """
        if self._cold_store is not None:
            if not getattr(ctx, "persist", True):
                return 0
            start = getattr(ctx, "turn_start_index", 0)
            written = await self._cold_store.flush_turn(
                ctx, ctx.messages[start:])
            ctx.turn_start_index = len(ctx.messages)
            ctx.turn_id = None
            ctx.turn_user_message_id = None
            return written
        if not ctx.session_id or not self._db:
            return 0
        sid = self._parse_session_id(ctx.session_id)
        if sid is None:
            return 0
        written = 0
        persist = getattr(ctx, "persist", True)
        for i in range(self._saved_up_to, len(ctx.messages)):
            m = ctx.messages[i]
            if persist and m.role == "assistant" and m.content and m.content.strip():
                await asyncio.to_thread(
                    self._db.save_agent_message, sid, "assistant", m.content,
                    agent_id=self._agent_id,
                )
                written += 1
            # 水位在所有分支推进：否则下一轮会把本轮未写行当 delta 补写。
            self._saved_up_to = i + 1
        return written


# ── Storage 层（LongTermMemory 专用） ──────────────────────────


class MemoryStorage(ABC):
    """记忆持久化存储基类。"""

    @abstractmethod
    async def search(self, query: str, top_k: int = 5) -> list[dict]:
        """搜索相关记忆。"""
        ...

    @abstractmethod
    async def save(self, session_id: str, content: str,
                   memory_type: str = "summary", **meta: Any) -> None:
        """保存一条记忆。"""
        ...

    @abstractmethod
    async def batch_save(self, records: list[dict]) -> None:
        """批量保存。"""
        ...


class PgMemoryStorage(MemoryStorage):
    """PostgreSQL 实现的记忆存储。

    包装项目现有的同步 psycopg2 PostgreSQL 实例，
    通过 asyncio.to_thread 桥接到异步接口。

    表结构:
        agent_memories (
            id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            session_id  TEXT NOT NULL,
            memory_id   TEXT NOT NULL DEFAULT '',
            memory_type TEXT NOT NULL DEFAULT 'summary',
            content     TEXT NOT NULL,
            created_at  TIMESTAMPTZ DEFAULT now(),
            updated_at  TIMESTAMPTZ DEFAULT now()
        )

    索引:
        - idx_memories_session: (session_id, created_at DESC)
        - idx_memories_search: GIN (to_tsvector('simple', content))
    """

    def __init__(self, db, memory_id: str = ""):
        self._db = db
        self._memory_id = memory_id

    def _memory_scope(self) -> list[str]:
        """检索范围：全局画像 ∪ 当前角色（默认助手仅全局画像）。"""
        if self._memory_id == USER_MEMORY_ID:
            return [USER_MEMORY_ID]
        return [USER_MEMORY_ID, self._memory_id]

    async def search(self, query: str, top_k: int = 5, session_id: str = "") -> list[dict]:
        """使用 PostgreSQL 全文搜索检索相关记忆。

        Args:
            query: 搜索关键词。
            top_k: 返回结果数上限。
            session_id: 可选，指定后仅搜索该会话内的记忆。
        """
        return await asyncio.to_thread(self._search_sync, query, top_k, session_id)

    async def semantic_search(self, query_embedding: list[float],
                              top_k: int = 5) -> list[dict]:
        """pgvector 余弦近邻检索（NULL embedding 行不参与）。"""
        return await asyncio.to_thread(
            self._db.search_memories_semantic,
            query_embedding, self._memory_scope(), top_k=top_k)

    async def save(self, session_id: str, content: str,
                   memory_type: str = "summary", created_at=None,
                   **meta: Any) -> None:
        return await asyncio.to_thread(
            self._save_sync, session_id, content, memory_type, created_at,
        )

    async def batch_save(self, records: list[dict]) -> None:
        if not records:
            return
        return await asyncio.to_thread(self._batch_save_sync, records)

    # ── 同步实现（在 asyncio.to_thread 中执行） ──────────────

    def _search_sync(self, query: str, top_k: int, session_id: str = "") -> list[dict]:
        with self._db.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if _CJK_RE.search(query):
                    # CJK 搜索：拆成单个关键词，OR 语义（ILIKE ANY）
                    keywords = query.split()
                    if not keywords:
                        return []
                    patterns = [f"%{kw}%" for kw in keywords]
                    cur.execute(
                        """
                        SELECT id, session_id, memory_type, content, created_at
                        FROM agent_memories
                        WHERE memory_id = ANY(%s)
                          AND content ILIKE ANY(%s)
                          AND (%s = '' OR session_id = %s)
                        ORDER BY created_at DESC
                        LIMIT %s
                        """,
                        (self._memory_scope(), patterns, session_id, session_id, top_k),
                    )
                else:
                    # ASCII 搜索：拆成 OR 连接，PG 的 english 配置处理停用词
                    keywords = query.split()
                    if not keywords:
                        return []
                    tsq_parts = " | ".join(keywords)
                    cur.execute(
                        """
                        SELECT id, session_id, memory_type, content, created_at
                        FROM agent_memories
                        WHERE memory_id = ANY(%s)
                          AND to_tsvector('english', content) @@ to_tsquery('english', %s)
                          AND (%s = '' OR session_id = %s)
                        ORDER BY ts_rank(to_tsvector('english', content), to_tsquery('english', %s)) DESC
                        LIMIT %s
                        """,
                        (self._memory_scope(), tsq_parts, session_id, session_id, tsq_parts, top_k),
                    )
                return [dict(r) for r in cur.fetchall()]

    def _save_sync(self, session_id: str, content: str,
                   memory_type: str = "summary", created_at=None) -> None:
        with self._db.get_conn() as conn:
            with conn.cursor() as cur:
                if created_at is not None:
                    cur.execute(
                        """
                        INSERT INTO agent_memories
                            (session_id, memory_id, memory_type, content, created_at)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (session_id, self._memory_id, memory_type, content, created_at),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO agent_memories
                            (session_id, memory_id, memory_type, content)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (session_id, self._memory_id, memory_type, content),
                    )

    def _batch_save_sync(self, records: list[dict]) -> None:
        stamp = next((r["created_at"] for r in records if "created_at" in r), None)
        with self._db.get_conn() as conn:
            with conn.cursor() as cur:
                if stamp is not None:
                    psycopg2.extras.execute_values(
                        cur,
                        """
                        INSERT INTO agent_memories
                            (session_id, memory_id, memory_type, content, created_at)
                        VALUES %s
                        """,
                        [
                            (r["session_id"], self._memory_id,
                             r.get("memory_type", "summary"), r["content"],
                             r.get("created_at", stamp))
                            for r in records
                        ],
                    )
                else:
                    psycopg2.extras.execute_values(
                        cur,
                        """
                        INSERT INTO agent_memories
                            (session_id, memory_id, memory_type, content)
                        VALUES %s
                        """,
                        [
                            (r["session_id"], self._memory_id,
                             r.get("memory_type", "summary"), r["content"])
                            for r in records
                        ],
                    )


# ── LongTermMemory ─────────────────────────────────────────────

# 小结注入侧保险:摘要存库不截断,仅注入时保尾截断兜底
_SUMMARY_INJECT_CAP = 2000


class LongTermMemory(ShortTermMemory):
    """长期记忆（角色记忆）-- 继承 ShortTerm,叠加跨会话注入块。

    加载（build/activate 时总是执行）:
    - 「上一会话小结」(order=7): 该角色最近一条 ``memory_type='summary'`` 记忆,
      超长时按 ``_SUMMARY_INJECT_CAP`` 保尾截断。
    - 「用户画像」(order=8): 全局画像最近 3 条(由 ShortTermMemory.load 注入)。
    跨会话内容只进 ``ctx.memories``,``ctx.messages`` 保持本会话纯净(显示/水位零改动)。
    每轮 ``load_turn`` 按输入检索「相关记忆」(order=10),范围覆盖该 memory_id 全部会话。

    提炼不在 save 路径(由 MemoryExtractor 会话生命周期触发写入)。
    """

    def __init__(self, db, mem_storage, memory_id: str, window_size: int = 20,
                 agent_id: str = "0", embedding=None, cold_store=None,
                 user_id: str = "owner"):
        super().__init__(db, window_size, agent_id,
                         mem_storage=mem_storage, embedding=embedding,
                         cold_store=cold_store, user_id=user_id)
        self._memory_id = memory_id

    async def load(self, ctx):
        await super().load(ctx)  # ctx.messages 只装本会话
        # 上一会话小结（用户画像块由 ShortTermMemory.load 注入 order=8）
        try:
            rows = await asyncio.to_thread(
                self._db.get_recent_memories, self._memory_id, 1, "summary"
            )
        except Exception as e:
            logger.warning("session summary load failed: %s", e)
            return
        if not rows:
            return
        text = rows[0]["content"]
        # shortcut: 多子批会话各产一条 summary，load 只注入最新一条，早批上下文不跨会话
        if len(text) > _SUMMARY_INJECT_CAP:
            text = "…[前段省略]\n" + text[-_SUMMARY_INJECT_CAP:]
        ctx.memories.append(MemoryBlock(
            title="上一会话小结", content=text, source="memory", order=7,
        ))

    async def load_turn(self, ctx) -> None:
        """每轮相关记忆检索（全局画像 + 当前角色，语义优先/词面兜底）。

        同题块就地替换:同步对话不重复累积;前几轮的检索结果被本轮覆盖。
        """
        if not ctx.user_input or self._mem_storage is None:
            return
        mems = await _semantic_recall(
            self._mem_storage, self._embedding, ctx.user_input
        )
        _apply_related_block(ctx, mems)

    async def save(self, ctx) -> int:
        return await super().save(ctx)

# ── 记忆提炼（会话生命周期触发） ──────────────────
#
# 每轮按 session 游标续读新消息（不过滤 agent_id），按字符预算在消息边界
# 切子批；每个子批一次 LLM 调用，同时产出两层 fact（全局用户画像 / 角色记忆）
# 与一条会话小结（``memory_type='summary'``），单事务批量写入并推进游标。
# 空批次、解析失败也推进游标——宁可丢一批 fact，不能让同一批消息被永久重跑。
# 小结存全文不截断，注入侧另按字数保尾截断兜底。

# 名字保留旧模块名：caplog 断言与日志检索不随归并变化
extract_logger = logging.getLogger("agent.memory_extract")

# 单个 session 单轮提炼的消息上限（超出部分下一轮从游标续跑）
_EXTRACT_BATCH_LIMIT = 200
# 单条消息渲染封顶（头+尾各 2000），超长报告全文对提炼无价值
_MSG_CHAR_CAP = 4000
# 子批累计渲染字符预算，超出即在下一条消息边界切批（绝不切半条消息）
_BATCH_CHAR_BUDGET = 30000
# 每轮顺手回填 embedding 的行数上限（覆盖存量行 + 提炼时服务宕机的行）
_BACKFILL_LIMIT = 50

_USER_SCOPE = "user"

# 同一 session commit 连续失败达到该次数后降级只推游标（丢批换不卡死）
_COMMIT_MAX_FAILURES = 3
# session_id → 连续 commit 失败次数（进程内状态，重启重置）
_commit_failures: dict[int, int] = {}

_EXTRACT_SYSTEM_PROMPT = """你是记忆提炼助手。阅读这段对话转写，提取值得长期记住的信息，以 JSON 输出。

## 输入格式
每行以说话人开头：`用户:` 是用户本人；`[助手]:` 是默认助手；`[角色名]:` 是对应的角色。

## 提炼规则
1. 只提取稳定、可复用的事实：
   - 用户本人的长期偏好、背景、专业领域、明确观点、明确约束
   - 用户对某个角色提出的持续委托、约定、该角色语境下的偏好
2. 不提取：
   - 一次性状态与寒暄（"今天有点累"、"你好"）
   - 本轮任务的临时进展（"刚才那篇看完了"）
   - 用户没说过的推断——不要替用户脑补
3. 每条 fact 一句完整短句，主语写"用户"；不写序号、不复述原文冗余细节。
4. 归属 scope：
   - 换任何角色聊都成立的用户事实 → "user"
   - 离开该角色就没意义的互动事实 → 角色名（必须与转写中出现过的角色名一致）
5. 已知信息不重复提取；无值得记住的内容时输出空列表。

## 会话小结
无论是否提取到 fact，都要输出 session_summary，给下次会话续上上下文用。要求交代来龙去脉，让没读过原对话的人能接得上：
1. 用户来做什么（来意）
2. 关键的输入内容：用户提供的材料、此前助手或其他角色给出的重要结果
3. 对方的关键结论或核心立场——是"说了什么值得接着聊的判断"，不是主题清单
4. 未完成事项：对方提出的待办、悬而未决的问题、用户还没回应的邀请；没有就写"无"

压缩按内容分寸，不按字数：
- 寒暄、过场、日常短交流一笔带过甚至省略
- 当后面的回答依赖前面的输入时（例如先汇总了行情再请角色点评），必须把那个输入的实质要点一并概括，不能只写"查看了热点"之类——否则后面的结论悬空、看不懂来由
- 关键的长文本（无论出自助手还是角色）都要提炼出实质要点，不可省略
- 不设字数上限，但每个要点只说一遍，不复述原文细节
- scope 填本次会话的主要角色名；纯默认助手的会话填 "user"

## 输出格式（严格 JSON，不要 markdown 代码块，不要解释文字）
{"memories": [{"scope": "user" 或 "角色名", "content": "..."}],
 "session_summary": {"scope": "user" 或 "角色名", "content": "..."}}

## 示例
输入:
用户: 我长期做价投，不碰短线
[助手]: 好的，明白了
用户: 帮我重点盯白酒板块的龙头
[巴菲特]: 记下了，我会持续关注。

输出:
{"memories": [
  {"scope": "user", "content": "用户长期做价值投资，不碰短线交易"},
  {"scope": "巴菲特", "content": "用户请巴菲特重点跟踪白酒板块龙头企业"}
],
 "session_summary": {"scope": "巴菲特", "content": "用户询问当日市场热点并请巴菲特点评。未完成事项：巴菲特表示将持续跟踪白酒板块龙头，用户尚未回应。"}}
"""


def _make_llm_chat(hub: ModelHub):
    """构造提炼用 chat 闭包（模型 ``default``，temperature=0 保输出稳定）。

    ``BaseClient.chat`` 不透传 kwargs，按调用覆写参数一律走 ``bind``。
    """

    async def chat(messages: list[dict]) -> str:
        ai = await hub.get("default").bind(temperature=0).ainvoke(messages)
        return _chunk_text(ai)

    return chat


def _parse_ts(value):
    """``get_session_messages_since`` 的 created_at 可能是 datetime 或 isoformat 字符串。"""
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def _role_names(db) -> dict[str, str]:
    """角色定义 id → 显示名（失败降级为空表：标记退化为原始 id）。"""
    try:
        defs = db.list_agent_definitions()
    except Exception as e:
        extract_logger.warning("load role definitions failed: %s", e)
        return {}
    return {d.id: d.name for d in defs if d.id and d.name}


def _render_message(row: dict, role_names: dict[str, str]) -> str:
    """单条消息渲染：用户无括号，助手/角色带 ``[名称]`` 主体标记。

    ``content`` 超 ``_MSG_CHAR_CAP`` 时取头+尾各 2000 字符，中段省略。
    """
    content = row.get("content") or ""
    if len(content) > _MSG_CHAR_CAP:
        content = content[:2000] + "\n…[中段省略]\n" + content[-2000:]
    if row.get("role") == "user":
        return f"用户: {content}"
    agent_id = str(row.get("agent_id") or "0")
    if agent_id == "0":
        name = "助手"
    else:
        name = role_names.get(agent_id, agent_id)
    return f"[{name}]: {content}"


def _render_conversation(rows: list[dict], role_names: dict[str, str]) -> str:
    """整段会话转写：逐条渲染后按换行拼接。"""
    return "\n".join(_render_message(r, role_names) for r in rows)


def _split_batches(
    rows: list[dict], role_names: dict[str, str],
) -> list[list[dict]]:
    """按渲染后累计字符在消息边界切子批；单条超预算的自成一批（绝不切半条）。"""
    batches: list[list[dict]] = []
    current: list[dict] = []
    size = 0
    for row in rows:
        length = len(_render_message(row, role_names))
        if current and size + length > _BATCH_CHAR_BUDGET:
            batches.append(current)
            current, size = [], 0
        current.append(row)
        size += length
    if current:
        batches.append(current)
    return batches


def _parse_json(out: str) -> dict | None:
    """解析 LLM 输出为 dict；空输出或解析失败返回 None（失败留痕一次）。"""
    text = (out or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        try:
            data = json.loads(match.group(0)) if match else None
        except json.JSONDecodeError:
            data = None
    if not isinstance(data, dict):
        # 丢批必须留痕：否则"解析失败"与"确实没值得记的"无法区分
        extract_logger.warning(
            "memory extract output unparseable, dropping batch: %.200s", text)
        return None
    return data


def _parse_facts(
    data: dict | None, role_ids_by_name: dict[str, str],
) -> list[tuple[str, str]]:
    """解析已解析的 JSON → ``[(memory_id, content)]``；无内容返回空表。"""
    if not isinstance(data, dict):
        return []

    facts: list[tuple[str, str]] = []
    for item in data.get("memories") or []:
        if not isinstance(item, dict):
            continue
        content = (item.get("content") or "").strip()
        scope = (item.get("scope") or "").strip()
        if not content:
            continue
        if scope == _USER_SCOPE:
            facts.append((USER_MEMORY_ID, content))
        elif scope in role_ids_by_name:
            facts.append((role_ids_by_name[scope], content))
        else:
            extract_logger.info("dropping memory fact with unknown scope %r", scope)
    return facts


def _parse_summary(
    data: dict | None, role_ids_by_name: dict[str, str],
) -> tuple[str | None, str]:
    """解析 session_summary → ``(memory_id, content)``；缺失/未知 scope → ``(None, "")``。"""
    if not isinstance(data, dict):
        return None, ""
    summary = data.get("session_summary")
    if not isinstance(summary, dict):
        return None, ""
    content = (summary.get("content") or "").strip()
    scope = (summary.get("scope") or "").strip()
    if not content:
        return None, ""
    if scope == _USER_SCOPE:
        return USER_MEMORY_ID, content
    if scope in role_ids_by_name:
        return role_ids_by_name[scope], content
    extract_logger.info("dropping memory summary with unknown scope %r", scope)
    return None, ""


async def _backfill_embeddings(db, embedding) -> None:
    """给 NULL embedding 的存量记忆补向量（失败只记日志，不影响提炼）。"""
    if embedding is None:
        return
    try:
        rows = await asyncio.to_thread(
            db.get_memories_without_embedding, _BACKFILL_LIMIT)
        if not rows:
            return
        vectors = await asyncio.to_thread(
            embedding.embed, [r["content"] for r in rows])
        if not vectors or len(vectors) != len(rows):
            return
        await asyncio.to_thread(
            db.update_memory_embeddings,
            [(r["id"], v) for r, v in zip(rows, vectors)],
        )
    except Exception as e:
        extract_logger.warning("memory embedding backfill failed: %s", e)


async def extract_new_memories(
    db, models_config: dict, llm_chat=None, embedding=None,
) -> int:
    """按 session 游标提炼新消息为 ``agent_memories`` 记录。返回值 = 写入行数（fact + summary）。

    Args:
        db: 持有 ``get_sessions_with_new_messages`` /
            ``get_session_messages_since`` / ``commit_memory_extraction`` 的
            PostgreSQL 实例。
        models_config: ``config["agent"]["models"]``,``llm_chat`` 为 None 时用于构建 ModelHub。
        llm_chat: ``async (messages: list[dict]) -> str`` 测试注入口；
            None 时内部用 ModelHub default。
        embedding: 语义检索用的 embedding 客户端（同步 ``embed`` 接口）；
            None 时 fact/summary 的 embedding 置 NULL，靠回填兜底。
    """
    sessions = await asyncio.to_thread(db.get_sessions_with_new_messages)
    if not sessions:
        return 0

    if llm_chat is None:
        llm_chat = _make_llm_chat(ModelHub(models_config))

    role_names = await asyncio.to_thread(_role_names, db)
    role_ids_by_name = {name: rid for rid, name in role_names.items()}

    total = 0
    for entry in sessions:
        session_id = entry["session_id"]
        try:
            raw_rows = await asyncio.to_thread(
                db.get_session_messages_since,
                session_id, entry["last_message_id"], _EXTRACT_BATCH_LIMIT,
            )
            if not raw_rows:
                continue

            for batch in _split_batches(raw_rows, role_names):
                messages = [
                    {"role": "system", "content": _EXTRACT_SYSTEM_PROMPT},
                    {"role": "user",
                     "content": _render_conversation(batch, role_names)},
                ]
                out = (await llm_chat(messages) or "").strip()
                data = _parse_json(out)
                facts = _parse_facts(data, role_ids_by_name)
                summary = _parse_summary(data, role_ids_by_name)

                # 水位以「子批内最新源消息时间」为准,而非 fact 的 INSERT 时间:
                # 提炼期间到达的新消息 id > 子批最后一跳,下一轮仍会被扫到。
                stamps = [r["created_at"] for r in batch if r.get("created_at")]
                batch_max = max(_parse_ts(s) for s in stamps) if stamps else None

                # fact 与 summary 一起 embed；顺序与 records 一致，summary 在末尾
                pairs = facts + ([summary] if summary[0] else [])
                embeddings = None
                if pairs and embedding is not None:
                    try:
                        vectors = await asyncio.to_thread(
                            embedding.embed, [content for _, content in pairs])
                        if vectors and len(vectors) == len(pairs):
                            embeddings = vectors
                    except Exception as e:
                        extract_logger.warning(
                            "memory extract embedding failed for session %s: %s",
                            session_id, e)

                records = [
                    {
                        "session_id": str(session_id),
                        "memory_id": memory_id,
                        "memory_type": "fact",
                        "content": content,
                        "created_at": batch_max,
                        "embedding": embeddings[i] if embeddings else None,
                    }
                    for i, (memory_id, content) in enumerate(facts)
                ]
                if summary[0]:
                    records.append({
                        "session_id": str(session_id),
                        "memory_id": summary[0],
                        "memory_type": "summary",
                        "content": summary[1],
                        "created_at": batch_max,
                        "embedding": (
                            embeddings[len(facts)] if embeddings else None),
                    })

                # 记录与游标同事务:零记录也提交（只推游标）。
                try:
                    await asyncio.to_thread(
                        db.commit_memory_extraction,
                        session_id, batch[-1]["id"], records,
                    )
                except Exception as e:
                    failures = _commit_failures.get(session_id, 0) + 1
                    _commit_failures[session_id] = failures
                    extract_logger.error(
                        "memory commit failed for session %s (attempt %d/%d): %s",
                        session_id, failures, _COMMIT_MAX_FAILURES, e)
                    if failures >= _COMMIT_MAX_FAILURES:
                        # 持续失败（如向量维度不匹配）不能每轮重发 LLM：
                        # 降级只推游标，丢这批记录换系统不卡死。
                        extract_logger.error(
                            "session %s commit keeps failing; advancing cursor "
                            "without facts to avoid unbounded LLM retries",
                            session_id)
                        await asyncio.to_thread(
                            db.commit_memory_extraction,
                            session_id, raw_rows[-1]["id"], [])
                        _commit_failures.pop(session_id, None)
                    break  # 失败即停止该 session 剩余子批，下轮从游标续跑
                _commit_failures.pop(session_id, None)
                total += len(records)
        except Exception as e:
            extract_logger.warning(
                "memory extract failed for session %s: %s", session_id, e)
            continue

    await _backfill_embeddings(db, embedding)
    return total


# drain 单次触发的 pass 上限：正常场景一两轮即空
_DRAIN_MAX_PASSES = 20


class MemoryExtractor:
    """会话生命周期（open/switch/close 三时机）→ 提炼 nudge。

    游标设计下任何时刻触发都等价，时机只影响延迟。fire-and-forget：
    调用方只拿到 ``asyncio.Task``，绝不 await 提炼本身，提炼永远不在
    请求路径同步等待。任务间用 ``asyncio.Lock`` 串行，后到者等锁后
    重扫积压，通常扫到空即返回。``wait_for`` 为本轮对话任务时先等它
    落库再扫，避免读到半截消息。
    """

    def __init__(self, db, models_config: dict, embedding=None, llm_chat=None):
        self._db = db
        self._models_config = models_config
        self._embedding = embedding
        self._llm_chat = llm_chat      # 测试注入口，生产为 None
        self._lock = asyncio.Lock()
        # 强引用在跑的任务：asyncio 只持弱引用，不显式持有会被 GC 掉
        self._tasks: set[asyncio.Task] = set()

    def poke(self, reason: str, session_id: int | None = None,
             wait_for: asyncio.Task | None = None) -> asyncio.Task:
        return self._schedule(reason, session_id, wait_for)

    def _schedule(self, reason, session_id, wait_for) -> asyncio.Task:
        task = asyncio.create_task(
            self._run(reason, session_id, wait_for),
            name=f"memory-extract-{reason}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run(self, reason, session_id, wait_for) -> None:
        if wait_for is not None:
            try:
                await asyncio.shield(wait_for)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise        # 自身被取消(关闭)，不能吞
                # 被等待的会话任务被取消(用户 stop)；消息可能已落库，继续扫
            except Exception:
                # 会话任务失败不代表消息没落库；游标兜底，照常扫
                pass
        try:
            async with self._lock:
                for _ in range(_DRAIN_MAX_PASSES):
                    pending = await asyncio.to_thread(
                        self._db.get_sessions_with_new_messages)
                    if not pending:
                        return
                    extract_logger.info(
                        "memory extract trigger fired (%s, session=%s): "
                        "%d session(s) pending",
                        reason, session_id, len(pending))
                    await extract_new_memories(
                        self._db, self._models_config,
                        llm_chat=self._llm_chat, embedding=self._embedding)
                # for 正常结束 = 打满 _DRAIN_MAX_PASSES；再查一次确认仍有积压才告警
                remaining = await asyncio.to_thread(
                    self._db.get_sessions_with_new_messages)
                if remaining:
                    extract_logger.warning(
                        "memory extract drain hit %d passes, %d session(s) "
                        "still pending (session=%s)",
                        _DRAIN_MAX_PASSES, len(remaining), session_id)
        except Exception:
            # fire-and-forget: 失败只留日志，不能变成无人检索的 Task 异常
            extract_logger.exception(
                "memory extract trigger %s (session=%s) failed",
                reason, session_id)
        # shortcut: drain 上限 20 pass，超过说明 commit 层卡死，留给下次触发；
        # 降级推游标保证正常场景必然抽干
