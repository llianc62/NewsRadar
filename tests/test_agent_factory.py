"""Tests for AgentFactory — build DefaultAgent from AgentDefinition."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from agent.factory import AgentFactory, _register_mcp_tools
from agent.factory import DEFAULT_ASSISTANT_ID, default_assistant_definition
from agent.agent import DefaultAgent
from agent.executor import ReActExecutor
from agent.memory import LongTermMemory, MemoryExtractor, NullMemory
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


def retrieval_embedding_cfg(**overrides) -> dict:
    from storage.postgres import RETRIEVAL_EMBEDDING_DIM

    cfg = {
        "embedding_enabled": True,
        "embedding_provider": "ollama",
        "embedding_model": "retrieval-embed",
        "embedding_base_url": "http://127.0.0.1:11434/v1",
        "embedding_api_key": "ollama",
        "embedding_dim": RETRIEVAL_EMBEDDING_DIM,
    }
    cfg.update(overrides)
    return cfg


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

    def test_mounts_memory_extractor(self):
        """工厂挂载 MemoryExtractor,web 层经 app.state 消费；embedding 受配置门控。"""
        db = MagicMock()
        factory = AgentFactory(_models_cfg(), db, Registry())

        assert isinstance(factory.memory_extractor, MemoryExtractor)
        assert factory.memory_extractor._db is db
        assert factory.memory_extractor._embedding is None
        assert factory.memory_extractor._user_id == "owner"


class TestAgentFactoryStart:
    @pytest.mark.asyncio
    async def test_start_registers_mcp_tools(self, monkeypatch):
        """start():mcp enabled 时注册 MCP 工具并保留客户端;disabled/None 时不注册。"""
        import agent.factory as factory_mod

        calls = []

        class _FakeClient:
            async def close(self):
                pass

        fake_client = _FakeClient()

        async def fake_register(registry, mcp_cfg):
            calls.append((registry, mcp_cfg))
            return fake_client

        monkeypatch.setattr(factory_mod, "_register_mcp_tools", fake_register)

        mcp_cfg = {"enabled": True}
        factory = AgentFactory(_models_cfg(), MagicMock(), Registry(), mcp_cfg=mcp_cfg)
        await factory.start()
        assert len(calls) == 1
        assert calls[0][0] is factory.registry, "必须注册进工厂自己的 registry"
        assert calls[0][1] is mcp_cfg
        assert factory._mcp_clients == [fake_client], "工厂必须保留共享连接以便 close()"

        await AgentFactory(
            _models_cfg(), MagicMock(), Registry(), mcp_cfg={"enabled": False},
        ).start()
        await AgentFactory(
            _models_cfg(), MagicMock(), Registry(), mcp_cfg=None,
        ).start()
        assert len(calls) == 1, "disabled/None 不应触发注册"

    @pytest.mark.asyncio
    async def test_start_raises_when_mcp_registration_fails(self, monkeypatch):
        """注册失败(3 次尝试仍失败)必须显式抛错,不得静默降级为无 MCP 工具的 daemon。"""
        import agent.factory as factory_mod

        async def fake_register(registry, mcp_cfg):
            return None

        monkeypatch.setattr(factory_mod, "_register_mcp_tools", fake_register)

        factory = AgentFactory(
            _models_cfg(), MagicMock(), Registry(), mcp_cfg={"enabled": True},
        )
        with pytest.raises(RuntimeError, match="MCP 工具注册失败"):
            await factory.start()

    @pytest.mark.asyncio
    async def test_close_releases_mcp_client_and_is_idempotent(self):
        """close():关闭并释放共享客户端;重复调用/关闭失败都不抛。"""
        factory = AgentFactory(_models_cfg(), MagicMock(), Registry())

        class _FakeClient:
            def __init__(self):
                self.closed = False

            async def close(self):
                self.closed = True

        client = _FakeClient()
        factory._mcp_clients = [client]
        await factory.close()
        assert client.closed is True
        assert factory._mcp_clients == []

        await factory.close()  # 无客户端 -> no-op

        class _BoomClient:
            async def close(self):
                raise RuntimeError("boom")

        factory._mcp_clients = [_BoomClient()]
        await factory.close()  # 不得抛
        assert factory._mcp_clients == []


@pytest.mark.asyncio
async def test_register_mcp_tools_closes_client_on_post_connect_failure(monkeypatch):
    """连接建立后 add_mcp 失败 -> 必须先关掉该客户端再重试,不泄漏 owner 任务。"""
    import agent.factory as factory_mod

    clients = []

    class _FakeClient:
        def __init__(self):
            self.closed = False

        def get_tools(self):
            return [{"name": "search_news"}]

        async def close(self):
            self.closed = True

    class _FlakyRegistry:
        def __init__(self):
            self.calls = 0

        def add_mcp(self, client, level_map=None, exclude=None):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("add_mcp boom")

    async def fake_connector(mcp_cfg):
        client = _FakeClient()
        clients.append(client)
        return client

    monkeypatch.setattr(factory_mod, "_create_agent_connector", fake_connector)

    result = await factory_mod._register_mcp_tools(_FlakyRegistry(), {"enabled": True})

    assert result is clients[1], "重试成功后返回新客户端"
    assert clients[0].closed is True, "失败的客户端必须被关闭"
    assert clients[1].closed is False


def test_full_prompt_base_only_when_role_empty():
    """角色 system_prompt 为空时只用基座,无尾随分隔符。"""
    factory = AgentFactory(_models_cfg(), MagicMock(), Registry(), base_prompt="# base")
    defn = AgentDefinition(id="a", name="n", system_prompt="")

    assert factory._full_prompt(defn) == "# base"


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
    async def test_build_wires_long_term_memory_and_p2_context(self):
        """build() 装配带 memory_id 的 LongTermMemory 与 P2 budget/ActiveContext/Compactor。"""
        from agent.memory import LongTermMemory

        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(
            models, db, make_registry([]),
            window_size=7, compress_threshold=0.6,
            compress_target=0.4, min_window=1,
        )
        defn = AgentDefinition(
            id="agent-comp", name="Comp Agent", system_prompt="x",
        )

        agent = factory.build(defn)

        assert isinstance(agent.memory, LongTermMemory)
        assert agent.memory._memory_id == defn.id
        assert agent.memory._agent_id == defn.id
        assert agent.memory._fact_service is factory.fact_service
        # P2 上下文组件注入 Agent(→ Context)
        assert agent._active_context is factory.active_context
        assert agent._compactor is factory.compactor
        assert agent._working_budget is factory.budget
        assert factory.budget.working_budget_tokens == 128000
        assert agent._summarize is not None  # legacy summarizer kept compatible
        ctx = await agent._make_ctx("hi", "1", "default")
        assert ctx.active_context is factory.active_context
        assert ctx.compactor is factory.compactor
        assert ctx.working_budget is factory.budget
        assert ctx.max_context_tokens == factory.budget.working_budget_tokens

    def test_short_memory_reads_user_profile_with_embedding(self, monkeypatch):
        """默认助手装配 FactService；embedding 启用时由检索服务持有。"""
        from agent.memory import ShortTermMemory

        monkeypatch.setenv("KNOWLEDGE_EMBEDDING_API_KEY", "sk-embed-test")
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(
            models, db, make_registry([]),
            retrieval_config=retrieval_embedding_cfg(),
        )

        agent = factory.build(AgentDefinition(
            id="", name="默认助手", system_prompt="", memory_type="short",
        ))

        assert isinstance(agent.memory, ShortTermMemory)
        assert agent.memory._fact_service is factory.fact_service
        assert factory.retrieval_service._embedding is not None
        assert factory.retrieval_service._embedding is not factory.embedding
        assert factory.retrieval_service._embedding.model == "retrieval-embed"
        assert factory.memory_extractor._embedding is \
            factory.retrieval_service._embedding
        assert factory.embedding is not None

    def test_long_memory_gets_embedding_client(self, monkeypatch):
        monkeypatch.setenv("KNOWLEDGE_EMBEDDING_API_KEY", "sk-embed-test")
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(
            models, db, make_registry([]),
            retrieval_config=retrieval_embedding_cfg(),
        )

        agent = factory.build(AgentDefinition(
            id="a1", name="角色", system_prompt="x",
        ))

        assert agent.memory._fact_service is factory.fact_service
        assert factory.retrieval_service._embedding is not None
        assert factory.retrieval_service._embedding is not factory.embedding
        assert factory.retrieval_service._embedding.model == "retrieval-embed"

    def test_build_retrieval_embedding_client_returns_none_when_disabled(
        self, monkeypatch,
    ):
        monkeypatch.delenv("KNOWLEDGE_EMBEDDING_API_KEY", raising=False)
        factory = AgentFactory(
            _models_cfg(), MagicMock(), Registry(),
            retrieval_config={"embedding_enabled": False},
        )
        assert factory._build_retrieval_embedding_client() is None

    def test_build_retrieval_embedding_client_uses_ollama_defaults(
        self, monkeypatch,
    ):
        import agent.knowledge as knowledge

        monkeypatch.delenv("KNOWLEDGE_EMBEDDING_API_KEY", raising=False)
        captured: dict = {}

        class _FakeEmbeddingClient:
            def __init__(self, api_key="", base_url="", model=""):
                captured.update(api_key=api_key, base_url=base_url, model=model)
                self.api_key = api_key
                self.base_url = base_url
                self.model = model

        monkeypatch.setattr(knowledge, "EmbeddingClient", _FakeEmbeddingClient)
        factory = AgentFactory(
            _models_cfg(), MagicMock(), Registry(),
            retrieval_config=retrieval_embedding_cfg(embedding_model="bge-m3"),
        )
        captured.clear()
        client = factory._build_retrieval_embedding_client()
        assert isinstance(client, _FakeEmbeddingClient)
        assert captured == {
            "api_key": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "bge-m3",
        }

    def test_build_retrieval_embedding_client_dimension_mismatch_returns_none(
        self, monkeypatch, caplog,
    ):
        import logging

        import agent.knowledge as knowledge
        from storage.postgres import RETRIEVAL_EMBEDDING_DIM

        monkeypatch.delenv("KNOWLEDGE_EMBEDDING_API_KEY", raising=False)

        class _Boom:
            def __init__(self, *a, **k):
                raise AssertionError("dimension mismatch must not build client")

        monkeypatch.setattr(knowledge, "EmbeddingClient", _Boom)
        cfg = retrieval_embedding_cfg(embedding_dim=RETRIEVAL_EMBEDDING_DIM + 1)
        with caplog.at_level(logging.WARNING):
            factory = AgentFactory(
                _models_cfg(), MagicMock(), Registry(), retrieval_config=cfg)
            assert factory._build_retrieval_embedding_client() is None
            assert factory.retrieval_service._embedding is None
        assert any("dimension" in r.getMessage().lower()
                   for r in caplog.records)

    def test_retrieval_dim_accepts_1024_while_knowledge_is_768(
        self, monkeypatch,
    ):
        import agent.knowledge as knowledge
        import storage.postgres as pg

        monkeypatch.delenv("KNOWLEDGE_EMBEDDING_API_KEY", raising=False)
        monkeypatch.setattr(pg, "KNOWLEDGE_EMBEDDING_DIM", 768)
        monkeypatch.setattr(pg, "RETRIEVAL_EMBEDDING_DIM", 1024)

        class _FakeEmbeddingClient:
            def __init__(self, api_key="", base_url="", model=""):
                self.api_key, self.base_url, self.model = api_key, base_url, model

        monkeypatch.setattr(knowledge, "EmbeddingClient", _FakeEmbeddingClient)
        factory = AgentFactory(
            _models_cfg(), MagicMock(), Registry(),
            retrieval_config=retrieval_embedding_cfg(embedding_dim=1024),
        )
        assert isinstance(factory._build_retrieval_embedding_client(),
                          _FakeEmbeddingClient)

    def test_build_retrieval_embedding_client_requires_openai_compatible_key(
        self, monkeypatch,
    ):
        monkeypatch.delenv("KNOWLEDGE_EMBEDDING_API_KEY", raising=False)
        factory = AgentFactory(
            _models_cfg(), MagicMock(), Registry(),
            retrieval_config={
                "embedding_enabled": True,
                "embedding_provider": "openai_compatible",
                "embedding_model": "embed-x",
                "embedding_api_key": "",
            },
        )
        assert factory._build_retrieval_embedding_client() is None
    def test_factory_passes_retrieval_embedding_options(self, monkeypatch):
        monkeypatch.delenv("KNOWLEDGE_EMBEDDING_API_KEY", raising=False)
        factory = AgentFactory(
            _models_cfg(), MagicMock(), Registry(),
            retrieval_config={
                "embedding_enabled": False,
                "rrf_k": 77,
                "top_k": 3,
                "backfill_batch_size": 9,
            },
        )
        assert factory.retrieval_service._embedding is None
        assert factory.retrieval_service.rrf_k == 77
        assert factory.retrieval_service.top_k == 3
        assert factory.retrieval_service.backfill_batch_size == 9
        assert factory.memory_extractor._embedding is None

    def test_retrieval_embedding_gated_by_config_false_even_with_key(
        self, monkeypatch,
    ):
        monkeypatch.setenv("KNOWLEDGE_EMBEDDING_API_KEY", "sk-embed-test")
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(
            models, db, make_registry([]),
            retrieval_config={"embedding_enabled": False},
        )
        # 知识库客户端仍按 env key 构建，但 retrieval 不启用
        assert factory.embedding is not None
        assert factory.retrieval_service._embedding is None
        assert factory.memory_extractor._embedding is None

    def test_retrieval_embedding_enabled_without_key_is_none(self, monkeypatch):
        monkeypatch.delenv("KNOWLEDGE_EMBEDDING_API_KEY", raising=False)
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(
            models, db, make_registry([]),
            retrieval_config={"embedding_enabled": True},
        )
        assert factory.embedding is None
        assert factory.retrieval_service._embedding is None
        assert factory.memory_extractor._embedding is None

    def test_factory_passes_consolidation_config(self):
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        factory = AgentFactory(
            models, db, Registry(),
            facts_config={
                "max_tokens": 1234,
                "consolidate_conflict_threshold": 5,
                "consolidate_interval_hours": 12,
            },
            user_id="user-7",
        )
        assert factory.fact_service._max_tokens == 1234
        assert factory.fact_service._conflict_threshold == 5
        assert factory.fact_service._interval_hours == 12
        assert factory.memory_extractor._user_id == "user-7"

    def test_embedding_none_without_api_key(self, monkeypatch):
        monkeypatch.delenv("KNOWLEDGE_EMBEDDING_API_KEY", raising=False)
        models = {"default": {"protocol": "openai", "model": "gpt-4o-mini", "api_key": "sk-test"}}
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(models, db, make_registry([]))

        agent = factory.build(AgentDefinition(id="a1", name="角色", system_prompt="x"))

        assert factory.embedding is None
        assert factory.retrieval_service._embedding is None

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
        # P1: 检索工具作为系统工具注入所有普通 agent，不受 defn.tools 白名单影响
        assert set(agent.tools.list_tools()) == {
            "search_history", "read_history"}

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


class TestAgentFactoryTaskRunners:
    """build() 按 defn.tasks 装配 AgentTaskRunner；start/stop 管理循环。"""

    def test_build_assembles_task_runners(self):
        from agent.data import AgentTaskSpec
        from agent.tasks import AgentTaskRunner

        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(_models_cfg(), db, make_registry([]),
                               timezone="Asia/Shanghai")
        spec = AgentTaskSpec(name="weixin-notify", times=["09:00"],
                             instruction="i")
        agent = factory.build(AgentDefinition(
            id="report", name="定时报告", tasks=[spec]))

        assert len(factory._task_runners) == 1
        runner = factory._task_runners[0]
        assert isinstance(runner, AgentTaskRunner)
        assert runner.spec is spec
        assert runner._factory is not None
        assert runner._timezone == "Asia/Shanghai"

    def test_rebuild_skips_duplicate_task_runner_name(self, caplog):
        """同一 defn 连续 build：同名 task 只装一次，并留 warning。"""
        from agent.data import AgentTaskSpec

        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(_models_cfg(), db, make_registry([]))
        defn = AgentDefinition(
            id="report", name="定时报告",
            tasks=[AgentTaskSpec(name="weixin-notify", times=["09:00"],
                                 instruction="i")])

        factory.build(defn)
        factory.build(defn)

        assert len(factory._task_runners) == 1
        assert "weixin-notify" in caplog.text
        assert "已注册" in caplog.text

    def test_distinct_task_names_assemble_separately(self):
        from agent.data import AgentTaskSpec

        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(_models_cfg(), db, make_registry([]))
        factory.build(AgentDefinition(
            id="r1", name="报告一",
            tasks=[AgentTaskSpec(name="task-a", times=["09:00"],
                                 instruction="i")]))
        factory.build(AgentDefinition(
            id="r2", name="报告二",
            tasks=[AgentTaskSpec(name="task-b", times=["10:00"],
                                 instruction="i")]))

        assert [r.spec.name for r in factory._task_runners] == \
            ["task-a", "task-b"]

    def test_build_without_tasks_assembles_nothing(self):
        factory = AgentFactory(_models_cfg(), MagicMock(), make_registry([]))
        factory.build(AgentDefinition(id="a", name="n"))
        assert factory._task_runners == []

    @pytest.mark.asyncio
    async def test_start_then_stop_task_runners(self):
        class _FakeRunner:
            def __init__(self):
                self.spec = SimpleNamespace(name="r", times=["09:00"])
                self.started = False
                self.stopped = False

            async def start(self):
                self.started = True

            async def stop(self):
                self.stopped = True

        runner = _FakeRunner()
        factory = AgentFactory(_models_cfg(), MagicMock(), make_registry([]))
        factory._task_runners = [runner]
        await factory.start_task_runners()
        await asyncio.sleep(0)  # 让任务体跑完
        assert runner.started is True
        # 幂等：重复 start 不创建新任务
        await factory.start_task_runners()
        await factory.stop_task_runners()
        assert runner.stopped is True
        assert factory._runner_tasks == []


@pytest.mark.asyncio
async def test_register_mcp_tools_includes_all_tools():
    """共享 registry 含 get_incremental_news / weixin_notify（排除已删）。"""
    from agent.factory import _register_mcp_tools
    from agent.mcp import MCPClient

    client = MCPClient()
    client._connected = True
    client._tools = [
        {"name": "search_news", "description": "", "inputSchema": {}},
        {"name": "get_incremental_news", "description": "",
         "inputSchema": {}},
        {"name": "weixin_notify", "description": "", "inputSchema": {}},
    ]

    async def fake_connector(mcp_cfg):
        return client

    reg = Registry()
    import agent.factory as factory_mod
    with patch.object(factory_mod, "_create_agent_connector", fake_connector):
        got = await _register_mcp_tools(reg, {"enabled": True})

    assert got is client
    assert {"search_news", "get_incremental_news",
            "weixin_notify"} <= set(reg.list_tools())


def test_weixin_notify_level_is_one():
    from agent.factory import LEVEL_MAP

    assert LEVEL_MAP["weixin_notify"] == 1
    assert LEVEL_MAP["get_incremental_news"] == 2


def test_default_assistant_definition():
    """默认助手定义:固定 ID / 全量工具 / long 记忆 / 无 prompt / 无知识库。"""
    from agent.factory import DEFAULT_ASSISTANT_ID, default_assistant_definition

    d = default_assistant_definition()

    assert d.id == DEFAULT_ASSISTANT_ID and d.tools is None
    assert d.memory_type == "long"
    assert d.system_prompt == "" and d.knowledge_id is None
    # 固定 ID 必须确定性:重启/多进程生成的定义一致,才能与 DB 种子行对上
    assert d.id == default_assistant_definition().id


# ── Backward compatibility tests ────────────────────────────────


class _FakeMCPChild:
    """最小子进程桩:记录 terminate/wait/kill 调用。"""

    def __init__(self):
        self.terminated = False
        self.waited = False
        self.killed = False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    async def wait(self):
        self.waited = True
        return 0


@pytest.mark.asyncio
async def test_start_mcp_server_kills_child_when_server_not_ready(monkeypatch):
    """就绪超时 -> 必须先 terminate 子进程再抛错,不留孤儿进程。"""
    import agent.factory as factory_mod

    child = _FakeMCPChild()
    captured = {}

    async def fake_exec(*args, **kwargs):
        captured["args"] = args
        captured.update(kwargs)
        return child

    async def fake_wait_for_server(port, timeout=10.0):
        raise RuntimeError("port not ready")

    monkeypatch.setattr(factory_mod.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(factory_mod, "_wait_for_server", fake_wait_for_server)

    with pytest.raises(RuntimeError, match="port not ready"):
        await factory_mod.start_mcp_server(
            "agent.mcp.news_server",
            {"transport": "sse", "port": 8001, "host": "localhost"},
        )

    assert child.terminated is True
    assert child.waited is True
    assert child.killed is False
    # 子进程管道无人 drain,必须用 DEVNULL 防缓冲区写满死锁
    assert captured["stdout"] is factory_mod.subprocess.DEVNULL
    assert captured["stderr"] is factory_mod.subprocess.DEVNULL


@pytest.mark.asyncio
async def test_start_mcp_server_keeps_original_error_when_cleanup_fails(monkeypatch):
    """清理失败(子进程已退)不得掩盖原始就绪异常,且仍要尝试 kill。"""

    class _DeadChild(_FakeMCPChild):
        def terminate(self):
            raise OSError("process gone")

        async def wait(self):
            raise OSError("process gone")

    import agent.factory as factory_mod

    child = _DeadChild()

    async def fake_exec(*args, **kwargs):
        return child

    async def fake_wait_for_server(port, timeout=10.0):
        raise RuntimeError("port not ready")

    monkeypatch.setattr(factory_mod.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(factory_mod, "_wait_for_server", fake_wait_for_server)

    with pytest.raises(RuntimeError, match="port not ready"):
        await factory_mod.start_mcp_server(
            "agent.mcp.news_server",
            {"transport": "sse", "port": 8001, "host": "localhost"},
        )

    assert child.killed is True


@pytest.mark.asyncio
async def test_start_mcp_server_passes_host_and_module(monkeypatch):
    """命令行必须带模块名、--host 与实际端口。"""
    import agent.factory as factory_mod

    child = _FakeMCPChild()
    captured = {}

    async def fake_exec(*args, **kwargs):
        captured["args"] = args
        return child

    async def fake_wait_for_server(port, timeout=10.0):
        return None

    monkeypatch.setattr(factory_mod.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(factory_mod, "_wait_for_server", fake_wait_for_server)

    await factory_mod.start_mcp_server(
        "agent.mcp.weixin_server",
        {"transport": "sse", "host": "127.0.0.1", "port": 8002})

    assert captured["args"] == (
        "python", "-m", "agent.mcp.weixin_server",
        "--transport", "sse", "--host", "127.0.0.1", "--port", "8002")


class TestStartRegistersBothServers:
    """start() 按两段 enabled 独立注册；任一失败显式 RuntimeError。"""

    @pytest.mark.asyncio
    async def test_dual_server_registration(self, monkeypatch):
        import agent.factory as factory_mod
        from agent.mcp import MCPClient

        calls = []

        async def fake_register(registry, cfg):
            calls.append(cfg)
            client = MCPClient()
            client._connected = True
            return client

        monkeypatch.setattr(factory_mod, "_register_mcp_tools", fake_register)
        db = MagicMock()
        db.get_agent_definition.return_value = default_assistant_definition()
        factory = AgentFactory(
            _models_cfg(), db, Registry(),
            mcp_cfg={"enabled": True, "host": "127.0.0.1", "port": 8001,
                     "transport": "sse"},
            mcp_weixin_cfg={"enabled": True, "host": "127.0.0.1",
                            "port": 8002, "transport": "sse"},
        )

        await factory.start()

        assert [c["port"] for c in calls] == [8001, 8002]
        assert len(factory._mcp_clients) == 2

    @pytest.mark.asyncio
    async def test_weixin_disabled_skips_its_registration(self, monkeypatch):
        import agent.factory as factory_mod
        from agent.mcp import MCPClient

        calls = []

        async def fake_register(registry, cfg):
            calls.append(cfg)
            client = MCPClient()
            client._connected = True
            return client

        monkeypatch.setattr(factory_mod, "_register_mcp_tools", fake_register)
        db = MagicMock()
        db.get_agent_definition.return_value = default_assistant_definition()
        factory = AgentFactory(
            _models_cfg(), db, Registry(),
            mcp_cfg={"enabled": True, "host": "127.0.0.1", "port": 8001,
                     "transport": "sse"},
            mcp_weixin_cfg={"enabled": False},
        )

        await factory.start()

        assert [c["port"] for c in calls] == [8001]

    @pytest.mark.asyncio
    async def test_register_failure_raises_not_degrades(self, monkeypatch):
        import agent.factory as factory_mod

        async def fake_register(registry, cfg):
            return None

        monkeypatch.setattr(factory_mod, "_register_mcp_tools", fake_register)
        db = MagicMock()
        db.get_agent_definition.return_value = default_assistant_definition()
        factory = AgentFactory(
            _models_cfg(), db, Registry(),
            mcp_cfg={"enabled": True, "host": "127.0.0.1", "port": 8001,
                     "transport": "sse"},
        )

        with pytest.raises(RuntimeError, match="3 次尝试仍失败"):
            await factory.start()


class TestBackwardCompatibility:
    """Verify factory exports after create_agent removal."""

    def test_create_agent_removed(self):
        """create_agent 已删除,统一构建入口是 AgentFactory.build。"""
        import agent as pkg
        import agent.factory as f

        assert not hasattr(f, "create_agent")
        assert not hasattr(pkg, "create_agent")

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


def test_default_assistant_definition_uses_long_memory():
    """默认助手定义走 memory_type='long'(角色级记忆,含跨会话小结)。"""
    from agent.factory import DEFAULT_ASSISTANT_ID, default_assistant_definition

    d = default_assistant_definition()
    assert d.memory_type == "long"
    assert d.id == DEFAULT_ASSISTANT_ID


class TestSeedDefaultAssistant:
    """start() 种子默认助手进 agent_definitions(提炼器 scope 映射只认表内角色)。"""

    @pytest.mark.asyncio
    async def test_start_seeds_when_missing(self):
        db = MagicMock()
        db.get_agent_definition.return_value = None
        factory = AgentFactory(_models_cfg(), db, Registry())
        await factory.start()

        db.get_agent_definition.assert_called_once_with(DEFAULT_ASSISTANT_ID)
        created = db.create_agent_definition.call_args.args[0]
        assert created.id == DEFAULT_ASSISTANT_ID and created.name == "默认助手"

    @pytest.mark.asyncio
    async def test_start_is_idempotent_when_row_exists(self):
        db = MagicMock()
        db.get_agent_definition.return_value = default_assistant_definition()
        factory = AgentFactory(_models_cfg(), db, Registry())
        await factory.start()

        db.create_agent_definition.assert_not_called()

    @pytest.mark.asyncio
    async def test_seed_failure_degrades_without_raising(self):
        db = MagicMock()
        db.get_agent_definition.side_effect = RuntimeError("db down")
        factory = AgentFactory(_models_cfg(), db, Registry())
        await factory.start()  # 只降级告警,不阻塞启动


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


def _e2e_db(this_rows=None, summary=None, facts=None, turns=None) -> MagicMock:
    """Fake db:只提供 Memory.load/save、facts 与 P2 context 查询方法。"""
    db = MagicMock()
    db.get_agent_messages.return_value = this_rows or []
    db.list_completed_turn_messages.return_value = turns or []
    db.list_context_blocks.return_value = []
    db.max_context_block_end.return_value = None
    db.list_active_facts.return_value = facts or []
    db.get_recent_memories.side_effect = lambda memory_id, limit=5, memory_type=None: (
        (summary or []) if memory_type == "summary" else []
    )
    db.search_memories_semantic.return_value = []
    db.get_agent_knowledge.return_value = None
    return db


def _install_stub_brain(agent: DefaultAgent, client: _StubLLM) -> None:
    """把 executor 的 brain 换成桩,避免真实 API 调用。"""
    brain = MagicMock()
    brain.get.return_value = client
    brain.get_model_version.return_value = "test-v1"
    agent.executor._brain = brain


def _models_cfg() -> dict:
    return {
        "default": {"protocol": "openai", "model": "gpt-4o-mini",
                    "api_key": "sk-test"},
        # 真实 weixin_report.md 的 model 档位（start() 会解析该文件）
        "distill": {"protocol": "openai", "model": "gpt-4o-mini",
                    "api_key": "sk-test"},
    }


@pytest.mark.asyncio
async def test_role_agent_full_chain():
    """角色 agent 全链路:build -> activate -> chat_stream,只注入 canonical facts。"""
    db = _e2e_db(
        this_rows=[
            {"role": "user", "content": "本会话问题"},
            {"role": "assistant", "content": "本会话回答"},
        ],
        summary=[{
            "memory_type": "summary",
            "content": "旧会话小结：用户在问白酒。",
        }],
        facts=[
            {"fact_id": "f1", "scope": "__user__", "content": "用户偏好价值投资"},
            {"fact_id": "f2", "scope": "agent-9", "content": "巴菲特偏好价值投资"},
        ],
        turns=[
            {"id": 101, "session_id": 5, "turn_id": 1, "role": "user",
             "content": "本会话问题", "agent_id": "0", "tool_calls": None,
             "tool_call_id": None, "tool_name": None, "reasoning": None},
            {"id": 102, "session_id": 5, "turn_id": 1, "role": "assistant",
             "content": "本会话回答", "agent_id": "0", "tool_calls": None,
             "tool_call_id": None, "tool_name": None, "reasoning": None},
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
    # P2: memory.load 不把历史灌进 ctx.messages；视图由 DB Top N/块重建
    assert agent._ctx.messages == []
    assert agent._ctx.active_context is factory.active_context
    view = await agent.executor._build_llm_messages(agent._ctx)
    view_contents = [str(m.get("content") or "") for m in view]
    assert "本会话问题" in view_contents and "本会话回答" in view_contents
    assert all("旧会话" not in c for c in view_contents)
    assert all("上一会话" not in c for c in view_contents)

    # activate 时注入 global + role facts（旧用户画像/相关记忆块不再出现）
    facts_blocks = [b for b in agent._ctx.memories if b.source == "facts"]
    assert len(facts_blocks) == 1
    assert facts_blocks[0].order == 5
    assert "用户偏好价值投资" in facts_blocks[0].content
    assert "巴菲特偏好价值投资" in facts_blocks[0].content
    assert facts_blocks[0].content.index("用户偏好价值投资") < \
        facts_blocks[0].content.index("巴菲特偏好价值投资")
    assert not any(b.title == "相关记忆" for b in agent._ctx.memories)

    async for _ in agent.chat_stream("你好"):
        pass

    # assistant 落库带真实 agent_id;user 由 web 层落库,不在此
    calls = db.save_agent_message.call_args_list
    assert calls
    assert all(c.args[1] == "assistant" for c in calls)
    assert calls[-1].args[0] == 5
    assert calls[-1].kwargs.get("agent_id") == "agent-9"
    assert calls[-1].args[2] == client.reply

    # LLM 首条 system 是基座 + 角色拼接,并含 facts 块
    assert client.last_messages[0]["role"] == "system"
    assert "# 基座提示" in client.last_messages[0]["content"]
    assert "你是巴菲特" in client.last_messages[0]["content"]
    assert any(
        m["role"] == "system" and "长期事实" in m["content"]
        and "用户偏好价值投资" in m["content"]
        for m in client.last_messages
    )
    assert not any(
        m["role"] == "system" and "相关记忆" in m["content"]
        for m in client.last_messages
    )


@pytest.mark.asyncio
async def test_role_agent_prior_session_summary_not_injected():
    """上一会话小结已降级为可检索索引，不再默认注入 LLM。"""
    db = _e2e_db(
        this_rows=[],
        summary=[{
            "memory_type": "summary",
            "content": "上一会话询问白酒板块，计划持续跟踪龙头。",
        }],
    )
    factory = AgentFactory(_models_cfg(), db, Registry(), base_prompt="# 基座提示")
    defn = AgentDefinition(id="agent-9", name="巴菲特", system_prompt="你是巴菲特")
    agent = factory.build(defn)

    await agent.activate("5")

    assert agent._ctx.messages == []
    msgs = await agent.executor._build_llm_messages(agent._ctx)
    assert not any(
        m["role"] == "system" and "上一会话小结" in m["content"]
        for m in msgs
    )
    # 旧表读取不再发生
    db.get_recent_memories.assert_not_called()

# ── spec 文件解析（Task 1） ─────────────────────────────────────


class TestParseTaskSpecFile:
    """agent/weixin_report.md 式 spec：frontmatter + 多行指令正文。"""

    def _write(self, tmp_path, body: str = "", front: str | None = None):
        front = front if front is not None else (
            "name: weixin-report\n"
            "enabled: true\n"
            'times: ["09:00", "12:00", "20:00"]\n'
            "weekdays_only: true\n"
            "model: distill\n"
        )
        f = tmp_path / "weixin_report.md"
        f.write_text(f"---\n{front}---\n{body}", encoding="utf-8")
        return f

    def test_parse_task_spec_file_full(self, tmp_path):
        from agent.factory import parse_task_spec_file

        body = (
            "执行微信定时推送（{label}）：时间窗 {start} – {end}。\n"
            "调用 get_incremental_news 后用 weixin_notify 推送。\n"
            '示例 {"a": 1} 花括号原样保留。\n'
        )
        spec = parse_task_spec_file(
            self._write(tmp_path, body), {"distill": {}, "quick": {}})
        assert spec.name == "weixin-report"
        assert spec.times == ["09:00", "12:00", "20:00"]
        assert spec.weekdays_only is True
        assert spec.model == "distill"
        assert '示例 {"a": 1}' in spec.instruction
        assert spec.session_title == "定时报告"  # 死字段，走 dataclass 默认

    def test_parse_task_spec_file_missing_returns_none(self, tmp_path):
        from agent.factory import parse_task_spec_file

        assert parse_task_spec_file(
            tmp_path / "nope.md", {"distill": {}}) is None

    def test_parse_task_spec_file_disabled_returns_none(self, tmp_path):
        from agent.factory import parse_task_spec_file

        f = self._write(
            tmp_path, "正文\n",
            front="name: x\nenabled: false\ntimes: [\"09:00\"]\nmodel: distill\n")
        assert parse_task_spec_file(f, {"distill": {}}) is None

    def test_parse_task_spec_file_bad_times_raises(self, tmp_path):
        from agent.factory import parse_task_spec_file

        f = self._write(
            tmp_path, "正文\n",
            front="name: x\nenabled: true\ntimes: [\"9:00\"]\nmodel: distill\n")
        with pytest.raises(ValueError, match="times"):
            parse_task_spec_file(f, {"distill": {}})

    def test_parse_task_spec_file_bad_model_raises(self, tmp_path):
        from agent.factory import parse_task_spec_file

        f = self._write(
            tmp_path, "正文\n",
            front="name: x\nenabled: true\ntimes: [\"09:00\"]\nmodel: nope\n")
        with pytest.raises(ValueError, match="model"):
            parse_task_spec_file(f, {"distill": {}})

    def test_parse_task_spec_file_empty_times_raises(self, tmp_path):
        from agent.factory import parse_task_spec_file

        f = self._write(
            tmp_path, "正文\n",
            front="name: x\nenabled: true\ntimes: []\nmodel: distill\n")
        with pytest.raises(ValueError, match="times"):
            parse_task_spec_file(f, {"distill": {}})


# ── factory 装载 spec 到 default agent（Task 3） ────────────────


class TestFactoryMainTaskSpecs:
    """default agent 的定时任务来自 spec 文件，start 时解析缓存。"""

    def _write_spec(self, tmp_path, times="09:00"):
        f = tmp_path / "weixin_report.md"
        f.write_text(
            "---\n"
            "name: weixin-report\n"
            "enabled: true\n"
            f'times: ["{times}"]\n'
            "weekdays_only: true\n"
            "model: default\n"
            "---\n"
            "执行微信定时推送（{label}）：{start} – {end}\n",
            encoding="utf-8")
        return f

    @pytest.mark.asyncio
    async def test_build_default_agent_attaches_spec_tasks(
            self, tmp_path, monkeypatch):
        import agent.factory as factory_mod

        monkeypatch.setattr(
            factory_mod, "_MAIN_TASK_SPEC_PATH", self._write_spec(tmp_path))
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(_models_cfg(), db, make_registry([]))
        await factory.start()

        factory.build(default_assistant_definition())

        assert len(factory._task_runners) == 1
        runner = factory._task_runners[0]
        assert runner.spec.name == "weixin-report"
        assert runner.spec.times == ["09:00"]
        assert runner._factory is factory

    @pytest.mark.asyncio
    async def test_rebuild_uses_cached_specs(self, tmp_path, monkeypatch):
        """start 后改文件再 build 不重读（重启才生效）。"""
        import agent.factory as factory_mod

        path = self._write_spec(tmp_path, times="09:00")
        monkeypatch.setattr(factory_mod, "_MAIN_TASK_SPEC_PATH", path)
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(_models_cfg(), db, make_registry([]))
        await factory.start()

        path.write_text(
            path.read_text(encoding="utf-8").replace("09:00", "20:00"),
            encoding="utf-8")
        monkeypatch.setattr(
            factory_mod, "parse_task_spec_file",
            lambda *a, **k: pytest.fail("rebuild 不应重读 spec 文件"))

        factory.build(default_assistant_definition())  # 不抛即走缓存
        assert factory._task_runners[0].spec.times == ["09:00"]

    @pytest.mark.asyncio
    async def test_non_default_definition_gets_no_tasks(
            self, tmp_path, monkeypatch):
        import agent.factory as factory_mod

        monkeypatch.setattr(
            factory_mod, "_MAIN_TASK_SPEC_PATH", self._write_spec(tmp_path))
        db = MagicMock()
        db.get_agent_knowledge.return_value = None
        factory = AgentFactory(_models_cfg(), db, make_registry([]))
        await factory.start()

        factory.build(AgentDefinition(id="other", name="别人"))

        assert factory._task_runners == []


# ── P0 cold_store wiring ─────────────────────────────────────────


def test_build_passes_cold_store_and_user_id_to_memories():
    cold = object()
    factory = AgentFactory(
        _models_cfg(), MagicMock(), make_registry([]),
        cold_store=cold, user_id="owner-x",
    )
    short_agent = factory.build(AgentDefinition(
        id="", name="s", system_prompt="", memory_type="short"))
    long_agent = factory.build(AgentDefinition(
        id="a1", name="l", system_prompt=""))
    for agent in (short_agent, long_agent):
        assert agent.memory._cold_store is cold
        assert agent.memory.user_id == "owner-x"


@pytest.mark.asyncio
async def test_factory_start_replays_outbox_then_reconciles():
    calls = []

    class _Cold:
        async def replay_outbox(self):
            calls.append("replay")

        async def reconcile_interrupted_turns(self):
            calls.append("reconcile")

    factory = AgentFactory(_models_cfg(), MagicMock(), make_registry([]),
                           cold_store=_Cold())
    await factory.start()
    assert calls == ["replay", "reconcile"]
