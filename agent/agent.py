"""DefaultAgent - 模块化 Agent 基座。

轻量化设计：DefaultAgent 只持有配置和 executor，不参与 LLM/工具/记忆的
运行时调度。所有运行时组件在构造时注入 executor（或由 DefaultAgent 自动
注入到默认 ReActExecutor），chat/chat_stream 只构建 Context 并调
``executor.run(ctx)`` / ``executor.run_stream(ctx)``。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from .executor import Executor, ReActExecutor
from .model_hub import ModelHub
from .memory import Memory, NullMemory
from .data import AgentResult, Context

if TYPE_CHECKING:
    from .knowledge import KnowledgeEngine
    from .tools import Registry


def _last_model_used(ctx: Context) -> str:
    """取 ``ctx.messages`` 中最后一条 assistant 消息的 ``model_used``。"""
    for msg in reversed(ctx.messages):
        if msg.role == "assistant":
            return msg.model_used or ""
    return ""


class DefaultAgent:
    """模块化 Agent 基座。

    config 接收总配置文件（config.yaml）中关于模型配置的子项 dict
    （即 ``config["agent"]["models"]``），直接传递给 ModelHub。
    config 是必传参数。

    使用方式::

        # 最小构造 -- 只传必填参数（自动创建 ReActExecutor + brain）
        agent = DefaultAgent(
            config={
                "default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "..."},
            },
        )

        # 传入已装配的 executor（推荐，组件由 factory 注入）
        agent = DefaultAgent(
            config={...},
            executor=ReActExecutor(brain=hub, memory=mem, tools=reg),
            memory=mem,
            tools=reg,
        )
    """

    def __init__(
        self,
        config: dict,
        executor: Executor | None = None,
        memory: Memory | None = None,
        knowledge: "KnowledgeEngine | None" = None,
        tools: "Registry | None" = None,
        system_prompt: str = "",
        running_mode: str = "normal",
        approval_callback=None,
        max_context_tokens: int = 128000,
        compress_threshold: float = 0.7,
        window_size: int = 20,
        summarize=None,
        compress_target: float = 0.5,
        min_window: int = 2,
        observer=None,
        active_context=None,
        compactor=None,
        working_budget=None,
        budgets=None,
    ):
        if running_mode not in ("strict", "normal", "loose"):
            raise ValueError(f"Invalid running_mode: {running_mode}")
        self._running_mode = running_mode
        self._approval_callback = approval_callback
        self._max_context_tokens = max_context_tokens
        self._compress_threshold = compress_threshold
        self._window_size = window_size
        self._summarize = summarize
        self._compress_target = compress_target
        self._min_window = min_window
        self._observer = observer
        self._active_context = active_context
        self._compactor = compactor
        self._working_budget = working_budget
        self._budgets = dict(budgets or {})
        self.brain = ModelHub(config=config)
        self.memory = memory or NullMemory()
        self._knowledge = knowledge
        self.tools = tools
        self.system_prompt = system_prompt
        # executor 由调用方传入时要求已装配（brain/memory 已设）；
        # 未传则 DefaultAgent 构造 ReActExecutor 并注入 brain/memory/tools。
        self.executor = executor or ReActExecutor(
            brain=self.brain,
            memory=self.memory,
            knowledge=knowledge,
            tools=tools,
            approval_callback=approval_callback,
            hooks=None,
        )
        self._ctx: "Context | None" = None

    def _budget_for(self, model_name: str):
        if self._budgets:
            return (self._budgets.get(model_name)
                    or self._budgets.get("default")
                    or self._working_budget)
        return self._working_budget

    @property
    def running_mode(self) -> str:
        return self._running_mode

    @running_mode.setter
    def running_mode(self, value: str):
        if value not in ("strict", "normal", "loose"):
            raise ValueError(f"Invalid running_mode: {value}")
        self._running_mode = value

    async def _make_ctx(
        self, user_input: str, session_id: str, model_name: str, persist: bool = True
    ) -> Context:
        """构建本次调用的 Context（仅基本字段，知识/记忆由 executor 注入）。"""
        agent_id = str(getattr(self.memory, "agent_id", "") or "0")
        user_id = str(getattr(self.memory, "user_id", "") or "owner")
        budget = self._budget_for(model_name or "default")
        max_context = (budget.working_budget_tokens if budget is not None
                       else self._max_context_tokens)
        compress_threshold = (
            budget.trigger_tokens / budget.working_budget_tokens
            if budget is not None and budget.working_budget_tokens else
            self._compress_threshold)
        return Context(
            user_input=user_input,
            session_id=session_id,
            system_prompt=self.system_prompt,
            model_name=model_name or "default",
            running_mode=self._running_mode,
            persist=persist,
            agent_id=agent_id,
            user_id=user_id,
            max_context_tokens=max_context,
            compress_threshold=compress_threshold,
            raw_turns=self._window_size,
            summarize=self._summarize,
            compress_target=self._compress_target,
            min_window=self._min_window,
            window_size=self._window_size,
            active_context=self._active_context,
            working_budget=budget,
            compactor=self._compactor,
            observer=self._observer,
        )

    async def _get_or_create_ctx(
        self, user_input: str, session_id: str, model_name: str, persist: bool = True
    ) -> Context:
        """复用已有 ctx;首次创建 + memory.load 恢复历史。

        后续轮只更新 user_input/model_name,不再 load(history 在 ctx.messages 累积)。
        memory.load 失败降级(不阻断),与原 _prepare 行为一致。
        """
        if not persist:
            # 报告轮/临时轮：独立 ephemeral ctx，不读写常驻 ctx、不 load 记忆
            return await self._make_ctx(
                user_input, session_id, model_name, persist=False)
        if self._ctx is not None:
            ctx = self._ctx
            ctx.user_input = user_input
            ctx.model_name = model_name or "default"
            budget = self._budget_for(ctx.model_name)
            ctx.working_budget = budget
            if budget is not None:
                ctx.max_context_tokens = budget.working_budget_tokens
                if budget.working_budget_tokens:
                    ctx.compress_threshold = (
                        budget.trigger_tokens / budget.working_budget_tokens)
            ctx.running_mode = self._running_mode
            ctx.persist = True
            ctx.agent_id = str(getattr(self.memory, "agent_id", "") or "0")
            ctx.user_id = str(getattr(self.memory, "user_id", "") or "owner")
            return ctx
        ctx = await self._make_ctx(user_input, session_id, model_name, persist)
        try:
            await self.memory.load(ctx)
        except Exception as e:
            import logging
            logging.getLogger("agent").warning("memory.load failed, degrade: %s", e)
        self._ctx = ctx
        return ctx

    # ── public API ──────────────────────────────────────────────

    async def activate(self, session_id: str = "") -> None:
        """手动 reload:重置 ctx 并从 DB 加载最近 window_size 条历史(可配)。

        切换 agent 时由 session 调用(切回的缓存 agent ctx 可能陈旧,
        缺其他 agent 期间的轮次)。同 agent 连续对话无需调用(ctx 复用)。
        无 session_id 且无既有 ctx 时仅重置(下次 chat 懒加载);
        load 失败降级不抛,与 ``_get_or_create_ctx`` 行为一致。
        """
        sid = session_id or (self._ctx.session_id if self._ctx else "")
        if not sid:
            self._ctx = None
            return
        ctx = await self._make_ctx("", sid, "default")
        try:
            await self.memory.load(ctx)
        except Exception as e:
            import logging
            logging.getLogger("agent").warning("activate memory.load failed, degrade: %s", e)
        self._ctx = ctx

    async def freeze(self) -> None:
        """手动保存状态:memory.save 增量落库。

        水位机制保证幂等(无新消息即 no-op),通常如此--自动 ``_finalize``
        已每轮落库,freeze 兜底其偶发失败。ctx 未创建时跳过,失败降级不抛。
        """
        if self._ctx is None:
            return
        try:
            await self.memory.save(self._ctx)
        except Exception as e:
            import logging
            logging.getLogger("agent").warning("freeze memory.save failed, degrade: %s", e)

    def get_conversation(self) -> list[dict]:
        """有序对话记录投影:``[{role, content}]``。

        供显示侧就近读取(热源):滤掉 tool 消息与纯 tool_call(无 content)
        的 assistant,保序返回 user/assistant 对话。ctx 未创建返回空列表;
        无内容时回退 DB 由调用方兜底。
        """
        if self._ctx is None:
            return []
        out: list[dict] = []
        for m in self._ctx.messages:
            if m.role == "user":
                out.append({"role": "user", "content": m.content or ""})
            elif m.role == "assistant" and m.content:
                out.append({"role": "assistant", "content": m.content})
        return out

    async def chat(
        self,
        user_input: str,
        session_id: str = "",
        model_name: str = "",
        persist: bool = True,
    ) -> AgentResult:
        """执行一次完整的 Agent 调用（非流式）。"""
        ctx = await self._get_or_create_ctx(user_input, session_id, model_name, persist)
        output = await self.executor.run(ctx)
        return AgentResult(
            content=output,
            model_used=ctx.final_output and _last_model_used(ctx),
            total_tokens=ctx.total_input_tokens + ctx.total_output_tokens,
            step_count=ctx.step_count,
        )

    async def chat_stream(
        self,
        user_input: str,
        session_id: str = "",
        model_name: str = "",
        persist: bool = True,
    ) -> AsyncIterator[str]:
        """流式版本 -- 逐 token 返回 LLM 输出。"""
        ctx = await self._get_or_create_ctx(user_input, session_id, model_name, persist)
        async for token in self.executor.run_stream(ctx):
            yield token


# ═════════════════════════════════════════════════════════════════
# 默认助手常驻包活（主会话）生命周期
# ═════════════════════════════════════════════════════════════════

_ARCHIVE_TITLE_LEN = 30


def create_default_agent(factory) -> "DefaultAgent":
    """经 AgentFactory 构建默认助手实例（factory.build 是唯一构造入口）。"""
    from .factory import default_assistant_definition

    return factory.build(default_assistant_definition())


async def rebuild_default_agent(factory) -> None:
    """重建常驻默认助手：freeze 旧实例（容错）→ build → activate(主会话)。

    主会话行变化（归档升主/删除重建）时调用换新实例，
    不改 :meth:`DefaultAgent.activate` 语义（新实例摘要水位天然归零）。
    """
    old = getattr(factory, "default_agent", None)
    if old is not None:
        try:
            await old.freeze()
        except Exception:
            pass  # freeze 只是兜底保存,失败不阻断重建
    agent = create_default_agent(factory)
    await agent.activate(str(factory.default_session_id))
    factory.default_agent = agent


async def ensure_default_agent(factory, db) -> int:
    """定位或创建主会话，必要时重建默认助手。返回主会话 id。

    兜底语义统一：任何需要主会话的时刻发现没有就建一个。
    psycopg2 阻塞调用走 ``to_thread``（连接池紧张时不卡事件循环）。
    """
    main = await asyncio.to_thread(db.get_main_session)
    if main is None:
        session_id = await asyncio.to_thread(
            db.create_agent_session, "主会话")
        await asyncio.to_thread(db.set_main_session, session_id)
    else:
        session_id = int(main["id"])
    changed = session_id != factory.default_session_id
    factory.default_session_id = session_id
    if factory.default_agent is None or changed:
        await rebuild_default_agent(factory)
    return session_id


async def archive_default_agent(factory, db, new_session_id: int) -> None:
    """旧主会话归档 → 新会话升主 → 默认助手重建绑定。

    旧主会话**无任何消息**（首条 user 消息都取不到）时直接删除——
    删除就是删除，不产生"已归档"壳子；有消息则 title 改写保留。
    """
    old_id = factory.default_session_id
    if old_id:
        if db.get_first_user_message(old_id) is None:
            await asyncio.to_thread(db.delete_agent_session, old_id)
        else:
            await asyncio.to_thread(
                db.update_session_title, old_id, archive_title(db, old_id))
    await asyncio.to_thread(db.set_main_session, new_session_id)
    factory.default_session_id = new_session_id
    await rebuild_default_agent(factory)


def archive_title(db, session_id: int) -> str:
    """归档 title：首条 user 消息截 30 字。代码生成，不调 LLM。
    调用方保证会话有消息（空会话在归档流程中直接删除，不走到这里）。"""
    return db.get_first_user_message(session_id)[:_ARCHIVE_TITLE_LEN]
