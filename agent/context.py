"""P2 layered context: budget derivation, token counter, ActiveContext, Compactor."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from .observability import estimate_tokens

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
