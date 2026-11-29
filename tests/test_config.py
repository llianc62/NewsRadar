"""config.py 回归测试。"""

from config import load_config


def test_crawler_config_exposes_consumed_keys():
    """回归: _load_crawler_config 白名单必须回传消费方读取的 key。

    消费方: main.py(定时周期)、web/settings.py(设置页)、news/crawler.py(WAF 降频/退避)。
    漏回传时 yaml 里改这些值会被静默忽略,永远用默认值。
    """
    cfg = load_config("config/config.yaml")["crawler"]
    for key in ("crawl_circle", "sync_circle",
                "waf_request_interval", "retry_backoff_base_minutes"):
        assert key in cfg, f"crawler 配置缺 {key},yaml 中该项将失效"
    assert "daemon_interval_minutes" not in cfg
    assert "sync_interval_minutes" not in cfg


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


def test_weixin_channel_defaults_to_owner_only(monkeypatch):
    # 断言 yaml 默认(opt-in);本地 .env 的 WEIXIN_ENABLED=true 属环境覆盖,
    # 固定 env 让测试不依赖开发者本机的 .env
    monkeypatch.setenv("WEIXIN_ENABLED", "false")
    cfg = load_config("config/config.yaml")["weixin"]
    assert cfg["enabled"] is False
    assert cfg["allow_from"] == []
    assert cfg["agent_id"] == ""
    assert cfg["account_file"] == "~/.newsradar/weixin/account.json"
    assert cfg["model"] == "quick"
