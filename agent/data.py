"""Agent 数据模型 — Message、Context、AgentResult 等核心类型。"""

from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable

logger = logging.getLogger(__name__)


@dataclass
class Message:
    """统一消息类型,覆盖 system/user/assistant/tool 四种角色。"""
    role: str  # "system" | "user" | "assistant" | "tool"
    content: str | None = None
    # assistant 专用
    tool_calls: list[dict] | None = None
    usage: dict | None = None
    reasoning_content: str | None = None
    model_used: str | None = None                # 新增:模型版本
    # tool 专用
    name: str | None = None
    tool_call_id: str | None = None
    tool_result: "ToolResult | None" = None      # 新增:执行详情(归 tool 消息)
    # 通用
    timestamp: float = 0.0

    def __post_init__(self):
        if self.timestamp == 0.0:
            self.timestamp = time.time()


def split_turns(messages: list[Message]) -> list[list[Message]]:
    """按 role=="user" 边界切轮;无 user 前缀的游离消息兜底成单独块。"""
    turns = []
    for m in messages:
        if m.role == "user":
            turns.append([m])
        elif turns:
            turns[-1].append(m)
        else:
            turns.append([m])
    return turns


def turn_text(turn: list[Message]) -> tuple[str, str]:
    """返回 (user文本, 该轮最终 assistant 文本)(最终 = 末尾第一个无 tool_calls 且有 content 的)。"""
    u = next((m.content for m in turn if m.role == "user"), "")
    a = next((m.content for m in reversed(turn)
              if m.role == "assistant" and not m.tool_calls and m.content), "")
    return u, a


def _chunk_text(chunk: Any) -> str:
    """从 ``AIMessageChunk.content`` 提取文本增量。

    content 兼容两种形态：
    - OpenAI 系（含 DeepSeek）：str，直接返回；
    - Anthropic 系（含 thinking）：content block 列表，只取 ``type="text"``
      块的文本；thinking / tool_use 块跳过（否则 block repr 会被当文本拼进回复）。
    """
    content = getattr(chunk, "content", None)
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def _render_turn(user: str, assistant: str) -> str:
    """把一轮投影为纯文本(丢弃工具结果/工具调用),空半截省略。"""
    parts = []
    if user:
        parts.append(f"用户: {user}")
    if assistant:
        parts.append(f"助手: {assistant}")
    return "\n".join(parts)


@dataclass
class MemoryBlock:
    """可注入 prompt 的背景块 -- 长期记忆/知识等。"""
    title: str
    content: str
    source: str = ""    # "memory" / "knowledge"
    order: int = 0


@dataclass
class ToolResult:
    """单次工具执行的结构化记录 -- 归 tool 消息的 tool_result 字段(不存 ctx)。"""
    name: str
    args: dict
    result: str = ""
    raw_result: str = ""
    error: str = ""
    timing_ms: int = 0
    retries: int = 0
    success: bool = True
    tool_call_id: str = ""


@dataclass
class Context:
    """单次 agent 调用的共享上下文 -- 输入区 + 执行区。"""

    # ── 输入区 ─────────────────────────────────
    user_input: str = ""
    session_id: str = ""
    system_prompt: str = ""
    model_name: str = "default"
    running_mode: str = "normal"
    persist: bool = True              # False = 本轮零落库，水位仍推进
    memories: list[MemoryBlock] = field(default_factory=list)
    agent_id: str = "0"
    user_id: str = "owner"

    # ── 执行区 ─────────────────────────────────
    messages: list[Message] = field(default_factory=list)
    step_count: int = 0
    turn_id: int | None = None
    turn_start_index: int = 0
    turn_user_message_id: int | None = None

    # ── token 状态 ─────────────────────────────
    total_input_tokens: int = 0
    last_input_tokens: int = 0        # 上一次实际发给 LLM 的输入 token(压缩/停手用)
    total_output_tokens: int = 0
    max_context_tokens: int = 128000
    reserve_tokens: int = 4000
    compress_threshold: float = 0.7   # Task 4 停手/截断用
    raw_turns: int = 20               # 有效窗口,_prepare 写、_build_llm_messages 读

    # ── 压缩 ─────────────────────────────────
    summarize: Callable | None = None  # async (old_summary, overflow_texts) -> str;None 则不压缩
    compress_target: float = 0.5
    min_window: int = 2
    window_size: int = 20
    _summary: str = ""
    _summarized_turns: int = 0

    # ── P2 分层上下文 ─────────────────────────
    active_context: Any | None = None
    working_budget: Any | None = None
    compactor: Any | None = None

    # ── 观测 ─────────────────────────────────
    observer: Any | None = None

    @property
    def final_output(self) -> str:
        """最终 assistant 输出(messages 最后一条 assistant 的 content)。"""
        for msg in reversed(self.messages):
            if msg.role == "assistant" and msg.content:
                return msg.content
        return ""

    @property
    def context_usage_ratio(self) -> float:
        """当前上下文使用率(0.0 ~ 1.0+)。"""
        total = self.total_input_tokens + self.total_output_tokens
        limit = self.max_context_tokens - self.reserve_tokens
        return total / limit if limit > 0 else 0.0

    async def compress(self) -> None:
        """压缩上下文:超阈值时把最老文本轮折进滚动摘要,不删 ``self.messages``。

        只产出摘要(写 ``self.memories``)并可收缩 ``self.raw_turns``;
        summarize 失败降级(保留旧摘要/水位,不抛)。
        """
        # 先注入既有摘要:activate() 重建的 ctx memories=[]、续轮未达阈值时,
        # 摘要前缀也不丢(等价旧 load 重注入);title 替换保幂等。
        self._sync_summary_block()

        size = self.last_input_tokens
        if size <= 0:
            size = sum(len(m.content or "") for m in self.messages)
        if size < self.compress_threshold * self.max_context_tokens:
            return
        started = time.monotonic()
        raw_before = self.raw_turns
        summarized_before = self._summarized_turns
        turns = split_turns(self.messages)
        total = len(turns)
        summary_calls = 0
        summarize_error = False
        if self.summarize is None:  # 无摘要器则只回设窗口,压缩无从谈起
            self.raw_turns = self.window_size
            await self._record_compaction(
                size=size, started=started, total_turns=total,
                raw_before=raw_before, summarized_before=summarized_before,
                summary_calls=summary_calls, summarize_error=summarize_error,
                extra={"no_summarizer": True},
            )
            return
        window = self.window_size
        try:
            while (size >= self.compress_target * self.max_context_tokens
                   and window > self.min_window):
                overflow_end = total - window
                # total < window 时 overflow_end 为负:负切片会绕到尾部、
                # 把窗口内的轮折走并写入负水位。只有真正越界才折。
                if overflow_end > self._summarized_turns:
                    new_overflow = turns[self._summarized_turns:overflow_end]
                    if new_overflow:
                        texts = [
                            _render_turn(*turn_text(t)) for t in new_overflow
                        ]
                        # 空摘要不得推进水位:否则这些轮离开 raw 窗口又没写摘要块,
                        # 等于永久丢轮。保留旧摘要/水位,后续轮次再重试。
                        tok = current_ctx.set(self)
                        try:
                            new_summary = await self.summarize(self._summary, texts)
                        finally:
                            current_ctx.reset(tok)
                            summary_calls += 1
                        if new_summary:
                            self._summary = new_summary
                            self._summarized_turns = max(
                                self._summarized_turns, overflow_end)
                window = max(self.min_window, window // 2)
        except Exception as e:
            # 摘要失败:保留旧摘要与水位,降级不阻断对话
            summarize_error = True
            logger.warning("compress summarize failed, degrade: %s", e)
        # 不变式:未摘要的轮必在 raw 窗口(收缩窗口不得丢轮)
        self.raw_turns = max(window, total - self._summarized_turns)
        self._sync_summary_block()  # 本轮新摘要落块
        await self._record_compaction(
            size=size, started=started, total_turns=total,
            raw_before=raw_before, summarized_before=summarized_before,
            summary_calls=summary_calls, summarize_error=summarize_error,
        )

    async def _record_compaction(
        self, *, size: int, started: float, total_turns: int,
        raw_before: int, summarized_before: int, summary_calls: int,
        summarize_error: bool, extra: dict | None = None,
    ) -> None:
        if self.observer is None:
            return
        detail = {
            "size": size,
            "threshold_tokens": int(self.compress_threshold * self.max_context_tokens),
            "target_tokens": int(self.compress_target * self.max_context_tokens),
            "total_turns": total_turns,
            "raw_turns_before": raw_before,
            "raw_turns_after": self.raw_turns,
            "summarized_before": summarized_before,
            "summarized_after": self._summarized_turns,
            "summarize_calls": summary_calls,
            "summarize_error": summarize_error,
        }
        if extra:
            detail.update(extra)
        try:
            await self.observer.record_event(
                self, "compaction", tokens=size,
                latency_ms=int((time.monotonic() - started) * 1000),
                detail=detail,
            )
        except Exception as e:
            logger.warning("agent observation failed: %s", e)

    def _sync_summary_block(self) -> None:
        """把 ``_summary`` 刷新进 memories(同题替换,幂等)。空摘要不动。"""
        if not self._summary:
            return
        block = MemoryBlock(
            title="对话摘要", content=self._summary,
            source="memory", order=5,
        )
        for i, b in enumerate(self.memories):
            if b.title == "对话摘要":
                self.memories[i] = block
                return
        self.memories.append(block)


current_ctx: ContextVar[Context | None] = ContextVar("current_ctx", default=None)


@dataclass
class AgentResult:
    """Agent 调用的返回结果。"""

    content: str
    model_used: str = ""
    total_tokens: int = 0
    step_count: int = 0


@dataclass
class AgentConfig:
    """DefaultAgent 组件配置——由 AgentFactory 构建后注入。"""

    brain: Any = None  # ModelHub
    executor: Any = None  # DirectExecutor | ReActExecutor
    memory: Any = None  # Memory
    tools: Any = None  # ToolRegistry
    knowledge: Any = None  # KnowledgeEngine | None
    system_prompt: str = ""


@dataclass
class AgentTaskSpec:
    """Agent 内部定时任务规格——挂在 AgentDefinition 上由 runner 装配。"""

    name: str
    times: list[str]                # ["09:00", "12:00", "20:00"]
    instruction: str                 # 模板，含 {label} {start} {end} 占位
    weekdays_only: bool = True
    model: str = "quick"
    session_title: str = "定时报告"


@dataclass
class AgentDefinition:
    """角色定义——运行时创建 Agent 的全部信息。"""

    id: str  # UUID
    name: str  # 显示名称
    description: str = ""
    system_prompt: str = ""  # 角色提示词（大字段）
    tools: list[str] | None = field(default_factory=list)  # 工具名列表;None=全部
    knowledge_id: str | None = None  # 关联知识库 UUID
    memory_type: str = "long"  # 记忆类型:long | short
    tasks: list[AgentTaskSpec] = field(default_factory=list)  # 定时任务
    metadata: dict = field(default_factory=dict)
    created_at: str = ""  # ISO format
    updated_at: str = ""


@dataclass
class AgentKnowledge:
    """知识库定义——namespace 的实体层。"""

    id: str  # UUID
    name: str  # 显示名称
    description: str = ""
    namespace: str = ""  # 内部 namespace，如 "kb_<uuid>"
    created_at: str = ""
    updated_at: str = ""