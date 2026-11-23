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


def test_memory_extract_config_defaults():
    """回归: 记忆提炼间隔与回顾块上限须由 _load_agent_config 回传。"""
    cfg = load_config("config/config.yaml")["agent"]
    assert cfg["memory_extract_interval_minutes"] == 10
    assert cfg["recall_max_chars"] == 6000
