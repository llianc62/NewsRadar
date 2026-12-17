# coding=utf-8
"""本地批量提炼任务——领取 → 提炼 → 单篇事务 → 向量 / retry / backfill。

由 daemon 的 ``DistillBatch`` 定时任务驱动（``batch_distill.enabled`` 开关），
与 ``analyzer.backend`` 解耦：直接构造本地 Ollama 的 :class:`AgentAnalyzer`
（并发覆盖为 1）。``cli distill`` 的存量回填是同一批函数的独立进程入口，
与 daemon 靠 ``distill_claims`` 领取互斥。

口径区别：claim 循环按 ``distill_state('since')``（默认=注册启用时刻）只领取
启用之后创建的文章；每轮末尾的 backfill 步传 ``days=failure_retention_days``
（默认 7）作为安全网，会补领启用前一周内创建但未提炼的文章（历史全量仍需
CLI 手动回填）。停摆判定同样按 since 收口，历史存量 backlog 不计入。
"""
from __future__ import annotations

import copy
import os
from datetime import datetime
from typing import Any, Dict, List
from urllib.parse import urlparse

from news.analyzer.agent import AgentAnalyzer, DistillTransportError

DEFAULT_BATCH_CONFIG: dict = {
    "enabled": False,
    "interval_min": 120,
    "since": "",
    "claim_limit": 20,
    "lease_seconds": 7200,
    "stall_threshold_hours": 3.0,
}


def load_batch_config(config: dict) -> dict:
    """``config["batch_distill"]`` 与默认值合并（缺键取默认）。"""
    merged = dict(DEFAULT_BATCH_CONFIG)
    merged.update((config or {}).get("batch_distill") or {})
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
        since = cfg.get("since") or self._db.get_or_init_distill_since(
            datetime.now().isoformat(timespec="seconds"))
        skip_sources = (
            ((self._config.get("analyzer") or {}).get("distill") or {})
            .get("skip_sources") or []
        )
        while not self._stopped():
            rows = self._db.claim_missing_distilled_articles(
                limit=cfg["claim_limit"], since=since,
                skip_sources=skip_sources,
                lease_seconds=cfg["lease_seconds"],
                claimed_by=f"daemon:{os.getpid()}",
            )
            if not rows:
                break
            out["claimed"] += len(rows)
            urls = [r.get("url", "") for r in rows]
            for i, row in enumerate(rows):
                if self._stopped():
                    self._db.release_distill_claims(urls[i:])
                    out["stopped"] = True
                    return out
                try:
                    result = self._crawler._distill_article(
                        self._db, row, self._analyzer)
                except DistillTransportError:
                    self._db.release_distill_claims(urls[i:])
                    out["aborted"] = "transport"
                    return out
                if result is None:
                    out["failed"] += 1
                    continue
                ok = self._db.apply_distill_result(
                    row["url"],
                    self._crawler._content_hash(row.get("content") or ""),
                    result,
                )
                if ok:
                    out["success"] += 1
                    self._crawler._persist_embeddings(
                        [{**row, "_distilled": result}])
                else:
                    out["skipped"] += 1
            self._db.release_distill_claims(urls)
            # 不足一页说明暂无更多待领取（防 Mock 恒定返回同一批导致空转）
            if len(rows) < cfg["claim_limit"]:
                break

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

    # 启用时刻即初始化 since（避免注册到首跑之间入库的文章落在 since 之前）；
    # 显式配置 since 时以配置值为准，与 job/停摆判定同口径。
    since_default = cfg.get("since") or datetime.now().isoformat(
        timespec="seconds")
    db.get_or_init_distill_since(since_default)

    async def job():
        runner = DistillBatchJob(
            config, db, crawler, analyzer, lock=lock, stop_event=stop_event)
        return await scheduler.run_blocking(crawler, runner.run)

    scheduler.register("DistillBatch", job, interval_min=cfg["interval_min"])
    return True
