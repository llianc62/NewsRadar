from agent.data import (
    AgentConfig,
    AgentDefinition,
    AgentKnowledge,
    AgentTaskSpec,
    Context,
    MemoryBlock,
    Message,
    ToolResult,
    split_turns,
    turn_text,
)


def test_message_has_model_used_and_tool_result():
    msg = Message(role="assistant", content="hi", model_used="gpt-4o-mini-2024")
    assert msg.model_used == "gpt-4o-mini-2024"
    assert msg.tool_result is None


def test_message_no_stop_reason():
    msg = Message(role="assistant")
    assert not hasattr(msg, "stop_reason")


def test_message_tool_with_tool_result():
    tr = ToolResult(name="search", args={"q": "x"})
    msg = Message(role="tool", tool_call_id="c1", name="search", content="r", tool_result=tr)
    assert msg.tool_result is tr


def test_memory_block_defaults():
    mb = MemoryBlock(title="相关记忆", content="text")
    assert mb.source == ""
    assert mb.order == 0


def test_tool_result_defaults():
    tr = ToolResult(name="n", args={})
    assert tr.result == ""
    assert tr.success is True
    assert tr.timing_ms == 0
    assert tr.tool_call_id == ""


def test_agent_config_defaults():
    config = AgentConfig()
    assert config.brain is None
    assert config.executor is None
    assert config.memory is None
    assert config.tools is None
    assert config.knowledge is None
    assert config.system_prompt == ""


def test_agent_definition_defaults():
    definition = AgentDefinition(id="uuid-1", name="Tester")
    assert definition.id == "uuid-1"
    assert definition.name == "Tester"
    assert definition.description == ""
    assert definition.system_prompt == ""
    assert definition.tools == []
    assert definition.knowledge_id is None
    assert definition.memory_type == "long"
    assert definition.metadata == {}
    assert definition.created_at == ""
    assert definition.updated_at == ""


def test_agent_definition_tools_none_allowed():
    d = AgentDefinition(id="x", name="n", tools=None)
    assert d.tools is None


def test_agent_definition_tools_isolation():
    a = AgentDefinition(id="a", name="A", tools=["search"])
    b = AgentDefinition(id="b", name="B")
    assert a.tools == ["search"]
    assert b.tools == []


def test_agent_task_spec_defaults():
    spec = AgentTaskSpec(name="weixin-notify", times=["09:00"],
                         instruction="推送 {label} {start} {end}")
    assert spec.name == "weixin-notify"
    assert spec.times == ["09:00"]
    assert spec.weekdays_only is True
    assert spec.model == "quick"
    assert spec.session_title == "定时报告"


def test_agent_definition_tasks_default_empty():
    d = AgentDefinition(id="uuid-1", name="Tester")
    assert d.tasks == []


def test_agent_definition_with_tasks():
    spec = AgentTaskSpec(name="n", times=["09:00"], instruction="i")
    d = AgentDefinition(id="uuid-2", name="R", tasks=[spec])
    assert d.tasks == [spec]


def test_agent_definition_tasks_isolation():
    spec = AgentTaskSpec(name="n", times=["09:00"], instruction="i")
    a = AgentDefinition(id="a", name="A", tasks=[spec])
    b = AgentDefinition(id="b", name="B")
    assert a.tasks == [spec]
    assert b.tasks == []


def test_agent_knowledge_defaults():
    kb = AgentKnowledge(id="kb-1", name="Macro")
    assert kb.id == "kb-1"
    assert kb.name == "Macro"
    assert kb.description == ""
    assert kb.namespace == ""
    assert kb.created_at == ""
    assert kb.updated_at == ""


def test_context_input_zone():
    ctx = Context(user_input="hi", session_id="s1", system_prompt="sys")
    assert ctx.messages == []
    assert ctx.memories == []


def test_context_execution_zone():
    ctx = Context()
    assert ctx.messages == []
    assert ctx.step_count == 0


def test_context_final_output_from_messages():
    ctx = Context()
    ctx.messages = [
        Message(role="user", content="q"),
        Message(role="assistant", content="answer", model_used="m1"),
    ]
    assert ctx.final_output == "answer"


def test_context_final_output_empty():
    ctx = Context()
    assert ctx.final_output == ""


def test_context_removed_fields():
    ctx = Context()
    assert not hasattr(ctx, "memory_context")
    assert not hasattr(ctx, "knowledge_context")
    assert not hasattr(ctx, "assistant_output")
    assert not hasattr(ctx, "model_used")
    assert not hasattr(ctx, "tool_calls")
    assert not hasattr(ctx, "total_tokens")


def test_split_turns_and_turn_text():
    msgs = [
        Message(role="user", content="q1"),
        Message(role="assistant", tool_calls=[{"id": "1"}]),
        Message(role="tool", tool_call_id="1", content="r1"),
        Message(role="assistant", content="a1"),
        Message(role="user", content="q2"),
        Message(role="assistant", content="a2"),
    ]
    turns = split_turns(msgs)
    assert [t[0].content for t in turns] == ["q1", "q2"]
    assert turn_text(turns[0]) == ("q1", "a1")


def test_split_turns_empty_and_trailing_user():
    assert split_turns([]) == []
    turns = split_turns([Message(role="user", content="q")])
    assert turn_text(turns[0]) == ("q", "")
