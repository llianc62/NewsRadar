"""Memory module — 记忆系统的 ABC 与内置实现。"""

from __future__ import annotations

import asyncio
import logging
import re
from abc import ABC, abstractmethod
from typing import Any

import jieba.analyse
import jieba.posseg
import psycopg2.extras

from .data import Context, MemoryBlock, Message, split_turns, turn_text

logger = logging.getLogger(__name__)

# CJK 字符检测（与 storage/postgres.py 保持一致）
_CJK_RE = re.compile(r"[一-鿿㐀-䶿豈-﫿]")


# ── Module 层 ──────────────────────────────────────────────────


class MemoryModule(ABC):
    """记忆模块基类 -- executor 在 _prepare/_finalize 调用 load/save。"""

    @abstractmethod
    async def load(self, ctx: "Context") -> None:
        """注入前:加载历史对话 -> ctx.messages(LongTerm 额外填 ctx.memories)。"""

    @abstractmethod
    async def save(self, ctx: "Context") -> None:
        """收尾后:保存当前对话(LongTerm 额外提炼关键信息)。"""

    async def compress(self, ctx: "Context") -> None:
        """压缩上下文 -- 基类 no-op(不删源,只产出摘要 / 写 raw_turns)。"""


class NullMemory(MemoryModule):
    """空记忆 -- 什么都不做,显式关闭记忆。"""
    async def load(self, ctx): pass
    async def save(self, ctx) -> int: return 0


class ShortTermMemory(MemoryModule):
    """短期记忆 -- load 历史对话(agent_messages 表),save 增量落库。

    增量水位 ``_saved_up_to`` 为本模块私有状态,语义"当前服务中的
    ctx.messages 前 N 条已持久化":load 建立基线(入口复位、尾部对齐),
    save 逐条推进。重复调用无 delta 即 no-op,freeze 与 _finalize
    任意并存不重复 INSERT;单条失败时水位停在失败处,重试只补剩余。
    """

    def __init__(self, db, window_size: int = 20):
        if window_size < 1:
            raise ValueError("window_size must be >= 1")
        self._db = db
        self._window_size = window_size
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
                    self._db.save_agent_message, sid, "assistant", m.content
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
            agent_name  TEXT NOT NULL DEFAULT '',
            memory_type TEXT NOT NULL DEFAULT 'summary',
            content     TEXT NOT NULL,
            created_at  TIMESTAMPTZ DEFAULT now(),
            updated_at  TIMESTAMPTZ DEFAULT now()
        )

    索引:
        - idx_memories_session: (session_id, created_at DESC)
        - idx_memories_search: GIN (to_tsvector('simple', content))
    """

    def __init__(self, db, agent_name: str = ""):
        self._db = db
        self._agent_name = agent_name

    async def search(self, query: str, top_k: int = 5, session_id: str = "") -> list[dict]:
        """使用 PostgreSQL 全文搜索检索相关记忆。

        Args:
            query: 搜索关键词。
            top_k: 返回结果数上限。
            session_id: 可选，指定后仅搜索该会话内的记忆。
        """
        return await asyncio.to_thread(self._search_sync, query, top_k, session_id)

    async def save(self, session_id: str, content: str,
                   memory_type: str = "summary", **meta: Any) -> None:
        return await asyncio.to_thread(
            self._save_sync, session_id, content, memory_type,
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
                        WHERE agent_name = %s
                          AND content ILIKE ANY(%s)
                          AND (%s = '' OR session_id = %s)
                        ORDER BY created_at DESC
                        LIMIT %s
                        """,
                        (self._agent_name, patterns, session_id, session_id, top_k),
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
                        WHERE agent_name = %s
                          AND to_tsvector('english', content) @@ to_tsquery('english', %s)
                          AND (%s = '' OR session_id = %s)
                        ORDER BY ts_rank(to_tsvector('english', content), to_tsquery('english', %s)) DESC
                        LIMIT %s
                        """,
                        (self._agent_name, tsq_parts, session_id, session_id, tsq_parts, top_k),
                    )
                return [dict(r) for r in cur.fetchall()]

    def _save_sync(self, session_id: str, content: str,
                   memory_type: str = "summary") -> None:
        with self._db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO agent_memories
                        (session_id, agent_name, memory_type, content)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (session_id, self._agent_name, memory_type, content),
                )

    def _batch_save_sync(self, records: list[dict]) -> None:
        with self._db.get_conn() as conn:
            with conn.cursor() as cur:
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO agent_memories
                        (session_id, agent_name, memory_type, content)
                    VALUES %s
                    """,
                    [
                        (r["session_id"], self._agent_name,
                         r.get("memory_type", "summary"), r["content"])
                        for r in records
                    ],
                )


# ── LongTermMemory ─────────────────────────────────────────────


class LongTermMemory(ShortTermMemory):
    """长期记忆 -- 继承 ShortTerm,叠加 agent_memories 检索/提炼 + 上下文压缩。

    记忆提取策略:
    - 触发性: 检测到关键信息时即时存储(实体/长回复 -> fact)
    - 压缩: 超阈值时把最老文本轮折进滚动摘要(_summary),写 ctx.raw_turns
    """

    def __init__(self, db, mem_storage, summarize=None, window_size: int = 20,
                 compress_threshold: float = 0.7, compress_target: float = 0.5,
                 min_window: int = 2):
        """``summarize(old_summary: str, overflow_texts: list[str]) -> str``

        把溢出轮文本(每轮一个投影字符串,工具结果/工具调用丢弃)合并进滚动摘要;None 则不压缩。
        """
        super().__init__(db, window_size)
        if not compress_target < compress_threshold:
            raise ValueError("compress_target must be < compress_threshold")
        if min_window > window_size:
            raise ValueError("min_window must be <= window_size")
        self._mem_storage = mem_storage
        self.summarize = summarize
        self._compress_threshold = compress_threshold
        self._compress_target = compress_target
        self._min_window = min_window
        self._summary = ""
        self._summarized_turns = 0

    async def load(self, ctx):
        await super().load(ctx)
        # 重注入既有摘要:activate() 建的是新 ctx(memories=[]),实例的
        # _summary 却仍持旧摘要。若续轮未再触发压缩,摘要就永远不给 LLM 看。
        # compress 同样按 title 替换,故不会重复。
        if self._summary:
            ctx.memories.append(MemoryBlock(
                title="对话摘要", content=self._summary,
                source="memory", order=5,
            ))
        if not ctx.user_input:
            return
        query = self._build_search_query(ctx.user_input)
        if not query:
            return
        mems = await self._mem_storage.search(query, top_k=5, session_id=ctx.session_id)
        if mems:
            ctx.memories.append(MemoryBlock(
                title="相关记忆", source="memory",
                content=self._format_memories(mems), order=10,
            ))

    async def save(self, ctx) -> int:
        n = await super().save(ctx)
        if n > 0 and self._should_extract(ctx):  # 仅实际落库的轮次才提炼
            await self._extract_and_store(ctx)
        return n

    def _build_search_query(self, user_input: str) -> str:
        """提取检索关键词。

        中文：用 jieba TF-IDF 提取关键词，自动压低通用词权重（的、是等）。
        英文：跳过 jieba（其 IDF 模型没有英文词权重），由 PG FTS 处理停用词 + stemming。
        """
        cleaned = re.sub(r'[^\w\s一-鿿]', ' ', user_input)
        stripped = cleaned.strip()
        if not stripped:
            return ""

        if _CJK_RE.search(cleaned):
            # 中文 -> jieba TF-IDF 提取关键词
            keywords = jieba.analyse.tfidf(cleaned, topK=10, withWeight=False)
            return ' '.join(keywords) if keywords else stripped
        else:
            # 英文 -> 跳过 jieba，PG FTS 自己处理
            return stripped

    def _should_extract(self, ctx: Any) -> bool:
        """判断本次对话是否需要触发记忆提取。

        触发条件（任一满足即可）:
        1. 用户输入包含命名实体（人名、地名、机构名），值得记住
        2. assistant 输出较长（>100 字符），可能包含值得记住的信息
        """
        if self._has_notable_entities(ctx.user_input):
            return True
        return len(ctx.final_output) > 100

    @staticmethod
    def _has_notable_entities(text: str) -> bool:
        """用 jieba POS 标签检测是否包含值得记忆的命名实体。"""
        if not text or len(text) < 3:
            return False
        words = jieba.posseg.lcut(text)
        for w in words:
            if w.flag in ("nr", "ns", "nt") and len(w.word) >= 2:
                return True
        return False

    async def _extract_and_store(self, ctx: Any) -> None:
        """提取关键信息并存储。"""
        summary = ctx.final_output[:200]

        await self._mem_storage.save(
            session_id=ctx.session_id,
            content=summary,
            memory_type="fact",
        )

    async def compress(self, ctx: "Context") -> None:
        """压缩上下文:超阈值时把最老文本轮折进滚动摘要,不删 ``ctx.messages``。

        只产出摘要(写 ``ctx.memories``)并可收缩 ``ctx.raw_turns``;
        summarize 失败降级(保留旧摘要/水位,不抛)。
        """
        size = ctx.last_input_tokens
        if size <= 0:
            size = sum(len(m.content or "") for m in ctx.messages)
        if size < self._compress_threshold * ctx.max_context_tokens:
            return
        if self.summarize is None:  # 无摘要器则只回设窗口,压缩无从谈起
            ctx.raw_turns = self._window_size
            return
        turns = split_turns(ctx.messages)
        total = len(turns)
        window = self._window_size
        try:
            while (size >= self._compress_target * ctx.max_context_tokens
                   and window > self._min_window):
                overflow_end = total - window
                # 只折新增溢出:从上次折到的位置开始,而非重折整个前缀
                new_overflow = turns[self._summarized_turns:overflow_end]
                if new_overflow:
                    texts = [
                        self._render_turn(*turn_text(t)) for t in new_overflow
                    ]
                    # 空摘要不得推进水位:否则这些轮离开 raw 窗口又没写摘要块,
                    # 等于永久丢轮。保留旧摘要/水位,后续轮次再重试。
                    new_summary = await self.summarize(self._summary, texts)
                    if new_summary:
                        self._summary = new_summary
                        self._summarized_turns = overflow_end
                window = max(self._min_window, window // 2)
        except Exception as e:
            # 摘要失败:保留旧摘要与水位,降级不阻断对话
            logger.warning("compress summarize failed, degrade: %s", e)
        # 不变式:未摘要的轮必在 raw 窗口(收缩窗口不得丢轮)
        ctx.raw_turns = max(window, total - self._summarized_turns)
        if self._summary:
            summary_block = MemoryBlock(
                title="对话摘要", content=self._summary,
                source="memory", order=5,
            )
            for i, b in enumerate(ctx.memories):
                if b.title == "对话摘要":
                    ctx.memories[i] = summary_block  # replace,非追加
                    break
            else:
                ctx.memories.append(summary_block)

    @staticmethod
    def _render_turn(user: str, assistant: str) -> str:
        """把一轮投影为纯文本(丢弃工具结果/工具调用),空半截省略。"""
        parts = []
        if user:
            parts.append(f"用户: {user}")
        if assistant:
            parts.append(f"助手: {assistant}")
        return "\n".join(parts)

    @staticmethod
    def _format_memories(memories: list[dict]) -> str:
        """将记忆列表格式化为可注入 Context 的文本。"""
        lines = ["## 相关记忆"]
        for m in memories:
            lines.append(f"- [{m.get('memory_type', 'note')}] {m['content']}")
        return "\n".join(lines)
