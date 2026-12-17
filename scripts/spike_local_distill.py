# coding=utf-8
"""Phase 0 spike：本地 Ollama 提炼 vs 云端提炼基线（100 篇样本）。

只读副本库 ``newsradar_spike``（拒绝连接生产库 ``newsradar``）。样本首次随机
抽取后落盘到 ``/tmp/spike_local_distill_sample.json``，后续换模型（如 qwen3:4b）
复用同一组 100 篇对照。

基线字段来源：summary / event_type / entities / key_facts / significance 取
新鲜 news_distilled 行；keywords 取主表 tags、sentiment 取主表 sentiment_score
（云提炼入库时已回填主表）。样本限定 ``a.summary = d.summary`` 以保证主表
keywords/sentiment 确为同一次云提炼产物（不带 jieba 兜底值）。

prompt 与校验直接复用 ``news/analyzer/agent.py``：``AgentAnalyzer._build_prompt``
（内含 ``DISTILL_PROMPT``）+ ``AgentAnalyzer._validate_distill``，不复制 prompt。

thinking 关闭：实测 Ollama 0.40.16 的 qwen3 模板忽略 prompt 内 ``/no_think``
（仍输出 reasoning、completion_tokens 暴涨），OpenAI 兼容端点用
``reasoning_effort="none"`` 可关闭（>=0.9 的 Ollama 参数），脚本采用后者。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg2
import psycopg2.extras
import yaml

from agent.llm.openai_client import OpenAIClient
from news.analyzer.agent import AgentAnalyzer, _content_text

LOCAL_BASE_URL = "http://localhost:11434/v1"
DEFAULT_SAMPLE_FILE = "/tmp/spike_local_distill_sample.json"
DEFAULT_CONFIG = ROOT / "config" / "config.yaml"

SAMPLE_SQL = """
SELECT a.url, a.source_id, a.source_name, a.title, a.published_at, a.content,
       d.summary       AS base_summary,
       d.event_type    AS base_event_type,
       d.entities      AS base_entities,
       d.key_facts     AS base_key_facts,
       d.significance  AS base_significance,
       d.model         AS base_model,
       a.tags          AS base_keywords,
       a.sentiment_score AS base_sentiment
FROM news_articles a
JOIN news_distilled d ON d.url = a.url
 AND d.content_hash = encode(sha256(convert_to(left(a.content, 4000), 'UTF8')), 'hex')
WHERE a.content IS NOT NULL AND a.content <> ''
  AND COALESCE(a.url, '') <> ''
  AND NOT (a.source_name = ANY(%s))
  AND a.summary = d.summary
  AND COALESCE(array_length(a.tags, 1), 0) > 0
  AND a.sentiment_score IS NOT NULL
ORDER BY random()
LIMIT %s
"""


def load_yaml_cfg(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _row_to_plain(row: dict) -> dict:
    out = dict(row)
    out["published_at"] = str(out.get("published_at") or "")
    out["base_entities"] = out.get("base_entities") or []
    out["base_key_facts"] = out.get("base_key_facts") or []
    out["base_keywords"] = list(out.get("base_keywords") or [])
    return out


def fetch_sample(pg_cfg: dict, db: str, skip_sources: list, limit: int,
                 sample_file: Path) -> list:
    if sample_file.is_file():
        cached = json.loads(sample_file.read_text(encoding="utf-8"))
        rows = cached.get("rows", [])
        if len(rows) >= limit:
            print(f"复用样本缓存 {sample_file}（{len(rows)} 篇，取前 {limit} 篇）")
            return rows[:limit]
    if db == "newsradar":
        sys.exit("拒绝连接生产库 newsradar（spike 只跑副本库 newsradar_spike）")
    conn = psycopg2.connect(
        host=pg_cfg.get("host", "localhost"),
        port=pg_cfg.get("port", 5432),
        dbname=db,
        user=pg_cfg.get("user", "newsradar"),
        password=pg_cfg.get("password", "newsradar"),
    )
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(SAMPLE_SQL, (skip_sources, limit))
            rows = [_row_to_plain(r) for r in cur.fetchall()]
    finally:
        conn.close()
    sample_file.parent.mkdir(parents=True, exist_ok=True)
    sample_file.write_text(json.dumps({
        "db": db,
        "skip_sources": skip_sources,
        "filter": "fresh news_distilled + a.summary=d.summary + tags/sentiment non-null",
        "rows": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"随机抽取样本 {len(rows)} 篇 → {sample_file}")
    return rows


def _usage(msg) -> tuple:
    usage = getattr(msg, "usage_metadata", None) or {}
    if not usage:
        usage = (getattr(msg, "response_metadata", None) or {}).get("token_usage") or {}
    return (
        usage.get("input_tokens", usage.get("prompt_tokens")),
        usage.get("output_tokens", usage.get("completion_tokens")),
        usage.get("total_tokens"),
    )


async def distill_one(client, prompt: str):
    t0 = time.time()
    msg = await client.chat([{"role": "user", "content": prompt}])
    elapsed = time.time() - t0
    text = _content_text(msg.content).strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    return text, elapsed, _usage(msg)


def _parse(text: str, model: str):
    result = AgentAnalyzer._validate_distill(json.loads(text))
    result["model"] = model
    return result


def _diff_metrics(local: dict, base: dict) -> dict:
    def overlap(a, b):
        sa = {str(x).strip() for x in (a or []) if str(x).strip()}
        sb = {str(x).strip() for x in (b or []) if str(x).strip()}
        return round(len(sa & sb) / max(1, len(sb)), 3)

    l_ent = [e.get("name") for e in (local.get("entities") or []) if isinstance(e, dict)]
    b_ent = [e.get("name") for e in (base.get("entities") or []) if isinstance(e, dict)]
    l_sent, b_sent = local.get("sentiment"), base.get("sentiment")
    l_sig, b_sig = local.get("significance"), base.get("significance")
    return {
        "event_type_match": local.get("event_type") == base.get("event_type"),
        "keyword_overlap": overlap(local.get("keywords"), base.get("keywords")),
        "entity_overlap": overlap(l_ent, b_ent),
        "summary_len_local": len(local.get("summary") or ""),
        "summary_len_base": len(base.get("summary") or ""),
        "sentiment_delta": (l_sent - b_sent) if l_sent is not None and b_sent is not None else None,
        "significance_delta": (l_sig - b_sig) if l_sig is not None and b_sig is not None else None,
    }


def _build_summary(records: list, model: str, db: str, total_elapsed: float) -> dict:
    n = len(records)
    ok_count = sum(1 for r in records if r["json_ok"])
    first_count = sum(1 for r in records if r["first_attempt_ok"])
    done_times = [r["elapsed_seconds"] for r in records if r["json_ok"]]
    all_times = [r["elapsed_seconds"] for r in records]
    return {
        "model": model,
        "db": db,
        "sample_count": n,
        "json_ok_rate": round(ok_count / n, 4) if n else 0.0,
        "first_attempt_json_ok_rate": round(first_count / n, 4) if n else 0.0,
        "avg_elapsed_seconds": round(statistics.mean(all_times), 2) if all_times else 0,
        "median_elapsed_seconds": round(statistics.median(all_times), 2) if all_times else 0,
        "max_elapsed_seconds": round(max(all_times), 2) if all_times else 0,
        "avg_elapsed_ok_seconds": round(statistics.mean(done_times), 2) if done_times else 0,
        "estimated_200_articles_minutes": round(statistics.mean(all_times) * 200 / 60, 1) if all_times else 0,
        "total_elapsed_seconds": round(total_elapsed, 1),
        "avg_total_tokens": round(statistics.mean(
            [r["total_tokens"] for r in records if r["total_tokens"]]), 1)
        if any(r["total_tokens"] for r in records) else None,
        "avg_completion_tokens": round(statistics.mean(
            [r["completion_tokens"] for r in records if r["completion_tokens"]]), 1)
        if any(r["completion_tokens"] for r in records) else None,
        "thinking_detected_count": sum(1 for r in records if r["thinking_detected"]),
    }


def run(args) -> dict:
    cfg = load_yaml_cfg(Path(args.config))
    pg_cfg = cfg.get("postgresql", {})
    distill_cfg = (cfg.get("analyzer", {}) or {}).get("distill", {}) or {}
    skip_sources = list(distill_cfg.get("skip_sources") or [])
    truncate_chars = int(distill_cfg.get("truncate_chars", 3000))

    rows = fetch_sample(pg_cfg, args.db, skip_sources, args.limit,
                        Path(args.sample_file))

    # 复用仓库 _build_prompt：仅拿它拼 prompt，不调其内置 client
    analyzer = AgentAnalyzer({
        "agent": {"models": {"distill": {
            "model": args.model, "base_url": LOCAL_BASE_URL, "api_key": "ollama"}}},
        "analyzer": {"distill": {"truncate_chars": truncate_chars}},
    }, db=None)
    client = OpenAIClient(
        api_key="ollama", base_url=LOCAL_BASE_URL, model=args.model,
        model_kwargs={"response_format": {"type": "json_object"}},
        reasoning_effort="none",
        max_retries=1, request_timeout=120,
    )

    records = []
    t_all = time.time()
    out_path = Path(f"/tmp/spike_local_distill_{args.model.replace('/', '_')}.json")
    if out_path.is_file():
        tried = json.loads(out_path.read_text(encoding="utf-8"))
        if tried.get("summary", {}).get("model") == args.model:
            records = tried.get("records", [])
            print(f"续跑：已有 {len(records)} 篇结果，跳过已完成 URL", flush=True)
    done_urls = {r["url"] for r in records}
    consecutive_errors = 0
    print(f"模型 {args.model} | 样本 {len(rows)} 篇 | truncate={truncate_chars} | "
          f"reasoning_effort=none", flush=True)
    for i, row in enumerate(rows, 1):
        if row.get("url") in done_urls:
            continue
        item = {
            "title": row.get("title") or "",
            "source_name": row.get("source_name") or "",
            "published_at": row.get("published_at") or "",
            "content": row.get("content") or "",
        }
        prompt = analyzer._build_prompt(item)
        attempts = 0
        first_ok = False
        result = None
        error = None
        elapsed = 0.0
        tokens = (None, None, None)
        thinking = False
        for attempt in range(2):  # 初试 + 一次重试（对齐 analyzer distill.retries=1）
            attempts = attempt + 1
            try:
                text, dt, (pt, ct, tt) = asyncio.run(distill_one(client, prompt))
            except Exception as exc:
                elapsed += 0.0
                error = f"{type(exc).__name__}: {str(exc)[:200]}"
                break
            elapsed += dt
            tokens = (pt, ct, tt)
            if " thinking" in text or text.startswith(" thinking"):
                thinking = True
            try:
                result = _parse(text, args.model)
                if attempt == 0:
                    first_ok = True
                error = None
                break
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                error = f"{type(exc).__name__}: {str(exc)[:200]}"
                result = None
        if result is None:
            consecutive_errors += 1
        else:
            consecutive_errors = 0

        base = {
            "summary": row.get("base_summary"),
            "event_type": row.get("base_event_type"),
            "entities": row.get("base_entities") or [],
            "key_facts": row.get("base_key_facts") or [],
            "keywords": row.get("base_keywords") or [],
            "sentiment": row.get("base_sentiment"),
            "significance": row.get("base_significance"),
        }
        records.append({
            "url": row.get("url"),
            "source_name": row.get("source_name"),
            "title": row.get("title"),
            "published_at": row.get("published_at"),
            "first_attempt_ok": first_ok,
            "json_ok": result is not None,
            "attempts": attempts,
            "error": error,
            "thinking_detected": thinking,
            "elapsed_seconds": round(elapsed, 3),
            "prompt_tokens": tokens[0],
            "completion_tokens": tokens[1],
            "total_tokens": tokens[2],
            "baseline": base,
            "baseline_model": row.get("base_model"),
            "local": result,
            "diff": _diff_metrics(result, base) if result else None,
        })
        print(f"[{i}/{len(rows)}] {row.get('source_name')} | "
              f"ok={result is not None} first={first_ok} attempts={attempts} "
              f"{elapsed:.1f}s tokens={tokens[2]}", flush=True)
        # 逐篇落盘：长跑中断不丢已测结果（最终再写完整版）
        out_path.write_text(json.dumps({
            "summary": _build_summary(records, args.model, args.db,
                                      time.time() - t_all),
            "records": records,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        if consecutive_errors >= 3:
            print("连续 3 篇失败（疑似 Ollama/网络故障），中止本轮", flush=True)
            break

    total_elapsed = time.time() - t_all
    summary = _build_summary(records, args.model, args.db, total_elapsed)
    out = {"summary": summary, "records": records}
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2),
                        encoding="utf-8")

    print("\n=== 汇总 ===")
    for k, v in summary.items():
        print(f"{k}: {v}")
    print(f"输出: {out_path}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default="qwen3:8b", help="Ollama 模型 tag")
    ap.add_argument("--limit", type=int, default=100, help="样本篇数")
    ap.add_argument("--db", default="newsradar_spike", help="副本库名（禁止生产库）")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--sample-file", default=DEFAULT_SAMPLE_FILE)
    args = ap.parse_args()
    run(args)


if __name__ == "__main__":
    main()
