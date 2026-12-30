"""P2 Task 1: BudgetConfig derivation and TokenCounter."""
import pytest

from agent.context import BudgetConfig, TokenCounter


def test_budget_derives_128k_defaults():
    cfg = {"context": {"working_budget_preset": "128k"},
           "agent": {"models": {"default": {"context_window_tokens": 1_000_000}}}}
    b = BudgetConfig.from_config(cfg)
    assert (b.working_budget_tokens, b.trigger_tokens, b.target_tokens) == (
        128000, 64000, 40000)
    assert b.top_n_turns == 2 and b.top_n_max_tokens == 24000
    assert (b.block_target_tokens, b.block_min_tokens,
            b.summary_max_tokens) == (8000, 4000, 2000)
    assert b.read_max_tokens == 8000


def test_budget_derives_preset_table():
    expected = {
        "96k": (96000, 48000, 18000, 5000, 4000, 33000, 1250),
        "128k": (128000, 64000, 24000, 8000, 4000, 40000, 2000),
        "192k": (192000, 96000, 36000, 13000, 6500, 57000, 3250),
        "256k": (256000, 128000, 48000, 18000, 9000, 74000, 4500),
        "384k": (384000, 192000, 72000, 28000, 14000, 108000, 7000),
    }
    for preset, vals in expected.items():
        b = BudgetConfig.from_config(
            {"context": {"working_budget_preset": preset}})
        assert (b.working_budget_tokens, b.trigger_tokens,
                b.top_n_max_tokens, b.block_target_tokens,
                b.block_min_tokens, b.target_tokens,
                b.summary_max_tokens) == vals


def test_budget_rejects_invalid_preset_and_top_n():
    with pytest.raises(ValueError):
        BudgetConfig.from_config(
            {"context": {"working_budget_preset": "777k"}})
    with pytest.raises(ValueError):
        BudgetConfig.from_config({"context": {"top_n_turns": 0}})
    with pytest.raises(ValueError):
        BudgetConfig.from_config({"context": {"top_n_turns": 4}})


def test_budget_rejects_small_w():
    with pytest.raises(ValueError, match="W_min|96"):
        BudgetConfig.from_config({"context": {"working_budget_tokens": 50000}})
    cfg = {"context": {"working_budget_tokens": 96000},
           "agent": {"models": {"default": {"context_window_tokens": 1_000_000}}}}
    assert BudgetConfig.from_config(cfg).working_budget_tokens == 96000


def test_budget_per_model_override_and_hard_window():
    cfg = {"context": {"working_budget_preset": "128k"},
           "agent": {"models": {"default": {"context_window_tokens": 1_000_000,
                                           "budget": {"top_n_turns": 3}}}}}
    assert BudgetConfig.from_config(cfg).top_n_turns == 3
    cfg["agent"]["models"]["default"]["context_window_tokens"] = 128000
    with pytest.raises(ValueError):
        BudgetConfig.from_config(cfg)


def test_budget_measured_fixed_overhead_and_custom_derived():
    cfg = {"context": {"working_budget_preset": "128k",
                       "trigger_ratio": 0.5,
                       "block_target_tokens": 10000,
                       "summary_max_tokens": 2500}}
    b = BudgetConfig.from_config(cfg, measured_fixed_overhead=9000)
    assert b.fixed_overhead_tokens == 9000
    assert b.block_target_tokens == 10000
    assert b.summary_max_tokens == 2500
    # invalid explicit derived values are rejected
    with pytest.raises(ValueError):
        BudgetConfig.from_config(
            {"context": {"working_budget_preset": "128k",
                         "block_target_tokens": 3000}})
    with pytest.raises(ValueError):
        BudgetConfig.from_config(
            {"context": {"working_budget_preset": "128k",
                         "block_min_tokens": 9000}})


def test_token_counter_deterministic():
    tc = TokenCounter()
    assert tc.estimate_text("hello") == tc.estimate_text("hello")
    assert tc.estimate_text("x" * 400) == 100
    assert tc.estimator_version
    msgs = [{"role": "user", "content": "hello"},
            {"role": "assistant", "content": "world",
             "tool_calls": [{"id": "1", "function": {"name": "t",
                                                      "arguments": "{}"}}]}]
    assert tc.estimate_messages(msgs) >= tc.estimate_text("hello")
    blocks = [{"summary": "阶段摘要"}, {"summary": ""}]
    assert tc.estimate_blocks(blocks) == tc.estimate_text("阶段摘要")


def test_loader_preserves_model_window_and_budget_overrides(tmp_path):
    from config import load_config as _load

    p = tmp_path / "cfg.yaml"
    p.write_text(
        "context:\n"
        "  working_budget_preset: 96k\n"
        "agent:\n"
        "  models:\n"
        "    default:\n"
        "      protocol: openai\n"
        "      model: m\n"
        "      api_key: k\n"
        "      context_window_tokens: 200000\n"
        "      budget:\n"
        "        top_n_turns: 3\n",
        encoding="utf-8",
    )
    cfg = _load(str(p))
    b = BudgetConfig.from_config(cfg)
    assert b.working_budget_tokens == 96000
    assert b.top_n_turns == 3
    assert b.model_window_tokens == 200000


@pytest.fixture
def load_config():
    from config import load_config as _load
    return _load


def test_config_loader_exposes_context_defaults_and_model_window(load_config):
    cfg = load_config()
    assert cfg["context"]["working_budget_preset"] == "128k"
    assert cfg["context"]["top_n_turns"] == 2
    assert cfg["agent"]["models"]["default"]["context_window_tokens"] == 1000000
    b = BudgetConfig.from_config(cfg)
    assert b.working_budget_tokens == 128000


def test_config_yaml_quick_and_deep_have_model_windows_and_reserves():
    from config import load_config

    models = load_config("config/config.yaml")["agent"]["models"]
    for alias in ("default", "quick", "deep"):
        assert models[alias]["context_window_tokens"] == 1_000_000
        assert models[alias]["max_output_tokens"] == 8000
        assert models[alias]["safety_tokens"] == 8000


def test_factory_budget_for_model_alias_overrides():
    from unittest.mock import MagicMock
    from agent.factory import AgentFactory
    from agent.tools import Registry

    models = {
        "default": {"protocol": "openai", "model": "m", "api_key": "k",
                    "context_window_tokens": 1_000_000},
        "quick": {"protocol": "openai", "model": "q", "api_key": "k",
                  "context_window_tokens": 512_000},
        "deep": {"protocol": "openai", "model": "d", "api_key": "k",
                 "context_window_tokens": 2_000_000,
                 "budget": {"working_budget_preset": "192k"}},
    }
    factory = AgentFactory(
        models, MagicMock(), Registry(),
        context_config={"working_budget_preset": "128k"})
    assert factory.budget_for("default").model_window_tokens == 1_000_000
    assert factory.budget_for("quick").model_window_tokens == 512_000
    deep = factory.budget_for("deep")
    assert deep.model_window_tokens == 2_000_000
    assert deep.working_budget_tokens == 192_000
    # unknown alias falls back to default
    assert factory.budget_for("bogus") is factory.budget_for("default")
    assert factory.budget_for("default") is factory.budget
