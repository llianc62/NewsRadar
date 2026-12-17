# coding=utf-8
"""本地批量提炼任务——候选读取 → 提炼 → 单篇事务 → 向量 / retry / backfill。

由 daemon 的 ``DistillBatch`` 定时任务驱动（``batch_distill.enabled`` 开关），
与 ``analyzer.backend`` 解耦：直接构造本地 Ollama 的 :class:`AgentAnalyzer`
（并发覆盖为 1）。``cli distill`` 的存量回填是同一批函数的独立进程入口。

无领取表/租约/状态表：CLI 与 daemon 并发最坏重复调用一次本地 LLM；写库是
逐篇单行事务（``apply_distill_result`` 先 UPDATE 主表再 upsert distilled，
行锁串行、覆盖写幂等），可接受。

口径：每轮按 ``crawler.failure_retention_days``（默认 7 天）滚动窗口读取候选
（``get_missing_distilled_articles``），与末尾 backfill 步同口径；更早历史
不回填（需 CLI 手动）。本轮内存维护已尝试 url 集合，避免同轮重复领取。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, List
from urllib.parse import urlparse

from news.analyzer.agent import AgentAnalyzer, DistillTransportError

DEFAULT_BATCH_CONFIG: dict = {
    "enabled": False,
    "interval_min": 120,
    "claim_limit": 20,
    "reasoning_effort": "none",
    "stall_threshold_hours": 3.0,
}


def load_batch_config(config: dict) -> dict:
    """``config["batch_distill"]`` 与默认值合并（缺键取默认）。"""
    merged = dict(DEFAULT_BATCH_CONFIG)
    merged.update((config or {}).get("batch_distill") or {})
    raw_effort = merged.get("reasoning_effort", "none")
    merged["reasoning_effort"] = (
        "none" if raw_effort is None else str(raw_effort).strip())
    return merged


def is_local_base_url(base_url: str) -> bool:
    """base_url host 是否为 localhost / 127.0.0.1 / ::1。"""
    try:
        host = (urlparse(base_url or "").hostname or "").lower()
    except ValueError:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def validate_batch_config(config: dict) -> List[str]:
    """返回启动告警/错误列表（不抛异常）。"""
    warnings: List[str] = []
    distill_model = (
        ((config or {}).get("agent") or {}).get("models") or {}
    ).get("distill") or {}
    if not distill_model.get("model") or not distill_model.get("api_key"):
        warnings.append(
            "MODELS_DISTILL 缺失 model/api_key（agent.models.distill）"
            "——本地批量提炼不注册")
    elif not is_local_base_url(distill_model.get("base_url", "")):
        warnings.append(
            "MODELS_DISTILL base_url 必须指向本地 Ollama（localhost/"
            f"127.0.0.1），当前: {distill_model.get('base_url')!r}")

    cfg = load_batch_config(config)
    backend = ((config or {}).get("analyzer") or {}).get("backend")
    if cfg["enabled"] and backend == "agent":
        warnings.append(
            "batch_distill.enabled=true 但 analyzer.backend=agent 仍生效"
            "（检查 .env 的 ANALYZER_BACKEND=agent 是否未删）"
            "——爬取链路仍会调用 LLM")
    return warnings


def build_batch_analyzer(config: dict, db=None) -> AgentAnalyzer:
    """构造本地批量提炼用 AgentAnalyzer（并发强制覆盖为 1）。"""
    distill_model = (
        ((config or {}).get("agent") or {}).get("models") or {}
    ).get("distill") or {}
    if not distill_model.get("model") or not distill_model.get("api_key"):
        raise ValueError(
            "MODELS_DISTILL 缺失 model/api_key（agent.models.distill）")
    if not is_local_base_url(distill_model.get("base_url", "")):
        raise ValueError(
            "MODELS_DISTILL base_url 必须指向本地 Ollama（localhost/"
            f"127.0.0.1），当前: {distill_model.get('base_url')!r}")

    batch_cfg = copy.deepcopy(config)
    if not isinstance(batch_cfg.get("analyzer"), dict):
        batch_cfg["analyzer"] = {}
    distill_cfg = batch_cfg["analyzer"].get("distill")
    if not isinstance(distill_cfg, dict):
        distill_cfg = {}
        batch_cfg["analyzer"]["distill"] = distill_cfg
    distill_cfg["max_concurrency"] = 1
    distill_cfg["reasoning_effort"] = load_batch_config(config)["reasoning_effort"]
    return AgentAnalyzer(batch_cfg, db=db)


class DistillBatchJob:
    """一轮批量提炼任务体（由 daemon 线程池执行）。"""

    def __init__(
        self, config: dict, db: Any, crawler: Any, analyzer: Any, *,
        lock=None, stop_event=None,
    ) -> None:
        self._config = config or {}
        self._db = db
        self._crawler = crawler
        self._analyzer = analyzer
        self._lock = lock
        self._stop_event = stop_event
        self._cfg = load_batch_config(self._config)
        self._failure_retention_days = (
            self._config.get("crawler") or {}
        ).get("failure_retention_days", 7)

    def _stopped(self) -> bool:
        return bool(self._stop_event and self._stop_event.is_set())

    def run(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "claimed": 0, "success": 0, "failed": 0, "embeddings": 0,
            "aborted": None, "stopped": False, "skipped": 0,
        }
        if self._lock is not None:
            self._lock.acquire()
        try:
            return self._run(out)
        finally:
            if self._lock is not None:
                self._lock.release()

    def _run(self, out: Dict[str, Any]) -> Dict[str, Any]:
        cfg = self._cfg
        skip_sources = (
            ((self._config.get("analyzer") or {}).get("distill") or {})
            .get("skip_sources") or []
        )
        window_days = self._failure_retention_days
        attempted: set = set()
        while not self._stopped():
            rows = self._db.get_missing_distilled_articles(
                days=window_days, limit=cfg["claim_limit"],
                skip_sources=skip_sources,
            )
            if not rows:
                break
            fresh = [r for r in rows
                     if r.get("url", "") not in attempted]
            if not fresh:
                break
            out["claimed"] += len(fresh)
            for row in fresh:
                if self._stopped():
                    out["stopped"] = True
                    return out
                url = row.get("url", "")
                attempted.add(url)
                try:
                    result = self._crawler._distill_article(
                        self._db, row, self._analyzer)
                except DistillTransportError:
                    out["aborted"] = "transport"
                    return out
                if result is None:
                    out["failed"] += 1
                    continue
                ok = self._db.apply_distill_result(
                    url,
                    self._crawler._content_hash(row.get("content") or ""),
                    result,
                )
                if ok:
                    out["success"] += 1
                    self._crawler._persist_embeddings(
                        [{**row, "_distilled": result}])
                else:
                    out["skipped"] += 1

        if self._stopped():
            out["stopped"] = True
            return out

        try:
            out["embeddings"] = run_embedding_backfill(
                self._db, self._crawler, limit=cfg["claim_limit"])
            self._crawler._retry_distill_failures(self._analyzer)
            self._crawler.backfill_distilled(
                self._db, self._analyzer,
                days=self._failure_retention_days)
        except DistillTransportError:
            out["aborted"] = "transport"
        except Exception as e:
            print(f"[DistillBatch] retry/backfill error (non-fatal): {e}")
        return out


def run_embedding_backfill(pg: Any, crawler: Any, *, limit: int = 50) -> int:
    """为有新鲜提炼行但缺向量的文章补写 news_embeddings。"""
    rows = pg.get_missing_embedding_articles(limit) or []
    if not rows:
        return 0
    items = [
        {
            "url": r.get("url", ""),
            "title": r.get("title", ""),
            "source_name": r.get("source_name", ""),
            "published_at": str(r.get("published_at") or ""),
            "content": r.get("content", ""),
            "_distilled": {"summary": r.get("summary") or ""},
        }
        for r in rows
    ]
    crawler._persist_embeddings(items)
    return len(items)


def register_batch_job(
    scheduler, config: dict, db: Any, crawler, *,
    lock=None, stop_event=None, out=print,
) -> bool:
    """校验配置并把 DistillBatch 定时任务注册到 scheduler。

    - enabled=false → 不注册返回 False。
    - MODELS_DISTILL / base_url / embedding 维度级错误 → 告警并拒绝注册。
    - ANALYZER_BACKEND 防呆告警只打印不阻断。
    - analyzer 在注册时构造一次并由 job 闭包复用（配置热改需重启 daemon）。
    """
    cfg = load_batch_config(config)
    if not cfg["enabled"]:
        return False
    warnings = validate_batch_config(config)
    for w in warnings:
        out(f"[DistillBatch] 告警: {w}")
    if any("MODELS_DISTILL" in w or "base_url" in w for w in warnings):
        return False

    dim = (config.get("knowledge") or {}).get("embedding_dim")
    if dim:
        err = db.check_embedding_dim(int(dim))
        if err:
            out(f"[DistillBatch] 告警: {err}")
            return False

    try:
        analyzer = build_batch_analyzer(config, db)
    except ValueError as e:
        out(f"[DistillBatch] 告警: {e}")
        return False

    async def job():
        runner = DistillBatchJob(
            config, db, crawler, analyzer, lock=lock, stop_event=stop_event)
        return await scheduler.run_blocking(crawler, runner.run)

    scheduler.register("DistillBatch", job, interval_min=cfg["interval_min"])
    return True
