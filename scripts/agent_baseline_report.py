#!/usr/bin/env python3
"""Generate the P0-0 Agent baseline report from observation tables.

Usage:
    python scripts/agent_baseline_report.py --days 7 [--out path.md]
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg2.extras

from agent.baseline_report import render_report


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent P0-0 baseline report")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    from config import load_config
    from storage.postgres import PostgreSQL

    config = load_config("config/config.yaml")
    pg = PostgreSQL(config["postgresql"])
    pg.connect()
    try:
        with pg.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                interval = f"{int(args.days)} days"
                cur.execute(
                    """SELECT model, purpose, prompt_tokens, completion_tokens,
                              cached_tokens, latency_ms, context_breakdown,
                              ephemeral
                       FROM agent_usage
                       WHERE created_at >= NOW() - %s::interval
                       ORDER BY created_at DESC""",
                    (interval,),
                )
                usage_rows = cur.fetchall()
                cur.execute(
                    """SELECT event, tokens, latency_ms, detail
                       FROM agent_context_events
                       WHERE created_at >= NOW() - %s::interval
                       ORDER BY created_at DESC""",
                    (interval,),
                )
                event_rows = cur.fetchall()
                cur.execute(
                    """SELECT session_id, role, content
                       FROM agent_messages
                       WHERE created_at >= NOW() - %s::interval
                         AND role IN ('user', 'assistant')
                       ORDER BY created_at DESC
                       LIMIT 50000""",
                    (interval,),
                )
                message_rows = cur.fetchall()
        report = render_report(
            usage_rows, event_rows, message_rows, days=int(args.days))
    finally:
        pg.close()

    print(report)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
