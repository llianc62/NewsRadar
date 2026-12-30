"""Executor hierarchy - DirectExecutor and ReActExecutor.

All executors use the LLMClient protocol (``client.chat()`` / ``client.chat_stream()``)
which returns ``AIMessage`` directly - no ``ChatResult`` intermediate format.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any

from .model_hub import ModelHub
from .memory import Memory, NullMemory
from .data import Context, Message, ToolResult, _chunk_text, split_turns, turn_text

logger = logging.getLogger(__name__)

#: ``max_tool_rounds`` 打满后，对仍想调工具的模型回填的工具结果。全程保留
#: tool schemas（不摘除），超限后不再执行工具、而是返回此错误结果，逼模型
#: 基于已获取信息收尾——从根上避免"请求缺 tools 时 DeepSeek 把工具调用
#: 意图写成 DSML 标记纯文本"的退化路径（session 44 / 67 事故）。
_TOOL_CAP_RESULT = (
    "工具调用轮次已达上限，此工具未执行。请基于已获取的信息直接回答，不要再尝试调用工具。"
)

#: 上下文预算(``compress_threshold × max_context_tokens``)已满时的停手结果。
#: 与 ``_TOOL_CAP_RESULT``(轮次上限)原因不同:这里是 token 预算告急。
_CONTEXT_CAP_RESULT = (
    "[Context 上限] 已达上下文预算，请基于已有信息直接作答，不要再调用工具。"
)

#: 单条工具结果字符硬上限(未触预算时的固定常量)。
#: 24k：保真展平(key_facts/event_type)后每条约 850 字符，16k 只见约 19 条。
MAX_LEN = 24576

#: 特定工具的结果字符上限（未命中走 ``MAX_LEN``）。
#: 增量新闻原料需完整送达模型，24k 会截掉四分之三材料。
TOOL_RESULT_CAPS: dict[str, int] = {"get_incremental_news": 120_000}


class ContextWindowError(RuntimeError):
    """Raised before an LLM call when the prompt still exceeds the window."""


def _tool_calls_to_api(tool_calls: list[dict]) -> list[dict]:
    """将存储格式 ``[{name, args, id}]`` 转为 API 格式 ``[{function: {name, arguments}}]``。

    ``AIMessage.tool_calls`` 使用简化格式，OpenAI API 要求旧格式。
    此函数在 ``_messages_to_dicts`` 中调用，确保消息历史中的 tool_calls 能被 API 识别。
    """
    return [
        {
            "id": tc.get("id", ""),
            "type": "function",
            "function": {
                "name": tc.get("name", ""),
                "arguments": json.dumps(tc.get("args", {}), ensure_ascii=False),
            },
        }
        for tc in tool_calls
    ]


async def _record_chat_call(ctx: Context, ai: Any, tool_schemas, started: float,
                            model_version: str) -> None:
    """Record one chat call's usage; observation failures never affect the run."""
    if getattr(ctx, "observer", None) is None:
        return
    try:
        from .observability import context_breakdown, extract_usage
        active = getattr(ctx, "active_context", None)
        breakdown = context_breakdown(ctx, tool_schemas)
        if (active is not None
                and not isinstance(getattr(ctx, "_context_sections", None), dict)
                and hasattr(active, "breakdown")):
            breakdown = await active.breakdown(ctx, tool_schemas)
        await ctx.observer.record_usage(
            ctx, purpose="chat", model=model_version,
            usage=extract_usage(ai),
            latency_ms=int((time.monotonic() - started) * 1000),
            context_breakdown=breakdown,
        )
    except Exception as e:
        logger.warning("agent observation failed: %s", e)


def _ai_usage_to_dict(ai: Any) -> dict:
    """将 ``AIMessage.usage_metadata`` 转为兼容的 usage dict。"""
    um = getattr(ai, "usage_metadata", None)
    if um:
        return {
            "prompt_tokens": um.get("input_tokens", 0),
            "completion_tokens": um.get("output_tokens", 0),
            "total_tokens": um.get("total_tokens", 0),
        }
    return {}


def _ai_reasoning_content(ai: Any) -> str:
    """从 ``AIMessage.additional_kwargs`` 读取 ``reasoning_content``。"""
    return (getattr(ai, "additional_kwargs", None) or {}).get("reasoning_content", "") or ""


def _flatten_items(items: list) -> str:
    """逐条展平新闻/条目列表为纯文本，供 LLM 阅读。

    顶层 list 工具返回（get_source_stats）与 dict 里嵌套的
    list（get_hot_topics / search_news 的 items）共用此逻辑，保证语义一致。
    """
    parts = [f"共 {len(items)} 条结果:\n"]
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            parts.append(f"{i}. {item}")
            continue
        title = item.get("title") or item.get("name") or f"条目 {i}"
        source = item.get("source") or item.get("source_name") or ""
        desc = item.get("summary") or item.get("description") or ""
        line = f"{i}. {title}"
        if source:
            line += f" ({source})"
        if item.get("event_type"):
            line += f"（{item['event_type']}）"
        parts.append(line)
        if desc:
            parts.append(f"   {desc[:500]}")
        if item.get("key_facts"):
            joined = "；".join(str(f) for f in item["key_facts"][:6])
            parts.append(f"   关键事实: {joined[:400]}")
        for key in ("heat_score", "sentiment_score", "score", "price", "change"):
            val = item.get(key)
            if val is not None:
                parts.append(f"   {key}: {val}")
        parts.append("")
    return "\n".join(parts)


class PolicyDecision(Enum):
    """工具策略决策结果。"""
    ALLOW = auto()
    REJECT = auto()
    APPROVAL_REQUIRED = auto()


@dataclass
class PolicyResult:
    """工具策略检查结果。"""
    decision: PolicyDecision
    reason: str = ""
    message: str = ""


class ExecutorHook(ABC):
    """executor 生命周期 hook -- 开放各关键时机,子类按需 override,默认 no-op。"""

    async def before_chat(self, ctx: Context) -> None:
        """每次 LLM 调用前(可检查/改 messages、限流、监控)。"""

    async def after_chat(self, ctx: Context, ai: Any) -> None:
        """每次 LLM 返回后(AIMessage 已解析)。"""

    async def before_tool(self, name: str, args: dict, ctx: Context) -> dict | None:
        """工具执行前,可返回新 args 改写参数(返回 None 不改)。"""
        return None

    async def after_tool(self, tool_msg: Message, ctx: Context) -> None:
        """工具执行后(tool_msg 携带 tool_result 执行详情)。"""

    async def on_error(self, error: Exception, ctx: Context) -> None:
        """executor 捕获异常时。"""


class Executor(ABC):
    """执行器基类--定义 Agent 的执行策略。"""

    def __init__(self, approval_callback=None, hooks: list[ExecutorHook] | None = None):
        self._approval_callback = approval_callback
        # approval_callback signature:
        #   async (tool_def, args) -> {"approved": bool, "reason": str}
        self._hooks = hooks or []

    @abstractmethod
    async def run(
        self,
        ctx: Context,
        brain: ModelHub,
        memory: Memory | None = None,
        **kwargs: Any,
    ) -> str:
        """执行一次完整的推理循环。"""
        ...

    @abstractmethod
    async def run_stream(
        self,
        ctx: Context,
        brain: ModelHub,
        memory: Memory | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        """流式推理循环。"""
        ...

    async def _exec_tool_with_policy(
        self, tools, name: str, args: dict, running_mode: str = "normal",
        tool_context=None,
    ) -> str:
        """执行工具调用，带策略拦截。"""
        from .tools import Registry

        if not isinstance(tools, Registry):
            return await tools.execute(name, args)

        tool = tools.get_tool(name)
        if not tool:
            return f"[Policy] 工具 '{name}' 不存在"

        result = self._check_policy(tool, running_mode)
        if result.decision == PolicyDecision.REJECT:
            return f"[Policy] {result.message}"

        if result.decision == PolicyDecision.APPROVAL_REQUIRED:
            if self._approval_callback:
                decision = await self._approval_callback(tool.get_def(), args)
                if decision.get("approved"):
                    return await tools.execute(
                        name, args, tool_context=tool_context)
                return (
                    f"[Policy] 工具调用被拒绝: "
                    f"{decision.get('reason', '需要人工审批')}"
                )
            return (
                f"[Policy] 工具 '{name}' 需要审批，"
                f"但未配置审批回调"
            )

        return await tools.execute(name, args, tool_context=tool_context)

    @staticmethod
    def _check_policy(tool, running_mode: str = "normal") -> PolicyResult:
        """根据工具等级和运行模式做策略判断。"""
        threshold = {"strict": 2, "normal": 3, "loose": 4}.get(running_mode, 3)
        level = tool.level

        if level >= threshold:
            return PolicyResult(
                PolicyDecision.APPROVAL_REQUIRED,
                f"level {level} >= threshold {threshold}",
            )
        return PolicyResult(PolicyDecision.ALLOW)


class ReActExecutor(Executor):
    """ReAct 风格的推理循环--Agent 自主决定调工具还是回答。

    两级循环设计（参考 Pi agent loop）：
    - 内层循环：LLM -> 工具调用 -> LLM -> ... -> 文本回答
    - 工具执行三阶段：prepare -> execute -> finalize，每个工具独立隔离

    相较于旧版的核心改进：
    - ``_build_messages`` 只执行一次，不再每轮重复拼接 user_input
    - 检查 ``stop_reason``，截断时（length）不执行不完整的工具调用
    - 每个工具调用独立 try/except，错误不污染其他工具
    - 全程绑定 tool schemas（非流式/流式一致），``max_tool_rounds`` 打满后
      不再执行工具、而是回填"工具调用轮次已达上限"的错误结果，逼模型基于
      已有信息收尾——模型始终收到结构化 tool_calls，杜绝"缺 tools 时
      DeepSeek 把工具调用意图写成 XML/DSML 文本"的退化路径
    - 真正的流式输出：流式路径每步 ``chat_stream`` 且始终绑定 tool schemas，
      聚合 chunk 还原 tool_calls，最终回答不再二次生成
    """

    def __init__(
        self,
        brain: ModelHub,
        memory: Memory,
        knowledge=None,
        tools=None,
        max_steps: int = 50,
        max_tool_rounds: int = 20,
        llm_max_retries: int = 2,
        tool_max_retries: int = 1,
        approval_callback=None,
        hooks: list[ExecutorHook] | None = None,
    ):
        if max_steps < 1:
            raise ValueError("max_steps must be >= 1")
        super().__init__(approval_callback=approval_callback, hooks=hooks)
        self._brain = brain
        self._memory = memory
        self._knowledge = knowledge
        self._tools = tools
        self.max_steps = max_steps
        self.max_tool_rounds = max_tool_rounds
        self._llm_max_retries = llm_max_retries
        self._tool_max_retries = tool_max_retries

    # ── 三阶段:prepare ─────────────────────────────────────────

    async def _prepare(self, ctx: Context) -> None:
        """调用前准备 -- 检索知识 + 追加本轮 user 到 ctx.messages。

        memory.load 已由 DefaultAgent 首次 chat 时调用(懒加载),此处不重复。
        ctx.messages 跨轮累积,本轮只 append user(不重置)。
        knowledge.search 每轮调(与当前用户输入相关),失败降级不阻断。
        """
        if self._knowledge:
            try:
                await self._knowledge.search(ctx)
            except Exception as e:
                logger.warning("knowledge.search failed, degrade: %s", e)
        ctx.turn_start_index = len(ctx.messages)
        ctx.messages.append(Message(role="user", content=ctx.user_input))
        if getattr(ctx, "persist", True):
            begin_turn = getattr(self._memory, "begin_turn", None)
            if begin_turn is not None:
                try:
                    await begin_turn(ctx, ctx.messages[-1])
                except Exception as e:
                    logger.warning("memory.begin_turn failed, degrade: %s", e)
            compactor = getattr(ctx, "compactor", None)
            active = getattr(ctx, "active_context", None)
            if compactor is not None and active is not None and ctx.session_id:
                try:
                    waited = await compactor.await_pending(str(ctx.session_id))
                    if waited is False:
                        await compactor.run_compaction(
                            str(ctx.session_id),
                            user_id=str(getattr(ctx, "user_id", "") or "owner"),
                            trigger="fallback", current_ctx=ctx)
                except Exception as e:
                    logger.warning("compaction wait/fallback failed, degrade: %s", e)

    # ── LLM 消息拼装 ───────────────────────────────────────────

    async def _build_llm_messages(self, ctx: Context) -> list[dict]:
        """视图派生(不删 ``ctx.messages``):委托 ActiveContext 或旧窗口。

        有 ``ctx.active_context`` 时走分层视图(system/facts/blocks/Top N/
        当前轮);无则保留旧内存窗口(隔离单测兼容)。
        """
        if getattr(ctx, "active_context", None) is not None:
            return await ctx.active_context.build_messages(ctx)
        msgs: list[dict] = []
        if ctx.system_prompt:
            msgs.append({"role": "system", "content": ctx.system_prompt})
        for mb in sorted(ctx.memories, key=lambda m: m.order):
            msgs.append({"role": "system", "content": f"## {mb.title}\n{mb.content}"})
        turns = split_turns(ctx.messages)
        kept = turns[-ctx.raw_turns:] if ctx.raw_turns > 0 else []
        if kept:
            for turn in kept[:-1]:
                u, a = turn_text(turn)
                if u:
                    msgs.append({"role": "user", "content": u})
                if a:
                    msgs.append({"role": "assistant", "content": a})
            for m in kept[-1]:
                msgs.append(self._message_to_dict(m))
        return msgs

    @staticmethod
    def _message_to_dict(m: Message) -> dict:
        """将单条 Message 转为 LLM API dict。

        处理 tool_calls 格式转换(存储格式 -> API 格式)、reasoning_content
        回传(DeepSeek 思考模式兼容)、tool 消息的 tool_call_id。
        """
        d: dict = {"role": m.role}
        if m.role == "assistant" and m.tool_calls:
            # DeepSeek 思考模式要求 tool call 消息的 content 不能为 None
            # （ OpenAI / Anthropic 均兼容空字符串，不影响 ）
            d["content"] = m.content or ""
            d["tool_calls"] = _tool_calls_to_api(m.tool_calls)
            # DeepSeek 思考模式：reasoning_content 必须回传给 API
            if m.reasoning_content:
                d["reasoning_content"] = m.reasoning_content
        elif m.role == "tool":
            d["tool_call_id"] = m.tool_call_id or ""
            d["content"] = m.content or ""
        else:
            d["content"] = m.content or ""
        return d

    # ── 推理循环 (Task 8) ──────────────────────────────────────

    async def _react_step(self, ctx: Context, client, tool_schemas, model_version):
        """单步 LLM 调用 -- hooks + 重试 + 字段提取 + token 累计。

        不修改 ``ctx.messages``(由调用方决定如何 append assistant 消息)。
        返回 ``(ai, tool_calls, finish_reason)``。
        """
        for h in self._hooks:
            try: await h.before_chat(ctx)
            except Exception as e: logger.warning("before_chat hook: %s", e)

        llm_messages = await self._build_llm_messages(ctx)
        started = time.monotonic()
        ai = await self._call_llm(client, llm_messages, tool_schemas, ctx)

        for h in self._hooks:
            try: await h.after_chat(ctx, ai)
            except Exception as e: logger.warning("after_chat hook: %s", e)

        tool_calls = list(ai.tool_calls) if ai.tool_calls else []
        finish_reason = (ai.response_metadata or {}).get("finish_reason", "")
        usage = _ai_usage_to_dict(ai)
        if usage:
            ctx.last_input_tokens = usage.get("prompt_tokens", 0)
            ctx.total_input_tokens += usage.get("prompt_tokens", 0)
            ctx.total_output_tokens += usage.get("completion_tokens", 0)
        await _record_chat_call(ctx, ai, tool_schemas, started, model_version)
        return ai, tool_calls, finish_reason

    @staticmethod
    def _make_assistant_msg(ai, tool_calls, model_version, content=None):
        """从 AIMessage 构建 assistant Message(可选覆盖 content,用于流式累积)。"""
        return Message(
            role="assistant",
            content=content if content is not None else (_chunk_text(ai) or None),
            tool_calls=tool_calls or None,
            usage=_ai_usage_to_dict(ai) or None,
            reasoning_content=_ai_reasoning_content(ai) or None,
            model_used=model_version,
        )

    async def _loop(self, ctx: Context) -> None:
        tool_schemas = (
            self._tools.get_schemas(persist=ctx.persist)
            if self._tools else None)
        client = self._brain.get(ctx.model_name or "default")
        model_version = self._brain.get_model_version(ctx.model_name or "default")
        tool_rounds = 0

        for step in range(self.max_steps):
            ai, tool_calls, finish_reason = await self._react_step(
                ctx, client, tool_schemas, model_version,
            )
            ctx.messages.append(
                self._make_assistant_msg(ai, tool_calls, model_version)
            )

            if not tool_calls:
                ctx.step_count = step + 1
                return

            if finish_reason in ("length", "max_tokens"):
                for tc in tool_calls:
                    ctx.messages.append(Message(
                        role="tool", tool_call_id=tc.get("id", ""),
                        content="[Error] 工具调用被截断", name=tc.get("name", ""),
                    ))
                ctx.step_count = step + 1
                return

            tool_rounds += 1
            if tool_rounds > self.max_tool_rounds:
                # 工具轮超限:不执行,回填"已达上限"结果(全程保留 schemas),
                # 逼模型基于已有信息收尾,而非在缺 tools 时退化写 DSML 文本
                for tc in tool_calls:
                    ctx.messages.append(Message(
                        role="tool", tool_call_id=tc.get("id", ""),
                        content=_TOOL_CAP_RESULT, name=tc.get("name", ""),
                    ))
            else:
                await self._execute_tool_calls(tool_calls, ctx)
        ctx.step_count = self.max_steps

    @staticmethod
    def _estimate_prompt_tokens(messages, tool_schemas=None) -> int:
        from .observability import estimate_tokens
        total = 0
        for m in messages or []:
            if isinstance(m, dict):
                total += estimate_tokens(m.get("content") or "")
                total += estimate_tokens(m.get("reasoning_content") or "")
                tool_calls = m.get("tool_calls")
            else:
                total += estimate_tokens(getattr(m, "content", "") or "")
                total += estimate_tokens(
                    getattr(m, "reasoning_content", "") or "")
                tool_calls = getattr(m, "tool_calls", None)
            if tool_calls:
                try:
                    total += estimate_tokens(
                        json.dumps(tool_calls, ensure_ascii=False))
                except (TypeError, ValueError):
                    total += estimate_tokens(str(tool_calls))
        if tool_schemas:
            total += estimate_tokens(
                json.dumps(tool_schemas, ensure_ascii=False))
        return total

    @staticmethod
    def _over_window(tokens: int, budget) -> bool:
        if tokens > int(budget.working_budget_tokens):
            return True
        reserves = (int(getattr(budget, "reserve_output_tokens", 0))
                    + int(getattr(budget, "reserve_safety_tokens", 0)))
        window = int(getattr(budget, "model_window_tokens", 0))
        return window > 0 and tokens + reserves > window

    async def _ensure_window(self, ctx: Context, messages: list[dict],
                             tool_schemas=None) -> list[dict]:
        """Compact and rebuild before an LLM call; never send over the window."""
        budget = getattr(ctx, "working_budget", None)
        if budget is None:
            return messages
        tokens = self._estimate_prompt_tokens(messages, tool_schemas)
        if not self._over_window(tokens, budget):
            return messages
        compactor = getattr(ctx, "compactor", None)
        active = getattr(ctx, "active_context", None)
        sid = str(getattr(ctx, "session_id", "") or "")
        if (getattr(ctx, "persist", True) and sid
                and compactor is not None and active is not None):
            try:
                await compactor.await_pending(sid)
            except Exception as e:  # noqa: BLE001 - guard still re-checks
                logger.warning("window guard await_pending failed: %s", e)
            messages = await self._build_llm_messages(ctx)
            tokens = self._estimate_prompt_tokens(messages, tool_schemas)
            if self._over_window(tokens, budget):
                try:
                    await compactor.run_compaction(
                        sid,
                        user_id=str(getattr(ctx, "user_id", "") or "owner"),
                        trigger="fallback", current_ctx=ctx)
                except Exception as e:  # noqa: BLE001
                    logger.warning("window guard compaction failed: %s", e)
                messages = await self._build_llm_messages(ctx)
                tokens = self._estimate_prompt_tokens(messages, tool_schemas)
        if self._over_window(tokens, budget):
            reserves = (int(getattr(budget, "reserve_output_tokens", 0))
                        + int(getattr(budget, "reserve_safety_tokens", 0)))
            raise ContextWindowError(
                f"上下文窗口超限: 估算 {tokens} tokens + 预留 {reserves} "
                f"> 工作预算 {budget.working_budget_tokens} / "
                f"模型窗口 {budget.model_window_tokens}")
        return messages

    async def _call_llm(self, client, messages, tool_schemas, ctx):
        messages = await self._ensure_window(ctx, messages, tool_schemas)
        last = None
        for attempt in range(self._llm_max_retries + 1):
            try:
                return await client.chat(messages=messages, tools=tool_schemas)
            except Exception as e:
                last = e
                if attempt < self._llm_max_retries:
                    await asyncio.sleep(2 ** attempt)
                else:
                    raise

    # ── 工具执行 (Task 8) ──────────────────────────────────────

    @staticmethod
    def _budget_values(ctx: Context) -> tuple[int, int, int]:
        """Return (work_tokens, stop_tokens, read_max_tokens)."""
        wb = getattr(ctx, "working_budget", None)
        if wb is not None:
            return (
                max(1, int(wb.working_budget_tokens)),
                max(1, int(wb.trigger_tokens)),
                max(1, int(wb.read_max_tokens)),
            )
        legacy = int(ctx.compress_threshold * ctx.max_context_tokens)
        return max(1, legacy), max(1, legacy), MAX_LEN

    async def _execute_tool(
        self, tc: dict, ctx: Context, cap: int | None = None,
    ) -> Message:
        name, args = tc["name"], tc.get("args", {})
        for h in self._hooks:
            try:
                new = await h.before_tool(name, args, ctx)
                if new is not None: args = new
            except Exception as e: logger.warning("before_tool hook: %s", e)

        from .tools import Registry
        from .tools.base import ToolContext
        if not getattr(ctx, "persist", True) and isinstance(self._tools, Registry):
            t = self._tools.get_tool(name)
            if t is not None and not getattr(t, "ephemeral_allowed", True):
                return Message(
                    role="tool", tool_call_id=tc.get("id", ""),
                    content=f"[Policy] 工具 '{name}' 在临时/报告轮不可用",
                    name=name,
                )
        work_tokens, _stop_tokens, read_cap = self._budget_values(ctx)
        remaining = max(0, work_tokens - int(ctx.last_input_tokens or 0))
        if name in ("search_history", "read_history"):
            remaining = min(remaining, read_cap)
        tool_ctx = ToolContext(
            user_id=str(getattr(ctx, "user_id", "") or "owner"),
            session_id=str(getattr(ctx, "session_id", "") or ""),
            agent_id=str(getattr(ctx, "agent_id", "") or "0"),
            ctx=ctx,
            remaining_budget=remaining,
        )
        tr = ToolResult(name=name, args=args, tool_call_id=tc.get("id", ""))
        start = time.monotonic()
        for attempt in range(self._tool_max_retries + 1):
            try:
                raw = await self._exec_tool_with_policy(
                    self._tools, name, args, ctx.running_mode,
                    tool_context=tool_ctx)
                tr.result = raw
                tr.raw_result = raw
                tr.success = True
                break
            except Exception as e:
                tr.error = str(e)
                tr.retries = attempt
                if attempt < self._tool_max_retries:
                    await asyncio.sleep(2 ** attempt)
                else:
                    tr.success = False
        tr.timing_ms = int((time.monotonic() - start) * 1000)

        # 结果上限预算感知:append 后 size 恒 <= 工作预算。
        # 调用方(单轮多工具)传入累计感知的 cap;单独调用时退化为本轮全预算。
        if cap is None:
            cap = MAX_LEN
            if ctx.last_input_tokens > 0:
                # shortcut: 预算按 token 计,cap 作用在字符串上(保守近似),
                # 接入真实 tokenizer 时可改为按 token 截断。
                cap = min(MAX_LEN, max(0, work_tokens - ctx.last_input_tokens))
            if name in ("search_history", "read_history"):
                cap = min(cap, read_cap)
        tr.result = self._normalize_tool_result(tr.result, cap) if tr.success else tr.result
        content = tr.result if tr.success else f"[Error] {tr.error}"
        tool_msg = Message(
            role="tool", tool_call_id=tr.tool_call_id,
            content=content, name=name, tool_result=tr,
        )
        for h in self._hooks:
            try: await h.after_tool(tool_msg, ctx)
            except Exception as e: logger.warning("after_tool hook: %s", e)
        if getattr(ctx, "observer", None) is not None:
            try:
                from .observability import estimate_tokens
                await ctx.observer.record_event(
                    ctx, "tool_result",
                    tokens=estimate_tokens(content),
                    detail={
                        "name": name, "success": tr.success,
                        "retries": tr.retries, "timing_ms": tr.timing_ms,
                        "content_chars": len(content),
                    },
                )
            except Exception as e:
                logger.warning("agent observation failed: %s", e)
        return tool_msg

    # ── 三阶段:finalize + run/run_stream (Task 9) ──────────────

    async def _finalize(self, ctx: Context) -> None:
        """收尾 -- 保存对话 + 提炼长期记忆。

        ``memory.save`` 失败仅 log.warning,不影响已完成的返回值
        (spec 6.2 / 9.1 异常矩阵)。
        """
        if not getattr(ctx, "persist", True):
            return
        try:
            await self._memory.save(ctx)
        except Exception as e:
            logger.warning("memory.save failed, not fatal: %s", e)

    async def run(self, ctx: Context) -> str:
        """非流式推理 -- ``_prepare`` -> ``_loop`` -> ``_finalize``。

        异常兜底:``_loop`` 内未捕获的异常(如 LLM 重试耗尽)在此 catch,
        记 ``log.exception`` + ``on_error`` hook,返回 ``[Executor 错误]`` 文本
        (不进 messages,spec 9.2 原则)。``_finalize`` 始终执行。
        """
        await self._prepare(ctx)
        try:
            await self._loop(ctx)
            output = ctx.final_output
        except Exception as e:
            logger.exception("executor run failed")
            for h in self._hooks:
                try: await h.on_error(e, ctx)
                except Exception: pass
            output = f"[Executor 错误] {e}"
        finally:
            try:
                await self._finalize(ctx)
            finally:
                self._maybe_schedule_compaction(ctx)
        return output

    async def run_stream(self, ctx: Context) -> AsyncIterator[str]:
        """流式推理 -- ``_prepare`` -> ``_loop_stream`` -> ``_finalize``。

        每步都流式且绑定 tool schemas(见 ``_loop_stream``)。异常兜底同
        ``run``:catch 后 ``yield [Executor 错误]`` 文本,
        ``_finalize`` 始终执行。
        """
        await self._prepare(ctx)
        try:
            async for tok in self._loop_stream(ctx):
                yield tok
        except Exception as e:
            logger.exception("executor run_stream failed")
            for h in self._hooks:
                try: await h.on_error(e, ctx)
                except Exception: pass
            yield f"[Executor 错误] {e}"
        finally:
            try:
                await self._finalize(ctx)
            finally:
                self._maybe_schedule_compaction(ctx)

    def _maybe_schedule_compaction(self, ctx: Context) -> None:
        if not getattr(ctx, "persist", True):
            return
        compactor = getattr(ctx, "compactor", None)
        if compactor is None:
            return
        try:
            compactor.maybe_schedule(ctx)
        except Exception as e:  # noqa: BLE001 - never break reply
            logger.warning("compaction schedule failed, degrade: %s", e)

    async def _execute_tool_calls(self, tool_calls: list[dict], ctx: Context) -> None:
        """依次执行工具调用并 append 结果;用户中断时补占位再抛。

        assistant(tool_calls) 消息此时已入历史,若 tool_call 无对应 tool
        结果消息,下轮 ``_build_llm_messages`` 产生的请求会被
        OpenAI/DeepSeek 以 400 拒绝,故 CancelledError 时为未回填的
        tool_call 补中断占位消息。
        """
        work_tokens, stop_tokens, read_cap = self._budget_values(ctx)
        added = 0  # 本轮已 append 字符数(≈token,保守近似)
        try:
            for tc in tool_calls:
                if (ctx.last_input_tokens > 0
                        and ctx.last_input_tokens >= stop_tokens):
                    # 预算已满:不执行,回填停手提示,逼模型基于已有信息作答
                    ctx.messages.append(Message(
                        role="tool", tool_call_id=tc.get("id", ""),
                        content=_CONTEXT_CAP_RESULT, name=tc.get("name", ""),
                    ))
                    continue
                base = TOOL_RESULT_CAPS.get(tc["name"], MAX_LEN)
                cap = base
                if ctx.last_input_tokens > 0:
                    # 同轮多工具共享剩余预算:减去已 append 的字符,防叠加过冲
                    cap = min(base, max(
                        0, work_tokens - ctx.last_input_tokens - added))
                if tc["name"] in ("search_history", "read_history"):
                    cap = min(cap, read_cap)
                msg = await self._execute_tool(tc, ctx, cap=cap)
                ctx.messages.append(msg)
                added += len(msg.content or "")
        except asyncio.CancelledError:
            answered = {m.tool_call_id for m in ctx.messages if m.role == "tool"}
            for tc in tool_calls:
                if tc.get("id", "") not in answered:
                    ctx.messages.append(Message(
                        role="tool", tool_call_id=tc.get("id", ""),
                        content="[Error] 用户中断,工具未执行", name=tc.get("name", ""),
                    ))
            raise

    async def _loop_stream(self, ctx: Context) -> AsyncIterator[str]:
        """真流式推理循环 -- 每步都 ``chat_stream(tools=...)``，聚合 chunk。

        早期实现是两段式：非流式 ``chat``（带 tools）判定无工具调用后，再用
        ``chat_stream``（**不带 tools**）重新生成最终回答。重新生成时请求缺
        tools，DeepSeek 等模型会把工具调用意图写成 DSML 等标记纯文本流给用户，
        而判定调用生成的真正回答被丢弃（还会为最终回答付双倍生成成本）。

        现改为与 ``_loop`` 同构的单层循环：每步流式且始终绑定 tool schemas，
        ``AIMessageChunk`` 聚合（``+`` 合并）后从 ``agg.tool_calls`` 还原工具
        调用——无工具调用的步即最终回答，逐 token 已流出，不再二次生成。
        """
        tool_schemas = (
            self._tools.get_schemas(persist=ctx.persist)
            if self._tools else None)
        client = self._brain.get(ctx.model_name or "default")
        model_version = self._brain.get_model_version(ctx.model_name or "default")
        tool_rounds = 0

        for step in range(self.max_steps):
            for h in self._hooks:
                try: await h.before_chat(ctx)
                except Exception as e: logger.warning("before_chat hook: %s", e)

            llm_messages = await self._build_llm_messages(ctx)
            llm_messages = await self._ensure_window(
                ctx, llm_messages, tool_schemas)

            agg = None
            chunks: list[str] = []
            started = time.monotonic()
            try:
                for attempt in range(self._llm_max_retries + 1):
                    try:
                        async for chunk in client.chat_stream(
                            messages=llm_messages, tools=tool_schemas,
                        ):
                            token = _chunk_text(chunk)
                            if token:
                                chunks.append(token)
                                # 调用方只可能以 cancel(CancelledError,
                                # BaseException)中断生成器,不会 athrow 普通
                                # Exception,故此处 yield 不会被误当流式失败重试
                                yield token
                            agg = chunk if agg is None else agg + chunk
                        break
                    except Exception:
                        # 已消费过 chunk 则不能重试(重放会重复输出),直接抛
                        if agg is not None or attempt >= self._llm_max_retries:
                            raise
                        await asyncio.sleep(2 ** attempt)
            except asyncio.CancelledError:
                # 用户 stop:已流出的 partial 先入历史,
                # run_stream 的 finally 会 _finalize 落库(不丢 partial)
                if chunks:
                    ctx.messages.append(
                        self._make_assistant_msg(
                            agg, [], model_version, content="".join(chunks),
                        )
                    )
                raise

            ai = agg  # AIMessageChunk 是 AIMessage 子类,复用消息构建
            if ai is None:
                # 流式响应完全为空:按空最终回答收尾,避免 AttributeError
                ctx.step_count = step + 1
                ctx.messages.append(
                    Message(role="assistant", content=None, model_used=model_version)
                )
                return
            await _record_chat_call(ctx, ai, tool_schemas, started, model_version)
            for h in self._hooks:
                try: await h.after_chat(ctx, ai)
                except Exception as e: logger.warning("after_chat hook: %s", e)

            tool_calls = list(ai.tool_calls) if ai.tool_calls else []
            finish_reason = (ai.response_metadata or {}).get("finish_reason", "")
            usage = _ai_usage_to_dict(ai)
            if usage:
                ctx.last_input_tokens = usage.get("prompt_tokens", 0)
                ctx.total_input_tokens += usage.get("prompt_tokens", 0)
                ctx.total_output_tokens += usage.get("completion_tokens", 0)

            if not tool_calls:
                # 最终文本步:内容已逐 token 流出,直接入历史
                ctx.step_count = step + 1
                ctx.messages.append(
                    self._make_assistant_msg(
                        ai, tool_calls, model_version,
                        content="".join(chunks) or None,
                    )
                )
                return

            # 有工具调用:append assistant 消息(含 tool_calls)再执行工具
            ctx.messages.append(
                self._make_assistant_msg(
                    ai, tool_calls, model_version,
                    content="".join(chunks) or None,
                )
            )

            if finish_reason in ("length", "max_tokens"):
                for tc in tool_calls:
                    ctx.messages.append(Message(
                        role="tool", tool_call_id=tc.get("id", ""),
                        content="[Error] 工具调用被截断", name=tc.get("name", ""),
                    ))
                ctx.step_count = step + 1
                return

            tool_rounds += 1
            if tool_rounds > self.max_tool_rounds:
                # 工具轮超限:不执行,回填"已达上限"结果(全程保留 schemas)
                for tc in tool_calls:
                    ctx.messages.append(Message(
                        role="tool", tool_call_id=tc.get("id", ""),
                        content=_TOOL_CAP_RESULT, name=tc.get("name", ""),
                    ))
            else:
                await self._execute_tool_calls(tool_calls, ctx)
        ctx.step_count = self.max_steps
        fallback = (ctx.messages[-1].content or "已达最大步数") if ctx.messages else "已达最大步数"
        yield fallback

    # ── 工具结果归一化 ──────────────────────────────────────────

    @staticmethod
    def _normalize_tool_result(raw: str, max_len: int = MAX_LEN) -> str:
        """归一化工具返回结果，确保对 LLM 友好。

        先整体解析 + 展平，最后再对纯文本截断——绝不能先截断原始 JSON
        （会产出非法 JSON、丢失分页元数据如 get_hot_topics 的 next_offset）。
        ``max_len`` 由调用方按剩余 token 预算传入，默认 ``MAX_LEN``。
        """
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            obj = None

        if isinstance(obj, list):
            text = _flatten_items(obj)
        elif isinstance(obj, dict):
            # key: value 展平；嵌套 list（get_hot_topics 的 items）逐条展平
            parts = []
            for k, v in obj.items():
                if isinstance(v, list):
                    parts.append(f"{k}:\n{_flatten_items(v)}")
                elif isinstance(v, dict):
                    parts.append(f"{k}: {json.dumps(v, ensure_ascii=False)[:500]}")
                else:
                    parts.append(f"{k}: {v}")
            text = "\n".join(parts)
        else:
            text = raw

        # 展平后再截断（够容纳 get_hot_topics 30 条热点完整展平）
        if len(text) > max_len:
            orig_len = len(text)
            # 标记预留空间,保证追加后最终长度仍 <= max_len
            marker = f"\n\n[截断: 结果过长 ({orig_len} 字符)，仅保留前 {max_len} 字符]"
            text = text[: max(0, max_len - len(marker))] + marker
        return text

    # ── 消息构建 ──────────────────────────────────────────────

    @staticmethod
    def _messages_to_dicts(messages: list[Message]) -> list[dict]:
        """将 Message 列表转为 LLM API 所需的 dict 列表。

        转换时处理 tool_calls 格式：存储格式 ``[{name, args, id}]`` -> API 格式 ``[{function: {name, arguments}}]``。
        单条转换逻辑见 ``_message_to_dict``。
        """
        return [ReActExecutor._message_to_dict(m) for m in messages]


class DirectExecutor(ReActExecutor):
    """简单直调执行器 -- 单次 chat,无工具循环。共享 _prepare/_finalize。

    流式路径继承 ``ReActExecutor.run_stream``(无 tools 时即单次直答)。
    """

    async def _loop(self, ctx: Context) -> None:
        client = self._brain.get(ctx.model_name or "default")
        model_version = self._brain.get_model_version(ctx.model_name or "default")
        for h in self._hooks:
            try: await h.before_chat(ctx)
            except Exception as e: logger.warning("before_chat hook: %s", e)

        llm_messages = await self._build_llm_messages(ctx)
        started = time.monotonic()
        ai = await self._call_llm(client, llm_messages, None, ctx)
        content = _chunk_text(ai)
        for h in self._hooks:
            try: await h.after_chat(ctx, ai)
            except Exception as e: logger.warning("after_chat hook: %s", e)

        await _record_chat_call(ctx, ai, None, started, model_version)
        ctx.messages.append(Message(role="assistant", content=content or None, model_used=model_version))
        ctx.step_count = 1
