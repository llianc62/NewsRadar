"""Canonical facts: injection, validated operations and consolidation."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from .data import Context, MemoryBlock
from .observability import estimate_tokens
from .redaction import Redactor

logger = logging.getLogger("agent.facts")

USER_SCOPE = "__user__"

_CONSOLIDATE_PROMPT = """你是长期事实整理助手。阅读当前 active facts，合并重复/冲突条目，输出严格 JSON：
{"operations": [{"op": "consolidate|supersede", "fact_ids": ["旧 id"], "fact_id": "旧 id",
  "scope": "条目 scope", "content": "合并后的完整事实", "source_message_ids": [..], "reason": "..."}]}
规则：不新增无关事实；每个操作必须给出原 fact id；不能凭空编造；无操作时输出 {"operations": []}。"""


def _parse_json(text: str):
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"(\{.*\}|\[.*\])", raw, re.S)
        if not m:
            return None
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            return None


class FactService:
    """Owns fact validation, versioned writes, injection and consolidation."""

    def __init__(self, db, max_tokens: int = 3000, conflict_threshold: int = 3,
                 interval_hours: int = 24, llm_chat=None, redactor=None,
                 observer=None):
        self._db = db
        self._max_tokens = max(1, int(max_tokens))
        self._conflict_threshold = max(1, int(conflict_threshold))
        self._interval_hours = max(1, int(interval_hours))
        self._llm_chat = llm_chat
        self.redactor = redactor or Redactor()
        self._observer = observer

    @staticmethod
    def _scopes(agent_id: str) -> list[str]:
        scopes = [USER_SCOPE]
        if agent_id and agent_id != USER_SCOPE:
            scopes.append(agent_id)
        return scopes

    def _ordered(self, rows: list[dict], agent_id: str) -> list[dict]:
        global_rows = [f for f in rows if f.get("scope") == USER_SCOPE]
        role_rows = [f for f in rows if f.get("scope") == agent_id
                     and f.get("scope") != USER_SCOPE]
        other = [f for f in rows if f.get("scope") not in (USER_SCOPE, agent_id)]
        return global_rows + role_rows + other

    async def active_facts(self, user_id: str, agent_id: str) -> list[dict]:
        rows = await asyncio.to_thread(
            self._db.list_active_facts, user_id, self._scopes(agent_id))
        return self._ordered(list(rows or []), agent_id)

    async def inject_blocks(self, ctx: Context) -> None:
        user_id = str(getattr(ctx, "user_id", "") or "owner")
        agent_id = str(getattr(ctx, "agent_id", "") or "0")
        facts = await self.active_facts(user_id, agent_id)
        ctx.memories = [b for b in ctx.memories if b.source != "facts"]
        if not facts:
            return
        lines = [f"- [{f.get('scope', USER_SCOPE)}] {f.get('content', '')}"
                 for f in facts if str(f.get("content") or "").strip()]
        if not lines:
            return
        kept: list[str] = []
        total = 0
        dropped = 0
        for line in lines:
            cost = estimate_tokens(line) + (1 if kept else 0)
            if total + cost <= self._max_tokens:
                kept.append(line)
                total += cost
            else:
                dropped += 1
        truncated = False
        if not kept:
            # Keep a budget-respecting prefix of the top-priority line rather
            # than silently dropping every fact; warn either way.
            prefix = lines[0][:max(1, self._max_tokens)]
            while prefix and estimate_tokens(prefix) > self._max_tokens:
                prefix = prefix[:-1]
            if prefix:
                kept = [prefix]
            dropped = len(lines) - len(kept)
            truncated = True
        elif dropped:
            truncated = True
        content = "\n".join(kept)
        if truncated:
            logger.warning(
                "facts.truncated kept=%d dropped=%d max_tokens=%d",
                len(kept), dropped, self._max_tokens)
            observer = getattr(ctx, "observer", None)
            if observer is not None:
                try:
                    await observer.record_event(
                        ctx, "fact_inject_truncated",
                        detail={"kept": len(kept), "dropped": dropped})
                except Exception as e:  # noqa: BLE001
                    logger.warning("agent observation failed: %s", e)
        ctx.memories.append(MemoryBlock(
            title="长期事实", content=content, source="facts", order=5))

    def _redact(self, text: str) -> str:
        out, _ = self.redactor.redact(text)
        return out or ""

    async def prepare_operations(self, user_id: str, agent_id: str,
                                 raw_ops: list[dict],
                                 batch_message_ids: list[int]) -> dict:
        """Validate/redact fact operations without writing them."""
        allowed_scopes = set(self._scopes(agent_id))
        batch = {int(x) for x in (batch_message_ids or [])}
        rows = await self.active_facts(user_id, agent_id)
        by_id = {str(f["fact_id"]): f for f in rows}
        valid: list[dict] = []
        rejected = 0
        for raw in raw_ops or []:
            if not isinstance(raw, dict):
                rejected += 1
                continue
            op = raw.get("op")
            scope = str(raw.get("scope") or "").strip()
            content = str(raw.get("content") or "").strip()
            if op not in ("add", "update", "supersede"):
                logger.info("facts.rejected op=%r reason=invalid_op", op)
                rejected += 1
                continue
            if scope not in allowed_scopes:
                logger.info("facts.rejected op=%r reason=invalid_scope", op)
                rejected += 1
                continue
            if not content:
                rejected += 1
                continue
            source_ids = raw.get("source_message_ids")
            if source_ids is None:
                source_ids = []
            if not isinstance(source_ids, list):
                rejected += 1
                continue
            try:
                source_ids = [int(x) for x in source_ids]
            except (TypeError, ValueError):
                rejected += 1
                continue
            if any(x not in batch for x in source_ids):
                logger.info("facts.rejected op=%r reason=source_outside_batch", op)
                rejected += 1
                continue
            op_dict = {
                "op": op, "scope": scope, "content": self._redact(content),
                "source_message_ids": source_ids,
                "reason": str(raw.get("reason") or ""),
                "conflict_flag": bool(raw.get("conflict_flag", False)),
            }
            fact_id = str(raw.get("fact_id") or "").strip()
            if op in ("update", "supersede"):
                target = by_id.get(fact_id)
                if not fact_id or target is None or target.get("scope") != scope:
                    logger.info("facts.rejected op=%r reason=fact_scope_mismatch", op)
                    rejected += 1
                    continue
                op_dict["fact_id"] = fact_id
            valid.append(op_dict)
        return {"operations": valid, "rejected": rejected}

    async def apply_operations(self, user_id: str, agent_id: str,
                               raw_ops: list[dict],
                               batch_message_ids: list[int]) -> dict:
        prepared = await self.prepare_operations(
            user_id, agent_id, raw_ops, batch_message_ids)
        valid = prepared["operations"]
        rejected = prepared["rejected"]
        if not valid:
            return {"applied": 0, "conflicts": 0, "fact_ids": [],
                    "rejected": rejected}
        res = await asyncio.to_thread(
            self._db.apply_fact_operations, user_id, valid)
        return {
            "applied": int(res.get("applied", 0)),
            "conflicts": int(res.get("conflicts", 0)),
            "fact_ids": list(res.get("fact_ids") or []),
            "rejected": rejected,
        }

    def _record_deadletter(self, scope: str, reason: str, attempts: int) -> None:
        try:
            self._db.record_deadletter(
                "consolidate", None, scope, reason[:500], attempts)
        except Exception as e:  # noqa: BLE001
            logger.warning("fact consolidation deadletter failed: %s", e)

    async def _record_event(self, user_id: str, scope: str, detail: dict,
                            *, tokens: int = 0, latency_ms: int = 0) -> None:
        payload = {"scope": scope, **detail}
        if self._observer is not None:
            try:
                ctx = Context(session_id="", user_id=user_id or "owner",
                              agent_id=str(scope or "0"), persist=True,
                              observer=self._observer)
                await self._observer.record_event(
                    ctx, "fact_consolidate", tokens=tokens,
                    latency_ms=latency_ms, detail=payload)
            except Exception as e:  # noqa: BLE001
                logger.warning("fact consolidate event failed: %s", e)
            return
        try:
            self._db.record_agent_context_event(
                "", "fact_consolidate", tokens=tokens,
                latency_ms=latency_ms, detail=payload,
                user_id=user_id, agent_id=str(scope or "0"))
        except Exception as e:  # noqa: BLE001
            logger.warning("fact consolidate event failed: %s", e)

    async def _record_usage(self, user_id: str, reply, started: float) -> None:
        if self._observer is None:
            return
        usage = getattr(reply, "usage", None)
        if not usage:
            return
        try:
            ctx = Context(session_id="", user_id=user_id or "owner",
                          persist=True, observer=self._observer)
            await self._observer.record_usage(
                ctx, purpose="consolidate",
                model=str(getattr(reply, "model", "") or "default"),
                usage=usage,
                latency_ms=int((time.monotonic() - started) * 1000))
        except Exception as e:  # noqa: BLE001
            logger.warning("fact consolidate usage failed: %s", e)

    async def consolidate(self, user_id: str, scope: str) -> dict:
        started = time.monotonic()
        facts = await asyncio.to_thread(
            self._db.list_active_facts, user_id, [scope])
        active = [f for f in (facts or []) if f.get("status") == "active"]
        if not active:
            return {"applied": 0, "conflicts": 0, "fact_ids": [],
                    "deadlettered": False}
        if self._llm_chat is None:
            self._record_deadletter(scope, "no llm_chat configured", 1)
            await self._record_event(
                user_id, scope, {"applied": 0, "deadlettered": True},
                latency_ms=int((time.monotonic() - started) * 1000))
            return {"applied": 0, "conflicts": 0, "fact_ids": [],
                    "deadlettered": True}
        payload = [
            {"fact_id": f["fact_id"], "scope": f["scope"],
             "content": f["content"], "conflict_flag": f.get("conflict_flag", False)}
            for f in active
        ]
        messages = [
            {"role": "system", "content": _CONSOLIDATE_PROMPT},
            {"role": "user", "content": json.dumps(
                {"facts": payload}, ensure_ascii=False)},
        ]
        data = None
        attempts = 0
        reason = ""
        prompt_tokens = estimate_tokens(json.dumps(messages, ensure_ascii=False))
        output_tokens = 0
        for attempt in range(2):
            attempts = attempt + 1
            call_started = time.monotonic()
            try:
                out = await self._llm_chat(messages)
            except Exception as e:  # noqa: BLE001
                reason = f"llm error: {e}"
                continue
            await self._record_usage(user_id, out, call_started)
            output_tokens += estimate_tokens(str(out))
            data = _parse_json(out)
            if data is not None:
                break
            reason = "invalid json"
        if data is None:
            self._record_deadletter(scope, reason or "invalid json", attempts)
            await self._record_event(
                user_id, scope, {"applied": 0, "deadlettered": True},
                tokens=prompt_tokens + output_tokens,
                latency_ms=int((time.monotonic() - started) * 1000))
            return {"applied": 0, "conflicts": 0, "fact_ids": [],
                    "deadlettered": True}
        ops_raw = data
        if isinstance(data, dict):
            ops_raw = data.get("operations", data.get("memories", []))
        if not isinstance(ops_raw, list):
            self._record_deadletter(scope, "invalid schema: operations", attempts)
            await self._record_event(
                user_id, scope, {"applied": 0, "deadlettered": True},
                tokens=prompt_tokens + output_tokens,
                latency_ms=int((time.monotonic() - started) * 1000))
            return {"applied": 0, "conflicts": 0, "fact_ids": [],
                    "deadlettered": True}
        by_id = {str(f["fact_id"]): f for f in active}
        valid: list[dict] = []
        for raw in ops_raw:
            if not isinstance(raw, dict):
                continue
            op = raw.get("op")
            op_scope = str(raw.get("scope") or scope).strip()
            if op_scope != scope:
                continue
            content = str(raw.get("content") or "").strip()
            if not content:
                continue
            source_ids = [int(x) for x in (raw.get("source_message_ids") or [])
                          if isinstance(x, (int, str)) and str(x).isdigit()]
            base = {
                "scope": scope, "content": self._redact(content),
                "source_message_ids": source_ids,
                "reason": str(raw.get("reason") or ""),
            }
            if op in ("consolidate", "merge"):
                ids = [str(x) for x in (raw.get("fact_ids") or [])]
                if not ids or any(i not in by_id for i in ids):
                    continue
                valid.append({"op": "consolidate", "fact_ids": ids, **base})
            elif op == "supersede":
                fid = str(raw.get("fact_id") or raw.get("fact_ids", [""])[0] or "")
                if not fid or fid not in by_id:
                    continue
                valid.append({"op": "supersede", "fact_id": fid, **base})
        if not valid:
            await self._record_event(
                user_id, scope, {"applied": 0, "deadlettered": False},
                tokens=prompt_tokens + output_tokens,
                latency_ms=int((time.monotonic() - started) * 1000))
            return {"applied": 0, "conflicts": 0, "fact_ids": [],
                    "deadlettered": False}
        try:
            res = await asyncio.to_thread(
                self._db.apply_fact_operations, user_id, valid)
        except Exception as e:  # noqa: BLE001
            self._record_deadletter(scope, f"apply failed: {e}", attempts)
            await self._record_event(
                user_id, scope, {"applied": 0, "deadlettered": True},
                tokens=prompt_tokens + output_tokens,
                latency_ms=int((time.monotonic() - started) * 1000))
            return {"applied": 0, "conflicts": 0, "fact_ids": [],
                    "deadlettered": True}
        applied = int(res.get("applied", len(valid)))
        await self._record_event(
            user_id, scope, {"applied": applied, "deadlettered": False},
            tokens=prompt_tokens + output_tokens,
            latency_ms=int((time.monotonic() - started) * 1000))
        return {"applied": applied,
                "conflicts": int(res.get("conflicts", 0)),
                "fact_ids": list(res.get("fact_ids") or []),
                "deadlettered": False}

    async def needs_consolidation(self, user_id: str, scope: str) -> bool:
        facts = await asyncio.to_thread(
            self._db.list_active_facts, user_id, [scope])
        active = [f for f in (facts or []) if f.get("status") == "active"]
        if not active:
            return False
        text = "\n".join(
            f"- [{f.get('scope', scope)}] {f.get('content', '')}"
            for f in active)
        if estimate_tokens(text) > self._max_tokens:
            return True
        conflicts = sum(1 for f in active if f.get("conflict_flag"))
        if conflicts >= self._conflict_threshold:
            return True
        getter = getattr(self._db, "get_last_fact_consolidation", None)
        if getter is None:
            return True
        last = await asyncio.to_thread(getter, user_id, scope)
        if not last or not last.get("created_at"):
            return True
        created = last["created_at"]
        try:
            stamp = (created if isinstance(created, datetime)
                     else datetime.fromisoformat(str(created)))
        except ValueError:
            return True
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - stamp > timedelta(
            hours=self._interval_hours)
