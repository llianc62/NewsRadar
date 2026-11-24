"""Tests for AgentFactory — build DefaultAgent from AgentDefinition."""

from __future__ import annotations

import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from agent.factory import AgentFactory, _register_mcp_tools, create_agent
from agent.agent import DefaultAgent
from agent.executor import ReActExecutor
from agent.memory import LongTermMemory, NullMemory
from agent.data import AgentConfig, AgentDefinition, AgentKnowledge, Context
from agent.tools import Registry
from agent.tools.base import BaseTool, ToolDef


# ── helpers ──────────────────────────────────────────────────────


class _FakeTool(BaseTool):
    """Fake tool for testing registry resolution."""

    def __init__(self, name: str, description: str = "", level: int = 1, category: str = "test"):
        self._name = name
        self._description = description
        self._level = level
        self._category = category

    @property
    def category(self) -> str:
        return self._category

    @property
    def level(self) -> int:
        return self._level

    def get_def(self) -> ToolDef:
        return ToolDef(self._name, self._description, level=self._level)

    async def execute(self, **kwargs):
        return f"fake:{self._name}"


def make_registry(tool_names: list[str]) -> Registry:
    """Create a Registry pre-populated with fake tools."""
    reg = Registry()
    for name in tool_names:
        reg.add_tool(_FakeTool(name, f"Desc of {name}"))
    return reg


def make_ai(content="", tool_calls=None):
    """Create an AIMessage-like object for executor tests."""
    tcs = []
    for tc in (tool_calls or []):
        tcs.append({
            "name": tc["name"],
            "args": tc.get("args", {}),
            "id": tc.get("id", ""),
            "type": "tool_call",
        })
    return AIMessage(content=content, tool_calls=tcs)


@pytest.fixture
def mock_brain():
    """Mock ModelHub for executor tests.

    Self-referential: brain.get() returns brain itself, so brain.chat
    is the client chat method.
    """
    brain = MagicMock()
    brain.get.return_value = brain
    brain.get_model_version.return_value = "test-model-v1"
    brain.chat = AsyncMock(return_value=make_ai(content="", tool_calls=[]))
    return brain


# ── AgentFactory tests ───────────────────────────────────────────


class TestAgentFactoryInit:
    def test_init_stores_dependencies(self):
        """AgentFactory stores models_config, db, registry."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        reg = Registry()

        factory = AgentFactory(models, db, reg)

        assert factory._models_config is models
        assert factory._db is db
        assert factory._registry is reg


class TestAgentFactoryResolveTools:
    def test_resolves_registered_tools(self):
        """_resolve_tools creates a new Registry with tools found in the global registry."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        global_reg = make_registry(["search_news", "get_current_time", "calculator"])
        db = MagicMock()
        factory = AgentFactory(models, db, global_reg)

        tool_reg = factory._resolve_tools(["search_news", "calculator"])

        assert isinstance(tool_reg, Registry)
        assert "search_news" in tool_reg.list_tools()
        assert "calculator" in tool_reg.list_tools()
        assert "get_current_time" not in tool_reg.list_tools()

    def test_skips_unknown_tools(self):
        """_resolve_tools silently skips tool names not in the global registry."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        global_reg = make_registry(["search_news"])
        db = MagicMock()
        factory = AgentFactory(models, db, global_reg)

        tool_reg = factory._resolve_tools(["unknown_tool", "search_news"])

        assert "search_news" in tool_reg.list_tools()
        assert "unknown_tool" not in tool_reg.list_tools()

    def test_empty_tool_list_returns_empty_registry(self):
        """_resolve_tools with empty list returns empty Registry."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        global_reg = make_registry(["search_news"])
        db = MagicMock()
        factory = AgentFactory(models, db, global_reg)

        tool_reg = factory._resolve_tools([])

        assert tool_reg.list_tools() == []

    def test_resolve_tools_none_returns_all(self):
        """tools=None -> 返回全局 registry 同一对象(共享引用,不拷贝)。"""
        global_reg = make_registry(["a", "b"])
        factory = AgentFactory(_models_cfg(), MagicMock(), global_reg)

        assert factory._resolve_tools(None) is global_reg


class TestAgentFactoryResolveKnowledge:
    def test_returns_none_when_no_knowledge_id(self):
        """_resolve_knowledge returns None when knowledge_id is None."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        factory = AgentFactory(models, db, Registry())

        result = factory._resolve_knowledge(None)

        assert result == (None, None)

    def test_returns_none_when_kb_not_found(self):
        """_resolve_knowledge returns None when DB returns None for knowledge_id."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(models, db, Registry())

        result = factory._resolve_knowledge("nonexistent-id")

        assert result == (None, None)
        db.get_agent_knowledge.assert_called_once_with("nonexistent-id")

    def test_creates_knowledge_engine_when_kb_found(self):
        """_resolve_knowledge creates KnowledgeEngine when KB exists in DB."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        kb = AgentKnowledge(
            id="kb-1",
            name="Test KB",
            namespace="kb_test",
        )
        db.get_agent_knowledge.return_value = kb

        with patch.dict(os.environ, {
            "KNOWLEDGE_EMBEDDING_API_KEY": "sk-embed-test",
            "KNOWLEDGE_EMBEDDING_BASE_URL": "https://embed.example.com",
            "KNOWLEDGE_EMBEDDING_MODEL": "text-embedding-3-large",
        }):
            factory = AgentFactory(models, db, Registry())
            result = factory._resolve_knowledge("kb-1")

        engine, namespace = result
        assert engine is not None
        assert namespace == "kb_test"
        # Verify it's a KnowledgeEngine by checking its attributes
        assert hasattr(engine, "_store")
        assert hasattr(engine, "_embedding")
        assert engine._top_k == 5

    def test_respects_top_k_parameter(self):
        """_resolve_knowledge passes top_k param to KnowledgeEngine."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        kb = AgentKnowledge(id="kb-1", name="Test KB", namespace="kb_test")
        db.get_agent_knowledge.return_value = kb

        with patch.dict(os.environ, {"KNOWLEDGE_EMBEDDING_API_KEY": "sk-embed-test"}):
            factory = AgentFactory(models, db, Registry(), top_k=10)
            result = factory._resolve_knowledge("kb-1")

        engine, namespace = result
        assert engine._top_k == 10
        assert namespace == "kb_test"


class TestAgentFactoryBuild:
    @pytest.mark.asyncio
    async def test_build_wires_long_term_memory_and_compression(self):
        """build() 装配带 memory_id 的 LongTermMemory,压缩参数交给 Agent/Context。"""
        from agent.memory import LongTermMemory

        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(
            models, db, make_registry([]),
            window_size=7, compress_threshold=0.6,
            compress_target=0.4, min_window=1,
            recall_max_chars=1234,
        )
        defn = AgentDefinition(
            id="agent-comp", name="Comp Agent", system_prompt="x",
        )

        agent = factory.build(defn)

        assert isinstance(agent.memory, LongTermMemory)
        assert agent.memory._memory_id == defn.id
        assert agent.memory._agent_id == defn.id
        assert agent.memory._recall_max_chars == 1234
        assert agent.memory._window_size == 7
        assert agent.memory._mem_storage._memory_id == defn.id
        # 压缩参数落在 Agent(→ Context)
        assert agent._summarize is not None
        assert agent._compress_threshold == 0.6
        assert agent._compress_target == 0.4
        assert agent._min_window == 1
        assert agent._window_size == 7
        # _make_ctx 是唯一把 Agent 参数接到 Context.compress 的链路
        ctx = await agent._make_ctx("hi", "1", "default")
        assert ctx.summarize is not None
        assert ctx.compress_target == 0.4
        assert ctx.min_window == 1

    def test_build_creates_default_agent(self):
        """build() creates a DefaultAgent from an AgentDefinition."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        global_reg = make_registry(["search_news", "get_current_time"])
        db = MagicMock()
        db.get_agent_knowledge.return_value = None

        factory = AgentFactory(models, db, global_reg)
        defn = AgentDefinition(
            id="agent-1",
            name="Test Agent",
            description="A test agent",
            system_prompt="You are a test agent.",
            tools=["search_news"],
        )

        agent = factory.build(defn)

        assert agent is not None
        assert agent.system_prompt == "You are a test agent."
        assert agent.brain is not None
        assert agent.executor is not None
        assert agent.memory is not None
        assert agent.tools is not None
        assert "search_news" in agent.tools.list_tools()

    def test_build_passes_knowledge_to_agent(self):
        """build() attaches KnowledgeEngine when knowledge_id is valid."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        global_reg = make_registry(["search_news"])
        db = MagicMock()
        kb = AgentKnowledge(id="kb-1", name="Test KB", namespace="kb_test")
        db.get_agent_knowledge.return_value = kb

        with patch.dict(os.environ, {"KNOWLEDGE_EMBEDDING_API_KEY": "sk-embed-test"}):
            factory = AgentFactory(models, db, global_reg)
            defn = AgentDefinition(
                id="agent-1",
                name="KB Agent",
                system_prompt="You have knowledge.",
                tools=["search_news"],
                knowledge_id="kb-1",
            )
            agent = factory.build(defn)

        # DefaultAgent stores knowledge; namespace is bound to KnowledgeEngine
        assert agent is not None
        assert agent._knowledge is not None
        assert agent._knowledge._namespace == "kb_test"

    def test_build_with_no_tools(self):
        """build() works with an AgentDefinition that has no tools."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        global_reg = make_registry(["search_news"])
        db = MagicMock()
        factory = AgentFactory(models, db, global_reg)
        defn = AgentDefinition(
            id="agent-2",
            name="No Tools Agent",
            system_prompt="I have no tools.",
        )

        agent = factory.build(defn)

        assert agent is not None
        assert agent.tools.list_tools() == []

    def test_build_with_multiple_tools(self):
        """build() resolves multiple tools from the global registry."""
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        global_reg = make_registry(["tool_a", "tool_b", "tool_c", "tool_d"])
        db = MagicMock()
        factory = AgentFactory(models, db, global_reg)
        defn = AgentDefinition(
            id="agent-3",
            name="Multi Tool Agent",
            system_prompt="I have many tools.",
            tools=["tool_a", "tool_c", "tool_d"],
        )

        agent = factory.build(defn)

        tools = agent.tools.list_tools()
        assert "tool_a" in tools
        assert "tool_c" in tools
        assert "tool_d" in tools
        assert "tool_b" not in tools

    def test_build_short_memory(self):
        """memory_type='short' -> ShortTermMemory,且 tools=None 复用全局 registry。"""
        from agent.memory import ShortTermMemory

        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(_models_cfg(), db, make_registry([]))
        agent = factory.build(AgentDefinition(
            id="", name="默认助手",
            system_prompt="", tools=None, memory_type="short",
        ))

        assert isinstance(agent.memory, ShortTermMemory)
        assert agent.tools is factory.registry


def test_default_assistant_definition():
    """默认助手定义:无 id / 全量工具 / short 记忆 / 无 prompt / 无知识库。"""
    from agent.factory import default_assistant_definition

    d = default_assistant_definition()

    assert d.id == "" and d.tools is None and d.memory_type == "short"
    assert d.system_prompt == "" and d.knowledge_id is None


# ── Backward compatibility tests ────────────────────────────────


class TestBackwardCompatibility:
    """Verify existing create_agent remains intact."""

    def test_create_agent_signature(self):
        """create_agent is still importable and callable."""
        # Just verify the function exists and is importable
        assert callable(create_agent)

    def test_register_mcp_tools_signature(self):
        """_register_mcp_tools is still importable and callable."""
        assert callable(_register_mcp_tools)


# ── DefaultAgent + executor integration (Task 11) ───────────────


class TestDefaultAgentExecutorIntegration:
    """Verify DefaultAgent delegates to executor.run(ctx) correctly."""

    @pytest.mark.asyncio
    async def test_chat_uses_executor_run(self, mock_brain):
        """DefaultAgent.chat calls executor.run(ctx) and returns AgentResult."""
        mock_brain.chat.return_value = make_ai(content="a", tool_calls=[])
        ex = ReActExecutor(brain=mock_brain, memory=NullMemory())
        agent = DefaultAgent(
            config={"default": {"protocol": "openai", "model": "gpt-4o", "api_key": "sk-test"}},
            executor=ex,
            memory=NullMemory(),
        )
        result = await agent.chat("hi", session_id="s1")
        assert result.content == "a"
        assert isinstance(result.step_count, int)

    @pytest.mark.asyncio
    async def test_chat_stream_uses_executor_run_stream(self, mock_brain):
        """DefaultAgent.chat_stream delegates to executor.run_stream(ctx)."""
        from langchain_core.messages import AIMessageChunk

        mock_brain.chat.return_value = make_ai(content="hello world", tool_calls=[])

        async def _stream(*args, **kwargs):
            for tok in ["hello ", "world"]:
                yield AIMessageChunk(content=tok)

        mock_brain.chat_stream = _stream
        ex = ReActExecutor(brain=mock_brain, memory=NullMemory())
        agent = DefaultAgent(
            config={"default": {"protocol": "openai", "model": "gpt-4o", "api_key": "sk-test"}},
            executor=ex,
            memory=NullMemory(),
        )
        tokens = [t async for t in agent.chat_stream("hi", session_id="s1")]
        assert "".join(tokens).startswith("hello")


# ── create_agent memory_type (Task 3) ───────────────────────────


@pytest.mark.asyncio
async def test_create_agent_memory_type_null():
    """memory_type='null' -> NullMemory(即使传 db)。"""
    from agent.factory import create_agent
    from agent.memory import NullMemory
    agent = await create_agent(
        {"default": {"protocol": "openai", "model": "x", "api_key": "k"}},
        memory_type="null",
        register_mcp=False,
        db=object(),
    )
    assert isinstance(agent.memory, NullMemory)


@pytest.mark.asyncio
async def test_create_agent_long_degrades_to_short(caplog):
    """memory_type='long' 已退役 -> 降级 ShortTermMemory(D8) + warning。"""
    from agent.factory import create_agent
    from agent.memory import LongTermMemory, ShortTermMemory
    with caplog.at_level(logging.WARNING, logger="agent.factory"):
        agent = await create_agent(
            {"default": {"protocol": "openai", "model": "x", "api_key": "k"}},
            memory_type="long",
            register_mcp=False,
            db=object(),
        )
    assert isinstance(agent.memory, ShortTermMemory)
    assert not isinstance(agent.memory, LongTermMemory)
    assert "已退役" in caplog.text


def test_default_assistant_definition_uses_short_memory():
    """源码断言:默认助手角色定义走 memory_type='short'(D2),不用 long。"""
    import inspect
    from agent.factory import default_assistant_definition

    src = inspect.getsource(default_assistant_definition)
    assert 'memory_type="short"' in src
    assert 'memory_type="long"' not in src


# ── create_agent compression wiring (Task 5) ────────────────────


@pytest.mark.asyncio
async def test_create_agent_long_wires_compression():
    """memory_type='long' 降级 short 后,压缩参数仍接到 Agent。"""
    from agent.factory import create_agent
    from agent.memory import ShortTermMemory

    agent = await create_agent(
        {"default": {"protocol": "openai", "model": "x", "api_key": "k"}},
        memory_type="long",
        register_mcp=False,
        mcp_cfg=None,
        db=object(),
        window_size=7,
        compress_threshold=0.6,
        compress_target=0.4,
        min_window=1,
    )
    assert isinstance(agent.memory, ShortTermMemory)
    assert agent._summarize is not None
    assert agent._compress_threshold == 0.6
    assert agent._compress_target == 0.4
    assert agent._min_window == 1


@pytest.mark.asyncio
async def test_create_agent_short_wires_summarize():
    """memory_type='short' 也接 summarize(压缩归 Context,所有类型统一)。"""
    from agent.factory import create_agent

    agent = await create_agent(
        {"default": {"protocol": "openai", "model": "x", "api_key": "k"}},
        memory_type="short",
        register_mcp=False,
        db=object(),
    )
    assert agent._summarize is not None


# ── 角色 agent 端到端回归(Task 8) ───────────────────────────────


class _StubLLM:
    """最小 LLM 客户端桩:不联网,记录收到的 messages。"""

    def __init__(self, reply: str = "从前有一位投资者。"):
        self.reply = reply
        self.last_messages: list[dict] = []

    async def chat(self, messages, tools=None, **kwargs) -> AIMessage:
        self.last_messages = messages
        return AIMessage(content=self.reply)

    async def chat_stream(self, messages, tools=None, **kwargs):
        self.last_messages = messages
        for i in range(0, len(self.reply), 4):
            yield AIMessageChunk(content=self.reply[i:i + 4])


def _e2e_db(this_rows=None, prior_rows=None, facts=None) -> MagicMock:
    """Fake db:只提供 LongTermMemory.load/save 触及的方法。"""
    db = MagicMock()
    db.get_agent_messages.return_value = this_rows or []
    db.get_latest_agent_messages.return_value = prior_rows or []
    db.get_recent_memories.return_value = facts or []
    db.get_agent_knowledge.return_value = None
    return db


def _install_stub_brain(agent: DefaultAgent, client: _StubLLM) -> None:
    """把 executor 的 brain 换成桩,避免真实 API 调用。"""
    brain = MagicMock()
    brain.get.return_value = client
    brain.get_model_version.return_value = "test-v1"
    agent.executor._brain = brain


def _models_cfg() -> dict:
    return {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}


@pytest.mark.asyncio
async def test_role_agent_full_chain():
    """角色 agent 全链路:build -> activate -> chat_stream,跨会话不漏进本会话。"""
    db = _e2e_db(
        this_rows=[
            {"role": "user", "content": "本会话问题"},
            {"role": "assistant", "content": "本会话回答"},
        ],
        prior_rows=[
            {"session_id": 7, "role": "user", "content": "旧会话问题"},
            {"session_id": 7, "role": "assistant", "content": "旧会话回答"},
        ],
    )
    factory = AgentFactory(
        _models_cfg(), db, Registry(), base_prompt="# 基座提示",
    )
    defn = AgentDefinition(
        id="agent-9", name="巴菲特", system_prompt="你是巴菲特",
        tools=[], knowledge_id=None,
    )

    agent = factory.build(defn)

    # 角色记忆 + 压缩能力 + prompt 拼接
    assert isinstance(agent.memory, LongTermMemory)
    assert agent.memory._memory_id == "agent-9"
    assert agent._summarize is not None
    assert agent._ctx is None
    assert "# 基座提示" in agent.system_prompt
    assert "你是巴菲特" in agent.system_prompt

    client = _StubLLM()
    _install_stub_brain(agent, client)

    await agent.activate("5")
    assert agent._ctx.summarize is not None
    # 显示侧只含本会话,上一会话不串入
    assert [c["content"] for c in agent.get_conversation()] == [
        "本会话问题", "本会话回答",
    ]
    assert all("旧会话" not in c["content"] for c in agent.get_conversation())

    # 每轮相关记忆检索经 load_turn 注入(activate 时 user_input 为空,不检索)
    agent.memory._mem_storage.search = AsyncMock(
        return_value=[{"memory_type": "fact", "content": "巴菲特偏好价值投资"}]
    )

    async for _ in agent.chat_stream("你好"):
        pass

    # 本轮检索结果进入 ctx.memories(order=10)
    related = [b for b in agent._ctx.memories if b.title == "相关记忆"]
    assert len(related) == 1
    assert related[0].order == 10
    assert "巴菲特偏好价值投资" in related[0].content

    # assistant 落库带真实 agent_id;user 由 web 层落库,不在此
    calls = db.save_agent_message.call_args_list
    assert calls
    assert all(c.args[1] == "assistant" for c in calls)
    assert calls[-1].args[0] == 5
    assert calls[-1].kwargs.get("agent_id") == "agent-9"
    assert calls[-1].args[2] == client.reply

    # LLM 首条 system 是基座 + 角色拼接,并含本轮相关记忆块
    assert client.last_messages[0]["role"] == "system"
    assert "# 基座提示" in client.last_messages[0]["content"]
    assert "你是巴菲特" in client.last_messages[0]["content"]
    assert any(
        m["role"] == "system" and "相关记忆" in m["content"]
        for m in client.last_messages
    )


@pytest.mark.asyncio
async def test_role_agent_prior_session_recall_e2e():
    """上一会话内容只经 ctx.memories 注入 LLM,ctx.messages 保持纯净。"""
    db = _e2e_db(
        this_rows=[],
        prior_rows=[
            {"session_id": 7, "role": "user", "content": "上一会话问题一"},
            {"session_id": 7, "role": "assistant", "content": "上一会话回答一"},
            {"session_id": 7, "role": "user", "content": "上一会话问题二"},
        ],
    )
    factory = AgentFactory(_models_cfg(), db, Registry(), base_prompt="# 基座提示")
    defn = AgentDefinition(id="agent-9", name="巴菲特", system_prompt="你是巴菲特")
    agent = factory.build(defn)

    await agent.activate("5")

    # 跨会话轮次不得进入 ctx.messages
    assert agent._ctx.messages == []

    msgs = agent.executor._build_llm_messages(agent._ctx)
    recall = [
        m for m in msgs
        if m["role"] == "system" and "上一会话回顾" in m["content"]
    ]
    assert len(recall) == 1
    assert "上一会话问题二" in recall[0]["content"]
    assert "上一会话回答一" in recall[0]["content"]

    # LLM 收到的 user/assistant 消息里没有上一会话原文
    for m in msgs:
        if m["role"] in ("user", "assistant"):
            assert "上一会话" not in m["content"]