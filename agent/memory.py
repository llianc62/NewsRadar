"""Memory module — 记忆系统的 ABC 与内置实现。"""

from __future__ import annotations

import asyncio
import logging
import re
from abc import ABC, abstractmethod
from typing import Any

import jieba.analyse
import psycopg2.extras

from .data import Context, MemoryBlock, Message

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
        mems = db.get_recent_memories(USER_MEMORY_ID, k)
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
                 mem_storage=None, embedding=None):
        if window_size < 1:
            raise ValueError("window_size must be >= 1")
        self._db = db
        self._window_size = window_size
        self._agent_id = agent_id
        self._mem_storage = mem_storage  # 默认助手:绑 USER_MEMORY_ID 的存储
        self._embedding = embedding      # 语义检索查询侧 embedding（可选）
        self._saved_up_to = 0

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
        # 全局用户画像（默认助手也读；无角色记忆/回顾块）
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
            Message(role=m["role"], content=m["content"]) for m in msgs
        ]
        self._saved_up_to = len(ctx.messages)  # 已加载 = 已在库,建立基线

    async def load_turn(self, ctx) -> None:
        """每轮补充「相关记忆」（范围仅全局画像，词面兜底）。"""
        if not ctx.user_input or self._mem_storage is None:
            return
        mems = await _semantic_recall(
            self._mem_storage, self._embedding, ctx.user_input
        )
        _apply_related_block(ctx, mems)

    async def save(self, ctx) -> int:
        """增量落库:持久化 ``messages[_saved_up_to:]`` 中的新 assistant 回复。

        user 由接口层落库、tool 消息与纯 tool_call(无内容)assistant
        不入库,但水位照常推进(已核对)。返回新写入条数(0 = 无 delta)。
        """
        if not ctx.session_id or not self._db:
            return 0
        sid = self._parse_session_id(ctx.session_id)
        if sid is None:
            return 0
        written = 0
        for i in range(self._saved_up_to, len(ctx.messages)):
            m = ctx.messages[i]
            if m.role == "assistant" and m.content and m.content.strip():
                await asyncio.to_thread(
                    self._db.save_agent_message, sid, "assistant", m.content,
                    agent_id=self._agent_id,
                )
                written += 1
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


class LongTermMemory(ShortTermMemory):
    """长期记忆（角色记忆）-- 继承 ShortTerm,叠加跨会话注入块。

    加载（build/activate 时总是执行）:
    - 「上一会话回顾」(order=7): 该角色最近其他会话的完整转写,按字符封顶保尾截断。
    - 「历史记忆」(order=8): 该 memory_id 最近 5 条记忆,排除 top-1 会话去重。
    跨会话内容只进 ``ctx.memories``,``ctx.messages`` 保持本会话纯净(显示/水位零改动)。
    每轮 ``load_turn`` 按输入检索「相关记忆」(order=10),范围覆盖该 memory_id 全部会话。

    提炼不在 save 路径(移至 daemon 定时任务)。
    """

    def __init__(self, db, mem_storage, memory_id: str, window_size: int = 20,
                 agent_id: str = "0", recall_max_chars: int = 6000,
                 embedding=None):
        super().__init__(db, window_size, agent_id,
                         mem_storage=mem_storage, embedding=embedding)
        self._memory_id = memory_id
        self._recall_max_chars = recall_max_chars

    async def load(self, ctx):
        await super().load(ctx)  # ctx.messages 只装本会话
        sid = self._parse_session_id(ctx.session_id)
        if sid is None:
            return

        # 1) 上一会话回顾（用户画像块由 ShortTermMemory.load 注入 order=8）
        rows = await asyncio.to_thread(
            self._db.get_latest_agent_messages, self._agent_id, sid
        )
        if rows:
            text = "\n".join(
                f"用户: {r['content']}" if r["role"] == "user"
                else f"助手: {r['content']}"
                for r in rows
            )
            if len(text) > self._recall_max_chars > 0:
                text = "…[较早部分已省略]\n" + text[-self._recall_max_chars:]
            ctx.memories.append(MemoryBlock(
                title="上一会话回顾", content=text, source="memory", order=7,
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
