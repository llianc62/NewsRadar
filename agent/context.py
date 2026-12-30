"""P2 layered context: budget derivation, token counter, ActiveContext, Compactor."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any

from .data import Context, _render_turn, current_ctx
from .observability import estimate_tokens

logger = logging.getLogger("agent.context")

_PRESETS: dict[str, int] = {
    "96k": 96_000,
    "128k": 128_000,
    "192k": 192_000,
    "256k": 256_000,
    "384k": 384_000,
}


def _ceil_to_16k(value: float) -> int:
    return int(math.ceil(value / 16_000.0) * 16_000)


def _floor_to_1k(value: float) -> int:
    return int(math.floor(value / 1000.0) * 1000)


def _int_value(mapping: dict, key: str, default: int, *,
               allow_none: bool = False) -> int:
    raw = mapping.get(key)
    if raw is None:
        if allow_none:
            return default
        return default
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {key}: {raw!r}") from exc


@dataclass(frozen=True)
class BudgetConfig:
    """Derived working-context budget (single main input is working budget W)."""

    working_budget_tokens: int
    trigger_tokens: int
    target_tokens: int
    top_n_turns: int
    top_n_max_tokens: int
    block_target_tokens: int
    block_min_tokens: int
    summary_max_tokens: int
    summary_merge_min_blocks: int
    summary_merge_max_depth: int
    max_blocks_per_compaction: int
    read_max_tokens: int
    fixed_overhead_tokens: int
    model_window_tokens: int
    reserve_output_tokens: int
    reserve_safety_tokens: int
    working_budget_preset: str

    @classmethod
    def from_config(cls, config: dict, model_alias: str = "default",
                    measured_fixed_overhead: int | None = None) -> "BudgetConfig":
        config = config or {}
        context = dict(config.get("context") or {})
        agent = config.get("agent") or {}
        models = agent.get("models") or {}
        model_cfg = models.get(model_alias)
        if not isinstance(model_cfg, dict):
            model_cfg = models.get("default") if isinstance(
                models.get("default"), dict) else {}
        budget_overrides = model_cfg.get("budget") or {}
        if not isinstance(budget_overrides, dict):
            raise ValueError("agent.models.<alias>.budget must be a mapping")
        merged = {**context, **budget_overrides}

        preset_raw = merged.get("working_budget_preset", "128k")
        preset = str(preset_raw or "").strip().lower()
        if preset not in _PRESETS:
            raise ValueError(
                f"invalid working_budget_preset: {preset_raw!r} "
                f"(expected one of {', '.join(_PRESETS)})")

        custom_w = merged.get("working_budget_tokens")
        if custom_w is not None:
            try:
                working = int(custom_w)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid working_budget_tokens: {custom_w!r}") from exc
        else:
            working = _PRESETS[preset]
        if working <= 0:
            raise ValueError("working_budget_tokens must be positive")

        if measured_fixed_overhead is not None:
            fixed = int(measured_fixed_overhead)
        else:
            fixed = _int_value(merged, "fixed_overhead_tokens", 8000)
        if fixed < 0:
            raise ValueError("fixed_overhead_tokens must be >= 0")

        try:
            trigger_ratio = float(merged.get("trigger_ratio", 0.5))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid trigger_ratio") from exc
        if not (0 < trigger_ratio <= 1):
            raise ValueError("trigger_ratio must be in (0, 1]")

        def model_int(key: str, default: int) -> int:
            raw = model_cfg.get(key, default)
            try:
                val = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid model {key}: {raw!r}") from exc
            if val < 0:
                raise ValueError(f"model {key} must be >= 0")
            return val

        model_window = model_int("context_window_tokens", 1_000_000)
        r_out = model_int("max_output_tokens", 8000)
        r_safe = model_int("safety_tokens", 8000)

        w_min_formula = _ceil_to_16k((16_000 + fixed) / 0.3125)
        w_min = max(96_000, w_min_formula)
        if working < w_min:
            raise ValueError(
                f"working_budget_tokens {working} < W_min {w_min} "
                "(96k floor / block space insufficient)")
        if working + r_out + r_safe > model_window:
            raise ValueError(
                f"working_budget_tokens {working} + reserves "
                f"{r_out + r_safe} exceed model window {model_window}")

        trigger = int(math.floor(trigger_ratio * working))
        c_top_calc = int(math.floor(0.375 * trigger))
        h_calc = trigger - fixed - c_top_calc
        b_calc = _floor_to_1k(h_calc / 4)
        b_min_calc = max(4000, int(b_calc / 2))
        l_calc = trigger - 3 * b_calc
        s_calc = max(1, int(b_calc / 4))

        top_n_turns = _int_value(merged, "top_n_turns", 2)
        if top_n_turns not in (1, 2, 3):
            raise ValueError("top_n_turns must be 1, 2 or 3")
        top_n_max = _int_value(merged, "top_n_max_tokens", c_top_calc)
        block_target = _int_value(merged, "block_target_tokens", b_calc)
        block_min = _int_value(merged, "block_min_tokens", b_min_calc)
        summary_max = _int_value(merged, "summary_max_tokens", s_calc)
        target = _int_value(merged, "target_tokens", l_calc)
        read_max = _int_value(merged, "read_max_tokens", max(1, b_calc))
        merge_min = _int_value(merged, "summary_merge_min_blocks", 2)
        merge_depth = _int_value(merged, "summary_merge_max_depth", 2)
        max_blocks = _int_value(merged, "max_blocks_per_compaction", 2)

        if top_n_max <= 0 or target <= 0 or summary_max <= 0 or read_max <= 0:
            raise ValueError("derived budget values must be positive")
        if block_target < 4000:
            raise ValueError("block_target_tokens must be >= 4000")
        if block_min < 1 or block_min > block_target:
            raise ValueError("block_min_tokens must be within (0, block_target_tokens]")
        if h_calc < 4 * block_min:
            raise ValueError(
                f"H {h_calc} < 4 * block_min_tokens {block_min}; increase W (W_min {w_min})")
        if merge_min < 2:
            raise ValueError("summary_merge_min_blocks must be >= 2")
        if merge_depth < 1:
            raise ValueError("summary_merge_max_depth must be >= 1")
        if max_blocks < 1:
            raise ValueError("max_blocks_per_compaction must be >= 1")

        return cls(
            working_budget_tokens=working,
            trigger_tokens=trigger,
            target_tokens=target,
            top_n_turns=top_n_turns,
            top_n_max_tokens=top_n_max,
            block_target_tokens=block_target,
            block_min_tokens=block_min,
            summary_max_tokens=summary_max,
            summary_merge_min_blocks=merge_min,
            summary_merge_max_depth=merge_depth,
            max_blocks_per_compaction=max_blocks,
            read_max_tokens=read_max,
            fixed_overhead_tokens=fixed,
            model_window_tokens=model_window,
            reserve_output_tokens=r_out,
            reserve_safety_tokens=r_safe,
            working_budget_preset=preset,
        )


class TokenCounter:
    """Deterministic pre-call estimator delegating to the shared char estimator."""

    estimator_version = "cjk1-ascii4-v1"

    def estimate_text(self, text: str | None) -> int:
        return estimate_tokens(text or "")

    def estimate_messages(self, messages: list[Any]) -> int:
        total = 0
        for msg in messages or []:
            if isinstance(msg, dict):
                total += self.estimate_text(msg.get("content") or "")
                total += self.estimate_text(msg.get("reasoning_content") or "")
                tool_calls = msg.get("tool_calls")
            else:
                total += self.estimate_text(getattr(msg, "content", "") or "")
                total += self.estimate_text(
                    getattr(msg, "reasoning_content", "") or "")
                tool_calls = getattr(msg, "tool_calls", None)
            if tool_calls:
                try:
                    total += self.estimate_text(
                        json.dumps(tool_calls, ensure_ascii=False))
                except (TypeError, ValueError):
                    total += self.estimate_text(str(tool_calls))
        return total

    def estimate_blocks(self, blocks: list[dict]) -> int:
        total = 0
        for block in blocks or []:
            if not isinstance(block, dict):
                continue
            text = block.get("summary")
            if text is None:
                text = block.get("content") or ""
            total += self.estimate_text(text)
        return total


# ═════════════════════════════════════════════════════════════════
# ActiveContext — Top N boundary + layered view assembly
# ═════════════════════════════════════════════════════════════════

_RETRIEVAL_TOOLS = ("search_history", "read_history")


def _parse_session_id(session_id: Any) -> int | None:
    try:
        sid = int(session_id)
    except (TypeError, ValueError):
        return None
    return sid if sid >= 1 else None


def _as_rows(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return []


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _tool_calls_to_api(tool_calls: Any) -> list[dict] | None:
    if not tool_calls:
        return None
    if isinstance(tool_calls, str):
        try:
            tool_calls = json.loads(tool_calls)
        except (json.JSONDecodeError, ValueError):
            return None
    if not isinstance(tool_calls, list):
        return None
    out: list[dict] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        if isinstance(fn, dict):
            args = fn.get("arguments", "{}")
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            out.append({
                "id": str(tc.get("id", "")),
                "type": "function",
                "function": {"name": str(fn.get("name", "") or ""),
                             "arguments": args},
            })
            continue
        args = tc.get("args", {})
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        out.append({
            "id": str(tc.get("id", "")),
            "type": "function",
            "function": {"name": str(tc.get("name", "") or ""),
                         "arguments": args},
        })
    return out or None


def _message_to_dict(m: Any, *, include_reasoning: bool) -> dict:
    role = getattr(m, "role", None) or ""
    content = getattr(m, "content", None) or ""
    if role == "assistant":
        tool_calls = _tool_calls_to_api(getattr(m, "tool_calls", None))
        d: dict = {"role": "assistant",
                   "content": content if content else ("" if tool_calls else "")}
        if tool_calls:
            d["content"] = content or ""
            d["tool_calls"] = tool_calls
            reasoning = getattr(m, "reasoning_content", None)
            if include_reasoning and reasoning:
                d["reasoning_content"] = reasoning
        return d
    if role == "tool":
        return {"role": "tool",
                "tool_call_id": getattr(m, "tool_call_id", "") or "",
                "content": content}
    return {"role": role, "content": content}


def _row_to_dict(row: Any, *, include_reasoning: bool) -> dict:
    role = _row_get(row, "role", "") or ""
    content = _row_get(row, "content", "") or ""
    if role == "assistant":
        tool_calls = _tool_calls_to_api(_row_get(row, "tool_calls"))
        d: dict = {"role": "assistant", "content": content}
        if tool_calls:
            d["content"] = content or ""
            d["tool_calls"] = tool_calls
            reasoning = _row_get(row, "reasoning")
            if include_reasoning and reasoning:
                d["reasoning_content"] = reasoning
        return d
    if role == "tool":
        return {"role": "tool",
                "tool_call_id": _row_get(row, "tool_call_id", "") or "",
                "content": content}
    return {"role": role, "content": content}


def _sanitize_tool_pairing(msgs: list[dict]) -> list[dict]:
    """Drop orphan tool calls/results so the LLM view keeps valid pairing."""
    future_tool_ids = {
        m.get("tool_call_id") for m in msgs
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    declared: set[str] = set()
    answered: set[str] = set()
    out: list[dict] = []
    for m in msgs:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            kept = [tc for tc in m["tool_calls"]
                    if tc.get("id") in future_tool_ids]
            if kept:
                nm = dict(m)
                nm["tool_calls"] = kept
                for tc in kept:
                    declared.add(tc["id"])
                out.append(nm)
            elif m.get("content"):
                nm = dict(m)
                nm.pop("tool_calls", None)
                out.append(nm)
            continue
        if role == "tool":
            tid = m.get("tool_call_id")
            if tid and tid in declared and tid not in answered:
                answered.add(tid)
                out.append(m)
            continue
        out.append(m)
    return out


def _raw_turn_text(turn: list[dict]) -> str:
    u = next((str(r.get("content") or "") for r in turn
              if r.get("role") == "user"), "")
    a = ""
    for r in reversed(turn):
        if (r.get("role") == "assistant" and not r.get("tool_calls")
                and r.get("content")):
            a = str(r.get("content") or "")
            break
    return _render_turn(u, a)


def _turn_first_id(turn: list[dict]) -> int | None:
    ids = [i for i in (_int_or_none(r.get("id")) for r in turn)
           if i is not None]
    return min(ids) if ids else None


def _turn_last_id(turn: list[dict]) -> int | None:
    ids = [i for i in (_int_or_none(r.get("id")) for r in turn)
           if i is not None]
    return max(ids) if ids else None


class ActiveContext:
    """Assemble the layered LLM view: system/facts/blocks/Top N/current."""

    def __init__(self, db, budget: BudgetConfig,
                 token_counter: TokenCounter | None = None):
        self._db = db
        self.budget = budget
        self.token_counter = token_counter or TokenCounter()
        self._materialize_locks: dict[str, asyncio.Lock] = {}

    # ── DB read helpers ─────────────────────────────────────────

    @staticmethod
    def _valid(ctx: Any) -> int | None:
        if not getattr(ctx, "persist", True):
            return None
        return _parse_session_id(getattr(ctx, "session_id", ""))

    @staticmethod
    def _user_id(ctx: Any) -> str:
        return str(getattr(ctx, "user_id", "") or "owner")

    async def _load_completed(self, ctx: Any, sid: int,
                              exclude_turn_id: int | None) -> list[dict]:
        fn = getattr(self._db, "list_completed_turn_messages", None)
        if fn is None:
            return []
        try:
            if exclude_turn_id is not None:
                rows = await asyncio.to_thread(
                    fn, sid, exclude_turn_id=exclude_turn_id)
            else:
                rows = await asyncio.to_thread(fn, sid)
        except Exception as e:  # noqa: BLE001
            logger.warning("load completed turns failed: %s", e)
            return []
        return [r for r in _as_rows(rows) if isinstance(r, dict)]

    async def _load_blocks(self, ctx: Any, sid: int) -> list[dict]:
        fn = getattr(self._db, "list_context_blocks", None)
        if fn is None:
            return []
        try:
            rows = await asyncio.to_thread(
                fn, sid, self._user_id(ctx), active_only=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("load context blocks failed: %s", e)
            return []
        return [r for r in _as_rows(rows) if isinstance(r, dict)]

    async def _max_block_end(self, ctx: Any, sid: int) -> int | None:
        fn = getattr(self._db, "max_context_block_end", None)
        if fn is None:
            return None
        try:
            value = await asyncio.to_thread(
                fn, sid, self._user_id(ctx))
        except Exception as e:  # noqa: BLE001
            logger.warning("max context block end failed: %s", e)
            return None
        return _int_or_none(value)

    @staticmethod
    def _group_turns(rows: list[dict]) -> list[list[dict]]:
        ordered = sorted(
            (r for r in rows if isinstance(r, dict)),
            key=lambda r: (_int_or_none(r.get("id")) or 0))
        groups: list[list[dict]] = []
        index: dict[Any, list[dict]] = {}
        for row in ordered:
            tid = row.get("turn_id")
            key = tid if tid is not None else f"id:{row.get('id')}"
            if key not in index:
                index[key] = []
                groups.append(index[key])
            index[key].append(row)
        return groups

    def _split_top_n(self, turns: list[list[dict]]) -> tuple[
            list[list[dict]], list[list[dict]]]:
        """Return (overflow, retained) where retained is a suffix within caps."""
        retained: list[list[dict]] = []
        total = 0
        for turn in reversed(turns):
            if len(retained) >= self.budget.top_n_turns:
                break
            cost = self.token_counter.estimate_text(_raw_turn_text(turn))
            if total + cost > self.budget.top_n_max_tokens:
                break
            retained.append(turn)
            total += cost
        retained.reverse()
        keep = len(retained)
        if keep == 0:
            return list(turns), []
        return turns[:-keep], retained

    # ── Top N materialization ───────────────────────────────────

    async def ensure_top_n_blocks(self, ctx: Any) -> int:
        sid = self._valid(ctx)
        if sid is None or self._db is None:
            return 0
        lock = self._materialize_locks.setdefault(str(sid), asyncio.Lock())
        async with lock:
            return await self._ensure_top_n_blocks_locked(ctx, sid)

    async def _ensure_top_n_blocks_locked(self, ctx: Any, sid: int) -> int:
        rows = await self._load_completed(
            ctx, sid, getattr(ctx, "turn_id", None))
        turns = self._group_turns(rows)
        if not turns:
            return 0
        overflow, _retained = self._split_top_n(turns)
        if not overflow:
            return 0
        max_end = await self._max_block_end(ctx, sid)
        floor_id = max_end if max_end is not None else 0
        pending = [t for t in overflow
                   if (_turn_last_id(t) or 0) > floor_id]
        if not pending:
            return 0

        batches: list[list[tuple[list[dict], str, int]]] = []
        cur: list[tuple[list[dict], str, int]] = []
        cur_tokens = 0
        target = self.budget.block_target_tokens
        for turn in pending:
            text = _raw_turn_text(turn)
            tokens = self.token_counter.estimate_text(text)
            if cur and cur_tokens + tokens > target:
                batches.append(cur)
                cur, cur_tokens = [], 0
            cur.append((turn, text, tokens))
            cur_tokens += tokens
            if cur_tokens >= target:
                batches.append(cur)
                cur, cur_tokens = [], 0
        if cur:
            batches.append(cur)

        insert = getattr(self._db, "insert_raw_context_block", None)
        if insert is None:
            return 0
        created = 0
        for batch in batches:
            first_turn = batch[0][0]
            last_turn = batch[-1][0]
            raw_text = "\n\n".join(t for _, t, _ in batch).strip()
            token_count = sum(tok for *_, tok in batch)
            turn_start = _int_or_none(_row_get(first_turn[0], "turn_id"))
            turn_end = _int_or_none(_row_get(last_turn[-1], "turn_id"))
            try:
                inserted = await asyncio.to_thread(
                    insert, sid, self._user_id(ctx), -1,
                    _turn_first_id(first_turn), _turn_last_id(last_turn),
                    turn_start, turn_end, token_count, raw_text)
            except Exception as e:  # noqa: BLE001 - keep turns in Top N
                logger.warning("materialize raw context block failed: %s", e)
                break
            if inserted is not None:
                created += 1
        return created

    # ── View assembly ───────────────────────────────────────────

    def _system_messages(self, ctx: Any) -> list[dict]:
        msgs: list[dict] = []
        if getattr(ctx, "system_prompt", ""):
            msgs.append({"role": "system", "content": ctx.system_prompt})
        for mb in sorted(getattr(ctx, "memories", []) or [],
                         key=lambda m: getattr(m, "order", 0)):
            msgs.append({"role": "system",
                         "content": f"## {mb.title}\n{mb.content}"})
        return msgs

    def _current_slice(self, ctx: Any) -> list[Any]:
        messages = list(getattr(ctx, "messages", []) or [])
        start = getattr(ctx, "turn_start_index", 0) or 0
        if start < 0 or start > len(messages):
            start = 0
        return messages[start:]

    def _legacy_parts(self, ctx: Any) -> dict:
        system_msgs = self._system_messages(ctx)
        messages = list(getattr(ctx, "messages", []) or [])
        msg_dicts: list[dict] = []
        retrieval = 0
        current = 0
        for m in messages:
            d = _message_to_dict(m, include_reasoning=True)
            msg_dicts.append(d)
            toks = self.token_counter.estimate_messages([d])
            if (getattr(m, "role", "") == "tool"
                    and getattr(m, "name", "") in _RETRIEVAL_TOOLS):
                retrieval += toks
            else:
                current += toks
        facts = sum(
            self.token_counter.estimate_text(f"## {mb.title}\n{mb.content}")
            for mb in (getattr(ctx, "memories", []) or []))
        return {
            "messages": system_msgs + msg_dicts,
            "system": self.token_counter.estimate_text(
                getattr(ctx, "system_prompt", "") or ""),
            "facts": facts,
            "blocks": 0,
            "top_n_raw": 0,
            "retrieval": retrieval,
            "current": current,
        }

    def _assemble_parts(self, ctx: Any, blocks: list[dict],
                        turns: list[list[dict]],
                        max_end: int | None) -> dict:
        overflow, retained = self._split_top_n(turns)
        floor_id = max_end if max_end is not None else 0
        uncovered = [t for t in overflow
                     if (_turn_last_id(t) or 0) > floor_id]
        included = sorted(uncovered + retained,
                          key=lambda t: (_turn_first_id(t) or 0))

        msgs = self._system_messages(ctx)
        blocks_tokens = 0
        for block in sorted(blocks, key=lambda b: (
                _int_or_none(b.get("ordinal")) or 0,
                _int_or_none(b.get("block_id")) or 0)):
            text = str(block.get("summary") or "")
            content = f"## 历史阶段摘要\n{text}"
            msgs.append({"role": "system", "content": content})
            blocks_tokens += self.token_counter.estimate_text(content)

        top_msgs: list[dict] = []
        for turn in included:
            turn_msgs = [_row_to_dict(row, include_reasoning=False)
                         for row in turn]
            top_msgs.extend(_sanitize_tool_pairing(turn_msgs))
        msgs.extend(top_msgs)

        current_slice = self._current_slice(ctx)
        raw_current = [
            _message_to_dict(m, include_reasoning=True)
            for m in current_slice
        ]
        current_msgs = _sanitize_tool_pairing(raw_current)
        tool_src = {
            getattr(m, "tool_call_id", None): m
            for m in current_slice
            if getattr(m, "role", "") == "tool"
        }
        retrieval = 0
        current_tokens = 0
        for d in current_msgs:
            toks = self.token_counter.estimate_messages([d])
            if d.get("role") == "tool":
                src = tool_src.get(d.get("tool_call_id"))
                if (src is not None
                        and getattr(src, "name", "") in _RETRIEVAL_TOOLS):
                    retrieval += toks
                    continue
            current_tokens += toks
        msgs.extend(current_msgs)

        facts = sum(
            self.token_counter.estimate_text(f"## {mb.title}\n{mb.content}")
            for mb in (getattr(ctx, "memories", []) or []))
        return {
            "messages": msgs,
            "system": self.token_counter.estimate_text(
                getattr(ctx, "system_prompt", "") or ""),
            "facts": facts,
            "blocks": blocks_tokens,
            "top_n_raw": self.token_counter.estimate_messages(top_msgs),
            "retrieval": retrieval,
            "current": current_tokens,
            "top_msgs": top_msgs,
            "current_msgs": current_msgs,
        }

    async def _fresh_parts(self, ctx: Any) -> dict:
        sid = self._valid(ctx)
        if sid is None or self._db is None:
            return self._legacy_parts(ctx)
        blocks = await self._load_blocks(ctx, sid)
        rows = await self._load_completed(
            ctx, sid, getattr(ctx, "turn_id", None))
        turns = self._group_turns(rows)
        max_end = await self._max_block_end(ctx, sid)
        return self._assemble_parts(ctx, blocks, turns, max_end)

    def _record_sections(self, ctx: Any, parts: dict) -> None:
        try:
            ctx._context_sections = {
                key: int(parts.get(key) or 0)
                for key in ("system", "facts", "blocks", "top_n_raw",
                            "retrieval", "current")
            }
        except Exception:
            pass

    def _breakdown_from_sections(self, ctx: Any, sections: dict,
                                 tool_schemas: list[dict] | None) -> dict:
        system = int(sections.get("system") or 0)
        if tool_schemas is None:
            tools = max(0, self.budget.fixed_overhead_tokens - system)
        else:
            tools = (self.token_counter.estimate_text(
                json.dumps(tool_schemas, ensure_ascii=False))
                if tool_schemas else 0)
        facts = int(sections.get("facts") or 0)
        blocks = int(sections.get("blocks") or 0)
        top_n_raw = int(sections.get("top_n_raw") or 0)
        retrieval = int(sections.get("retrieval") or 0)
        current = int(sections.get("current") or 0)
        total = (system + tools + facts + blocks + top_n_raw
                 + retrieval + current)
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

    async def build_messages(self, ctx: Any) -> list[dict]:
        sid = self._valid(ctx)
        if sid is None or self._db is None:
            parts = self._legacy_parts(ctx)
            self._record_sections(ctx, parts)
            return parts["messages"]
        await self.ensure_top_n_blocks(ctx)
        parts = await self._fresh_parts(ctx)
        self._record_sections(ctx, parts)
        return parts["messages"]

    async def breakdown(self, ctx: Any,
                        tool_schemas: list[dict] | None = None) -> dict:
        parts = await self._fresh_parts(ctx)
        return self._breakdown_from_sections(ctx, parts, tool_schemas)

    async def estimate_input_tokens(
        self, ctx: Any, tool_schemas: list[dict] | None = None) -> int:
        return int((await self.breakdown(ctx, tool_schemas))["total"])

    def breakdown_sync(self, ctx: Any,
                       tool_schemas: list[dict] | None = None) -> dict | None:
        sections = getattr(ctx, "_context_sections", None)
        if not isinstance(sections, dict):
            return None
        return self._breakdown_from_sections(ctx, sections, tool_schemas)

    def estimate_input_tokens_sync(self, ctx: Any) -> int:
        cached = self.breakdown_sync(ctx)
        if cached is not None:
            return int(cached["total"])
        system = self.token_counter.estimate_text(
            getattr(ctx, "system_prompt", "") or "")
        facts = sum(
            self.token_counter.estimate_text(f"## {mb.title}\n{mb.content}")
            for mb in (getattr(ctx, "memories", []) or []))
        messages = self.token_counter.estimate_messages(
            list(getattr(ctx, "messages", []) or []))
        return max(self.budget.fixed_overhead_tokens, system) + facts + messages


# ═════════════════════════════════════════════════════════════════
# Compactor — raw -> compressed -> merged -> evicted state machine
# ═════════════════════════════════════════════════════════════════

_SUMMARIZER_VERSION = "p2-block-v1"

_BLOCK_PROMPT = """阶段内容:
{text}

请输出简洁的结构化中文摘要，覆盖：阶段目标、关键结论与决策、重要约束/状态、未决事项、对话记录索引（session_id 与 message_id 范围）。不要寒暄或冗余细节。"""

_BLOCK_PROMPT_SHORT = """阶段内容:
{text}

用更短的中文要点输出：目标、结论/决策、约束、未决事项、索引。"""

_MERGE_PROMPT = """阶段摘要集合:
{text}

合并为一段简洁的结构化中文摘要，保留阶段目标、结论/决策、约束、未决事项与对话记录索引。"""

_MERGE_PROMPT_SHORT = """阶段摘要集合:
{text}

输出更短的中文要点合并摘要：目标、结论、约束、未决项与索引。"""


def _truncate_to_tokens(text: str, max_tokens: int,
                        counter: TokenCounter) -> str:
    if counter.estimate_text(text) <= max_tokens:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if counter.estimate_text(text[:mid]) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip()


class Compactor:
    """Per-session single-flight block compaction with bounded summary calls."""

    def __init__(self, db, budget: BudgetConfig, summarize,
                 active_context: ActiveContext,
                 token_counter: TokenCounter | None = None,
                 observer=None):
        self._db = db
        self.budget = budget
        self._summarize = summarize
        self._active_context = active_context
        self.token_counter = token_counter or TokenCounter()
        self._observer = observer
        self._locks: dict[str, asyncio.Lock] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self.last_fallback: str | None = None
        self.wait_timeout: float = 30.0

    # ── scheduling ──────────────────────────────────────────────

    def maybe_schedule(self, ctx: Any) -> bool:
        if not getattr(ctx, "persist", True) or self._db is None:
            return False
        sid = _parse_session_id(getattr(ctx, "session_id", ""))
        if sid is None:
            return False
        key = str(sid)
        existing = self._tasks.get(key)
        if existing is not None and not existing.done():
            return False
        last = int(getattr(ctx, "last_input_tokens", 0) or 0)
        if last <= 0:
            sync_est = getattr(
                self._active_context, "estimate_input_tokens_sync", None)
            if callable(sync_est):
                est = int(sync_est(ctx))
            else:
                system = self.token_counter.estimate_text(
                    getattr(ctx, "system_prompt", "") or "")
                facts = sum(
                    self.token_counter.estimate_text(
                        f"## {mb.title}\n{mb.content}")
                    for mb in (getattr(ctx, "memories", []) or []))
                messages = self.token_counter.estimate_messages(
                    list(getattr(ctx, "messages", []) or []))
                est = (max(self.budget.fixed_overhead_tokens, system)
                       + facts + messages)
            if est < self.budget.trigger_tokens:
                return False
        elif last < self.budget.trigger_tokens:
            return False
        try:
            task = asyncio.create_task(
                self.run_compaction(
                    key, user_id=str(getattr(ctx, "user_id", "") or "owner"),
                    trigger="auto", current_ctx=ctx),
                name=f"context-compact-{key}")
        except RuntimeError:
            return False
        self._tasks[key] = task

        def _done(t: asyncio.Task) -> None:
            try:
                exc = t.exception()
            except asyncio.CancelledError:
                return
            except Exception:  # noqa: BLE001
                return
            if exc is not None:
                logger.warning("background compaction failed for %s: %s",
                               key, exc)

        task.add_done_callback(_done)
        return True

    @staticmethod
    def _task_succeeded(task: asyncio.Task) -> bool:
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return False
        except Exception:  # noqa: BLE001
            return False
        if exc is not None:
            return False
        try:
            res = task.result()
        except Exception:  # noqa: BLE001
            return False
        return not (isinstance(res, dict) and res.get("error"))

    async def await_pending(self, session_id: str,
                            timeout: float | None = None) -> bool:
        key = str(session_id)
        wait = self.wait_timeout if timeout is None else timeout
        task = self._tasks.get(key)
        if task is None:
            self.last_fallback = None
            return True
        if task.done():
            ok = self._task_succeeded(task)
            self.last_fallback = None if ok else "sync"
            return ok
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=wait)
        except asyncio.TimeoutError:
            self.last_fallback = "sync"
            return False
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            self.last_fallback = "sync"
            return False
        ok = self._task_succeeded(task)
        self.last_fallback = None if ok else "sync"
        return ok

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def manual_compact(self, session_id: str,
                             user_id: str = "owner", *,
                             timeout: float | None = None) -> dict:
        key = str(session_id)
        task = self._tasks.get(key)
        if task is not None and not task.done():
            wait = self.wait_timeout if timeout is None else timeout
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=wait)
            except asyncio.TimeoutError:
                return {
                    "triggered": False, "summarized": 0, "merged": 0,
                    "evicted": 0,
                    "error": f"timeout waiting for in-flight compaction ({wait}s)",
                }
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - proceed to manual pass
                pass
        return await self.run_compaction(
            key, user_id=user_id, trigger="manual")

    # ── helpers ─────────────────────────────────────────────────

    @staticmethod
    def _parse_sid(value: Any) -> int | None:
        return _parse_session_id(value)

    def _event_ctx(self, sid: int, user_id: str) -> Context:
        return Context(
            session_id=str(sid), user_id=user_id or "owner",
            agent_id="0", persist=True, observer=self._observer)

    async def _record_event(self, sid: int, user_id: str, event: str, *,
                            tokens: int = 0, latency_ms: int = 0,
                            detail: dict | None = None) -> None:
        if self._observer is None:
            return
        try:
            await self._observer.record_event(
                self._event_ctx(sid, user_id), event,
                tokens=tokens, latency_ms=latency_ms, detail=detail or {})
        except Exception as e:  # noqa: BLE001
            logger.warning("agent observation failed: %s", e)

    def _accepts_max_tokens(self) -> bool:
        if self._summarize is None:
            return False
        try:
            sig = inspect.signature(self._summarize)
        except (TypeError, ValueError):
            return True
        for param in sig.parameters.values():
            if param.name == "max_tokens" or param.kind == param.VAR_KEYWORD:
                return True
        return False

    async def _call_summarize(self, prompt: str, sid: int, user_id: str,
                              max_tokens: int) -> str:
        if self._summarize is None:
            raise RuntimeError("no block summarizer configured")
        ctx = self._event_ctx(sid, user_id)
        token = current_ctx.set(ctx)
        try:
            if self._accepts_max_tokens():
                out = await self._summarize(prompt, max_tokens=max_tokens)
            else:
                out = await self._summarize(prompt)
        finally:
            current_ctx.reset(token)
        return str(out or "").strip()

    async def _summarize_text(self, text: str, sid: int, user_id: str, *,
                              merge: bool = False) -> str:
        cap = self.budget.summary_max_tokens
        template = _MERGE_PROMPT if merge else _BLOCK_PROMPT
        short_template = _MERGE_PROMPT_SHORT if merge else _BLOCK_PROMPT_SHORT
        last = ""
        for attempt in range(2):
            prompt = (short_template if attempt else template).format(text=text)
            out = await self._call_summarize(prompt, sid, user_id, cap)
            last = out
            if not out:
                if attempt == 0:
                    continue
                raise RuntimeError("empty summary")
            if self.token_counter.estimate_text(out) > cap:
                if attempt == 0:
                    continue
                truncated = _truncate_to_tokens(out, cap, self.token_counter)
                logger.warning(
                    "block summary over cap %d, truncated (session=%s)",
                    cap, sid)
                return truncated
            return out
        return last

    async def _list_blocks(self, sid: int, user_id: str) -> list[dict]:
        fn = getattr(self._db, "list_context_blocks", None)
        if fn is None:
            return []
        try:
            rows = await asyncio.to_thread(fn, sid, user_id, active_only=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("compactor list blocks failed: %s", e)
            return []
        return [r for r in _as_rows(rows) if isinstance(r, dict)]

    async def _estimate(self, sid: int, user_id: str,
                        current_ctx: Any) -> int:
        if current_ctx is not None and self._active_context is not None:
            try:
                return await self._active_context.estimate_input_tokens(
                    current_ctx)
            except Exception as e:  # noqa: BLE001
                logger.warning("compactor estimate failed: %s", e)
        blocks = await self._list_blocks(sid, user_id)
        total = self.budget.fixed_overhead_tokens
        for block in blocks:
            tc = _int_or_none(block.get("token_count")) or 0
            if tc <= 0:
                tc = self.token_counter.estimate_text(
                    str(block.get("summary") or ""))
            total += tc
        return total

    def _merge_candidate(self, blocks: list[dict]) -> tuple[
            list[dict] | None, int]:
        need = self.budget.summary_merge_min_blocks
        max_depth = self.budget.summary_merge_max_depth
        ordered = sorted(blocks, key=lambda b: (
            _int_or_none(b.get("ordinal")) or 0,
            _int_or_none(b.get("block_id")) or 0))
        if len(ordered) < need:
            return None, 0
        candidates = ordered[:need]
        if any(str(c.get("state")) == "raw" for c in candidates):
            return None, 0
        if any((_int_or_none(c.get("merge_depth")) or 0) >= max_depth
               for c in candidates):
            return None, 0
        new_depth = max(
            (_int_or_none(c.get("merge_depth")) or 0)
            for c in candidates) + 1
        if new_depth > max_depth:
            return None, 0
        return candidates, new_depth

    # ── main pass ───────────────────────────────────────────────

    async def run_compaction(self, session_id: str, *,
                             user_id: str = "owner",
                             trigger: str = "auto",
                             current_ctx: Any = None) -> dict:
        result = {
            "triggered": False, "summarized": 0, "merged": 0,
            "evicted": 0, "error": None,
        }
        sid = self._parse_sid(session_id)
        if sid is None or self._db is None:
            return result
        result["triggered"] = True
        key = str(sid)
        lock = self._locks.setdefault(key, asyncio.Lock())
        started = time.monotonic()
        llm_calls = 0
        error: str | None = None
        async with lock:
            blocks = await self._list_blocks(sid, user_id)
            try:
                while True:
                    est = await self._estimate(sid, user_id, current_ctx)
                    blocks = await self._list_blocks(sid, user_id)
                    raw = [b for b in blocks
                           if str(b.get("state")) == "raw"]
                    can_llm = (llm_calls < self.budget.max_blocks_per_compaction)
                    if raw and can_llm and (
                            est > self.budget.target_tokens
                            or trigger == "manual"):
                        oldest = min(raw, key=lambda b: (
                            _int_or_none(b.get("ordinal")) or 0,
                            _int_or_none(b.get("block_id")) or 0))
                        text = str(oldest.get("summary") or "")
                        try:
                            summary = await self._summarize_text(
                                text, sid, user_id)
                        except Exception as e:  # noqa: BLE001
                            error = str(e) or e.__class__.__name__
                            await self._record_event(
                                sid, user_id, "compaction_failed",
                                tokens=est,
                                latency_ms=int((time.monotonic() - started) * 1000),
                                detail={
                                    "trigger": trigger,
                                    "block_id": oldest.get("block_id"),
                                    "stage": "summarize",
                                    "error": error[:500],
                                })
                            break
                        updated = await asyncio.to_thread(
                            self._db.update_context_block_summary,
                            int(oldest["block_id"]), summary,
                            self.token_counter.estimate_text(summary),
                            _SUMMARIZER_VERSION)
                        if not updated:
                            error = "update_context_block_summary rejected"
                            break
                        result["summarized"] += 1
                        llm_calls += 1
                        continue

                    if est <= self.budget.target_tokens:
                        break
                    active_raw = [b for b in blocks
                                  if str(b.get("state")) == "raw"]
                    if active_raw:
                        # unsummarized raw blocks remain; never merge/evict past them
                        break
                    candidate, new_depth = self._merge_candidate(blocks)
                    if candidate is not None and can_llm:
                        text = "\n\n".join(
                            f"[block {c.get('block_id')}] {c.get('summary') or ''}"
                            for c in candidate)
                        try:
                            summary = await self._summarize_text(
                                text, sid, user_id, merge=True)
                        except Exception as e:  # noqa: BLE001
                            error = str(e) or e.__class__.__name__
                            await self._record_event(
                                sid, user_id, "compaction_failed",
                                tokens=est,
                                latency_ms=int((time.monotonic() - started) * 1000),
                                detail={
                                    "trigger": trigger, "stage": "merge",
                                    "error": error[:500],
                                })
                            break
                        source_ids = [int(c["block_id"]) for c in candidate]
                        await asyncio.to_thread(
                            self._db.merge_context_blocks,
                            sid, user_id, source_ids, summary,
                            self.token_counter.estimate_text(summary),
                            _SUMMARIZER_VERSION, new_depth,
                            max_depth=self.budget.summary_merge_max_depth)
                        result["merged"] += 1
                        llm_calls += 1
                        continue
                    # no raw, no merge possible and still over target -> evict oldest
                    if not blocks:
                        break
                    oldest = min(blocks, key=lambda b: (
                        _int_or_none(b.get("ordinal")) or 0,
                        _int_or_none(b.get("block_id")) or 0))
                    evicted = await asyncio.to_thread(
                        self._db.evict_context_block, int(oldest["block_id"]))
                    if not evicted:
                        break
                    result["evicted"] += 1
                    continue
            except Exception as e:  # noqa: BLE001 - never break conversation
                error = str(e) or e.__class__.__name__
                logger.warning("compaction pass failed (session=%s): %s",
                               sid, e)
            result["error"] = error
            await self._record_event(
                sid, user_id, "compaction",
                tokens=await self._estimate(sid, user_id, current_ctx),
                latency_ms=int((time.monotonic() - started) * 1000),
                detail={
                    "trigger": trigger,
                    "summarized": result["summarized"],
                    "merged": result["merged"],
                    "evicted": result["evicted"],
                    "llm_calls": llm_calls,
                    "error": error[:500] if error else None,
                })
        return result

    async def rebuild_summary(self, block_id: int,
                              user_id: str = "owner") -> dict:
        if self._db is None:
            return {"rebuilt": False, "block_id": block_id,
                    "error": "no db"}
        get_block = getattr(self._db, "get_context_block", None)
        block = await asyncio.to_thread(get_block, block_id) if get_block else None
        if not block:
            return {"rebuilt": False, "block_id": block_id,
                    "error": "block not found"}
        sid = _parse_session_id(block.get("session_id")) or 0
        text = str(block.get("summary") or "")
        get_msgs = getattr(self._db, "get_context_block_messages", None)
        if get_msgs is not None:
            try:
                rows = _as_rows(await asyncio.to_thread(get_msgs, block_id))
                if rows:
                    parts = []
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        if row.get("role") == "user":
                            parts.append(f"用户: {row.get('content') or ''}")
                        elif (row.get("role") == "assistant"
                              and not row.get("tool_calls")
                              and row.get("content")):
                            parts.append(f"助手: {row.get('content')}")
                    if parts:
                        text = "\n".join(parts)
            except Exception as e:  # noqa: BLE001
                logger.warning("rebuild summary load messages failed: %s", e)
        try:
            summary = await self._summarize_text(text, sid, user_id)
        except Exception as e:  # noqa: BLE001
            return {"rebuilt": False, "block_id": block_id,
                    "error": str(e) or e.__class__.__name__}
        replace = getattr(self._db, "replace_context_block_summary", None)
        updated = False
        if replace is not None:
            updated = await asyncio.to_thread(
                replace, block_id, summary,
                self.token_counter.estimate_text(summary),
                _SUMMARIZER_VERSION)
        elif "update_context_block_summary" in dir(self._db):
            updated = await asyncio.to_thread(
                self._db.update_context_block_summary, block_id, summary,
                self.token_counter.estimate_text(summary),
                _SUMMARIZER_VERSION)
        return {"rebuilt": bool(updated), "block_id": block_id,
                "summary": summary, "error": None}
