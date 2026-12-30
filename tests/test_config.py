"""config.py 回归测试。"""

from config import load_config


def test_crawler_config_exposes_consumed_keys():
    """回归: _load_crawler_config 白名单必须回传消费方读取的 key。

    消费方: main.py(定时周期)、web/settings.py(设置页)、news/crawler.py(WAF 降频/退避)。
    漏回传时 yaml 里改这些值会被静默忽略,永远用默认值。
    """
    cfg = load_config("config/config.yaml")["crawler"]
    for key in ("crawl_circle", "sync_circle",
                "waf_request_interval", "retry_backoff_base_minutes",
                "proxy_bypass_hosts"):
        assert key in cfg, f"crawler 配置缺 {key},yaml 中该项将失效"
    assert "daemon_interval_minutes" not in cfg
    assert "sync_interval_minutes" not in cfg


def test_waf_request_interval_stays_three():
    assert load_config("config/config.yaml")["crawler"]["waf_request_interval"] == 3


def test_retrieval_embedding_defaults_and_nested_override():
    from config import _load_retrieval_config

    raw = {"retrieval": {
        "top_k": 7, "rrf_k": 42, "backfill_batch_size": 9,
        "embedding": {
            "enabled": True, "provider": "ollama",
            "model": "bge-m3", "dim": 1024,
            "base_url": "http://127.0.0.1:11434/v1",
        },
    }}
    cfg = _load_retrieval_config(raw)
    assert cfg["embedding_enabled"] is True
    assert cfg["embedding_provider"] == "ollama"
    assert cfg["embedding_model"] == "bge-m3"
    assert cfg["embedding_dim"] == 1024
    assert cfg["embedding_base_url"] == "http://127.0.0.1:11434/v1"
    assert cfg["embedding_api_key"] == "ollama"
    assert cfg["rrf_k"] == 42 and cfg["top_k"] == 7
    assert cfg["backfill_batch_size"] == 9

    defaults = _load_retrieval_config({})
    assert defaults["embedding_enabled"] is False
    assert defaults["embedding_provider"] == "openai_compatible"
    assert defaults["rrf_k"] == 60 and defaults["top_k"] == 5
    assert defaults["backfill_batch_size"] == 32


def test_retrieval_embedding_legacy_flat_key_still_read():
    from config import _load_retrieval_config

    cfg = _load_retrieval_config(
        {"retrieval": {"embedding_enabled": True, "embedding_model": "old"}})
    assert cfg["embedding_enabled"] is True
    assert cfg["embedding_model"] == "old"
    assert cfg["embedding_provider"] == "openai_compatible"


def test_retrieval_embedding_invalid_provider_falls_back():
    from config import _load_retrieval_config

    cfg = _load_retrieval_config(
        {"retrieval": {"embedding": {"provider": "bogus"}}})
    assert cfg["embedding_provider"] == "openai_compatible"


def test_proxy_bypass_hosts_normalized_and_default(tmp_path):
    from config import load_config
    base = "agent:\n  models:\n    distill:\n      protocol: openai\n      model: m\n      api_key: k\n"
    p = tmp_path / "a.yaml"
    p.write_text(base + "crawler:\n  proxy_bypass_hosts:\n    - ' HTTPS://WWW.CSRC.GOV.CN/path '\n    - 'foo.com:443'\n    - ''\n", encoding="utf-8")
    assert load_config(str(p))["crawler"]["proxy_bypass_hosts"] == ["csrc.gov.cn", "foo.com"]
    p2 = tmp_path / "b.yaml"
    p2.write_text(base, encoding="utf-8")
    assert load_config(str(p2))["crawler"]["proxy_bypass_hosts"] == ["csrc.gov.cn"]


def test_agent_compression_config_defaults():
    """回归: agent 段须暴露压缩参数,否则 yaml 中该项被静默忽略。"""
    cfg = load_config("config/config.yaml")["agent"]
    assert cfg["window_size"] == 20
    assert cfg["max_context_tokens"] == 128000
    assert cfg["compress_threshold"] == 0.7
    assert cfg["compress_target"] == 0.5
    assert cfg["min_window"] == 2


def test_env_file_fills_empty_but_not_set_vars(monkeypatch, tmp_path):
    """shell 导出空串的变量应被 .env 补上;已有非空值保持不变。"""
    from config import _fill_empty_env_from_file

    env_file = tmp_path / ".env"
    env_file.write_text('NO_PROXY="localhost,127.0.0.1"\nKEEP="from_file"\n')
    monkeypatch.setenv("NO_PROXY", "")      # 空串 = 视为未设置
    monkeypatch.setenv("KEEP", "from_shell")
    monkeypatch.delenv("NEVER_SET", raising=False)

    _fill_empty_env_from_file(env_file)

    import os
    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1"
    assert os.environ["KEEP"] == "from_shell"


def test_weixin_defaults_to_owner_only(monkeypatch):
    # 断言 yaml 默认(opt-in);本地 .env 的 WEIXIN_ENABLED=true 属环境覆盖,
    # 固定 env 让测试不依赖开发者本机的 .env
    monkeypatch.setenv("WEIXIN_ENABLED", "false")
    cfg = load_config("config/config.yaml")["weixin"]
    assert cfg["enabled"] is False
    assert cfg["allow_from"] == []
    assert cfg["agent_id"] == ""
    assert cfg["account_file"] == "~/.newsradar/weixin/account.json"
    assert cfg["model"] == "quick"


# ── analyzer.distill.skip_sources ───────────────────────────────

def test_distill_skip_sources_defaults_to_empty_list(tmp_path):
    """回归: distill 归一化必须回传 skip_sources,否则 yaml 中该项被静默忽略。"""
    path = tmp_path / "config.yaml"
    path.write_text(
        "agent:\n"
        "  models:\n"
        "    distill:\n"
        "      protocol: openai\n"
        "      model: deepseek-v4-flash\n"
        "      api_key: \"k\"\n"
        "analyzer:\n"
        "  backend: agent\n"
        "  distill:\n"
        "    max_concurrency: 8\n",
        encoding="utf-8",
    )
    cfg = load_config(str(path))["analyzer"]["distill"]
    assert cfg["skip_sources"] == []


def test_distill_skip_sources_loaded_from_production_yaml():
    cfg = load_config("config/config.yaml")["analyzer"]["distill"]
    assert cfg["skip_sources"] == ["中国新闻网", "观察者网", "爱范儿", "少数派", "稀土掘金"]


# ── mcp_weixin / host 收紧 ──────────────────────────────────────

def _write_config(tmp_path, extra_yaml: str = "", name="config.yaml"):
    """最小可加载 yaml：weixin/mcp_weixin 可控，agent.models 提供一个档位。"""
    path = tmp_path / name
    path.write_text(
        "agent:\n"
        "  models:\n"
        "    distill:\n"
        "      protocol: openai\n"
        "      model: deepseek-v4-flash\n"
        "      api_key: \"k\"\n"
        f"{extra_yaml}",
        encoding="utf-8",
    )
    return path


def test_mcp_weixin_defaults_follow_weixin_enabled(tmp_path, monkeypatch):
    monkeypatch.delenv("WEIXIN_ENABLED", raising=False)
    on = load_config(str(_write_config(
        tmp_path, "weixin:\n  enabled: true\n", "on.yaml")))["mcp_weixin"]
    assert on == {"enabled": True, "transport": "sse",
                  "host": "127.0.0.1", "port": 8002}

    off = load_config(str(_write_config(
        tmp_path, "weixin:\n  enabled: false\n", "off.yaml")))["mcp_weixin"]
    assert off["enabled"] is False


def test_mcp_weixin_explicit_enabled_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("WEIXIN_ENABLED", raising=False)
    cfg = load_config(str(_write_config(tmp_path, (
        "weixin:\n  enabled: true\n"
        "mcp_weixin:\n  enabled: false\n"
    ))))["mcp_weixin"]
    assert cfg["enabled"] is False


def test_mcp_server_host_defaults_localhost(tmp_path, monkeypatch):
    monkeypatch.delenv("WEIXIN_ENABLED", raising=False)
    cfg = load_config(str(_write_config(tmp_path)))
    assert cfg["mcp_server"]["host"] == "127.0.0.1"
    assert cfg["mcp_weixin"]["host"] == "127.0.0.1"


def test_weixin_notifier_section_gone(tmp_path, monkeypatch):
    monkeypatch.delenv("WEIXIN_ENABLED", raising=False)
    cfg = load_config(str(_write_config(
        tmp_path, "weixin:\n  enabled: true\n  notifier:\n    times: []\n")))
    assert "notifier" not in cfg["weixin"]


def test_production_yaml_mcp_sections():
    cfg = load_config("config/config.yaml")
    assert cfg["mcp_server"]["host"] == "127.0.0.1"
    assert cfg["mcp_weixin"]["port"] == 8002
    assert "notifier" not in cfg["weixin"]


# ── analyzer.backend env 覆盖 ────────────────────────────────────

def _write_backend_yaml(tmp_path, backend_line: str, name: str = "b.yaml") -> str:
    path = tmp_path / name
    path.write_text(
        "agent:\n"
        "  models:\n"
        "    distill:\n"
        "      protocol: openai\n"
        "      model: deepseek-v4-flash\n"
        "      api_key: \"k\"\n"
        "analyzer:\n"
        f"{backend_line}",
        encoding="utf-8",
    )
    return str(path)


def test_analyzer_backend_env_overrides_yaml_to_agent(tmp_path, monkeypatch):
    path = _write_backend_yaml(tmp_path, "  backend: jieba\n")
    monkeypatch.setenv("ANALYZER_BACKEND", "agent")
    assert load_config(path)["analyzer"]["backend"] == "agent"


def test_analyzer_backend_env_can_override_yaml_to_jieba(tmp_path, monkeypatch):
    path = _write_backend_yaml(tmp_path, "  backend: agent\n")
    monkeypatch.setenv("ANALYZER_BACKEND", "jieba")
    assert load_config(path)["analyzer"]["backend"] == "jieba"


def test_analyzer_backend_unset_or_blank_falls_back_to_yaml(tmp_path, monkeypatch):
    path = _write_backend_yaml(tmp_path, "  backend: agent\n")
    monkeypatch.delenv("ANALYZER_BACKEND", raising=False)
    assert load_config(path)["analyzer"]["backend"] == "agent"
    monkeypatch.setenv("ANALYZER_BACKEND", "   ")
    assert load_config(path)["analyzer"]["backend"] == "agent"


def test_analyzer_backend_missing_in_yaml_defaults_to_jieba(tmp_path, monkeypatch):
    path = tmp_path / "min.yaml"
    path.write_text(
        "app:\n  timezone: Asia/Shanghai\n"
        "agent:\n  models:\n    distill:\n      protocol: openai\n      model: deepseek-v4-flash\n      api_key: \"k\"\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("ANALYZER_BACKEND", raising=False)
    assert load_config(str(path))["analyzer"]["backend"] == "jieba"


def test_production_yaml_analyzer_backend_defaults_to_jieba(monkeypatch):
    monkeypatch.delenv("ANALYZER_BACKEND", raising=False)
    assert load_config("config/config.yaml")["analyzer"]["backend"] == "jieba"


# ── batch_distill 段加载（本地批量提炼开关） ──────────────────────

def test_batch_distill_config_loaded_from_production_yaml():
    """回归:load_config 必须回传 batch_distill 段,否则批量任务永不注册。"""
    cfg = load_config("config/config.yaml")["batch_distill"]
    assert cfg == {
        "enabled": False, "interval_min": 120,
        "claim_limit": 20, "reasoning_effort": "none",
        "stall_threshold_hours": 3.0,
    }


def test_batch_distill_reasoning_effort_configurable(tmp_path):
    path = _write_config(
        tmp_path, "batch_distill:\n  reasoning_effort: \"\"\n", "re.yaml")
    assert load_config(str(path))["batch_distill"]["reasoning_effort"] == ""


# ── downloader refactor: 新配置键与连接池预算 ─────────────────────────

from config import _load_crawler_config, _load_postgresql_config
from utils import clean_url


def test_new_crawler_keys_via_whitelist():
    cfg = _load_crawler_config({"crawler": {
        "source_workers": 3, "image_max_workers": 5,
        "download_images": False, "image_update_circle": 20,
    }})
    assert cfg["source_workers"] == 3 and cfg["image_max_workers"] == 5
    assert cfg["download_images"] is False and cfg["image_update_circle"] == 20
    d = _load_crawler_config({})
    assert d["source_workers"] == 8 and d["image_max_workers"] == 16
    assert d["download_images"] is True and d["image_update_circle"] == 60
    assert _load_postgresql_config({})["max_connections"] == 48


def test_clean_url_keeps_old_semantics():
    assert clean_url("https://x/a?id=2&utm_source=s#frag") == "https://x/a?id=2"
    assert clean_url("https://x/a#frag") == "https://x/a#frag"
    assert clean_url("https://x/a?utm_source=s") == "https://x/a"


def test_pool_budget_invariant_in_config_yaml():
    from config import load_config
    cfg = load_config("config/config.yaml")
    c = cfg["crawler"]
    assert c["max_workers"] + c["image_max_workers"] + 12 <= cfg["postgresql"]["max_connections"]


def test_agent_dialog_history_outbox_dir_and_legacy_fallback(caplog):
    import logging
    from config import _load_agent_config

    models = {"default": {"protocol": "openai", "model": "m"}}
    cfg = _load_agent_config({"agent": {
        "models": models,
        "dialog_history_outbox_dir": "data/new_outbox"}})
    assert cfg["dialog_history_outbox_dir"] == "data/new_outbox"
    assert "cold_outbox_dir" not in cfg

    with caplog.at_level(logging.WARNING):
        legacy = _load_agent_config({"agent": {
            "models": models,
            "cold_outbox_dir": "data/agent_cold_outbox"}})
    assert legacy["dialog_history_outbox_dir"] == "data/agent_cold_outbox"
    assert any("cold_outbox_dir" in r.message for r in caplog.records)

    # New key wins over legacy when both are present.
    both = _load_agent_config({"agent": {
        "models": models,
        "dialog_history_outbox_dir": "data/new",
        "cold_outbox_dir": "data/old"}})
    assert both["dialog_history_outbox_dir"] == "data/new"

    default = _load_agent_config({"agent": {"models": models}})
    assert default["dialog_history_outbox_dir"] == "data/dialog_history_outbox"


def test_config_yaml_uses_dialog_history_outbox_dir():
    cfg = load_config("config/config.yaml")["agent"]
    assert cfg["dialog_history_outbox_dir"] == "data/dialog_history_outbox"
