"""Memory module — 记忆系统的 ABC 与内置实现（P1 canonical facts + 检索索引）。"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

import psycopg2.extras

from .data import Context, Message, _chunk_text
from .facts import FactService, USER_SCOPE
from .model_hub import ModelHub
from .observability import LLMReply, extract_usage
from .redaction import Redactor
from .retrieval import RetrievalService

logger = logging.getLogger("agent.memory")

# 全局用户事实/画像的 scope（所有角色共享；角色 scope 用角色定义 id）
USER_MEMORY_ID = USER_SCOPE

# CJK 字符检测（与 storage/postgres.py 保持一致）
_CJK_RE = re.compile(r"[一-鿿㐀-䶿豈-﫿]")


# ── Module 层 ──────────────────────────────────────────────────


class Memory(ABC):
    """记忆模块基类 -- executor 在 _prepare/_finalize 调用 load/save。"""

    @abstractmethod
    async def load(self, ctx: "Context") -> None:
        """注入前:加载历史对话 -> ctx.messages + facts -> ctx.memories。"""

    @abstractmethod
    async def save(self, ctx: "Context") -> None:
        """收尾后:保存当前对话。"""

    async def begin_turn(self, ctx: "Context", user_message) -> int | None:
        """每轮开始前登记 turn（默认 no-op；对话记录实现用）。"""
        return None


class NullMemory(Memory):
    """空记忆 -- 什么都不做,显式关闭记忆。"""
    async def load(self, ctx): pass
    async def save(self, ctx) -> int: return 0


class ShortTermMemory(Memory):
    """短期记忆 -- load 历史对话(agent_messages 表) + facts 注入,save 增量落库。

    增量水位 ``_saved_up_to`` 为本模块私有状态,语义"当前服务中的
    ctx.messages 前 N 条已持久化":load 建立基线(入口复位、尾部对齐),
    save 逐条推进。重复调用无 delta 即 no-op,freeze 与 _finalize
    任意并存不重复 INSERT;单条失败时水位停在失败处,重试只补剩余。
    """

    def __init__(self, db, window_size: int = 20, agent_id: str = "0",
                 dialog_history=None, user_id: str = "owner",
                 fact_service: FactService | None = None):
        if window_size < 1:
            raise ValueError("window_size must be >= 1")
        self._db = db
        self._window_size = window_size
        self._agent_id = agent_id
        self._dialog_history = dialog_history
        self._user_id = user_id or "owner"
        self._fact_service = fact_service
        self._saved_up_to = 0

    @property
    def agent_id(self) -> str:
        return self._agent_id

    @property
    def user_id(self) -> str:
        return self._user_id

    @staticmethod
    def _parse_session_id(session_id: str) -> int | None:
        """将 ``ctx.session_id``(str)转为 DB 需要的 int。"""
        try:
            sid = int(session_id)
        except (TypeError, ValueError):
            return None
        return sid if sid >= 1 else None

    async def load(self, ctx):
        self._saved_up_to = 0  # 入口复位:ctx 即将整体重建,旧水位作废
        if self._fact_service is not None:
            try:
                await self._fact_service.inject_blocks(ctx)
            except Exception as e:
                logger.warning("fact inject failed, degrade: %s", e)
        if getattr(ctx, "active_context", None) is not None:
            # P2: layered view rebuilds history from DB blocks + Top N; do not
            # preload the whole transcript into ctx.messages.
            self._saved_up_to = len(ctx.messages)
            return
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
        if self._dialog_history is None:
            return None
        return await self._dialog_history.begin_turn(ctx, user_message)

    async def save(self, ctx) -> int:
        """收尾落库：有 dialog_history 时整轮交 DialogHistory；否则旧 assistant 水位逻辑。"""
        if self._dialog_history is not None:
            if not getattr(ctx, "persist", True):
                return 0
            start = getattr(ctx, "turn_start_index", 0)
            written = await self._dialog_history.flush_turn(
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
            self._saved_up_to = i + 1
        return written


# ── Storage 层（旧 agent_memories 只读保留；不再由工厂注入） ─────


class MemoryStorage(ABC):
    """记忆持久化存储基类（旧表兼容，只读/遗留测试）。"""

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
    """PostgreSQL 实现的旧 agent_memories 存储（legacy，保留兼容）。"""

    def __init__(self, db, memory_id: str = ""):
        self._db = db
        self._memory_id = memory_id

    def _memory_scope(self) -> list[str]:
        if self._memory_id == USER_MEMORY_ID:
            return [USER_MEMORY_ID]
        return [USER_MEMORY_ID, self._memory_id]

    async def search(self, query: str, top_k: int = 5, session_id: str = "") -> list[dict]:
        return await asyncio.to_thread(self._search_sync, query, top_k, session_id)

    async def semantic_search(self, query_embedding: list[float],
                              top_k: int = 5) -> list[dict]:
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

    def _search_sync(self, query: str, top_k: int, session_id: str = "") -> list[dict]:
        with self._db.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if _CJK_RE.search(query):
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
    """长期记忆（角色记忆）-- 与 ShortTerm 相同：只注入 canonical facts，
    不再注入上一会话小结或每轮相关记忆 top-5（历史改由检索工具按需读取）。"""

    def __init__(self, db, memory_id: str, window_size: int = 20,
                 agent_id: str = "0", dialog_history=None, user_id: str = "owner",
                 fact_service: FactService | None = None):
        super().__init__(db, window_size=window_size, agent_id=agent_id,
                         dialog_history=dialog_history, user_id=user_id,
                         fact_service=fact_service)
        self._memory_id = memory_id

    async def load(self, ctx):
        await super().load(ctx)

    async def save(self, ctx) -> int:
        return await super().save(ctx)


# ── 记忆提炼（对话记录游标 → facts + 检索索引） ──────────────────

extract_logger = logging.getLogger("agent.memory_extract")

_EXTRACT_BATCH_LIMIT = 200
_MSG_CHAR_CAP = 4000
_BATCH_CHAR_BUDGET = 30000
_USER_SCOPE = "user"
_LLM_RETRY_DELAYS = (1.0, 2.0)

_EXTRACT_SYSTEM_PROMPT = """你是记忆提炼助手。阅读带消息 ID 的对话转写，提取/更新长期事实并写会话小结，以 JSON 输出。

## 输入格式
每行以 `[id=消息ID]` 开头，后接说话人：`用户:` 是用户本人；`[助手]:` 是默认助手；`[角色名]:` 或 `[工具(name)]:` 是角色/工具消息。

## 规则
1. 只提取稳定、可复用的长期事实；不提取一次性状态、临时进展或寒暄；不要替用户脑补。
2. 已有事实（已知稳定事实）可用于 update/supersede：明确更正或同维度新偏好覆盖旧事实（supersede/update 必须带原 fact_id），新事实用 add。
3. scope：`__user__` 表示对所有角色成立的用户事实；角色专属事实填该角色名（必须与转写中出现过的角色名一致）。
4. source_message_ids 填支持该事实的消息 id 列表（来自本批转写）。
5. 输出严格 JSON，不要 markdown 代码块或解释文字。

## 输出格式
{"memories": [{"op": "add|update|supersede", "fact_id": "可选", "scope": "__user__|角色名",
  "content": "...", "source_message_ids": [1, 2], "reason": "..."}],
 "session_summary": {"scope": "__user__|角色名", "content": "..."}}

## 会话小结
交代来意、关键输入要点、关键结论/立场、未完成事项；不设硬字数上限但只说一遍。
"""


def _make_llm_chat(hub: ModelHub):
    async def chat(messages: list[dict]) -> str:
        ai = await hub.get("default").bind(temperature=0).ainvoke(messages)
        return LLMReply(
            _chunk_text(ai), usage=extract_usage(ai),
            model=hub.get_model_version("default") or "default")
    return chat


def _role_names(db) -> dict[str, str]:
    try:
        defs = db.list_agent_definitions()
    except Exception as e:
        extract_logger.warning("load role definitions failed: %s", e)
        return {}
    return {d.id: d.name for d in (defs or []) if d.id and d.name}


def _render_message(row: dict, role_names: dict[str, str]) -> str:
    content = row.get("content") or ""
    tool_calls = row.get("tool_calls")
    if tool_calls:
        try:
            content = (content + "\n工具调用: " + json.dumps(
                tool_calls, ensure_ascii=False)).strip()
        except Exception:
            pass
    if len(content) > _MSG_CHAR_CAP:
        content = content[:2000] + "\n…[中段省略]\n" + content[-2000:]
    mid = row.get("id")
    role = row.get("role")
    if role == "user":
        return f"[id={mid}] 用户: {content}"
    if role == "tool":
        name = row.get("tool_name") or "tool"
        return f"[id={mid}] [工具({name})]: {content}"
    agent_id = str(row.get("agent_id") or "0")
    name = "助手" if agent_id == "0" else role_names.get(agent_id, agent_id)
    return f"[id={mid}] [{name}]: {content}"


def _render_conversation(rows: list[dict], role_names: dict[str, str]) -> str:
    return "\n".join(_render_message(r, role_names) for r in rows)


def _split_batches(rows: list[dict],
                   role_names: dict[str, str]) -> list[list[dict]]:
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


def _parse_json(text: str) -> dict | None:
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            data = json.loads(m.group(0)) if m else None
        except json.JSONDecodeError:
            data = None
    if not isinstance(data, dict):
        extract_logger.warning(
            "memory extract output unparseable, dropping batch: %.200s", raw)
        return None
    return data


def _schema_ok(data: dict | None) -> bool:
    if not isinstance(data, dict):
        return False
    memories = data.get("memories", [])
    if not isinstance(memories, list):
        return False
    if any(not isinstance(item, dict) for item in memories):
        return False
    summary = data.get("session_summary")
    if summary is not None and not isinstance(summary, dict):
        return False
    return True


def _resolve_scope(raw_scope: str, role_ids_by_name: dict[str, str],
                   role_ids: set[str]) -> str | None:
    scope = (raw_scope or "").strip()
    if scope in (USER_SCOPE, "__user__"):
        return USER_SCOPE
    if scope in role_ids_by_name:
        return role_ids_by_name[scope]
    if scope in role_ids:
        return scope
    return None


def _parse_memory_ops(data: dict,
                      role_ids_by_name: dict[str, str],
                      role_ids: set[str]) -> list[dict]:
    ops: list[dict] = []
    for item in data.get("memories") or []:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "add").strip()
        if op not in ("add", "update", "supersede"):
            extract_logger.info("dropping memory op with invalid op %r", op)
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        scope = _resolve_scope(str(item.get("scope") or ""),
                               role_ids_by_name, role_ids)
        if scope is None:
            extract_logger.info("dropping memory fact with unknown scope %r",
                                item.get("scope"))
            continue
        sources: list[int] = []
        for value in item.get("source_message_ids") or []:
            try:
                sources.append(int(value))
            except (TypeError, ValueError):
                continue
        ops.append({
            "op": op,
            "fact_id": str(item.get("fact_id") or "").strip(),
            "scope": scope,
            "content": content,
            "source_message_ids": sources,
            "reason": str(item.get("reason") or ""),
        })
    return ops


def _parse_summary(data: dict, role_ids_by_name: dict[str, str],
                   role_ids: set[str]) -> dict | None:
    summary = data.get("session_summary")
    if not isinstance(summary, dict):
        return None
    content = str(summary.get("content") or "").strip()
    if not content:
        return None
    scope = _resolve_scope(str(summary.get("scope") or ""),
                           role_ids_by_name, role_ids)
    if scope is None:
        extract_logger.info("dropping memory summary with unknown scope %r",
                            summary.get("scope"))
        return None
    return {"scope": scope, "content": content}


async def _ask_llm(llm_chat, messages: list[dict],
                   max_attempts: int) -> tuple[str, str, int, list[dict]]:
    last = ""
    attempts = 0
    usage_records: list[dict] = []
    for i in range(max_attempts):
        attempts += 1
        started = time.monotonic()
        try:
            reply = await llm_chat(messages)
            usage = getattr(reply, "usage", None)
            if usage:
                usage_records.append({
                    "usage": dict(usage),
                    "model": str(getattr(reply, "model", "") or "default"),
                    "latency_ms": int((time.monotonic() - started) * 1000),
                })
            text = reply if isinstance(reply, str) else str(reply or "")
            return (text or "").strip(), "", attempts, usage_records
        except Exception as e:  # noqa: BLE001
            last = str(e)
            if i < max_attempts - 1:
                delay = _LLM_RETRY_DELAYS[min(i, len(_LLM_RETRY_DELAYS) - 1)]
                if delay:
                    await asyncio.sleep(delay)
    return "", last or "llm error", attempts, usage_records


async def _record_extract_usage(observer, session_id, user_id,
                                records: list[dict]) -> None:
    if observer is None or not records:
        return
    ctx = Context(session_id=str(session_id), user_id=user_id or "owner",
                  persist=True, observer=observer)
    for rec in records:
        try:
            await observer.record_usage(
                ctx, purpose="extract",
                model=rec.get("model") or "default",
                usage=rec.get("usage") or {},
                latency_ms=int(rec.get("latency_ms") or 0))
        except Exception as e:  # noqa: BLE001
            extract_logger.warning("extract usage observation failed: %s", e)


async def _record_extraction_event(observer, *, session_id, user_id,
                                   cursor, message_count, facts_applied,
                                   chunks_inserted, latency_ms,
                                   error=None) -> None:
    if observer is None:
        return
    try:
        ctx = Context(session_id=str(session_id), user_id=user_id or "owner",
                      persist=True, observer=observer)
        await observer.record_event(
            ctx, "extraction", tokens=0, latency_ms=int(latency_ms),
            detail={
                "session_id": session_id,
                "cursor": cursor,
                "message_count": int(message_count),
                "facts_applied": int(facts_applied),
                "chunks_inserted": int(chunks_inserted),
                "error": error,
            })
    except Exception as e:  # noqa: BLE001
        extract_logger.warning("extraction event observation failed: %s", e)


def _record_deadletter(db, kind: str, session_id: int | None, scope: str,
                       reason: str, attempts: int,
                       start_id: int | None, end_id: int | None) -> None:
    try:
        db.record_deadletter(
            kind, session_id, scope, reason[:500], attempts,
            message_start_id=start_id, message_end_id=end_id)
    except Exception as e:  # noqa: BLE001
        extract_logger.warning("record deadletter failed: %s", e)


async def _existing_facts_text(db, user_id: str, batch: list[dict]) -> str:
    scopes = [USER_MEMORY_ID] + sorted({
        str(r.get("agent_id") or "0") for r in batch})
    try:
        rows = await asyncio.to_thread(db.list_active_facts, user_id, scopes)
    except Exception:
        rows = []
    lines = []
    for f in (rows or [])[:50]:
        if not isinstance(f, dict):
            continue
        lines.append(
            f"- fact_id={f.get('fact_id')} scope={f.get('scope')} "
            f"content={f.get('content')}")
    return "\n".join(lines)


async def extract_new_memories(
    db, models_config: dict, llm_chat=None, embedding=None, *,
    fact_service: FactService | None = None,
    retrieval_service: RetrievalService | None = None,
    observer=None,
) -> int:
    """按 session 游标提炼对话记录为 canonical facts + 检索索引。"""
    sessions = await asyncio.to_thread(db.get_sessions_with_pending_dialog_messages)
    if not sessions:
        return 0
    if llm_chat is None:
        llm_chat = _make_llm_chat(ModelHub(models_config))
    if fact_service is None:
        fact_service = FactService(db)
    if retrieval_service is None:
        retrieval_service = RetrievalService(db, embedding=embedding)

    role_names = await asyncio.to_thread(_role_names, db)
    role_ids = set(role_names)
    role_ids_by_name = {name: rid for rid, name in role_names.items()}

    total = 0
    for entry in sessions:
        session_id = entry["session_id"]
        try:
            raw_rows = await asyncio.to_thread(
                db.get_dialog_messages_since,
                session_id, entry["last_message_id"], _EXTRACT_BATCH_LIMIT,
            )
            if not raw_rows:
                continue
            for batch in _split_batches(raw_rows, role_names):
                batch_started = time.monotonic()
                batch_ids = [int(r["id"]) for r in batch]
                batch_max_id = batch_ids[-1]
                user_id = str(batch[0].get("user_id") or "owner")
                facts_text = await _existing_facts_text(db, user_id, batch)
                transcript = _render_conversation(batch, role_names)
                user_msg = (
                    (f"已知稳定事实:\n{facts_text}\n\n" if facts_text else "")
                    + f"对话转写:\n{transcript}")
                messages = [
                    {"role": "system", "content": _EXTRACT_SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ]
                out, err, attempts, usage_records = await _ask_llm(
                    llm_chat, messages, 3)
                if err:
                    extract_logger.warning(
                        "memory extract llm failed for session %s: %s",
                        session_id, err)
                    _record_deadletter(
                        db, "extract", session_id, "", err, attempts,
                        batch_ids[0], batch_max_id)
                    await asyncio.to_thread(
                        db.commit_extraction_progress,
                        session_id, batch_max_id, None)
                    await _record_extraction_event(
                        observer, session_id=session_id, user_id=user_id,
                        cursor=batch_max_id, message_count=len(batch),
                        facts_applied=0, chunks_inserted=0,
                        latency_ms=(time.monotonic() - batch_started) * 1000,
                        error=err)
                    break
                data = _parse_json(out)
                if not _schema_ok(data):
                    out2, err2, attempts2, usage_records2 = await _ask_llm(
                        llm_chat, messages, 1)
                    usage_records.extend(usage_records2)
                    data2 = _parse_json(out2) if not err2 else None
                    attempts += attempts2
                    if err2 or not _schema_ok(data2):
                        reason = err2 or (
                            "invalid json" if data is None or data2 is None
                            else "invalid schema")
                        _record_deadletter(
                            db, "extract", session_id, "", reason, attempts,
                            batch_ids[0], batch_max_id)
                        await asyncio.to_thread(
                            db.commit_extraction_progress,
                            session_id, batch_max_id, None)
                        await _record_extract_usage(
                            observer, session_id, user_id, usage_records)
                        await _record_extraction_event(
                            observer, session_id=session_id, user_id=user_id,
                            cursor=batch_max_id, message_count=len(batch),
                            facts_applied=0, chunks_inserted=0,
                            latency_ms=(time.monotonic() - batch_started) * 1000,
                            error=reason)
                        break
                    data = data2
                await _record_extract_usage(
                    observer, session_id, user_id, usage_records)

                raw_ops = _parse_memory_ops(data, role_ids_by_name, role_ids)
                summary = _parse_summary(data, role_ids_by_name, role_ids)
                primary_agent = next(
                    (str(r.get("agent_id") or "0")
                     for r in reversed(batch) if r.get("role") != "user"),
                    str(batch[-1].get("agent_id") or "0"))
                grouped: dict[str, list[dict]] = {}
                for op in raw_ops:
                    grouped.setdefault(op["scope"], []).append(op)
                fact_operation_groups: list[dict] = []
                for scope, ops in grouped.items():
                    agent_key = scope if scope != USER_MEMORY_ID else primary_agent
                    prepared = await fact_service.prepare_operations(
                        user_id, agent_key, ops, batch_ids)
                    valid_ops = list(prepared.get("operations") or [])
                    if valid_ops:
                        fact_operation_groups.append({
                            "user_id": user_id,
                            "operations": valid_ops,
                        })

                chunks: list[dict] = []
                prep_msg = getattr(
                    retrieval_service, "prepare_message_chunks", None)
                if prep_msg is not None:
                    prepared_msgs = prep_msg(
                        user_id, session_id, primary_agent, batch)
                    if inspect.isawaitable(prepared_msgs):
                        prepared_msgs = await prepared_msgs
                    chunks.extend(prepared_msgs or [])
                else:
                    idx_msg = getattr(retrieval_service, "index_messages", None)
                    if idx_msg is not None:
                        indexed = idx_msg(
                            user_id, session_id, primary_agent, batch)
                        if inspect.isawaitable(indexed):
                            await indexed
                summary_count = 0
                if summary is not None:
                    summary_count = 1
                    prep = getattr(
                        retrieval_service, "prepare_summary_chunks", None)
                    if prep is not None:
                        prepared = prep(
                            user_id, session_id, summary["scope"],
                            summary["content"], batch_ids[0], batch_max_id)
                        if inspect.isawaitable(prepared):
                            prepared = await prepared
                        chunks.extend(prepared or [])
                    else:
                        idx = retrieval_service.index_summary(
                            user_id, session_id, summary["scope"],
                            summary["content"], batch_ids[0], batch_max_id)
                        if inspect.isawaitable(idx):
                            await idx

                try:
                    commit_res = await asyncio.to_thread(
                        db.commit_extraction_batch,
                        session_id, batch_max_id, chunks,
                        fact_operation_groups)
                except Exception as e:  # noqa: BLE001
                    reason = f"commit failed: {e}"
                    extract_logger.error(
                        "memory commit failed for session %s: %s",
                        session_id, e)
                    _record_deadletter(
                        db, "extract", session_id, "", reason, 1,
                        batch_ids[0], batch_max_id)
                    await _record_extraction_event(
                        observer, session_id=session_id, user_id=user_id,
                        cursor=batch_max_id, message_count=len(batch),
                        facts_applied=0, chunks_inserted=0,
                        latency_ms=(time.monotonic() - batch_started) * 1000,
                        error=reason)
                    break
                applied = 0
                chunks_inserted = len(chunks)
                if isinstance(commit_res, dict):
                    applied = int(commit_res.get("applied", 0))
                    chunks_inserted = int(
                        commit_res.get("chunks_inserted", chunks_inserted))
                await _record_extraction_event(
                    observer, session_id=session_id, user_id=user_id,
                    cursor=batch_max_id, message_count=len(batch),
                    facts_applied=applied, chunks_inserted=chunks_inserted,
                    latency_ms=(time.monotonic() - batch_started) * 1000)
                total += applied + summary_count
        except Exception as e:  # noqa: BLE001
            extract_logger.warning(
                "memory extract failed for session %s: %s", session_id, e)
            await _record_extraction_event(
                observer, session_id=session_id, user_id="owner",
                cursor=entry.get("max_id"), message_count=0,
                facts_applied=0, chunks_inserted=0,
                latency_ms=0, error=str(e))
            continue
    return total


def _fact_signature(scope, content) -> tuple[str, str]:
    return (str(scope or USER_MEMORY_ID), str(content or ""))


def _chunk_signature(chunk: dict) -> tuple:
    return (
        int(chunk.get("session_id") or 0),
        str(chunk.get("agent_id") or USER_MEMORY_ID),
        str(chunk.get("content") or ""),
        int(chunk.get("offset_start") or 0),
        int(chunk.get("offset_end") or 0),
    )


async def _existing_fact_signatures(db, user_id: str, scopes: list[str]) -> set:
    fn = getattr(db, "list_fact_signatures", None)
    if fn is not None:
        rows = await asyncio.to_thread(fn, user_id)
        return {_fact_signature(r.get("scope"), r.get("content"))
                for r in (rows or []) if isinstance(r, dict)}
    fn = getattr(db, "list_active_facts", None)
    if fn is not None:
        rows = await asyncio.to_thread(fn, user_id, scopes)
        return {_fact_signature(r.get("scope"), r.get("content"))
                for r in (rows or []) if isinstance(r, dict)}
    return set()


async def _existing_legacy_chunk_signatures(db, user_id: str) -> set:
    fn = getattr(db, "list_chunk_signatures", None)
    if fn is None:
        return set()
    try:
        rows = await asyncio.to_thread(fn, user_id, "legacy_summary")
    except TypeError:
        rows = await asyncio.to_thread(fn, user_id)
    sigs = set()
    for r in rows or []:
        if isinstance(r, dict):
            sigs.add(_chunk_signature(r))
        elif isinstance(r, (list, tuple)) and len(r) >= 5:
            sigs.add((int(r[0]), str(r[1] or USER_MEMORY_ID), str(r[2]),
                      int(r[3] or 0), int(r[4] or 0)))
    return sigs


async def migrate_legacy_memories(db, fact_service, retrieval_service) -> dict:
    """One-time idempotent migration: agent_memories -> facts + chunks."""
    state_name = "p1_legacy_agent_memories"
    try:
        done = await asyncio.to_thread(db.get_migration_state, state_name)
    except Exception:
        done = False
    if done:
        return {"facts": 0, "summaries": 0}
    try:
        rows = await asyncio.to_thread(db.list_legacy_memories)
    except Exception as e:  # noqa: BLE001
        extract_logger.warning("legacy memory load failed: %s", e)
        return {"facts": 0, "summaries": 0}
    redactor = getattr(fact_service, "redactor", None) or Redactor()
    fact_scopes = sorted({
        str(r.get("memory_id") or USER_MEMORY_ID)
        for r in (rows or [])
        if isinstance(r, dict) and r.get("memory_type") == "fact"
    })
    existing_facts = await _existing_fact_signatures(
        db, "owner", fact_scopes or [USER_MEMORY_ID])
    fact_ops: list[dict] = []
    summary_rows: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        kind = row.get("memory_type")
        content = str(row.get("content") or "").strip()
        if not content:
            continue
        if kind == "fact":
            redacted, _ = redactor.redact(content)
            scope = str(row.get("memory_id") or USER_MEMORY_ID)
            sig = _fact_signature(scope, redacted or "")
            if sig in existing_facts:
                continue
            existing_facts.add(sig)
            fact_ops.append({
                "op": "legacy",
                "scope": scope,
                "content": redacted or "",
                "source_message_ids": [],
                "reason": "legacy migration",
            })
        elif kind == "summary":
            summary_rows.append(row)
    nfacts = 0
    if fact_ops:
        res = await asyncio.to_thread(
            db.apply_fact_operations, "owner", fact_ops)
        nfacts = int(res.get("applied", len(fact_ops)))
    existing_chunks = await _existing_legacy_chunk_signatures(db, "owner")
    prepared_chunks: list[dict] = []
    nsummaries = 0
    for row in summary_rows:
        try:
            sid = int(row.get("session_id"))
        except (TypeError, ValueError):
            extract_logger.info(
                "skipping legacy summary with non-numeric session %r",
                row.get("session_id"))
            continue
        agent_id = str(row.get("memory_id") or USER_MEMORY_ID)
        content = row.get("content") or ""
        prep = getattr(retrieval_service, "prepare_summary_chunks", None)
        if prep is not None:
            prepared = prep(
                "owner", sid, agent_id, content, None, None,
                source_kind="legacy_summary")
            if inspect.isawaitable(prepared):
                prepared = await prepared
            kept = []
            for chunk in prepared or []:
                sig = _chunk_signature(chunk)
                if sig in existing_chunks:
                    continue
                existing_chunks.add(sig)
                kept.append(chunk)
            if kept:
                prepared_chunks.extend(kept)
                nsummaries += 1
            continue
        legacy_idx = getattr(retrieval_service, "index_legacy_summary", None)
        if legacy_idx is not None:
            idx = legacy_idx("owner", sid, agent_id, content)
        else:
            idx = retrieval_service.index_summary(
                "owner", sid, agent_id, content, None, None)
        if inspect.isawaitable(idx):
            await idx
        nsummaries += 1
    if prepared_chunks:
        await asyncio.to_thread(db.insert_retrieval_chunks, prepared_chunks)
    await asyncio.to_thread(db.set_migration_state, state_name)
    return {"facts": nfacts, "summaries": nsummaries}


# drain 单次触发的 pass 上限：正常场景一两轮即空
_DRAIN_MAX_PASSES = 20


class MemoryExtractor:
    """会话生命周期/定时触发 → 提炼对话记录为 facts + 检索索引。

    游标设计下任何时刻触发都等价，时机只影响延迟。fire-and-forget：
    调用方只拿到 ``asyncio.Task``，绝不 await 提炼本身。
    """

    def __init__(self, db, models_config: dict, embedding=None, llm_chat=None,
                 *, fact_service: FactService | None = None,
                 retrieval_service: RetrievalService | None = None,
                 interval_minutes: int = 5, user_id: str = "owner",
                 observer=None):
        self._db = db
        self._models_config = models_config
        self._embedding = embedding
        self._llm_chat = llm_chat
        self._fact_service = fact_service
        self._retrieval_service = retrieval_service
        self._observer = observer
        self._user_id = user_id or "owner"
        self._interval_minutes = max(1, int(interval_minutes))
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._timer_task: asyncio.Task | None = None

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

    def start_timer(self, interval_minutes: int | None = None) -> None:
        if interval_minutes is not None:
            self._interval_minutes = max(1, int(interval_minutes))
        if self._timer_task is not None and not self._timer_task.done():
            return
        self._timer_task = asyncio.create_task(
            self._timer_loop(), name="memory-extract-timer")

    async def stop_timer(self) -> None:
        task, self._timer_task = self._timer_task, None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _timer_loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval_minutes * 60)
            try:
                await self.replay_deadletters()
            except Exception as e:  # noqa: BLE001
                extract_logger.warning("deadletter replay failed: %s", e)
            await self.poke("timer", None)

    async def replay_deadletters(self) -> int:
        """Best-effort replay: consolidate retries + extract cursor rewind."""
        fn = getattr(self._db, "list_deadletters", None)
        if fn is None:
            return 0
        rows = await asyncio.to_thread(fn, 100, True)
        replayed = 0
        for row in rows or []:
            kind = row.get("kind")
            try:
                if kind == "consolidate" and self._fact_service is not None:
                    res = await self._fact_service.consolidate(
                        "owner", row.get("scope") or USER_MEMORY_ID)
                    if not res.get("deadlettered"):
                        await asyncio.to_thread(
                            self._db.mark_deadletter_replayed, row["id"])
                        replayed += 1
                elif kind == "extract" and row.get("session_id"):
                    start = row.get("message_start_id")
                    reset = getattr(self._db, "reset_extraction_cursor", None)
                    if start is not None and reset is not None:
                        await asyncio.to_thread(
                            reset, row["session_id"], int(start))
                        await extract_new_memories(
                            self._db, self._models_config,
                            llm_chat=self._llm_chat, embedding=self._embedding,
                            fact_service=self._fact_service,
                            retrieval_service=self._retrieval_service,
                            observer=self._observer)
                        await asyncio.to_thread(
                            self._db.mark_deadletter_replayed, row["id"])
                        replayed += 1
            except Exception as e:  # noqa: BLE001
                extract_logger.warning(
                    "deadletter replay failed (id=%s): %s", row.get("id"), e)
        return replayed

    async def _consolidation_scopes(self) -> list[str]:
        scopes = [USER_MEMORY_ID]
        try:
            defs = await asyncio.to_thread(self._db.list_agent_definitions)
            scopes.extend(sorted({
                str(d.id) for d in (defs or [])
                if getattr(d, "id", None)
            } - {USER_MEMORY_ID}))
        except Exception as e:  # noqa: BLE001
            extract_logger.warning("load scopes for consolidation failed: %s", e)
        return scopes

    async def _maybe_consolidate(self) -> None:
        if self._fact_service is None:
            return
        for scope in await self._consolidation_scopes():
            try:
                needs = getattr(
                    self._fact_service, "needs_consolidation", None)
                if needs is not None and not await needs(
                        self._user_id, scope):
                    continue
                await self._fact_service.consolidate(self._user_id, scope)
            except Exception as e:  # noqa: BLE001
                extract_logger.warning(
                    "fact consolidation check failed for %s/%s: %s",
                    self._user_id, scope, e)

    async def _maybe_backfill_embeddings(self) -> dict | None:
        service = self._retrieval_service
        fn = getattr(service, "backfill_embeddings", None) if service else None
        if not callable(fn):
            return None
        try:
            return await fn()
        except Exception as e:  # noqa: BLE001 - non-fatal background backfill
            extract_logger.warning(
                "retrieval embedding backfill failed: %s", e)
            return None

    async def _run(self, reason, session_id, wait_for) -> None:
        if wait_for is not None:
            try:
                await asyncio.shield(wait_for)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            except Exception:
                pass
        try:
            async with self._lock:
                for _ in range(_DRAIN_MAX_PASSES):
                    pending = await asyncio.to_thread(
                        self._db.get_sessions_with_pending_dialog_messages)
                    if not pending:
                        break
                    before = {
                        (p.get("session_id"), p.get("max_id"),
                         p.get("last_message_id"))
                        for p in pending
                    }
                    extract_logger.info(
                        "memory extract trigger fired (%s, session=%s): "
                        "%d session(s) pending",
                        reason, session_id, len(pending))
                    await extract_new_memories(
                        self._db, self._models_config,
                        llm_chat=self._llm_chat, embedding=self._embedding,
                        fact_service=self._fact_service,
                        retrieval_service=self._retrieval_service,
                        observer=self._observer)
                    after_pending = await asyncio.to_thread(
                        self._db.get_sessions_with_pending_dialog_messages)
                    after = {
                        (p.get("session_id"), p.get("max_id"),
                         p.get("last_message_id"))
                        for p in after_pending
                    }
                    if after and after == before:
                        extract_logger.warning(
                            "memory extract made no progress; stopping drain "
                            "(session=%s)", session_id)
                        break
                else:
                    remaining = await asyncio.to_thread(
                        self._db.get_sessions_with_pending_dialog_messages)
                    if remaining:
                        extract_logger.warning(
                            "memory extract drain hit %d passes, %d session(s) "
                            "still pending (session=%s)",
                            _DRAIN_MAX_PASSES, len(remaining), session_id)
                await self._maybe_consolidate()
                await self._maybe_backfill_embeddings()
        except Exception:
            extract_logger.exception(
                "memory extract trigger %s (session=%s) failed",
                reason, session_id)
