"""Agent observability helpers — token estimation and usage/event recording.

Write failures never affect the conversation path: only ``logger.warning``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any

from .data import Context, _render_turn, split_turns, turn_text

logger = logging.getLogger(__name__)


class LLMReply(str):
    """String reply carrying provider usage/model when the client exposes it."""

    def __new__(cls, text: str, *, usage: dict | None = None,
                model: str = ""):
        obj = super().__new__(cls, text or "")
        obj.usage = dict(usage or {})
        obj.model = str(model or "")
        return obj


def estimate_tokens(text: str | None) -> int:
    """Deterministic estimate: CJK chars = 1 token, other chars = ceil(len/4)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + math.ceil(other / 4)


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def extract_usage(ai: Any) -> dict:
    """Read provider usage_metadata, falling back for cached tokens."""
    if ai is None:
        return {
            "prompt_tokens": 0, "completion_tokens": 0,
            "cached_tokens": 0, "total_tokens": 0,
        }
    meta = getattr(ai, "usage_metadata", None) or {}
    prompt = _as_int(meta.get("input_tokens"))
    completion = _as_int(meta.get("output_tokens"))
    total = _as_int(meta.get("total_tokens")) or (prompt + completion)
    details = meta.get("input_token_details") or {}
    cached = _as_int(details.get("cache_read"))
    if not cached:
        resp_meta = getattr(ai, "response_metadata", None) or {}
        token_usage = resp_meta.get("token_usage") or {}
        cached = _as_int(token_usage.get("prompt_cache_hit_tokens"))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
        "total_tokens": total,
    }


def _message_tokens(msg) -> int:
    total = estimate_tokens(msg.content)
    total += estimate_tokens(msg.reasoning_content)
    if msg.tool_calls:
        total += estimate_tokens(json.dumps(msg.tool_calls, ensure_ascii=False))
    return total


def context_breakdown(ctx: Context, tool_schemas: list[dict] | None = None) -> dict[str, int]:
    """Estimate token split mirroring ``_build_llm_messages``; never mutates ctx."""
    active = getattr(ctx, "active_context", None)
    if active is not None:
        fn = getattr(active, "breakdown_sync", None)
        if fn is not None:
            b = fn(ctx, tool_schemas)
            if b is not None:
                return b
    system = estimate_tokens(ctx.system_prompt)
    tools = (
        estimate_tokens(json.dumps(tool_schemas, ensure_ascii=False))
        if tool_schemas else 0
    )
    facts = sum(
        estimate_tokens(f"## {mb.title}\n{mb.content}")
        for mb in ctx.memories
    )
    turns = split_turns(ctx.messages)
    kept = turns[-ctx.raw_turns:] if ctx.raw_turns > 0 else []
    top_n_raw = sum(
        estimate_tokens(_render_turn(*turn_text(turn)))
        for turn in kept[:-1]
    )
    current = sum(_message_tokens(m) for m in kept[-1]) if kept else 0
    blocks = 0
    retrieval = 0
    total = (
        system + tools + facts + blocks + top_n_raw + retrieval + current
    )
    return {
        "system": system,
        "tools": tools,
        "facts": facts,
        "blocks": blocks,
        "top_n_raw": top_n_raw,
        "retrieval": retrieval,
        "current": current,
        "total": total,
    }


class UsageObserver:
    """Persists usage/event rows via asyncio.to_thread; never raises."""

    def __init__(self, db: Any | None):
        self._db = db

    async def record_usage(
        self, ctx: Context, *, purpose: str, model: str, usage: dict,
        latency_ms: int, context_breakdown: dict | None = None,
    ) -> None:
        if self._db is None:
            return
        try:
            ephemeral = not getattr(ctx, "persist", True)
            await asyncio.to_thread(
                self._db.record_agent_usage,
                ctx.session_id,
                model or "",
                purpose,
                _as_int(usage.get("prompt_tokens")),
                _as_int(usage.get("completion_tokens")),
                _as_int(usage.get("cached_tokens")),
                int(latency_ms),
                context_breakdown or {},
                ephemeral,
                turn_id=getattr(ctx, "turn_id", None),
                agent_id=str(getattr(ctx, "agent_id", "0") or "0"),
                user_id=str(getattr(ctx, "user_id", "owner") or "owner"),
            )
        except Exception as e:
            logger.warning("agent observation failed: %s", e)

    async def record_event(
        self, ctx: Context, event: str, *, tokens: int = 0,
        latency_ms: int = 0, detail: dict | None = None,
    ) -> None:
        if not getattr(ctx, "persist", True):
            return
        if self._db is None:
            return
        try:
            await asyncio.to_thread(
                self._db.record_agent_context_event,
                ctx.session_id,
                event,
                int(tokens),
                int(latency_ms),
                detail or {},
                turn_id=getattr(ctx, "turn_id", None),
                agent_id=str(getattr(ctx, "agent_id", "0") or "0"),
                user_id=str(getattr(ctx, "user_id", "owner") or "owner"),
            )
        except Exception as e:
            logger.warning("agent observation failed: %s", e)
