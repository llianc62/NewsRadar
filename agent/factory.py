"""AgentFactory — 统一构建带工具的 DefaultAgent。

简化 Agent 的创建流程，自动装配 ReActExecutor、内置工具、
MCP 工具等依赖。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from .agent import DefaultAgent
from .context import ActiveContext, BudgetConfig, Compactor, TokenCounter
from .executor import ReActExecutor
from .facts import FactService
from .retrieval import RetrievalService
from .tools.retrieval_tools import build_retrieval_tools
from .memory import (
    LongTermMemory,
    Memory,
    MemoryExtractor,
    ShortTermMemory,
    migrate_legacy_memories,
)
from .model_hub import ModelHub
from .data import AgentDefinition, _chunk_text, current_ctx
from .observability import LLMReply, UsageObserver, extract_usage
from .tools import Registry
from .tools.tools import setup_builtin_tools

if TYPE_CHECKING:
    from .knowledge import KnowledgeEngine
    from .mcp import MCPClient

logger = logging.getLogger("agent.factory")

# MCP 工具 level 映射（模块级常量，多处复用）
LEVEL_MAP = {
    "search_news": 2,
    "get_hot_topics": 1,
    "get_news_detail": 2,
    "analyze_sentiment": 1,
    "get_source_stats": 1,
    "get_incremental_news": 2,
    "weixin_notify": 1,  # 主人定调：任何 agent 有推送需求可直接调用
}


def _build_summarizer(hub: ModelHub):
    """构造上下文压缩用 summarize 闭包(模型 ``default``)。

    客户端惰性构建,仅在实际压缩时发一次 chat 调用;无重试
    (compress 自身 try/except 降级)。
    """
    async def summarize(old_summary: str, overflow_texts: list[str]) -> str:
        joined = "\n\n".join(t for t in overflow_texts if t)
        user = (f"已有摘要:\n{old_summary}\n\n" if old_summary else "") + f"新增对话:\n{joined}"
        started = time.monotonic()
        ai = await hub.get("default").chat(messages=[
            {"role": "system", "content": "你是对话摘要助手。把对话压缩成简洁要点摘要,保留结论、事实、用户偏好;不要丢关键结论。"},
            {"role": "user", "content": user},
        ])
        ctx = current_ctx.get()
        if ctx is not None and getattr(ctx, "observer", None) is not None:
            try:
                await ctx.observer.record_usage(
                    ctx, purpose="summarize",
                    model=hub.get_model_version("default") or "default",
                    usage=extract_usage(ai),
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
            except Exception as e:
                logger.warning("agent observation failed: %s", e)
        # 空结果原样返回(不做 or old_summary 兜底),让 compress 能检测到
        # 空摘要进而不推进水位,避免静默丢轮。
        return _chunk_text(ai)
    return summarize


def _build_block_summarizer(hub: ModelHub):
    """P2 block summarizer: ``summarize(text, max_tokens) -> str``.

    Distinct from the legacy ``_build_summarizer`` (kept intact for
    compatibility/tests). Records summarize usage through the current
    observer context when one is bound by the Compactor.
    """
    async def summarize(text: str, max_tokens: int | None = None) -> str:
        messages = [
            {"role": "system", "content":
                "你是对话历史摘要助手。把给定阶段压缩成结构化中文摘要，"
                "保留阶段目标、关键结论与决策、重要约束/状态、未决事项与对话记录索引；"
                "不要寒暄，不要编造。"},
            {"role": "user", "content": text},
        ]
        started = time.monotonic()
        kwargs: dict = {"messages": messages}
        if max_tokens is not None:
            kwargs["max_tokens"] = int(max_tokens)
        ai = await hub.get("default").chat(**kwargs)
        ctx = current_ctx.get()
        if ctx is not None and getattr(ctx, "observer", None) is not None:
            try:
                await ctx.observer.record_usage(
                    ctx, purpose="summarize",
                    model=hub.get_model_version("default") or "default",
                    usage=extract_usage(ai),
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
            except Exception as e:
                logger.warning("agent observation failed: %s", e)
        return _chunk_text(ai)

    return summarize


# 默认助手固定 ID(uuid5 确定性生成):代码与 agent_definitions 种子行共用同一值,
# MemoryExtractor 的 scope→memory_id 映射只认表内角色,没有它"默认助手"相关的
# fact 与会话小结会因 unknown scope 被丢弃(memory.py:_parse_facts)。
DEFAULT_ASSISTANT_ID = str(
    uuid.uuid5(uuid.NAMESPACE_URL, "newsradar/default-assistant"))


def default_assistant_definition() -> AgentDefinition:
    """聊天室默认助手的角色定义:无角色个性/全量工具/角色级长期记忆。

    固定 ID 使记忆归自己名下(与角色约定一致);全局用户画像(__user__)
    仍被所有 agent 共享,故跨会话小结与相关记忆检索均成立。
    """
    return AgentDefinition(
        id=DEFAULT_ASSISTANT_ID, name="默认助手", system_prompt="",
        tools=None, knowledge_id=None, memory_type="long",
    )


# spec frontmatter 的 times 时刻格式（HH:MM，24 小时制）
_SPEC_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# default agent 的自动化任务 spec（start 时解析并缓存，改文件重启生效）
_MAIN_TASK_SPEC_PATH = Path(__file__).parent / "weixin_report.md"


def parse_task_spec_file(path: Path, models: dict) -> "AgentTaskSpec | None":
    """解析 spec 文件（YAML frontmatter + 多行指令正文）为 ``AgentTaskSpec``。

    文件缺失或 ``enabled: false`` 返回 None（操作员据此安全停用）；
    frontmatter 非法、times 非 HH:MM 或 model 不在档位表 → ValueError。
    """
    path = Path(path)
    if not path.exists():
        logger.info("任务 spec 文件缺失，跳过装配: %s", path)
        return None
    text = path.read_text(encoding="utf-8")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise ValueError(f"任务 spec 缺少 YAML frontmatter: {path}")
    meta = yaml.safe_load(parts[1]) or {}
    if not isinstance(meta, dict):
        raise ValueError(f"任务 spec frontmatter 必须是映射: {path}")
    if not meta.get("enabled", True):
        return None

    times = meta.get("times", [])
    if not isinstance(times, list):
        times = [times]
    times = [str(t).strip() for t in times if str(t).strip()]
    if not times:
        raise ValueError(f"任务 spec times 为空: {path}")
    for t in times:
        if not _SPEC_TIME_RE.match(t):
            raise ValueError(
                f"任务 spec times 含非法时刻 {t!r}（须为 HH:MM，如 \"09:00\"）")

    model = str(meta.get("model", "quick"))
    if model not in models:
        raise ValueError(
            f"任务 spec model={model!r} 不是 agent.models 已有档位"
            f"（可选: {', '.join(models)}）")

    from .data import AgentTaskSpec

    return AgentTaskSpec(
        name=str(meta.get("name") or path.stem),
        times=times,
        instruction=parts[2].strip(),
        weekdays_only=bool(meta.get("weekdays_only", True)),
        model=model,
    )


class AgentFactory:
    """从 :class:`AgentDefinition` 组装 :class:`DefaultAgent` 实例。

    将数据层（DB 中的角色定义）与运行时层（DefaultAgent 实例）
    连接起来。解析工具、知识库等依赖，一键构建可运行的 Agent。

    Args:
        models_config: 模型配置 dict（``config["agent"]["models"]``）。
        db: ``PostgreSQL`` 实例，用于知识库查询与记忆存储。
        registry: 全局工具注册表（``Registry``）；``None`` 时自建内置工具表。
        mcp_cfg: ``config["mcp_server"]``，``start()`` 时按它注册新闻 MCP 工具。
        mcp_weixin_cfg: ``config["mcp_weixin"]``，``start()`` 时注册微信推送工具。
        top_k: 知识库检索返回片段数，默认 5。
        window_size: 记忆加载窗口(最近 N 条)，默认 20。
    """

    def __init__(
        self,
        models_config: dict,
        db,
        registry: Registry | None = None,
        *,
        mcp_cfg: dict | None = None,
        mcp_weixin_cfg: dict | None = None,
        base_prompt: str = "",
        top_k: int = 5,
        window_size: int = 20,
        max_context_tokens: int = 128000,
        compress_threshold: float = 0.7,
        compress_target: float = 0.5,
        min_window: int = 2,
        timezone: str | None = None,
        dialog_history=None,
        user_id: str = "owner",
        facts_config: dict | None = None,
        retrieval_config: dict | None = None,
        session_handover_config: dict | None = None,
        extraction_config: dict | None = None,
        context_config: dict | None = None,
    ):
        self._models_config = models_config
        self._context_config = context_config or {}
        self._db = db
        self.dialog_history = dialog_history
        self._user_id = user_id or "owner"
        self._facts_cfg = facts_config or {}
        self._retrieval_cfg = retrieval_config or {}
        self._handover_cfg = session_handover_config or {}
        self._extraction_cfg = extraction_config or {}
        self._registry = registry if registry is not None else setup_builtin_tools()
        self._mcp_cfg = mcp_cfg
        self._mcp_weixin_cfg = mcp_weixin_cfg
        # start() 建立并保留的共享连接,close() 逐个释放
        self._mcp_clients: list[MCPClient] = []
        self._base_prompt = base_prompt
        self._top_k = top_k
        self._window_size = window_size
        self._max_context_tokens = max_context_tokens
        self._compress_threshold = compress_threshold
        self._compress_target = compress_target
        self._min_window = min_window
        # agent 内部定时任务（build 时按 defn.tasks 装配，start_task_runners 拉起）
        self._timezone = timezone
        self._main_task_specs: list = []  # start() 解析并缓存，rebuild 不重读文件
        self._task_runners: list = []
        self._runner_tasks: list[asyncio.Task] = []
        # P2 layered context: budget, active view, async compactor.
        self._observer = UsageObserver(db)
        budget_input = {
            "context": self._context_config,
            "agent": {"models": self._models_config},
        }
        self._budgets: dict[str, BudgetConfig] = {
            alias: BudgetConfig.from_config(budget_input, alias)
            for alias in self._models_config
        }
        if "default" not in self._budgets:
            self._budgets["default"] = BudgetConfig.from_config(budget_input)
        self.budget = self._budgets["default"]
        self.token_counter = TokenCounter()
        self.active_context = ActiveContext(
            db, self.budget, self.token_counter)
        self.compactor = Compactor(
            db, self.budget,
            _build_block_summarizer(ModelHub(self._models_config)),
            self.active_context, self.token_counter,
            observer=self._observer,
        )
        # 记忆/知识库共用的 embedding 客户端（无 key 时为 None → 词面兜底）
        self._embedding_client = self._build_embedding_client()
        # retrieval 独立 embedding 客户端（与知识库客户端分离）
        self._retrieval_embedding = self._build_retrieval_embedding_client()
        self.fact_service = FactService(
            db,
            max_tokens=int(self._facts_cfg.get("max_tokens", 3000)),
            conflict_threshold=int(self._facts_cfg.get(
                "consolidate_conflict_threshold", 3)),
            interval_hours=int(self._facts_cfg.get(
                "consolidate_interval_hours", 24)),
            llm_chat=_make_llm_chat(models_config),
            observer=self._observer,
        )
        self.retrieval_service = RetrievalService(
            db, embedding=self._retrieval_embedding,
            allow_main_session_read=bool(self._retrieval_cfg.get(
                "allow_main_session_read", False)),
            chunk_max_tokens=int(self._retrieval_cfg.get(
                "chunk_max_tokens", 800)),
            snippet_max_tokens=int(self._retrieval_cfg.get(
                "snippet_max_tokens", 120)),
            read_max_tokens=int(self._retrieval_cfg.get(
                "read_max_tokens", 8000)),
            dialog_history=self.dialog_history,
            rrf_k=int(self._retrieval_cfg.get("rrf_k", 60)),
            top_k=int(self._retrieval_cfg.get("top_k", 5)),
            backfill_batch_size=int(self._retrieval_cfg.get(
                "backfill_batch_size", 32)),
            observer=self._observer,
        )
        self._register_retrieval_tools()
        # web 层经 app.state.agent_factory.memory_extractor 消费
        self.memory_extractor = MemoryExtractor(
            db, models_config, embedding=self._retrieval_embedding,
            fact_service=self.fact_service,
            retrieval_service=self.retrieval_service,
            interval_minutes=int(self._extraction_cfg.get(
                "interval_minutes", 5)),
            user_id=self._user_id,
            observer=self._observer,
        )
        # 默认助手常驻包活（daemon 启动 ensure_default_agent 后挂载）：
        # web/微信/推送三端都持有 factory，经这三个属性共享——单一事实源
        self.default_agent: DefaultAgent | None = None
        self.default_session_id: int = 0
        self.default_lock: asyncio.Lock = asyncio.Lock()

    def _build_embedding_client(self):
        """按 ``KNOWLEDGE_EMBEDDING_*`` 构造 embedding 客户端；未配置返回 None。"""
        api_key = os.environ.get("KNOWLEDGE_EMBEDDING_API_KEY", "")
        if not api_key:
            return None
        from agent.knowledge import EmbeddingClient

        return EmbeddingClient(
            api_key=api_key,
            base_url=os.environ.get("KNOWLEDGE_EMBEDDING_BASE_URL", ""),
            model=os.environ.get("KNOWLEDGE_EMBEDDING_MODEL", "text-embedding-3-small"),
        )


    def _build_retrieval_embedding_client(self):
        """Construct the opt-in retrieval embedding client; None if unusable."""
        if not bool(self._retrieval_cfg.get("embedding_enabled", False)):
            return None
        from storage.postgres import KNOWLEDGE_EMBEDDING_DIM

        raw_dim = self._retrieval_cfg.get("embedding_dim")
        try:
            dim = int(raw_dim) if raw_dim is not None else int(
                KNOWLEDGE_EMBEDDING_DIM)
        except (TypeError, ValueError):
            dim = int(KNOWLEDGE_EMBEDDING_DIM)
        if dim != int(KNOWLEDGE_EMBEDDING_DIM):
            logger.warning(
                "retrieval embedding disabled: configured dimension %s != "
                "column dimension %s", dim, KNOWLEDGE_EMBEDDING_DIM)
            return None
        provider = str(
            self._retrieval_cfg.get("embedding_provider",
                                    "openai_compatible")
            or "openai_compatible").strip().lower()
        if provider not in ("ollama", "openai_compatible"):
            provider = "openai_compatible"
        base_url = str(
            self._retrieval_cfg.get("embedding_base_url", "") or "")
        api_key = str(
            self._retrieval_cfg.get("embedding_api_key", "") or "")
        model = str(
            self._retrieval_cfg.get("embedding_model", "") or "")
        if provider == "ollama":
            base_url = base_url or "http://127.0.0.1:11434/v1"
            api_key = api_key or "ollama"
        elif not api_key:
            logger.warning(
                "retrieval embedding disabled: openai_compatible provider "
                "requires embedding_api_key")
            return None
        from agent.knowledge import EmbeddingClient

        return EmbeddingClient(
            api_key=api_key,
            base_url=base_url,
            model=model or "text-embedding-3-small",
        )

    @property
    def embedding(self):
        """共享 embedding 客户端（daemon 提炼任务复用；未配置为 None）。"""
        return self._embedding_client

    async def start(self) -> None:
        """建立工厂共享的运行时资源:种子默认助手 + 按需注册 MCP 工具。

        Raises:
            RuntimeError: MCP 已启用但工具注册重试耗尽 —— 不得静默降级为
                无 MCP 工具的 daemon(角色 agent 会因此退化成 DSML 纯文本)。
        """
        await asyncio.to_thread(self._seed_default_assistant)
        if self.dialog_history is not None:
            await self.dialog_history.replay_outbox()
            await self.dialog_history.reconcile_interrupted_turns()
        try:
            await migrate_legacy_memories(
                self._db, self.fact_service, self.retrieval_service)
        except Exception:
            logger.exception("legacy agent_memories migration failed")
        self.memory_extractor.start_timer()
        spec = parse_task_spec_file(_MAIN_TASK_SPEC_PATH, self._models_config)
        self._main_task_specs = [spec] if spec is not None else []
        for cfg, label in ((self._mcp_cfg, "MCP"),
                           (self._mcp_weixin_cfg, "微信 MCP")):
            if not cfg or not cfg.get("enabled"):
                continue
            client = await _register_mcp_tools(self._registry, cfg)
            if client is None:
                raise RuntimeError(f"{label} 工具注册失败: 3 次尝试仍失败")
            self._mcp_clients.append(client)

    def _register_retrieval_tools(self) -> None:
        existing = set(self._registry.list_tools())
        for tool in build_retrieval_tools(self.retrieval_service):
            name = tool.get_def().name
            if name not in existing:
                self._registry.add_tool(tool)
                existing.add(name)

    def _attach_retrieval_tools(self, tools: Registry) -> None:
        existing = set(tools.list_tools())
        for name in ("search_history", "read_history"):
            if name in existing:
                continue
            tool = self._registry.get_tool(name)
            if tool is not None:
                tools.add_tool(tool)

    async def close(self) -> None:
        """关闭共享 MCP 连接(幂等;失败只记录,不抛)。

        释放客户端会让其长期 owner 任务正常退出,否则 shutdown 的
        gather 会等到超时。子进程由 daemon 的 supervisor 负责。
        """
        await self.memory_extractor.stop_timer()
        await self.compactor.close()
        clients, self._mcp_clients = self._mcp_clients, []
        for client in clients:
            try:
                await client.close()
            except Exception:
                logger.exception("AgentFactory 关闭共享 MCP 连接失败")

    @property
    def registry(self) -> Registry:
        """工厂持有的全局工具注册表（``tools=None`` 的 agent 共享此引用）。"""
        return self._registry

    def budget_for(self, model_name: str) -> BudgetConfig:
        """Return the working-context budget for a model alias."""
        return self._budgets.get(model_name) or self.budget

    def build(self, defn: AgentDefinition) -> DefaultAgent:
        """从角色定义构建可运行的 :class:`DefaultAgent`。

        自动解析工具（从全局 Registry 按名查找）、知识库（从 DB
        查询 ``AgentKnowledge`` -> 构建 ``KnowledgeEngine``），并按
        ``memory_type`` 装配会话级/角色级记忆。所有运行时组件在构造时
        注入 executor，DefaultAgent 只持有引用。

        Args:
            defn: 角色定义（含 system_prompt、tools、knowledge_id 等）。

        Returns:
            已装配的 :class:`DefaultAgent` 实例。
        """
        if defn.id == DEFAULT_ASSISTANT_ID and self._main_task_specs:
            # 缓存启动时解析的 spec：rebuild 不重读文件，运行期改坏不影响归档
            defn = replace(defn, tasks=self._main_task_specs)
        tools = self._resolve_tools(defn.tools)
        self._attach_retrieval_tools(tools)
        knowledge, _kb_namespace = self._resolve_knowledge(defn.knowledge_id)
        brain = ModelHub(self._models_config)
        memory = self._build_memory(defn)
        executor = ReActExecutor(
            brain=brain, memory=memory,
            knowledge=knowledge, tools=tools,
        )

        agent = DefaultAgent(
            config=self._models_config,
            executor=executor,
            memory=memory,
            knowledge=knowledge,
            tools=tools,
            system_prompt=self._full_prompt(defn),
            summarize=_build_summarizer(brain),
            max_context_tokens=self._max_context_tokens,
            compress_threshold=self._compress_threshold,
            compress_target=self._compress_target,
            min_window=self._min_window,
            window_size=self._window_size,
            observer=self._observer,
            active_context=self.active_context,
            compactor=self.compactor,
            working_budget=self.budget,
            budgets=self._budgets,
        )
        if defn.tasks:
            from .tasks import AgentTaskRunner

            registered = {r.spec.name for r in self._task_runners}
            for spec in defn.tasks:
                if spec.name in registered:
                    logger.warning("task runner %r 已注册，跳过重复装配",
                                   spec.name)
                    continue
                self._task_runners.append(
                    AgentTaskRunner(spec, self, self._timezone))
                registered.add(spec.name)
        return agent

    async def start_task_runners(self) -> None:
        """拉起所有已装配的定时任务循环（幂等：仅在未启动时创建任务）。"""
        if self._runner_tasks:
            return
        for runner in self._task_runners:
            print(f"[TaskRunner/{runner.spec.name}] daily at "
                  f"{', '.join(runner.spec.times)}")
        self._runner_tasks = [
            asyncio.create_task(runner.start(),
                                 name=f"task_{runner.spec.name}")
            for runner in self._task_runners]

    async def stop_task_runners(self) -> None:
        """停掉全部定时任务循环并取消在跑 fire（freeze/rebuild/shutdown 用）。"""
        for runner in self._task_runners:
            await runner.stop()
        for task in self._runner_tasks:
            if not task.done():
                task.cancel()
        if self._runner_tasks:
            await asyncio.gather(*self._runner_tasks,
                                  return_exceptions=True)
        self._runner_tasks = []

    def _seed_default_assistant(self) -> None:
        """把默认助手种进 ``agent_definitions``(幂等,启动时调用)。

        提炼器的 scope 映射只认表内角色;没有这行,LLM 归给"默认助手"的
        fact 与会话小结都会被当 unknown scope 丢弃。失败只告警降级,
        不阻塞启动(影响面仅限记忆归属)。
        """
        try:
            if self._db.get_agent_definition(DEFAULT_ASSISTANT_ID) is None:
                self._db.create_agent_definition(default_assistant_definition())
        except Exception:
            logger.exception("默认助手种子行写入失败;记忆提炼将无法归属默认助手")

    def _build_memory(self, defn: AgentDefinition) -> Memory:
        """装配记忆模块：两种类型都只注入 canonical facts，历史按需检索。"""
        if defn.memory_type == "short":
            return ShortTermMemory(
                self._db, window_size=self._window_size,
                agent_id=defn.id or "0",
                dialog_history=self.dialog_history, user_id=self._user_id,
                fact_service=self.fact_service,
            )
        return LongTermMemory(
            self._db, memory_id=defn.id, window_size=self._window_size,
            agent_id=defn.id, dialog_history=self.dialog_history,
            user_id=self._user_id, fact_service=self.fact_service,
        )

    def _full_prompt(self, defn: AgentDefinition) -> str:
        """拼接基座提示词与角色个性；任一侧为空时只用另一侧。"""
        if not self._base_prompt:
            return defn.system_prompt
        if not defn.system_prompt:
            return self._base_prompt
        return f"{self._base_prompt}\n\n{defn.system_prompt}"

    def _resolve_tools(self, tool_names: list[str] | None) -> Registry:
        """从全局注册表按名解析工具，创建子注册表。

        ``None`` 表示使用全部工具，直接返回全局 registry 同一对象
        （executor 只读，不拷贝）。未知工具名静默跳过（不阻断构建）。
        """
        if tool_names is None:
            return self._registry
        reg = Registry()
        for name in tool_names:
            tool = self._registry.get_tool(name)
            if tool is not None:
                reg.add_tool(tool)
        return reg

    def _resolve_knowledge(
        self, knowledge_id: str | None
    ) -> tuple[KnowledgeEngine | None, str | None]:
        """从 DB 查询知识库定义，构建 :class:`KnowledgeEngine`。

        ``knowledge_id`` 为 ``None`` 或 DB 中未找到时返回 ``(None, None)``。
        否则返回构建好的 ``KnowledgeEngine``（已绑定 ``namespace``）与
        对应 ``AgentKnowledge.namespace``。Embedding 配置从环境变量读取：
        ``KNOWLEDGE_EMBEDDING_API_KEY`` / ``KNOWLEDGE_EMBEDDING_BASE_URL`` /
        ``KNOWLEDGE_EMBEDDING_MODEL``。
        """
        if not knowledge_id:
            return None, None
        kb = self._db.get_agent_knowledge(knowledge_id)
        if not kb:
            return None, None
        from agent.knowledge import KnowledgeEngine, PgVectorKnowledgeStore

        if self._embedding_client is None:
            raise ValueError("EmbeddingClient 需要 api_key")

        engine = KnowledgeEngine(
            store=PgVectorKnowledgeStore(self._db),
            embedding=self._embedding_client,
            top_k=self._top_k,
            namespace=kb.namespace or "",
            # 与 config._load_knowledge_config / storage.postgres 建表维度同一来源
            dim=int(os.environ.get("KNOWLEDGE_EMBEDDING_DIM", "1536")),
        )
        return engine, kb.namespace or None


def load_base_prompt() -> str:
    """读取系统级基座提示词 ``agent/Agent.md``（缺失返回空串）。"""
    path = Path(__file__).parent / "Agent.md"
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8").strip()
    print("[Agent] Base prompt loaded from agent/Agent.md.")
    return text


def _make_llm_chat(models_config: dict):
    """Build the consolidation chat closure from the ``default`` model slot."""
    hub = ModelHub(models_config)

    async def chat(messages: list[dict]) -> str:
        ai = await hub.get("default").chat(messages=messages)
        return LLMReply(
            _chunk_text(ai), usage=extract_usage(ai),
            model=hub.get_model_version("default") or "default")

    return chat


async def start_mcp_server(module: str, mcp_cfg: dict) -> subprocess.Popen:
    """启动指定 MCP Server 子进程（SSE），返回子进程句柄。

    Args:
        module: 模块入口，如 ``agent.mcp.news_server``。
        mcp_cfg: 该 server 的配置段，含 host/port/transport。
    """
    # stdout/stderr 无人 drain:用 PIPE 会被子进程写满 64KB 后阻塞,proc.wait()
    # 永不返回。就绪由 TCP 探针判定,管道不承载信号,直接丢弃。
    proc = await asyncio.create_subprocess_exec(
        "python", "-m", module,
        "--transport", mcp_cfg["transport"],
        "--host", mcp_cfg["host"],
        "--port", str(mcp_cfg["port"]),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        await _wait_for_server(mcp_cfg["port"], timeout=10)
    except BaseException:
        # 就绪失败/被取消时子进程尚未交给调用方,必须在这里回收,
        # 否则看门狗的重试会不断泄漏孤儿进程(甚至占住端口阻断恢复)。
        # 清理失败不得掩盖原始异常。
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except BaseException:
            try:
                proc.kill()
            except OSError:
                pass
        raise
    logger.info(
        "MCP Server started (%s mode, http://%s:%s).",
        mcp_cfg["transport"], mcp_cfg["host"], mcp_cfg["port"],
    )
    return proc


async def _wait_for_server(port: int, timeout: float = 10.0) -> None:
    """轮询直到 MCP Server 端口可接受 TCP 连接。"""
    import asyncio

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("localhost", port),
                timeout=2,
            )
            writer.close()
            await writer.wait_closed()
            return
        except (OSError, asyncio.TimeoutError):
            await asyncio.sleep(0.3)
    raise RuntimeError(f"MCP Server 端口 {port} 未在 {timeout}s 内就绪")


async def _create_agent_connector(mcp_cfg: dict):
    """创建到 SSE MCP Server 的客户端连接。

    Args:
        mcp_cfg: ``config["mcp_server"]``
    """
    from .mcp import MCPClient

    base_url = f"http://{mcp_cfg['host']}:{mcp_cfg['port']}"
    session = await MCPClient.connect_sse(base_url)
    return session


async def _register_mcp_tools(registry: Registry, mcp_cfg: dict) -> MCPClient | None:
    """连接到 MCP Server（SSE）并注册其工具到 Registry。

    工厂持有一条共享 SSE 连接,所有 agent 复用;FastMCP 服务端 async
    处理并发请求。

    Returns:
        注册成功的 ``MCPClient``(调用方负责 close());3 次尝试全部失败返回 None。
    """
    for attempt in range(1, 4):
        client: MCPClient | None = None
        try:
            client = await _create_agent_connector(mcp_cfg)
            registry.add_mcp(client, level_map=LEVEL_MAP)
            tool_names = [t["name"] for t in client.get_tools()]
            logger.info(
                "Registered %d MCP tools (attempt %d): %s",
                len(tool_names), attempt, tool_names,
            )
            return client
        except Exception as exc:
            # 连接已建立但后续步骤失败:先关掉,避免每次重试泄漏 owner 任务/连接。
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    logger.exception("关闭失败的 MCP 连接时出错")
            if attempt < 3:
                wait = 1.0 * (2 ** (attempt - 1))
                logger.warning(
                    "MCP register failed (attempt %d/3): %s. Retrying in %.1fs...",
                    attempt, exc, wait, exc_info=True,
                )
                await asyncio.sleep(wait)
            else:
                logger.error(
                    "MCP register failed after 3 attempts: %s", exc,
                    exc_info=True,
                )
    return None

