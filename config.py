# coding=utf-8
"""
Configuration loader module.

Responsible for loading configuration from YAML files and environment
variables.  Follows the 12-factor pattern: environment variables take
precedence over file values.

Each config section has its own ``_load_*_config()`` function.

Note: the sibling ``config/`` directory holds project data files
(``config.yaml``, ``frequency_words.txt``) and must stay a plain data
directory — never add an ``__init__.py`` or any ``.py`` to it, or it
would shadow this module under the same ``config`` name.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import yaml

logger = logging.getLogger(__name__)

# 加载项目根目录的 .env（env.example 的 export 格式），让 main.py / `python -m cli`
# / MCP server 等所有入口都吃到同一份配置；已在 shell 里 export 的变量优先级更高。
try:
    from dotenv import dotenv_values, load_dotenv

    def _fill_empty_env_from_file(env_file: Path) -> None:
        """把 .env 的值补到"未设置或为空串"的环境变量上。

        load_dotenv(override=False) 只跳过"已存在"的键——shell 里导出为
        空串的变量(典型如 NO_PROXY="")也会挡住 .env 值。与 _get_env_*
        的"空值视为未设置"约定保持一致。
        """
        for key, value in dotenv_values(env_file).items():
            if value and not os.environ.get(key):
                os.environ[key] = value

    _env_file = Path(__file__).parent / ".env"
    load_dotenv(_env_file, override=False)
    _fill_empty_env_from_file(_env_file)
except ImportError:  # python-dotenv 缺失时跳过，仍可用 shell 注入环境变量
    pass


# =========================================================================
# Environment variable helpers
# =========================================================================

def _get_env_str(key: str, default: str = "") -> str:
    value = os.environ.get(key, "").strip()
    return value if value else default


def _get_env_int(key: str, default: int = 0) -> int:
    value = os.environ.get(key, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _get_env_bool(key: str) -> Optional[bool]:
    value = os.environ.get(key, "").strip().lower()
    if not value:
        return None
    return value in ("true", "1", "yes")


# =========================================================================
# Config section loaders
# =========================================================================

def _load_app_config(raw: Dict) -> Dict:
    app = raw.get("app", {})
    return {
        "timezone": _get_env_str("NEWSNOW_TIMEZONE") or app.get("timezone", "Asia/Shanghai"),
    }


def _parse_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return default if value is None else bool(value)


def _clamp_workers(value: Any, default: int) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def _normalize_proxy_bypass_hosts(value: Any) -> List[str]:
    """Normalize ``proxy_bypass_hosts``: lowercase hostnames, no scheme/port/www."""
    default = ["csrc.gov.cn"]
    if not isinstance(value, list):
        return default
    hosts: List[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        raw = item.strip()
        if not raw:
            continue
        if "://" in raw:
            host = urlparse(raw).hostname or ""
        else:
            host = raw.split("/", 1)[0].split(":", 1)[0]
        host = host.strip().lower()
        if host.startswith("www."):
            host = host[4:]
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def _load_crawler_config(raw: Dict) -> Dict:
    crawler = raw.get("crawler", {})
    return {
        "crawl_circle": crawler.get("crawl_circle", 60),
        "sync_circle": crawler.get("sync_circle", 60),
        "max_retry": _get_env_int("CRAWLER_MAX_RETRY")
        or crawler.get("max_retry", 3),
        "failure_retention_days": crawler.get("failure_retention_days", 7),
        "retry_batch_size": crawler.get("retry_batch_size", 200),
        "max_workers": crawler.get("max_workers", 8),
        "source_workers": _clamp_workers(crawler.get("source_workers", 8), 8),
        "image_max_workers": _clamp_workers(crawler.get("image_max_workers", 16), 16),
        "download_images": _parse_bool(crawler.get("download_images", True)),
        "image_update_circle": crawler.get("image_update_circle", 60),
        "timeout": crawler.get("timeout", 30),
        "waf_request_interval": crawler.get("waf_request_interval", 3),
        "retry_backoff_base_minutes": crawler.get("retry_backoff_base_minutes", 60),
        "proxy_bypass_hosts": _normalize_proxy_bypass_hosts(
            crawler.get("proxy_bypass_hosts", ["csrc.gov.cn"])),
        "newsnow": _load_newsnow_config(raw),
        "rss": _load_rss_config(raw),
    }


def _load_newsnow_config(raw: Dict) -> Dict:
    newsnow = raw.get("crawler", {}).get("newsnow", {})
    return {
        "enabled": newsnow.get("enabled", True),
        "url": newsnow.get("url", "https://newsnow.busiyi.world/api/s"),
        "timeout": newsnow.get("timeout", 20),
        "interval": newsnow.get("interval", 2000),
        "sources": newsnow.get("sources", []),
    }


def _load_rss_config(raw: Dict) -> Dict:
    rss = raw.get("crawler", {}).get("rss", {})
    env_enabled = _get_env_bool("RSS_ENABLED")
    return {
        "enabled": env_enabled if env_enabled is not None else rss.get("enabled", False),
        "interval": rss.get("interval", 1000),
        "timeout": rss.get("timeout", 20),
        "sources": rss.get("sources", []),
    }


def _load_notification_config(raw: Dict) -> Dict:
    notification = raw.get("notification", {})
    email = notification.get("email", {})
    return {
        "frequency_words": notification.get("frequency_words", "config/frequency_words.txt"),
        "keyword_limit_news": notification.get("keyword_limit_news", 0),
        "black_list": notification.get("black_list", []),
        "email": {
            "from_addr": _get_env_str("EMAIL_FROM_ADDR")
            or email.get("from_addr", ""),
            "to_addr": _get_env_str("EMAIL_TO_ADDR")
            or email.get("to_addr", ""),
            "password": _get_env_str("EMAIL_PASSWORD")
            or email.get("password", ""),
        },
    }


def _load_storage_config(raw: Dict) -> Dict:
    """Load storage config with separate cloud and resource sections.

    ``cloud`` — SQLite DB file transfer (CI ↔ daemon bridge).
        Env: ``CLOUD_S3_*`` → YAML.

    ``resource`` — project files/images (local MinIO object storage).
        Env: ``RESOURCE_S3_*`` → YAML.
    """
    storage = raw.get("storage", {})
    local = storage.get("local", {})
    cloud = storage.get("cloud", {})
    resource = storage.get("resource", {})
    return {
        "local": {
            "data_path": local.get("data_path", "output"),
        },
        "cloud": {
            "endpoint_url": _get_env_str("CLOUD_S3_ENDPOINT_URL")
            or cloud.get("endpoint_url", ""),
            "bucket_name": _get_env_str("CLOUD_S3_BUCKET_NAME")
            or cloud.get("bucket_name", ""),
            "access_key_id": _get_env_str("CLOUD_S3_ACCESS_KEY_ID")
            or cloud.get("access_key_id", ""),
            "secret_access_key": _get_env_str("CLOUD_S3_SECRET_ACCESS_KEY")
            or cloud.get("secret_access_key", ""),
            "region": _get_env_str("CLOUD_S3_REGION")
            or cloud.get("region", ""),
        },
        "resource": {
            "endpoint_url": _get_env_str("RESOURCE_S3_ENDPOINT_URL")
            or resource.get("endpoint_url", ""),
            "public_endpoint_url": _get_env_str("RESOURCE_S3_PUBLIC_ENDPOINT_URL")
            or resource.get("public_endpoint_url", ""),
            "bucket_name": _get_env_str("RESOURCE_S3_BUCKET_NAME")
            or resource.get("bucket_name", ""),
            "access_key_id": _get_env_str("RESOURCE_S3_ACCESS_KEY_ID")
            or resource.get("access_key_id", ""),
            "secret_access_key": _get_env_str("RESOURCE_S3_SECRET_ACCESS_KEY")
            or resource.get("secret_access_key", ""),
            "region": _get_env_str("RESOURCE_S3_REGION")
            or resource.get("region", ""),
        },
    }


def _load_postgresql_config(raw: Dict) -> Dict:
    pg = raw.get("postgresql", {})
    return {
        "host": _get_env_str("PG_HOST") or pg.get("host", "localhost"),
        "port": _get_env_int("PG_PORT") or pg.get("port", 5432),
        "database": _get_env_str("PG_DATABASE") or pg.get("database", "newsradar"),
        "user": _get_env_str("PG_USER") or pg.get("user", "newsradar"),
        "password": _get_env_str("PG_PASSWORD") or pg.get("password", ""),
        "min_connections": pg.get("min_connections", 2),
        "max_connections": pg.get("max_connections", 48),
    }


def _load_web_config(raw: Dict) -> Dict:
    web = raw.get("web", {})
    return {
        "host": _get_env_str("WEB_HOST") or web.get("host", "0.0.0.0"),
        "port": _get_env_int("WEB_PORT") or web.get("port", 8000),
    }


def _load_analyzer_config(raw: Dict) -> Dict:
    analyzer = raw.get("analyzer", {})
    heat_cfg = analyzer.get("heat", {})
    distill_cfg = analyzer.get("distill", {})
    return {
        "enabled": analyzer.get("enabled", True),
        "backend": _get_env_str("ANALYZER_BACKEND") or analyzer.get("backend", "jieba"),
        "heat": {
            "half_life_hours": heat_cfg.get("half_life_hours", 12),
            "tier_base": heat_cfg.get("tier_base", {1: 60, 2: 44, 3: 28, 4: 12}),
            "boost_cap": heat_cfg.get("boost_cap", {1: 25, 2: 30, 3: 35, 4: 40}),
        },
        # LLM 提炼参数（backend: agent 时生效）
        "distill": {
            "max_concurrency": distill_cfg.get("max_concurrency", 8),
            "timeout_seconds": distill_cfg.get("timeout_seconds", 60),
            "retries": distill_cfg.get("retries", 1),
            "truncate_chars": distill_cfg.get("truncate_chars", 3000),
            # 提炼黑名单：这些源走 jieba，不烧 LLM
            "skip_sources": list(distill_cfg.get("skip_sources") or []),
        },
    }


def _load_batch_distill_config(raw: Dict) -> Dict:
    """加载 ``batch_distill`` 配置段（本地批量提炼开关/间隔/领取参数）。"""
    bd = raw.get("batch_distill", {}) or {}
    enabled = bd.get("enabled", False)
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(enabled)

    def _to_int(v, default):
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    def _to_float(v, default):
        try:
            return float(v)
        except (TypeError, ValueError):
            return default

    raw_effort = bd.get("reasoning_effort", "none")
    return {
        "enabled": enabled,
        "interval_min": _to_int(bd.get("interval_min", 120), 120),
        "claim_limit": _to_int(bd.get("claim_limit", 20), 20),
        "reasoning_effort": (
            "none" if raw_effort is None else str(raw_effort).strip()),
        "stall_threshold_hours": _to_float(
            bd.get("stall_threshold_hours", 3.0), 3.0),
    }


def _load_models_config(agent_section: Dict) -> dict:
    """加载 ``agent.models`` 配置段 - key 为别名，value 为 {protocol, model, api_key, base_url}。

    Args:
        agent_section: ``raw["agent"]`` dict，含 ``models`` 子段。
    """
    models_raw = agent_section.get("models", {})
    if not models_raw:
        raise ValueError("agent.models 段未配置，至少需要一个模型")

    result = {}
    for name, cfg in models_raw.items():
        protocol = cfg.get("protocol", "openai")
        if protocol not in ("openai", "anthropic"):
            raise ValueError(f"不支持的 LLM 协议: {protocol!r}")

        env_prefix = f"MODELS_{name.upper()}"
        result[name] = {
            "protocol": protocol,
            "model": _get_env_str(f"{env_prefix}_MODEL") or cfg.get("model", ""),
            "base_url": _get_env_str(f"{env_prefix}_BASE_URL") or cfg.get("base_url", ""),
            "api_key": _get_env_str(f"{env_prefix}_API_KEY") or cfg.get("api_key", ""),
        }
        for key in ("context_window_tokens", "max_output_tokens",
                    "safety_tokens"):
            if cfg.get(key) is not None:
                result[name][key] = cfg[key]
        if isinstance(cfg.get("budget"), dict):
            result[name]["budget"] = dict(cfg["budget"])
    return result


_DEFAULT_CONTEXT_CONFIG = {
    "working_budget_preset": "128k",
    "fixed_overhead_tokens": 8000,
    "trigger_ratio": 0.5,
    "top_n_turns": 2,
    "summary_merge_min_blocks": 2,
    "summary_merge_max_depth": 2,
    "max_blocks_per_compaction": 2,
}


def _load_context_config(raw: Dict) -> Dict:
    """Top-level P2 working-context budget config (per-model overrides live
    under ``agent.models.<alias>.budget``). Values are validated by
    ``BudgetConfig.from_config`` when built; loader preserves raw values."""
    context = raw.get("context", {}) or {}
    result = dict(_DEFAULT_CONTEXT_CONFIG)
    for key, value in context.items():
        if value is not None:
            result[key] = value
    return result


def _load_agent_config(raw: dict) -> dict:
    agent = raw.get("agent", {})
    outbox_dir = agent.get("dialog_history_outbox_dir")
    if not outbox_dir and agent.get("cold_outbox_dir"):
        outbox_dir = agent.get("cold_outbox_dir")
        logger.warning(
            "agent.cold_outbox_dir is deprecated; "
            "use agent.dialog_history_outbox_dir")
    return {
        "window_size": agent.get("window_size", 20),
        "max_context_tokens": agent.get("max_context_tokens", 128000),
        "compress_threshold": agent.get("compress_threshold", 0.7),
        "compress_target": agent.get("compress_target", 0.5),
        "min_window": agent.get("min_window", 2),
        "memory_enabled": agent.get("memory_enabled", True),
        "compression_strategy": agent.get("compression_strategy", "window"),
        "default_model": agent.get("default_model", "quick"),
        "user_id": str(agent.get("user_id") or "owner"),
        "dialog_history_outbox_dir": str(
            outbox_dir or "data/dialog_history_outbox"),
        "models": _load_models_config(agent),
    }


def _to_positive_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _load_blob_config(raw: Dict) -> Dict:
    blob = raw.get("blob", {}) or {}
    return {
        "threshold_tokens": _to_positive_int(
            blob.get("threshold_tokens", 8000), 8000),
    }


def _load_retention_config(raw: Dict) -> Dict:
    retention = raw.get("retention", {}) or {}
    return {
        "message_days": _to_positive_int(
            retention.get("message_days", 365), 365),
        "tool_reasoning_days": _to_positive_int(
            retention.get("tool_reasoning_days", 90), 90),
    }


def _load_redaction_config(raw: Dict) -> Dict:
    redaction = raw.get("redaction", {}) or {}
    patterns = redaction.get("patterns", []) or []
    return {
        "enabled": bool(redaction.get("enabled", True)),
        "patterns": list(patterns),
    }


def _load_facts_config(raw: Dict) -> Dict:
    facts = raw.get("facts", {}) or {}
    return {
        "max_tokens": _to_positive_int(
            facts.get("max_tokens", 3000), 3000),
        "consolidate_conflict_threshold": _to_positive_int(
            facts.get("consolidate_conflict_threshold", 3), 3),
        "consolidate_interval_hours": _to_positive_int(
            facts.get("consolidate_interval_hours", 24), 24),
    }


def _first_text(*values: Any) -> str:
    for value in values:
        if value is not None:
            text = str(value).strip()
            if text:
                return text
    return ""


def _positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _default_embedding_dim() -> int:
    try:
        from storage.postgres import KNOWLEDGE_EMBEDDING_DIM

        return int(KNOWLEDGE_EMBEDDING_DIM) or 1536
    except Exception:  # noqa: BLE001 - import/config fallback
        return 1536


def _load_retrieval_config(raw: Dict) -> Dict:
    retrieval = raw.get("retrieval", {}) or {}
    nested = retrieval.get("embedding")
    embedding = nested if isinstance(nested, dict) else {}
    trigger = str(retrieval.get("trigger", "tool") or "tool")
    if trigger not in ("tool", "prefetch_hint"):
        trigger = "tool"
    enabled = _parse_bool(
        embedding.get("enabled") if "enabled" in embedding
        else retrieval.get("embedding_enabled", False),
        False,
    )
    provider = str(
        embedding.get("provider", "openai_compatible")
        or "openai_compatible").strip().lower()
    if provider not in ("ollama", "openai_compatible"):
        provider = "openai_compatible"
    model = _first_text(
        embedding.get("model"),
        _get_env_str("RETRIEVAL_EMBEDDING_MODEL"),
        retrieval.get("embedding_model"),
    )
    base_url = _first_text(
        embedding.get("base_url"),
        _get_env_str("RETRIEVAL_EMBEDDING_BASE_URL"),
    )
    api_key = _first_text(
        embedding.get("api_key"),
        _get_env_str("RETRIEVAL_EMBEDDING_API_KEY"),
    )
    if enabled:
        # Legacy KNOWLEDGE_EMBEDDING_* remains a fallback only once opt-in.
        model = model or _get_env_str("KNOWLEDGE_EMBEDDING_MODEL")
        base_url = base_url or _get_env_str("KNOWLEDGE_EMBEDDING_BASE_URL")
        api_key = api_key or _get_env_str("KNOWLEDGE_EMBEDDING_API_KEY")
    dim = _positive_int(embedding.get("dim"), 0)
    if dim <= 0:
        dim = _positive_int(_get_env_str("RETRIEVAL_EMBEDDING_DIM"), 0)
    if dim <= 0:
        dim = _default_embedding_dim()
    if provider == "ollama":
        base_url = base_url or "http://127.0.0.1:11434/v1"
        api_key = api_key or "ollama"
    return {
        "allow_main_session_read": _parse_bool(
            retrieval.get("allow_main_session_read", False), False),
        "trigger": trigger,
        "chunk_max_tokens": _to_positive_int(
            retrieval.get("chunk_max_tokens", 800), 800),
        "snippet_max_tokens": _to_positive_int(
            retrieval.get("snippet_max_tokens", 120), 120),
        "read_max_tokens": _to_positive_int(
            retrieval.get("read_max_tokens", 8000), 8000),
        "top_k": _positive_int(retrieval.get("top_k", 5), 5),
        "rrf_k": _positive_int(retrieval.get("rrf_k", 60), 60),
        "backfill_batch_size": _positive_int(
            retrieval.get("backfill_batch_size", 32), 32),
        "embedding_enabled": enabled,
        "embedding_provider": provider,
        "embedding_model": model,
        "embedding_base_url": base_url,
        "embedding_api_key": api_key,
        "embedding_dim": dim,
    }


def _load_session_handover_config(raw: Dict) -> Dict:
    handover = raw.get("session_handover", {}) or {}
    return {
        "require_owner": _parse_bool(handover.get("require_owner", True), True),
    }


def _load_extraction_config(raw: Dict) -> Dict:
    extraction = raw.get("extraction", {}) or {}
    return {
        "interval_minutes": _to_positive_int(
            extraction.get("interval_minutes", 5), 5),
    }


def _load_knowledge_config(raw: Dict) -> Dict:
    """加载 knowledge 配置段 - pgvector 知识库（独立于 agent.models 段）。

    DeepSeek 无 embedding 端点，故 embedding 用独立 base_url/api_key/model。
    默认 ``enabled: False``（需 pgvector 扩展 + embedding API key 才可用）。
    """
    knowledge = raw.get("knowledge", {})
    env_enabled = _get_env_bool("KNOWLEDGE_ENABLED")
    return {
        "enabled": env_enabled if env_enabled is not None
        else knowledge.get("enabled", False),
        "embedding_base_url": _get_env_str("KNOWLEDGE_EMBEDDING_BASE_URL")
        or knowledge.get("embedding_base_url", ""),
        "embedding_api_key": _get_env_str("KNOWLEDGE_EMBEDDING_API_KEY")
        or knowledge.get("embedding_api_key", ""),
        "embedding_model": _get_env_str("KNOWLEDGE_EMBEDDING_MODEL")
        or knowledge.get("embedding_model", "text-embedding-3-small"),
        # 只读 env，单一来源与 storage/postgres.py 的建表维度对齐，避免两处分叉
        "embedding_dim": _get_env_int("KNOWLEDGE_EMBEDDING_DIM") or 1536,
        "top_k": _get_env_int("KNOWLEDGE_TOP_K")
        or knowledge.get("top_k", 5),
        "table": knowledge.get("table", "knowledge_chunks"),
    }


def _load_mcp_server_config(raw: Dict) -> Dict:
    """加载 MCP 新闻服务配置段。

    config.yaml::

        mcp_server:
          enabled: true                  # 启动时拉起 MCP Server 子进程
          transport: sse                 # sse（推荐）| stdio（仅调试）
          host: "127.0.0.1"
          port: 8001

    ``transport`` 和 ``port`` 通过子进程 CLI 参数传递。
    """
    mcp = raw.get("mcp_server", {})
    return {
        "enabled": mcp.get("enabled", True),
        "transport": mcp.get("transport", "sse"),
        "host": mcp.get("host", "127.0.0.1"),
        "port": mcp.get("port", 8001),
    }


def _load_mcp_weixin_config(raw: Dict, weixin_enabled: bool) -> Dict:
    """加载微信通道 MCP 服务配置段（独立子进程，与 ``mcp_server`` 互不影响）。

    config.yaml::

        mcp_weixin:
          enabled: true                  # 缺省跟 weixin.enabled
          host: "127.0.0.1"
          port: 8002

    ``enabled: false`` 时子进程不拉、``weixin_notify`` 不注册。
    """
    mcp = raw.get("mcp_weixin", {}) or {}
    enabled = mcp.get("enabled")
    return {
        "enabled": weixin_enabled if enabled is None else bool(enabled),
        "transport": mcp.get("transport", "sse"),
        "host": mcp.get("host", "127.0.0.1"),
        "port": mcp.get("port", 8002),
    }


def _load_weixin_config(raw: Dict) -> Dict:
    """加载微信 ClawBot iLink 配置。

    Bot 凭证单独保存在用户目录的权限受限 JSON 文件中，不写进 config.yaml。
    """
    weixin = raw.get("weixin", {})
    env_enabled = _get_env_bool("WEIXIN_ENABLED")
    env_allow_from = _get_env_str("WEIXIN_ALLOW_FROM")
    allow_from = (
        [value.strip() for value in env_allow_from.split(",") if value.strip()]
        if env_allow_from
        else weixin.get("allow_from", [])
    )
    if not isinstance(allow_from, list):
        allow_from = []
    return {
        "enabled": env_enabled if env_enabled is not None else weixin.get("enabled", False),
        "account_file": _get_env_str("WEIXIN_ACCOUNT_FILE")
        or weixin.get("account_file", "~/.newsradar/weixin/account.json"),
        "allow_from": [str(value).strip() for value in allow_from if str(value).strip()],
        "agent_id": _get_env_str("WEIXIN_AGENT_ID")
        or str(weixin.get("agent_id", "") or ""),
        "model": _get_env_str("WEIXIN_MODEL") or weixin.get("model", "quick"),
        "max_message_chars": _get_env_int("WEIXIN_MAX_MESSAGE_CHARS")
        or weixin.get("max_message_chars", 3000),
    }


# =========================================================================
# Main loader
# =========================================================================

def load_config(path: str = "config/config.yaml") -> Dict[str, Any]:
    """Load configuration file, merging environment variables.

    Environment variables take precedence over file values (12-factor style).
    All env var mapping is centralized in the ``_load_*_config()`` functions.

    Returns:
        Structured config dict accessible by path:
        ``config["app"]["timezone"]``, ``config["storage"]["cloud"]["bucket_name"]``, ``config["storage"]["resource"]["bucket_name"]``
    """
    config_path = os.environ.get("CONFIG_PATH", path)

    if not Path(config_path).exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with open(config_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    print(f"Config loaded: {config_path}")

    weixin_cfg = _load_weixin_config(raw)
    config = {
        "app": _load_app_config(raw),
        "crawler": _load_crawler_config(raw),
        "notification": _load_notification_config(raw),
        "storage": _load_storage_config(raw),
        "postgresql": _load_postgresql_config(raw),
        "web": _load_web_config(raw),
        "analyzer": _load_analyzer_config(raw),
        "batch_distill": _load_batch_distill_config(raw),
        "agent": _load_agent_config(raw),
        "context": _load_context_config(raw),
        "blob": _load_blob_config(raw),
        "retention": _load_retention_config(raw),
        "redaction": _load_redaction_config(raw),
        "facts": _load_facts_config(raw),
        "retrieval": _load_retrieval_config(raw),
        "session_handover": _load_session_handover_config(raw),
        "extraction": _load_extraction_config(raw),
        "knowledge": _load_knowledge_config(raw),
        "mcp_server": _load_mcp_server_config(raw),
        "mcp_weixin": _load_mcp_weixin_config(raw, weixin_cfg["enabled"]),
        "weixin": weixin_cfg,
    }

    _print_config_sources(config)
    return config


def _print_config_sources(config: Dict) -> None:
    """Print key config sources (env var vs file)."""
    sources = []

    cloud = config["storage"]["cloud"]
    if cloud["endpoint_url"]:
        src = "env" if os.environ.get("CLOUD_S3_ENDPOINT_URL") else "file"
        sources.append(f"Cloud({src})")
    else:
        sources.append("Cloud(unconfigured)")

    resource = config["storage"]["resource"]
    if resource["endpoint_url"]:
        src = "env" if os.environ.get("RESOURCE_S3_ENDPOINT_URL") else "file"
        sources.append(f"Resource({src})")
    else:
        sources.append("Resource(unconfigured)")

    email = config["notification"]["email"]
    if email["from_addr"] and email["to_addr"]:
        src = "env" if os.environ.get("EMAIL_FROM_ADDR") else "file"
        sources.append(f"Email({src})")
    else:
        sources.append("Email(unconfigured)")

    weixin = config.get("weixin", {})
    account_file = Path(weixin.get("account_file", "")).expanduser()
    sources.append(
        "Weixin(enabled)" if weixin.get("enabled") and account_file.is_file()
        else "Weixin(enabled; login required)" if weixin.get("enabled")
        else "Weixin(disabled)"
    )

    print(f"Config sources: {', '.join(sources)}")
