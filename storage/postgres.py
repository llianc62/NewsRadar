# coding=utf-8
"""PostgreSQL database layer — connection pool, schema init, CRUD.

Wraps ``psycopg2`` ``ThreadedConnectionPool`` inside a ``PostgreSQL``
class (no more module-level global ``_pool``).
"""

import hashlib
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

import psycopg2
import psycopg2.extras
from psycopg2.pool import ThreadedConnectionPool

from agent.data import AgentDefinition, AgentKnowledge
from news.image_urls import (
    extract_remote_image_urls, normalize_image_url, image_url_hash,
)
from news.parser.quality import is_valid_media_url

logger = logging.getLogger(__name__)


class ImageOriginRegistrationError(Exception):
    """Image origin registration failed; rolls back the article write."""

# Detect CJK characters for search routing:
#   CJK search  → ILIKE + pg_trgm GIN index
#   ASCII search → FTS (to_tsvector @@ plainto_tsquery)
_CJK_RE = re.compile(r"[一-鿿㐀-䶿豈-﫿]")


def _contains_cjk(text: str) -> bool:
    """Return True if *text* contains any CJK character."""
    return bool(_CJK_RE.search(text))


# 知识库/记忆 embedding 维度（pgvector vector 列长度，建表时固化）。
# 从 env KNOWLEDGE_EMBEDDING_DIM 读（与 config 同源），默认对齐
# OpenAI text-embedding-3-small（1536）。切换维度需 DROP 重建表。
# 注意：在 import 时读取——所有入口须先 import config（load_dotenv）再
# import 本模块，否则 .env 里的维度不会生效。
KNOWLEDGE_EMBEDDING_DIM = int(os.environ.get("KNOWLEDGE_EMBEDDING_DIM", "1536"))


def _vec_to_str(vec: list[float]) -> str:
    """将浮点向量序列化为 pgvector 字面量 ``'[v1,v2,...]'``。

    psycopg2 原生不识别 pgvector 类型，零依赖方案：转成字符串后用
    ``::vector`` 强制转换（见 ingest/search_knowledge）。
    """
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"

# Register JSONB adapter
psycopg2.extras.register_default_jsonb(loads=json.loads)

# Module-level timezone default (used for HH:MM date parsing)
_timezone_offset: str = "+08:00"

# 锚定图片目标：只匹配 Markdown 图片目标与 HTML img src 内的本地路径，
# 远程 URL 里含 `/images/` 的片段不命中。
_MD_IMAGE_TARGET_RE = re.compile(r'(!\[[^\]]*\]\()([^\s)]+)([^)]*\))')
_HTML_IMAGE_SRC_RE = re.compile(
    r'(<img\b[^>]*?\bsrc=)(["\'])([^"\']+)(\2)', re.IGNORECASE)
_DATE_IN_PATH_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def rewrite_article_image_content(
    content: str,
    mapping: Dict[str, str],
    image_storage: Any,
    candidate_dates: List[str],
) -> Tuple[str, bool, bool]:
    """Rewrite image targets in *content* in a single anchored pass.

    Returns ``(new_content, changed, has_unresolved_legacy)``:

    - ``mapping`` (old remote URL → ``news/{D}/images/xxx``) is applied
      longest-URL-first so a short URL never matches inside a longer one.
    - Legacy bare ``images/...`` targets are normalized to
      ``news/{date}/images/...`` only when the object exists in
      *image_storage* for one of *candidate_dates*; otherwise the bare
      path is kept and ``has_unresolved_legacy`` is set.
    - Remote URLs, protocol-relative ``//``, ``/media/...`` and already
      dated ``news/YYYY-MM-DD/images/...`` targets are not matched.
    """
    original = content
    if not content:
        return content, False, False

    new_content = content
    if mapping:
        for old_url in sorted(mapping, key=len, reverse=True):
            if old_url:
                new_content = new_content.replace(old_url, mapping[old_url])

    unresolved = False
    dates = [d for d in candidate_dates if d]

    def _rewrite_target(target: str) -> str:
        nonlocal unresolved
        if not target.startswith("images/"):
            return target
        for date in dates:
            key = f"news/{date}/{target}"
            if image_storage.exists(key):
                return key
        unresolved = True
        logger.warning("legacy image path not found in storage: %s", target)
        return target

    def _md_sub(m: "re.Match[str]") -> str:
        return m.group(1) + _rewrite_target(m.group(2)) + m.group(3)

    def _html_sub(m: "re.Match[str]") -> str:
        return (m.group(1) + m.group(2) + _rewrite_target(m.group(3))
                + m.group(4))

    out = _MD_IMAGE_TARGET_RE.sub(_md_sub, new_content)
    out = _HTML_IMAGE_SRC_RE.sub(_html_sub, out)
    return out, out != original, unresolved

# ═══════════════════════════════════════════════════════════════════
# Batch UPSERT SQL templates (used by save_news_data)
# ═══════════════════════════════════════════════════════════════════

_COLUMNS = """title, source_id, source_name, source_type,
        tier, priority, url, mobile_url, rank,
        guid, published_at, crawled_at, summary, author,
        content, category, tags,
        crawled_from,
        ranks, heat_score,
        sentiment_score"""

_INSERT_PREFIX = f"INSERT INTO news_articles ({_COLUMNS}) VALUES %s"

_UPDATE_SET = """title = EXCLUDED.title,
        rank = EXCLUDED.rank,
        mobile_url = EXCLUDED.mobile_url,
        updated_at = NOW(),
        priority = EXCLUDED.priority,
        tier = EXCLUDED.tier,
        summary = EXCLUDED.summary,
        category = EXCLUDED.category,
        tags = EXCLUDED.tags,
        ranks = EXCLUDED.ranks,
        heat_score = EXCLUDED.heat_score,
        sentiment_score = EXCLUDED.sentiment_score,
        content = CASE
            WHEN news_articles.content IS NULL OR news_articles.content = ''
            THEN EXCLUDED.content
            ELSE news_articles.content
        END"""

_UPDATE_SET_OVERWRITE = """title = EXCLUDED.title,
        rank = EXCLUDED.rank,
        mobile_url = EXCLUDED.mobile_url,
        updated_at = NOW(),
        priority = EXCLUDED.priority,
        tier = EXCLUDED.tier,
        summary = EXCLUDED.summary,
        category = EXCLUDED.category,
        tags = EXCLUDED.tags,
        sentiment_score = EXCLUDED.sentiment_score,
        content = EXCLUDED.content"""

_HOTLIST_INSERT_SQL = f"""{_INSERT_PREFIX}
ON CONFLICT (url)
WHERE source_type = 'hotlist' AND url != ''
DO UPDATE SET
        content = EXCLUDED.content,
        updated_at = NOW()
WHERE (news_articles.content IS NULL OR news_articles.content = '')
  AND EXCLUDED.content IS NOT NULL
  AND EXCLUDED.content != ''
RETURNING url, content"""

_RSS_INSERT_SQL = f"""{_INSERT_PREFIX}
ON CONFLICT (source_id, guid)
WHERE source_type = 'rss' AND guid != ''
DO UPDATE SET {_UPDATE_SET}
RETURNING source_id, guid, url, content"""

_RSS_INSERT_SKIP_SQL = f"""{_INSERT_PREFIX}
ON CONFLICT (source_id, guid)
WHERE source_type = 'rss' AND guid != ''
DO NOTHING"""

_MANUAL_INSERT_SQL = f"""{_INSERT_PREFIX}
ON CONFLICT (source_id, url)
WHERE source_type = 'manual' AND url != ''
DO UPDATE SET {_UPDATE_SET_OVERWRITE}
RETURNING url, content"""

_MANUAL_INSERT_SKIP_SQL = f"""{_INSERT_PREFIX}
ON CONFLICT (source_id, url)
WHERE source_type = 'manual' AND url != ''
DO NOTHING"""

_FALLBACK_INSERT_SQL = f"{_INSERT_PREFIX}\nRETURNING url, content"

# get_recent_news 排序白名单 — ORDER BY 无法参数化，只允许查表取值拼接。
# 每个子句都以 created_at 收尾作决胜键，保证并列分数时分页顺序确定。
_RECENT_NEWS_ORDER_BY = {
    "created": "created_at DESC NULLS LAST, heat_score DESC NULLS LAST",
    "heat": "heat_score DESC NULLS LAST, created_at DESC NULLS LAST",
    "sentiment": "sentiment_score DESC NULLS LAST, created_at DESC NULLS LAST",
}

# 新闻提炼派生层的水合条件：副表行必须与主表当前正文一致
# （sha256(前 4000 字符)）。refetch 覆盖正文后旧提炼行自动失配、
# 被检索侧排除，由 backfill 重新提炼。content 为 NULL 时
# sha256 结果为 NULL，等值比较不成立——正好排除无正文行。
_DISTILLED_FRESH_JOIN = (
    "JOIN news_distilled d ON d.url = a.url AND d.content_hash = "
    "encode(sha256(convert_to(left(a.content, 4000), 'UTF8')), 'hex')"
)

# 检索侧水合摘要：副表 summary（LLM 重写版）优先、主表回退——
# backfill/retry 路径只写副表时主表摘要仍是站点原文。
_SUMMARY_HYDRATE = "COALESCE(NULLIF(d.summary, ''), a.summary) AS summary"

# search_news 水合用 LEFT JOIN：无新鲜提炼行的命中（jieba 模式
# 全库 / backfill 未补齐 / refetch 后 hash 失配）仍返回——主表字段照常、
# 提炼字段置 NULL。词面命中绝不静默丢结果（§5：旧功能不被新功能拖累）。
# get_entity_news / get_market_summary 保持 INNER：聚合语义要求有提炼行，
# 层空走 available=false 降级。
_DISTILLED_FRESH_LEFT = (
    "LEFT JOIN news_distilled d ON d.url = a.url AND d.content_hash = "
    "encode(sha256(convert_to(left(a.content, 4000), 'UTF8')), 'hex')"
)

# hot-news 搜索命中文本：主表三字段 + 新鲜提炼行 summary/key_facts。
# 仅在 search 非空时与 _DISTILLED_FRESH_LEFT 一起拼进查询。
_SEARCH_TEXT_DISTILLED = (
    "(a.title || ' ' || COALESCE(a.summary, '')"
    " || ' ' || COALESCE(a.content, '')"
    " || ' ' || COALESCE(d.summary, '')"
    " || ' ' || COALESCE(d.key_facts::text, ''))"
)


def _rowcount(cur, fallback: int = 0) -> int:
    value = getattr(cur, "rowcount", None)
    if isinstance(value, int) and value >= 0:
        return value
    return int(fallback or 0)


def _load_schema() -> str:
    """Read the PostgreSQL schema DDL from schema_postgres.sql."""
    schema_path = Path(__file__).parent / "postgres.sql"
    if not schema_path.exists():
        raise FileNotFoundError(
            f"PostgreSQL schema file not found: {schema_path}"
        )
    return schema_path.read_text(encoding="utf-8")


def _to_timestamptz(value: str, fallback_date: Optional[str]) -> Optional[datetime]:
    """Convert a time string (HH:MM or ISO 8601) to a datetime."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        pass
    if ":" in value and len(value.split(":")[0]) <= 2 and fallback_date:
        try:
            return datetime.fromisoformat(
                f"{fallback_date}T{value}:00{_timezone_offset}"
            )
        except (ValueError, TypeError):
            pass
    return None


class PostgreSQL:
    """PostgreSQL connection pool and CRUD operations.

    Usage::

        db = PostgreSQL({"host": "localhost", "port": 5432, ...})
        db.connect()
        db.init_schema()
        db.save_news_data(news_data, source_tiers)
        articles = db.get_recent_news(limit=10)
        db.close()
    """

    def __init__(self, pg_config: Dict[str, Any]):
        self._config = pg_config
        self._pool: Optional[ThreadedConnectionPool] = None

    # ── Lifecycle ──────────────────────────────────────────────────

    def connect(self) -> None:
        """Create the connection pool."""
        if self._pool is not None:
            return
        self._pool = ThreadedConnectionPool(
            minconn=self._config.get("min_connections", 2),
            maxconn=self._config.get("max_connections", 10),
            host=self._config["host"],
            port=self._config["port"],
            dbname=self._config["database"],
            user=self._config["user"],
            password=self._config["password"],
            options="-c timezone=Asia/Shanghai",
        )

    def close(self) -> None:
        """Close the connection pool."""
        if self._pool is not None:
            self._pool.closeall()
            self._pool = None
            print("[DB] Connection pool closed")

    def init_schema(self) -> None:
        """Run schema DDL if tables do not yet exist, then apply migrations."""
        if not self._schema_ready():
            conn = self._pool.getconn()
            try:
                with conn.cursor() as cur:
                    cur.execute(_load_schema())
                conn.commit()
                print("[DB] Schema initialized successfully")
            finally:
                self._pool.putconn(conn)
        else:
            print("[DB] Schema already exists — running migrations.")

        # Agent 表先建：migration 009 会 ALTER agent_messages，全新库上空表
        # 会让该 migration 抛 UndefinedTable（_init_agent_schema 本身幂等）。
        self._init_agent_schema()

        # Always run migrations (idempotent)
        self._run_migrations()

    def _run_migrations(self) -> None:
        """Idempotent schema migrations."""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                # Migration 001: rebuild full-text index to include content
                # (previous index may have been dropped or never included content)
                cur.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM pg_indexes
                        WHERE indexname = 'idx_fulltext'
                          AND indexdef LIKE '%COALESCE(content%'
                    )"""
                )
                has_content_in_index = cur.fetchone()[0]
                if not has_content_in_index:
                    print("[DB] Migrating: rebuilding idx_fulltext to include content...")
                    cur.execute("DROP INDEX IF EXISTS idx_fulltext")
                    cur.execute(
                        """CREATE INDEX idx_fulltext ON news_articles
                           USING GIN (to_tsvector('simple',
                               title || ' ' || COALESCE(summary, '') || ' '
                               || COALESCE(content, '')))"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: idx_fulltext rebuilt with content.")

                # Migration 002: create pg_trgm extension + trigram index for CJK search
                cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
                cur.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM pg_indexes
                        WHERE indexname = 'idx_fulltext_trgm'
                    )"""
                )
                has_trgm_index = cur.fetchone()[0]
                if not has_trgm_index:
                    print("[DB] Migrating: creating idx_fulltext_trgm for CJK ILIKE search...")
                    cur.execute(
                        """CREATE INDEX idx_fulltext_trgm ON news_articles
                           USING GIN ((title || ' ' || COALESCE(summary, '')
                           || ' ' || COALESCE(content, '')) gin_trgm_ops)"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: idx_fulltext_trgm created.")

                # Migration 003: create failed_tasks table for failure recording & lazy retry
                cur.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM information_schema.tables
                        WHERE table_schema = 'public'
                          AND table_name = 'failed_tasks'
                    )"""
                )
                has_failed_tasks = cur.fetchone()[0]
                if not has_failed_tasks:
                    print("[DB] Migrating: creating failed_tasks table...")
                    cur.execute(
                        """CREATE TABLE IF NOT EXISTS failed_tasks (
                            id              BIGSERIAL PRIMARY KEY,
                            task_type       VARCHAR(50) NOT NULL,
                            context         JSONB NOT NULL DEFAULT '{}',
                            retry_times     INTEGER NOT NULL DEFAULT 0,
                            max_retry       INTEGER NOT NULL DEFAULT 3,
                            last_retry      TIMESTAMPTZ DEFAULT NULL,
                            status          VARCHAR(20) NOT NULL DEFAULT 'pending'
                                                CHECK (status IN ('pending', 'failed', 'completed')),
                            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )"""
                    )
                    cur.execute(
                        """CREATE INDEX IF NOT EXISTS idx_failed_tasks_status
                           ON failed_tasks (status, task_type, retry_times)"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: failed_tasks table created.")

                # 去重索引表达式迁移：旧索引建在 (context->>'url')，NULL 互不
                # 相等使无 url 的 task 可重复插入。仅在索引缺失或仍是旧表达
                # 式时才 DROP+CREATE——无条件重建会每轮拿独占锁，且 DROP 与
                # CREATE 之间并发 record_failure 可插入重复 pending 行。
                cur.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM pg_indexes
                        WHERE indexname = 'idx_failed_tasks_dedup'
                          AND indexdef LIKE '%COALESCE%'
                    )"""
                )
                if not cur.fetchone()[0]:
                    print("[DB] Migrating: rebuilding idx_failed_tasks_dedup"
                          " with COALESCE expression...")
                    cur.execute("DROP INDEX IF EXISTS idx_failed_tasks_dedup")
                    cur.execute(
                        """CREATE UNIQUE INDEX idx_failed_tasks_dedup
                           ON failed_tasks (task_type, COALESCE(context->>'url', ''))
                           WHERE status = 'pending'"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: idx_failed_tasks_dedup rebuilt.")

                # Migration 004: change ranks column from SMALLINT[] to JSONB
                # for heat_score tracking with [rank, total] snapshots.
                cur.execute(
                    """SELECT data_type
                       FROM information_schema.columns
                       WHERE table_schema = 'public'
                         AND table_name = 'news_articles'
                         AND column_name = 'ranks'"""
                )
                col_type = cur.fetchone()
                if col_type and col_type[0] == 'ARRAY':
                    print("[DB] Migrating: changing ranks from SMALLINT[] to JSONB...")
                    cur.execute(
                        """ALTER TABLE news_articles
                           ALTER COLUMN ranks TYPE JSONB USING '[]'::jsonb"""
                    )
                    cur.execute(
                        """ALTER TABLE news_articles
                           ALTER COLUMN ranks SET DEFAULT '[]'::jsonb"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: ranks column converted to JSONB.")

                # Migration 006: change hotlist dedup from (source_id, url)
                # to (url) only, so same article from different source_ids
                # of the same provider is not duplicated.
                cur.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM pg_indexes
                        WHERE indexname = 'idx_dedup_hotlist'
                          AND indexdef LIKE '%source_id%'
                    )"""
                )
                if cur.fetchone()[0]:
                    print("[DB] Migrating: rebuilding idx_dedup_hotlist on (url) only...")
                    cur.execute("DROP INDEX IF EXISTS idx_dedup_hotlist")
                    cur.execute(
                        """CREATE UNIQUE INDEX idx_dedup_hotlist
                           ON news_articles (url)
                           WHERE source_type = 'hotlist' AND url != ''"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: idx_dedup_hotlist rebuilt on (url).")

                # Migration 007: add crawled_at column for original crawl timestamp
                cur.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'news_articles'
                          AND column_name = 'crawled_at'
                    )"""
                )
                if not cur.fetchone()[0]:
                    print("[DB] Migrating: adding crawled_at column...")
                    cur.execute(
                        """ALTER TABLE news_articles
                           ADD COLUMN crawled_at TIMESTAMPTZ DEFAULT NULL"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: crawled_at column added.")

                # Migration 008 (removed): news_images table was unused dead code

                # Migration 009: add agent_id + model_version to agent_messages
                cur.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'agent_messages'
                          AND column_name = 'agent_id'
                    )"""
                )
                if not cur.fetchone()[0]:
                    print("[DB] Migrating: adding agent_id + model_version to agent_messages...")
                    cur.execute(
                        """ALTER TABLE agent_messages
                           ADD COLUMN agent_id TEXT NOT NULL DEFAULT '0',
                           ADD COLUMN model_version TEXT NOT NULL DEFAULT ''"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: agent_messages extended with agent_id + model_version.")

                # Migration 010: rename agent_memories.agent_name -> memory_id.
                # Schema rename only: existing rows keep their values (no backfill).
                cur.execute(
                    """SELECT column_name
                       FROM information_schema.columns
                       WHERE table_schema = 'public'
                         AND table_name = 'agent_memories'
                         AND column_name IN ('agent_name', 'memory_id')"""
                )
                mem_cols = {r[0] for r in cur.fetchall()}
                if "agent_name" in mem_cols and "memory_id" not in mem_cols:
                    print("[DB] Migrating: renaming agent_memories.agent_name -> memory_id...")
                    cur.execute(
                        """ALTER TABLE agent_memories
                           RENAME COLUMN agent_name TO memory_id"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: agent_memories.memory_id renamed.")

                # Migration 011: agent_memories 语义检索 + session 提炼游标。
                # embedding 维度取自 KNOWLEDGE_EMBEDDING_DIM（与 knowledge_chunks
                # 同源）；换 embedding 模型需同时 DROP 重建两表。
                # 索引必须在 Migration 010 改名之后建（老库列名还是 agent_name）。
                cur.execute(
                    """CREATE INDEX IF NOT EXISTS idx_memories_memory_id
                       ON agent_memories (memory_id, created_at DESC)"""
                )
                cur.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'agent_memories'
                          AND column_name = 'embedding'
                    )"""
                )
                if not cur.fetchone()[0]:
                    print("[DB] Migrating: adding agent_memories.embedding...")
                    cur.execute(
                        f"""ALTER TABLE agent_memories
                            ADD COLUMN embedding vector({KNOWLEDGE_EMBEDDING_DIM})"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: agent_memories.embedding added.")
                # 索引无条件补建：列已存在但索引缺失（手工加列/半途状态）也要覆盖
                cur.execute(
                    """CREATE INDEX IF NOT EXISTS idx_memories_embedding
                       ON agent_memories USING hnsw (embedding vector_cosine_ops)"""
                )

                cur.execute(
                    """SELECT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname = 'uniq_memories_content'
                    )"""
                )
                if not cur.fetchone()[0]:
                    print("[DB] Migrating: deduping agent_memories + unique constraint...")
                    cur.execute(
                        """DELETE FROM agent_memories a USING agent_memories b
                           WHERE a.memory_id = b.memory_id
                             AND a.content = b.content
                             AND (COALESCE(a.created_at, 'epoch'), a.id)
                               < (COALESCE(b.created_at, 'epoch'), b.id)"""
                    )
                    removed = cur.rowcount
                    cur.execute(
                        """ALTER TABLE agent_memories
                           ADD CONSTRAINT uniq_memories_content
                           UNIQUE (memory_id, content)"""
                    )
                    conn.commit()
                    print(f"[DB] Migration complete: removed {removed} duplicate memories, "
                          "unique constraint added.")

                # 游标一次性初始化为各 session 当前最大消息 id：存量消息不重提炼。
                cur.execute("SELECT EXISTS (SELECT 1 FROM memory_extract_cursor)")
                if not cur.fetchone()[0]:
                    cur.execute(
                        """INSERT INTO memory_extract_cursor (session_id, last_message_id)
                           SELECT session_id, MAX(id) FROM agent_messages
                           GROUP BY session_id"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: memory_extract_cursor seeded.")

                # Migration 012: image_origins table (remote image URL -> local key)
                cur.execute(
                    """SELECT EXISTS (SELECT 1 FROM information_schema.tables
                       WHERE table_schema='public' AND table_name='image_origins')"""
                )
                if not cur.fetchone()[0]:
                    print("[DB] Migrating: creating image_origins table...")
                    cur.execute(
                        """CREATE TABLE IF NOT EXISTS image_origins (
                            original_url_hash CHAR(64) PRIMARY KEY,
                            original_url      TEXT NOT NULL,
                            storage_key       TEXT NULL,
                            referer           TEXT NOT NULL DEFAULT '',
                            created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )"""
                    )
                    cur.execute(
                        """CREATE INDEX IF NOT EXISTS idx_image_origins_pending
                           ON image_origins (created_at) WHERE storage_key IS NULL"""
                    )
                    cur.execute(
                        """CREATE INDEX IF NOT EXISTS idx_image_origins_storage_key
                           ON image_origins (storage_key)"""
                    )
                    conn.commit()
                    print("[DB] Migration complete: image_origins table created.")

                # Migration 013: P0 cold-memory schema (idempotent).
                cur.execute(
                    """SELECT data_type
                       FROM information_schema.columns
                       WHERE table_schema = 'public'
                         AND table_name = 'agent_messages'
                         AND column_name = 'id'"""
                )
                id_type_row = cur.fetchone()
                if id_type_row and id_type_row[0] != "bigint":
                    print("[DB] Migrating: widening agent_messages.id to BIGINT...")
                    cur.execute(
                        "ALTER TABLE agent_messages ALTER COLUMN id TYPE BIGINT")
                    cur.execute(
                        "ALTER SEQUENCE agent_messages_id_seq AS BIGINT")
                    conn.commit()
                    print("[DB] Migration complete: agent_messages.id is BIGINT.")

                cur.execute(
                    """SELECT conname, pg_get_constraintdef(oid)
                       FROM pg_constraint
                       WHERE conrelid = 'agent_messages'::regclass
                         AND contype = 'c'"""
                )
                constraints = cur.fetchall() or []
                has_tool_role = any(
                    "'tool'" in (definition or "")
                    and "role" in (definition or "")
                    for _, definition in constraints
                )
                if not has_tool_role:
                    for conname, definition in constraints:
                        if ("role" in (definition or "")
                                and "'user'" in (definition or "")
                                and "'assistant'" in (definition or "")):
                            safe_name = str(conname).replace('"', '""')
                            cur.execute(
                                f'ALTER TABLE agent_messages '
                                f'DROP CONSTRAINT IF EXISTS "{safe_name}"')
                    cur.execute(
                        """ALTER TABLE agent_messages
                           ADD CONSTRAINT agent_messages_role_check
                           CHECK (role IN ('user', 'assistant', 'tool'))"""
                    )
                    conn.commit()

                cur.execute(
                    """ALTER TABLE agent_sessions
                       ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'owner',
                       ADD COLUMN IF NOT EXISTS ttl_override_days INTEGER,
                       ADD COLUMN IF NOT EXISTS owner_agent_id TEXT NOT NULL DEFAULT '0'"""
                )
                cur.execute(
                    """ALTER TABLE agent_messages
                       ADD COLUMN IF NOT EXISTS turn_id BIGINT,
                       ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'owner',
                       ADD COLUMN IF NOT EXISTS content_ref TEXT,
                       ADD COLUMN IF NOT EXISTS tool_calls JSONB,
                       ADD COLUMN IF NOT EXISTS tool_call_id TEXT,
                       ADD COLUMN IF NOT EXISTS tool_name TEXT,
                       ADD COLUMN IF NOT EXISTS reasoning TEXT,
                       ADD COLUMN IF NOT EXISTS reasoning_ref TEXT,
                       ADD COLUMN IF NOT EXISTS token_count INTEGER NOT NULL DEFAULT 0,
                       ADD COLUMN IF NOT EXISTS redacted BOOLEAN NOT NULL DEFAULT false"""
                )
                cur.execute(
                    """ALTER TABLE agent_usage
                       ADD COLUMN IF NOT EXISTS turn_id BIGINT,
                       ADD COLUMN IF NOT EXISTS agent_id TEXT NOT NULL DEFAULT '0',
                       ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'owner'"""
                )
                cur.execute(
                    """ALTER TABLE agent_context_events
                       ADD COLUMN IF NOT EXISTS turn_id BIGINT,
                       ADD COLUMN IF NOT EXISTS agent_id TEXT NOT NULL DEFAULT '0',
                       ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'owner'"""
                )

                # Backfill legacy messages into completed turns (only if any
                # row still lacks turn_id; safe to re-run after partial runs).
                cur.execute(
                    "SELECT EXISTS (SELECT 1 FROM agent_messages WHERE turn_id IS NULL)")
                has_unassigned = cur.fetchone()
                if has_unassigned and has_unassigned[0]:
                    cur.execute(
                        """SELECT id, session_id, role, agent_id, user_id,
                                  content, created_at
                           FROM agent_messages
                           WHERE turn_id IS NULL
                           ORDER BY session_id, id"""
                    )
                    legacy_rows = cur.fetchall() or []
                    groups: list[dict] = []
                    current: dict | None = None
                    for row in legacy_rows:
                        msg_id, session_id, role = row[0], row[1], row[2]
                        agent_id = row[3] if len(row) > 3 and row[3] else "0"
                        user_id = row[4] if len(row) > 4 and row[4] else "owner"
                        created_at = row[6] if len(row) > 6 else None
                        if (current is None or role == "user"
                                or session_id != current["session_id"]):
                            current = {
                                "session_id": session_id,
                                "agent_id": agent_id,
                                "user_id": user_id,
                                "ids": [],
                                "user_message_id": None,
                                "started_at": created_at,
                                "ended_at": created_at,
                            }
                            groups.append(current)
                        current["ids"].append(msg_id)
                        if role == "user" and current["user_message_id"] is None:
                            current["user_message_id"] = msg_id
                        current["ended_at"] = created_at
                    for group in groups:
                        cur.execute(
                            """INSERT INTO agent_turns
                               (session_id, user_id, agent_id, user_message_id,
                                state, started_at, ended_at)
                               VALUES (%s, %s, %s, %s, 'completed',
                                       COALESCE(%s, NOW()), %s)
                               RETURNING id""",
                            (group["session_id"], group["user_id"],
                             group["agent_id"], group["user_message_id"],
                             group["started_at"], group["ended_at"]),
                        )
                        turn_id = cur.fetchone()[0]
                        cur.execute(
                            "UPDATE agent_messages SET turn_id = %s WHERE id = ANY(%s)",
                            (turn_id, group["ids"]),
                        )
                    conn.commit()

                for statement in (
                    """CREATE INDEX IF NOT EXISTS idx_agent_messages_session_id
                       ON agent_messages(session_id, id)""",
                    """CREATE INDEX IF NOT EXISTS idx_agent_messages_turn
                       ON agent_messages(turn_id)""",
                    """CREATE INDEX IF NOT EXISTS idx_agent_messages_user_session
                       ON agent_messages(user_id, session_id)""",
                    """CREATE INDEX IF NOT EXISTS idx_agent_turns_session
                       ON agent_turns(session_id, id)""",
                ):
                    cur.execute(statement)
                conn.commit()

                # Migration 014: P1 facts, retrieval chunks, deadletter and
                # migration state (idempotent).
                for statement in (
                    """CREATE TABLE IF NOT EXISTS agent_facts (
                        fact_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        user_id TEXT NOT NULL DEFAULT 'owner',
                        scope TEXT NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'active'
                            CHECK (status IN ('active', 'superseded')),
                        source_message_ids BIGINT[] NOT NULL DEFAULT '{}',
                        version INTEGER NOT NULL DEFAULT 1,
                        superseded_by UUID,
                        conflict_flag BOOLEAN NOT NULL DEFAULT false,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )""",
                    """CREATE INDEX IF NOT EXISTS idx_agent_facts_scope
                       ON agent_facts (user_id, scope, status)""",
                    """CREATE INDEX IF NOT EXISTS idx_agent_facts_sources
                       ON agent_facts USING GIN (source_message_ids)""",
                    """CREATE TABLE IF NOT EXISTS agent_fact_versions (
                        id BIGSERIAL PRIMARY KEY,
                        fact_id UUID NOT NULL,
                        version INTEGER NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL,
                        source_message_ids BIGINT[] NOT NULL DEFAULT '{}',
                        op TEXT NOT NULL CHECK (op IN
                            ('add', 'update', 'supersede',
                             'consolidate', 'legacy')),
                        reason TEXT NOT NULL DEFAULT '',
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (fact_id, version)
                    )""",
                    """CREATE TABLE IF NOT EXISTS retrieval_chunks (
                        chunk_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        user_id TEXT NOT NULL DEFAULT 'owner',
                        session_id INTEGER NOT NULL,
                        agent_id TEXT NOT NULL DEFAULT '0',
                        source_kind TEXT NOT NULL CHECK (source_kind IN
                            ('message', 'session_summary', 'legacy_summary')),
                        source_message_ids BIGINT[] NOT NULL DEFAULT '{}',
                        message_start_id BIGINT,
                        message_end_id BIGINT,
                        offset_start INTEGER NOT NULL DEFAULT 0,
                        offset_end INTEGER NOT NULL DEFAULT 0,
                        content TEXT NOT NULL,
                        search_tokens TEXT NOT NULL DEFAULT '',
                        token_count INTEGER NOT NULL DEFAULT 0,
                        embedding vector(%s),
                        embedding_model TEXT NOT NULL DEFAULT '',
                        tsv TSVECTOR,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )""".replace("%s", str(KNOWLEDGE_EMBEDDING_DIM)),
                    """CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_tsv
                       ON retrieval_chunks USING GIN (tsv)""",
                    """CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_user_session
                       ON retrieval_chunks (user_id, session_id)""",
                    """CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_sources
                       ON retrieval_chunks USING GIN (source_message_ids)""",
                    """CREATE TABLE IF NOT EXISTS agent_memory_deadletter (
                        id BIGSERIAL PRIMARY KEY,
                        kind TEXT NOT NULL
                            CHECK (kind IN ('extract', 'consolidate')),
                        session_id INTEGER,
                        scope TEXT NOT NULL DEFAULT '',
                        message_start_id BIGINT,
                        message_end_id BIGINT,
                        reason TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 1,
                        payload_ref TEXT NOT NULL DEFAULT '',
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        replayed_at TIMESTAMPTZ
                    )""",
                    """CREATE TABLE IF NOT EXISTS agent_migration_state (
                        name TEXT PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )""",
                    """CREATE INDEX IF NOT EXISTS idx_agent_messages_content_trgm
                       ON agent_messages USING GIN (content gin_trgm_ops)""",
                ):
                    cur.execute(statement)
                conn.commit()

                # Migration 015: P2 layered context blocks (idempotent).
                for statement in (
                    """CREATE TABLE IF NOT EXISTS context_blocks (
                        block_id BIGSERIAL PRIMARY KEY,
                        session_id INTEGER NOT NULL,
                        user_id TEXT NOT NULL DEFAULT 'owner',
                        ordinal INTEGER NOT NULL,
                        state TEXT NOT NULL
                            CHECK (state IN ('raw', 'compressed', 'merged')),
                        message_start_id BIGINT,
                        message_end_id BIGINT,
                        turn_start_id BIGINT,
                        turn_end_id BIGINT,
                        token_count INTEGER NOT NULL DEFAULT 0,
                        summary TEXT NOT NULL DEFAULT '',
                        source_block_ids BIGINT[] NOT NULL DEFAULT '{}',
                        summarizer_version TEXT NOT NULL DEFAULT '',
                        merge_depth INTEGER NOT NULL DEFAULT 0,
                        active BOOLEAN NOT NULL DEFAULT true,
                        replaced_by_block_id BIGINT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )""",
                    """CREATE INDEX IF NOT EXISTS idx_context_blocks_session_active
                       ON context_blocks(session_id, active, ordinal)""",
                    """CREATE INDEX IF NOT EXISTS idx_context_blocks_user_session
                       ON context_blocks(user_id, session_id)""",
                    """CREATE UNIQUE INDEX IF NOT EXISTS
                       idx_context_blocks_session_ordinal
                       ON context_blocks(session_id, ordinal)
                       WHERE active = true""",
                ):
                    cur.execute(statement)
                conn.commit()

                # Migration 016: P3 semantic retrieval HNSW index (idempotent).
                cur.execute(
                    """CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_embedding
                       ON retrieval_chunks USING hnsw (embedding vector_cosine_ops)"""
                )
                conn.commit()

                # Migration 017: dedupe retrieval_chunks then enforce a unique
                # source span so extraction retries are idempotent.
                cur.execute(
                    """DELETE FROM retrieval_chunks a
                       USING retrieval_chunks b
                       WHERE a.ctid <> b.ctid
                         AND a.session_id = b.session_id
                         AND a.source_kind = b.source_kind
                         AND COALESCE(a.message_start_id, -1) = COALESCE(b.message_start_id, -1)
                         AND COALESCE(a.message_end_id, -1) = COALESCE(b.message_end_id, -1)
                         AND a.offset_start = b.offset_start
                         AND a.offset_end = b.offset_end
                         AND md5(a.content) = md5(b.content)
                         AND (a.created_at, a.ctid) < (b.created_at, b.ctid)"""
                )
                cur.execute(
                    """CREATE UNIQUE INDEX IF NOT EXISTS uq_retrieval_chunks_source_span
                       ON retrieval_chunks (
                           session_id,
                           source_kind,
                           COALESCE(message_start_id, -1),
                           COALESCE(message_end_id, -1),
                           offset_start,
                           offset_end,
                           md5(content)
                       )"""
                )
                conn.commit()

        finally:
            self._pool.putconn(conn)

    def _init_agent_schema(self) -> None:
        """初始化 agent 子系统所需的所有表（幂等）。"""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS agent_sessions (
                        id SERIAL PRIMARY KEY,
                        title TEXT NOT NULL DEFAULT '新会话',
                        message_count INTEGER DEFAULT 0,
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        updated_at TIMESTAMPTZ DEFAULT NOW(),
                        user_id TEXT NOT NULL DEFAULT 'owner',
                        ttl_override_days INTEGER,
                        owner_agent_id TEXT NOT NULL DEFAULT '0'
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS agent_messages (
                        id BIGSERIAL PRIMARY KEY,
                        session_id INTEGER NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
                        role TEXT NOT NULL CONSTRAINT agent_messages_role_check
                            CHECK (role IN ('user', 'assistant', 'tool')),
                        agent_id TEXT NOT NULL DEFAULT '0',
                        model_version TEXT NOT NULL DEFAULT '',
                        content TEXT NOT NULL DEFAULT '',
                        created_at TIMESTAMPTZ DEFAULT NOW(),
                        turn_id BIGINT,
                        user_id TEXT NOT NULL DEFAULT 'owner',
                        content_ref TEXT,
                        tool_calls JSONB,
                        tool_call_id TEXT,
                        tool_name TEXT,
                        reasoning TEXT,
                        reasoning_ref TEXT,
                        token_count INTEGER NOT NULL DEFAULT 0,
                        redacted BOOLEAN NOT NULL DEFAULT false
                    );
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_agent_messages_session
                        ON agent_messages(session_id, created_at);
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_agent_messages_session_id
                        ON agent_messages(session_id, id);
                """)
                # 依赖新列（turn_id/user_id）的索引由 _run_migrations 在
                # ADD COLUMN 迁移之后创建；旧库 CREATE TABLE 是 no-op，不能先建。
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS agent_turns (
                        id BIGSERIAL PRIMARY KEY,
                        session_id INTEGER NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
                        user_id TEXT NOT NULL DEFAULT 'owner',
                        agent_id TEXT NOT NULL DEFAULT '0',
                        user_message_id BIGINT,
                        state TEXT NOT NULL DEFAULT 'running'
                            CONSTRAINT agent_turns_state_check
                            CHECK (state IN ('running', 'completed', 'interrupted', 'error', 'dirty')),
                        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        ended_at TIMESTAMPTZ
                    );
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_agent_turns_session
                        ON agent_turns(session_id, id);
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS agent_memories (
                        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        session_id  TEXT NOT NULL,
                        memory_id   TEXT NOT NULL DEFAULT '',
                        memory_type TEXT NOT NULL DEFAULT 'summary',
                        content     TEXT NOT NULL,
                        created_at  TIMESTAMPTZ DEFAULT now(),
                        updated_at  TIMESTAMPTZ DEFAULT now()
                    );
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_memories_session
                        ON agent_memories (session_id, created_at DESC);
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_memories_search
                        ON agent_memories USING GIN (to_tsvector('english', content));
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_memories_search_trgm
                        ON agent_memories USING GIN (content gin_trgm_ops);
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS memory_extract_cursor (
                        session_id      INTEGER PRIMARY KEY
                                        REFERENCES agent_sessions(id) ON DELETE CASCADE,
                        last_message_id BIGINT NOT NULL
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS agent_usage (
                        id BIGSERIAL PRIMARY KEY,
                        session_id TEXT NOT NULL DEFAULT '',
                        turn_id BIGINT,
                        agent_id TEXT NOT NULL DEFAULT '0',
                        user_id TEXT NOT NULL DEFAULT 'owner',
                        model TEXT NOT NULL DEFAULT '',
                        purpose TEXT NOT NULL DEFAULT 'chat',
                        prompt_tokens INTEGER NOT NULL DEFAULT 0,
                        completion_tokens INTEGER NOT NULL DEFAULT 0,
                        cached_tokens INTEGER NOT NULL DEFAULT 0,
                        latency_ms INTEGER NOT NULL DEFAULT 0,
                        context_breakdown JSONB NOT NULL DEFAULT '{}'::jsonb,
                        ephemeral BOOLEAN NOT NULL DEFAULT false,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_agent_usage_created
                        ON agent_usage(created_at DESC);
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_agent_usage_session
                        ON agent_usage(session_id, created_at DESC);
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS agent_context_events (
                        id BIGSERIAL PRIMARY KEY,
                        session_id TEXT NOT NULL DEFAULT '',
                        turn_id BIGINT,
                        agent_id TEXT NOT NULL DEFAULT '0',
                        user_id TEXT NOT NULL DEFAULT 'owner',
                        event TEXT NOT NULL,
                        tokens INTEGER NOT NULL DEFAULT 0,
                        latency_ms INTEGER NOT NULL DEFAULT 0,
                        detail JSONB NOT NULL DEFAULT '{}'::jsonb,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_agent_context_events_created
                        ON agent_context_events(created_at DESC);
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_agent_context_events_session
                        ON agent_context_events(session_id, created_at DESC);
                """)
                # ── 知识库（Phase 3，pgvector 语义检索） ────────────────
                # pgvector 扩展（pgvector/pgvector:pg16 镜像预装，trusted，
                # 非 superuser 的库 owner 可直接 CREATE EXTENSION）
                cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
                cur.execute(f"""
                    CREATE TABLE IF NOT EXISTS knowledge_chunks (
                        id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        source      TEXT NOT NULL,
                        namespace   TEXT NOT NULL DEFAULT '',
                        content     TEXT NOT NULL,
                        embedding   vector({KNOWLEDGE_EMBEDDING_DIM}),
                        metadata    JSONB DEFAULT '{{}}'::jsonb,
                        created_at  TIMESTAMPTZ DEFAULT NOW()
                    );
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_knowledge_namespace
                        ON knowledge_chunks (namespace);
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_knowledge_embedding
                        ON knowledge_chunks USING hnsw (embedding vector_cosine_ops);
                """)
                # ── 新闻提炼派生层（news_distilled + news_embeddings） ─────
                # 原始层 news_articles schema 零改动；副表按 url 键，可删
                # 可重建。jieba 模式无写入方，表空即降级，零特判。
                # 维度与 knowledge_chunks 同源（KNOWLEDGE_EMBEDDING_DIM），
                # 换 embedding 模型需 DROP 重建本表——主表不受影响。
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS news_distilled (
                        url           TEXT PRIMARY KEY,
                        content_hash  TEXT NOT NULL,
                        summary       TEXT,
                        event_type    TEXT,
                        entities      JSONB DEFAULT '[]',
                        key_facts     JSONB DEFAULT '[]',
                        significance  SMALLINT CHECK (significance BETWEEN 0 AND 100),
                        model         TEXT,
                        distilled_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                    );
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_distilled_event_type
                        ON news_distilled (event_type);
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_distilled_entities
                        ON news_distilled USING GIN (entities jsonb_path_ops);
                """)
                cur.execute(f"""
                    CREATE TABLE IF NOT EXISTS news_embeddings (
                        url          TEXT PRIMARY KEY,
                        embedding    vector({KNOWLEDGE_EMBEDDING_DIM}),
                        embedded_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                    );
                """)
                cur.execute("""
                    CREATE INDEX IF NOT EXISTS idx_news_embeddings_hnsw
                        ON news_embeddings USING hnsw (embedding vector_cosine_ops);
                """)
                # ── 角色系统（agent_definitions + agent_knowledge） ────────
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS agent_definitions (
                        id           TEXT PRIMARY KEY,
                        name         TEXT NOT NULL,
                        description  TEXT NOT NULL DEFAULT '',
                        system_prompt TEXT NOT NULL,
                        tools        JSONB NOT NULL DEFAULT '[]',
                        knowledge_id TEXT,
                        metadata     JSONB NOT NULL DEFAULT '{}',
                        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS agent_knowledge (
                        id          TEXT PRIMARY KEY,
                        name        TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        namespace   TEXT NOT NULL UNIQUE,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                # agent_sessions 加 agent_id 列（如不存在）
                cur.execute("""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_name='agent_sessions' AND column_name='agent_id'
                        ) THEN
                            ALTER TABLE agent_sessions ADD COLUMN agent_id TEXT;
                        END IF;
                    END $$;
                """)
                # 主会话标记：同一时刻至多一行 is_main=true（set_main_session 单 UPDATE 归一）
                cur.execute("""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_name='agent_sessions' AND column_name='is_main'
                        ) THEN
                            ALTER TABLE agent_sessions ADD COLUMN is_main boolean DEFAULT false;
                        END IF;
                    END $$;
                """)
                # ── 新闻源（已废弃，数据来自 config.yaml） ──────────────
            conn.commit()
            print("[DB] Agent schema initialized")
        finally:
            self._pool.putconn(conn)

    def create_agent_session(self, title: str = "新会话") -> int:
        """创建新会话，返回 session_id。"""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO agent_sessions (title) VALUES (%s) RETURNING id",
                    (title,),
                )
                session_id = cur.fetchone()[0]
            conn.commit()
            return session_id
        finally:
            self._pool.putconn(conn)

    def get_agent_sessions(self, limit: int = 20, offset: int = 0) -> list[dict]:
        """获取会话列表（按 updated_at 倒序）。"""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, title, message_count, created_at,
                              updated_at, owner_agent_id
                       FROM agent_sessions
                       ORDER BY updated_at DESC
                       LIMIT %s OFFSET %s""",
                    (limit, offset),
                )
                rows = cur.fetchall()
                return [
                    {
                        "id": r[0], "title": r[1], "message_count": r[2],
                        "created_at": r[3].isoformat() if r[3] else None,
                        "updated_at": r[4].isoformat() if r[4] else None,
                        "owner_agent_id": (
                            str(r[5] or "0") if len(r) > 5 else "0"),
                    }
                    for r in rows
                ]
        finally:
            self._pool.putconn(conn)

    def delete_agent_session(self, session_id: int) -> bool:
        """Delete a session and all session-scoped derived rows atomically.

        Cascades agent_messages/agent_turns/cursor via FK, and explicitly
        removes retrieval chunks, blocks, deadletters, legacy memories,
        usage/events, and trims or deletes facts sourced from this session.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id FROM agent_sessions WHERE id = %s",
                    (session_id,),
                )
                row = cur.fetchone()
                user_id = str(row[0] or "owner") if row else "owner"
                cur.execute(
                    "SELECT id FROM agent_messages WHERE session_id = %s",
                    (session_id,),
                )
                message_ids = [
                    int(r[0]) if isinstance(r, (tuple, list)) else int(r)
                    for r in (cur.fetchall() or []) if r is not None
                ]
                cur.execute(
                    "DELETE FROM agent_memories WHERE session_id = %s",
                    (str(session_id),),
                )
                cur.execute(
                    "DELETE FROM retrieval_chunks WHERE session_id = %s",
                    (session_id,),
                )
                cur.execute(
                    "DELETE FROM context_blocks WHERE session_id = %s",
                    (session_id,),
                )
                cur.execute(
                    "DELETE FROM agent_memory_deadletter WHERE session_id = %s",
                    (session_id,),
                )
                cur.execute(
                    "DELETE FROM agent_usage WHERE session_id = %s",
                    (str(session_id),),
                )
                cur.execute(
                    "DELETE FROM agent_context_events WHERE session_id = %s",
                    (str(session_id),),
                )
                self._cleanup_facts_for_deleted_messages(
                    cur, user_id, message_ids)
                cur.execute(
                    "DELETE FROM agent_sessions WHERE id = %s",
                    (session_id,),
                )
                deleted = _rowcount(cur) > 0
        return deleted

    # ── 主会话标记 ──────────────────────────────────────────────────

    def get_main_session(self) -> Optional[Dict]:
        """返回主会话 ``{id, title}``；无主会话返回 None。"""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, title FROM agent_sessions WHERE is_main LIMIT 1")
                row = cur.fetchone()
            return {"id": row[0], "title": row[1]} if row else None
        finally:
            self._pool.putconn(conn)

    def set_main_session(self, session_id: int) -> None:
        """置主会话。单 UPDATE 全表归一：``is_main = (id = %s)``。"""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE agent_sessions SET is_main = (id = %s)",
                    (session_id,),
                )
            conn.commit()
        finally:
            self._pool.putconn(conn)

    def update_session_title(self, session_id: int, title: str) -> bool:
        """改写会话标题。返回是否命中存在的行。"""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE agent_sessions SET title = %s WHERE id = %s",
                    (title, session_id),
                )
                updated = cur.rowcount > 0
            conn.commit()
            return updated
        finally:
            self._pool.putconn(conn)

    def get_first_user_message(self, session_id: int,
                              exclude_prefix: str = "") -> Optional[str]:
        """最早一条 user 消息 content（ORDER BY id ASC）。

        *exclude_prefix* 非空时排除以该前缀开头的消息（如报告指令）。
        """
        sql = ("SELECT content FROM agent_messages"
               " WHERE session_id = %s AND role = 'user'")
        params: list = [session_id]
        if exclude_prefix:
            sql += " AND content NOT LIKE %s"
            params.append(exclude_prefix + "%")
        sql += " ORDER BY id ASC LIMIT 1"
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                row = cur.fetchone()
            return row[0] if row else None
        finally:
            self._pool.putconn(conn)

    def get_agent_messages(self, session_id: int, limit: int | None = None) -> list[dict]:
        """获取某会话最近 ``limit`` 条消息（按时间正序返回）。

        ``limit=None`` 时读取全量消息（按时间正序）；有值时取「最近 N 条正序」。
        """
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                if limit is None:
                    cur.execute(
                        """SELECT id, session_id, role, agent_id, model_version, content, created_at
                           FROM agent_messages
                           WHERE session_id = %s
                             AND role IN ('user', 'assistant')
                           ORDER BY created_at ASC""",
                        (session_id,),
                    )
                else:
                    cur.execute(
                        """SELECT id, session_id, role, agent_id, model_version, content, created_at
                           FROM (
                               SELECT id, session_id, role, agent_id, model_version, content, created_at
                               FROM agent_messages
                               WHERE session_id = %s
                                 AND role IN ('user', 'assistant')
                               ORDER BY created_at DESC
                               LIMIT %s
                           ) t
                           ORDER BY created_at ASC""",
                        (session_id, limit),
                    )
                rows = cur.fetchall()
                return [
                    {
                        "id": r[0], "session_id": r[1], "role": r[2],
                        "agent_id": r[3],
                        "model_version": r[4],
                        "content": r[5],
                        "created_at": r[6].isoformat() if r[6] else None,
                    }
                    for r in rows
                ]
        finally:
            self._pool.putconn(conn)

    def save_agent_message(self, session_id: int, role: str, content: str,
                           agent_id: str = "0", model_version: str = "") -> int:
        """保存一条消息，返回 message_id。同时更新会话的 message_count 和 updated_at。

        Args:
            agent_id: 智能体 ID（0 = 默认助手）。
            model_version: 模型版本字符串，如 "deepseek-v4-pro"。
        """
        if role not in ("user", "assistant", "tool"):
            raise ValueError(
                f"role must be 'user', 'assistant' or 'tool', got {role!r}")
        if not content or not content.strip():
            raise ValueError("content must not be empty")
        if session_id < 1:
            raise ValueError(f"session_id must be positive, got {session_id}")
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO agent_messages (session_id, role, content, agent_id, model_version)
                       VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                    (session_id, role, content, agent_id, model_version),
                )
                msg_id = cur.fetchone()[0]
                if role in ("user", "assistant"):
                    cur.execute(
                        """UPDATE agent_sessions
                           SET message_count = message_count + 1,
                               updated_at = NOW()
                           WHERE id = %s""",
                        (session_id,),
                    )
                # 如果是首条用户消息，更新标题
                # 使用默认标题作为哨兵，确保即使首条消息是 assistant 也能触发
                if role == "user":
                    cur.execute(
                        """UPDATE agent_sessions
                           SET title = LEFT(%s, 30)
                           WHERE id = %s
                             AND title = '新会话'""",
                        (content, session_id),
                    )
            conn.commit()
            return msg_id
        finally:
            self._pool.putconn(conn)

    def record_agent_usage(
        self, session_id: str, model: str, purpose: str,
        prompt_tokens: int, completion_tokens: int,
        cached_tokens: int = 0, latency_ms: int = 0,
        context_breakdown: dict | None = None,
        ephemeral: bool = False,
        turn_id: int | None = None,
        agent_id: str = "0",
        user_id: str = "owner",
    ) -> int:
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO agent_usage
                       (session_id, model, purpose, prompt_tokens, completion_tokens,
                        cached_tokens, latency_ms, context_breakdown, ephemeral,
                        turn_id, agent_id, user_id)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                       RETURNING id""",
                    (session_id, model, purpose, prompt_tokens, completion_tokens,
                     cached_tokens, latency_ms,
                     psycopg2.extras.Json(context_breakdown or {}), ephemeral,
                     turn_id, agent_id, user_id),
                )
                row_id = cur.fetchone()[0]
            conn.commit()
            return row_id
        finally:
            self._pool.putconn(conn)

    def record_agent_context_event(
        self, session_id: str, event: str,
        tokens: int = 0, latency_ms: int = 0,
        detail: dict | None = None,
        turn_id: int | None = None,
        agent_id: str = "0",
        user_id: str = "owner",
    ) -> int:
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO agent_context_events
                       (session_id, event, tokens, latency_ms, detail,
                        turn_id, agent_id, user_id)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       RETURNING id""",
                    (session_id, event, tokens, latency_ms,
                     psycopg2.extras.Json(detail or {}),
                     turn_id, agent_id, user_id),
                )
                row_id = cur.fetchone()[0]
            conn.commit()
            return row_id
        finally:
            self._pool.putconn(conn)

    # ── Cold memory (P0) ────────────────────────────────────────────

    _TURN_STATES = ("running", "completed", "interrupted", "error", "dirty")

    @staticmethod
    def _insert_dialog_message(cur, session_id: int, turn_id: int,
                             rec: dict, agent_id: str,
                             user_id: str) -> tuple[int, str]:
        role = rec.get("role", "user")
        content = rec.get("content") or ""
        tool_calls = rec.get("tool_calls")
        cur.execute(
            """INSERT INTO agent_messages
               (session_id, turn_id, role, content, content_ref,
                tool_calls, tool_call_id, tool_name, reasoning,
                reasoning_ref, token_count, redacted, agent_id,
                model_version, user_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                       %s, %s, %s, %s, %s)
               RETURNING id""",
            (
                session_id, turn_id, role, content,
                rec.get("content_ref"),
                (psycopg2.extras.Json(tool_calls)
                 if tool_calls is not None else None),
                rec.get("tool_call_id"), rec.get("tool_name"),
                rec.get("reasoning"), rec.get("reasoning_ref"),
                int(rec.get("token_count") or 0),
                bool(rec.get("redacted", True)),
                rec.get("agent_id") or agent_id,
                rec.get("model_version") or "",
                rec.get("user_id") or user_id,
            ),
        )
        return cur.fetchone()[0], content

    def create_agent_turn(self, session_id: int, agent_id: str = "0",
                          user_id: str = "owner") -> int:
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO agent_turns
                       (session_id, agent_id, user_id, state)
                       VALUES (%s, %s, %s, 'running')
                       RETURNING id""",
                    (session_id, agent_id, user_id),
                )
                turn_id = cur.fetchone()[0]
            conn.commit()
            return turn_id
        finally:
            self._pool.putconn(conn)

    def set_agent_turn_state(self, turn_id: int, state: str,
                             user_message_id: int | None = None) -> None:
        if state not in self._TURN_STATES:
            raise ValueError(f"invalid turn state: {state!r}")
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE agent_turns
                       SET state = %s,
                           user_message_id = COALESCE(%s, user_message_id),
                           ended_at = CASE
                               WHEN %s IN ('completed', 'interrupted', 'error')
                               THEN NOW() ELSE ended_at END
                       WHERE id = %s""",
                    (state, user_message_id, state, turn_id),
                )
            conn.commit()
        finally:
            self._pool.putconn(conn)

    def begin_dialog_turn(self, session_id: int, agent_id: str,
                        user_id: str, record: dict) -> tuple[int, int]:
        """Create a running turn + persist its redacted user row atomically.

        Mid-turn crashes keep this user message; returns ``(turn_id,
        user_message_id)``.
        """
        rec = dict(record or {})
        rec["role"] = "user"
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO agent_turns
                       (session_id, user_id, agent_id, state)
                       VALUES (%s, %s, %s, 'running')
                       RETURNING id""",
                    (session_id, user_id, agent_id),
                )
                turn_id = cur.fetchone()[0]
                message_id, content = self._insert_dialog_message(
                    cur, session_id, turn_id, rec, agent_id, user_id)
                cur.execute(
                    """UPDATE agent_turns
                       SET user_message_id = %s WHERE id = %s""",
                    (message_id, turn_id),
                )
                cur.execute(
                    """UPDATE agent_sessions
                       SET message_count = message_count + 1,
                           updated_at = NOW()
                       WHERE id = %s""",
                    (session_id,),
                )
                if content:
                    cur.execute(
                        """UPDATE agent_sessions
                           SET title = LEFT(%s, 30)
                           WHERE id = %s
                             AND title = '新会话'""",
                        (content, session_id),
                    )
            return turn_id, message_id

    def save_dialog_turn(self, session_id: int, turn_id: int | None,
                       agent_id: str, user_id: str,
                       records: list[dict]) -> tuple[int, list[int]]:
        """Persist a turn's remaining records and mark it completed.

        Idempotent per turn: an already-completed ``turn_id`` skips all
        inserts (safe for outbox replay after a lost commit reply). When the
        turn already has a user row (begin_dialog_turn), duplicate user records
        are skipped too.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                existing_user_id: int | None = None
                if turn_id is not None:
                    cur.execute(
                        """SELECT state, user_message_id
                           FROM agent_turns WHERE id = %s FOR UPDATE""",
                        (turn_id,),
                    )
                    row = cur.fetchone()
                    if row:
                        if row[0] == "completed":
                            return turn_id, []
                        existing_user_id = row[1] if len(row) > 1 else None
                else:
                    cur.execute(
                        """INSERT INTO agent_turns
                           (session_id, user_id, agent_id, state)
                           VALUES (%s, %s, %s, 'running')
                           RETURNING id""",
                        (session_id, user_id, agent_id),
                    )
                    turn_id = cur.fetchone()[0]
                ids: list[int] = []
                first_user_id: int | None = None
                first_user_content = ""
                inserted_count = 0
                for rec in records:
                    role = rec.get("role", "user")
                    if role == "user" and (
                            first_user_id is not None
                            or existing_user_id is not None):
                        continue
                    msg_id, content = self._insert_dialog_message(
                        cur, session_id, turn_id, rec, agent_id, user_id)
                    ids.append(msg_id)
                    if role in ("user", "assistant"):
                        inserted_count += 1
                    if role == "user" and first_user_id is None:
                        first_user_id = msg_id
                        first_user_content = content
                if first_user_id is not None:
                    cur.execute(
                        """UPDATE agent_turns
                           SET user_message_id = %s WHERE id = %s""",
                        (first_user_id, turn_id),
                    )
                cur.execute(
                    """UPDATE agent_sessions
                       SET message_count = message_count + %s,
                           updated_at = NOW()
                       WHERE id = %s""",
                    (inserted_count, session_id),
                )
                if first_user_content:
                    cur.execute(
                        """UPDATE agent_sessions
                           SET title = LEFT(%s, 30)
                           WHERE id = %s
                             AND title = '新会话'""",
                        (first_user_content, session_id),
                    )
                cur.execute(
                    """UPDATE agent_turns
                       SET state = 'completed', ended_at = NOW()
                       WHERE id = %s""",
                    (turn_id,),
                )
            return turn_id, ids

    def get_dialog_messages(
        self, session_id: int, *, after_id: int | None = None,
        limit: int | None = None, roles: tuple[str, ...] | None = None,
    ) -> list[dict]:
        sql = """SELECT id, session_id, turn_id, role, agent_id, user_id,
                        model_version, content, content_ref, tool_calls,
                        tool_call_id, tool_name, reasoning, reasoning_ref,
                        token_count, redacted, created_at
                 FROM agent_messages
                 WHERE session_id = %s"""
        params: list = [session_id]
        if after_id is not None:
            sql += " AND id > %s"
            params.append(after_id)
        if roles:
            sql += " AND role = ANY(%s)"
            params.append(list(roles))
        sql += " ORDER BY id ASC"
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall()
                return [
                    {
                        "id": r[0], "session_id": r[1], "turn_id": r[2],
                        "role": r[3], "agent_id": r[4], "user_id": r[5],
                        "model_version": r[6], "content": r[7],
                        "content_ref": r[8], "tool_calls": r[9],
                        "tool_call_id": r[10], "tool_name": r[11],
                        "reasoning": r[12], "reasoning_ref": r[13],
                        "token_count": r[14], "redacted": r[15],
                        "created_at": r[16].isoformat() if r[16] else None,
                    }
                    for r in rows
                ]
        finally:
            self._pool.putconn(conn)

    # ── Layered context blocks (P2) ────────────────────────────────

    _CONTEXT_BLOCK_COLUMNS = (
        "block_id, session_id, user_id, ordinal, state, "
        "message_start_id, message_end_id, turn_start_id, turn_end_id, "
        "token_count, summary, source_block_ids, summarizer_version, "
        "merge_depth, active, replaced_by_block_id, created_at, updated_at"
    )

    _MESSAGE_ROW_COLUMNS = (
        "m.id, m.session_id, m.turn_id, m.role, m.agent_id, m.user_id, "
        "m.model_version, m.content, m.content_ref, m.tool_calls, "
        "m.tool_call_id, m.tool_name, m.reasoning, m.reasoning_ref, "
        "m.token_count, m.redacted, m.created_at"
    )

    @staticmethod
    def _context_block_dict(row) -> dict:
        if isinstance(row, dict):
            return dict(row)
        if row is None:
            return {}
        keys = (
            "block_id", "session_id", "user_id", "ordinal", "state",
            "message_start_id", "message_end_id", "turn_start_id",
            "turn_end_id", "token_count", "summary", "source_block_ids",
            "summarizer_version", "merge_depth", "active",
            "replaced_by_block_id", "created_at", "updated_at",
        )
        out = dict(zip(keys, row))
        if isinstance(out.get("created_at"), datetime):
            out["created_at"] = out["created_at"].isoformat()
        if isinstance(out.get("updated_at"), datetime):
            out["updated_at"] = out["updated_at"].isoformat()
        if out.get("source_block_ids") is None:
            out["source_block_ids"] = []
        return out

    @staticmethod
    def _dialog_message_dict(row) -> dict:
        if isinstance(row, dict):
            return dict(row)
        keys = (
            "id", "session_id", "turn_id", "role", "agent_id", "user_id",
            "model_version", "content", "content_ref", "tool_calls",
            "tool_call_id", "tool_name", "reasoning", "reasoning_ref",
            "token_count", "redacted", "created_at",
        )
        out = dict(zip(keys, row))
        if isinstance(out.get("created_at"), datetime):
            out["created_at"] = out["created_at"].isoformat()
        return out

    def list_context_blocks(self, session_id: int, user_id: str, *,
                            active_only: bool = True) -> list[dict]:
        sql = (
            f"SELECT {self._CONTEXT_BLOCK_COLUMNS} FROM context_blocks "
            "WHERE session_id = %s AND user_id = %s"
        )
        if active_only:
            sql += " AND active = true"
        sql += " ORDER BY ordinal ASC, block_id ASC"
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (session_id, user_id))
                rows = cur.fetchall() or []
        return [self._context_block_dict(r) for r in rows]

    def get_context_block(self, block_id: int) -> dict | None:
        sql = (f"SELECT {self._CONTEXT_BLOCK_COLUMNS} FROM context_blocks "
               "WHERE block_id = %s")
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (block_id,))
                row = cur.fetchone()
        return self._context_block_dict(row) if row else None

    def insert_raw_context_block(
        self, session_id: int, user_id: str, ordinal: int,
        message_start_id: int, message_end_id: int,
        turn_start_id: int | None, turn_end_id: int | None,
        token_count: int, raw_text: str,
    ) -> dict | None:
        """Serialize materialization per session; skip already-covered ranges.

        The advisory xact lock + waterline read + insert all run in one
        transaction so concurrent builders cannot double-materialize the same
        overflow turns or race on ``MAX(ordinal) + 1``. Returns None when the
        range is already covered by an existing block (active or inactive).
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(%s)", (int(session_id),))
                cur.execute(
                    """SELECT COALESCE(MAX(ordinal) + 1, 0),
                              MAX(message_end_id)
                       FROM context_blocks
                       WHERE session_id = %s AND user_id = %s""",
                    (session_id, user_id),
                )
                row = cur.fetchone()
                max_ordinal = (int(row[0])
                               if row and row[0] is not None else 0)
                max_end = row[1] if row and len(row) > 1 else None
                if (max_end is not None and message_start_id is not None
                        and int(message_start_id) <= int(max_end)):
                    return None
                if ordinal < 0:
                    ordinal = max_ordinal
                cur.execute(
                    f"""INSERT INTO context_blocks
                        (session_id, user_id, ordinal, state,
                         message_start_id, message_end_id,
                         turn_start_id, turn_end_id, token_count, summary)
                        VALUES (%s, %s, %s, 'raw', %s, %s, %s, %s, %s, %s)
                        RETURNING {self._CONTEXT_BLOCK_COLUMNS}""",
                    (session_id, user_id, ordinal, message_start_id,
                     message_end_id, turn_start_id, turn_end_id,
                     int(token_count), raw_text),
                )
                row = cur.fetchone()
        return self._context_block_dict(row) if row else None

    def update_context_block_summary(
        self, block_id: int, summary: str, token_count: int,
        summarizer_version: str,
    ) -> bool:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE context_blocks
                       SET summary = %s, token_count = %s,
                           summarizer_version = %s,
                           state = 'compressed', updated_at = NOW()
                       WHERE block_id = %s
                         AND active = true AND state = 'raw'""",
                    (summary, int(token_count), summarizer_version, block_id),
                )
                return cur.rowcount > 0

    def replace_context_block_summary(
        self, block_id: int, summary: str, token_count: int,
        summarizer_version: str,
    ) -> bool:
        """Admin/explicit rebuild: replace summary on any active block."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE context_blocks
                       SET summary = %s, token_count = %s,
                           summarizer_version = %s, updated_at = NOW()
                       WHERE block_id = %s AND active = true""",
                    (summary, int(token_count), summarizer_version, block_id),
                )
                return cur.rowcount > 0

    def merge_context_blocks(
        self, session_id: int, user_id: str, source_block_ids: list[int],
        summary: str, token_count: int, summarizer_version: str,
        merge_depth: int, max_depth: int | None = None,
    ) -> dict:
        ids = [int(i) for i in (source_block_ids or [])]
        limit_depth = 2 if max_depth is None else int(max_depth)
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("merge requires distinct source blocks")
        if int(merge_depth) > limit_depth:
            raise ValueError(
                f"merge depth {merge_depth} exceeds max depth {limit_depth}")
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(%s)", (int(session_id),))
                cur.execute(
                    f"""SELECT {self._CONTEXT_BLOCK_COLUMNS}
                        FROM context_blocks
                        WHERE block_id = ANY(%s)
                          AND session_id = %s AND user_id = %s
                          AND active = true
                        ORDER BY ordinal ASC
                        FOR UPDATE""",
                    (ids, session_id, user_id),
                )
                rows = [self._context_block_dict(r)
                        for r in (cur.fetchall() or [])]
                if len(rows) != len(ids):
                    raise ValueError("merge sources must be active blocks")
                for src in rows:
                    if src.get("state") not in ("compressed", "merged"):
                        raise ValueError("merge sources must be compressed")
                    if int(src.get("merge_depth") or 0) >= int(merge_depth):
                        raise ValueError("merge source depth >= result depth")
                starts = [r["message_start_id"] for r in rows
                          if r.get("message_start_id") is not None]
                ends = [r["message_end_id"] for r in rows
                        if r.get("message_end_id") is not None]
                start_id = min(starts) if starts else None
                end_id = max(ends) if ends else None
                turn_start = rows[0].get("turn_start_id")
                turn_end = rows[-1].get("turn_end_id")
                ordinal = min(int(r.get("ordinal") or 0) for r in rows)
                union: set[int] = set(ids)
                for src in rows:
                    for sid in (src.get("source_block_ids") or []):
                        union.add(int(sid))
                # Deactivate sources before inserting the merged row so the
                # partial UNIQUE(session_id, ordinal) WHERE active constraint
                # allows the merged block to keep the oldest ordinal.
                cur.execute(
                    """UPDATE context_blocks
                       SET active = false, updated_at = NOW()
                       WHERE block_id = ANY(%s) AND active = true""",
                    (ids,),
                )
                cur.execute(
                    f"""INSERT INTO context_blocks
                        (session_id, user_id, ordinal, state,
                         message_start_id, message_end_id,
                         turn_start_id, turn_end_id, token_count, summary,
                         source_block_ids, summarizer_version, merge_depth)
                        VALUES (%s, %s, %s, 'merged', %s, %s, %s, %s, %s,
                                %s, %s, %s, %s)
                        RETURNING {self._CONTEXT_BLOCK_COLUMNS}""",
                    (session_id, user_id, ordinal, start_id, end_id,
                     turn_start, turn_end, int(token_count), summary,
                     sorted(union), summarizer_version, int(merge_depth)),
                )
                merged = self._context_block_dict(cur.fetchone())
                cur.execute(
                    """UPDATE context_blocks
                       SET replaced_by_block_id = %s, updated_at = NOW()
                       WHERE block_id = ANY(%s)""",
                    (merged["block_id"], ids),
                )
        return merged

    def evict_context_block(self, block_id: int) -> bool:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE context_blocks
                       SET active = false, updated_at = NOW()
                       WHERE block_id = %s AND active = true""",
                    (block_id,),
                )
                return cur.rowcount > 0

    def max_context_block_end(self, session_id: int,
                              user_id: str) -> int | None:
        """High-water mark for materialization, intentionally over all states.

        Includes inactive/evicted blocks: eviction means forgetting, so an
        evicted message range must never be re-materialized into new raw
        blocks on a later build.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT MAX(message_end_id) FROM context_blocks
                       WHERE session_id = %s AND user_id = %s""",
                    (session_id, user_id),
                )
                row = cur.fetchone()
        if not row or row[0] is None:
            return None
        return int(row[0])

    def list_completed_turn_messages(
        self, session_id: int, *, exclude_turn_id: int | None = None,
    ) -> list[dict]:
        sql = (
            f"""SELECT {self._MESSAGE_ROW_COLUMNS}
                FROM agent_messages m
                JOIN agent_turns t ON t.id = m.turn_id
                WHERE m.session_id = %s
                  AND t.state IN ('completed', 'interrupted')"""
        )
        params: list = [session_id]
        if exclude_turn_id is not None:
            sql += " AND t.id <> %s"
            params.append(int(exclude_turn_id))
        sql += " ORDER BY m.id ASC"
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall() or []
        return [self._dialog_message_dict(r) for r in rows]

    def get_context_block_messages(self, block_id: int) -> list[dict]:
        sql = (
            f"""SELECT {self._MESSAGE_ROW_COLUMNS}
                FROM agent_messages m
                JOIN context_blocks b ON b.block_id = %s
                WHERE m.session_id = b.session_id
                  AND m.id BETWEEN b.message_start_id AND b.message_end_id
                ORDER BY m.id ASC"""
        )
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (block_id,))
                rows = cur.fetchall() or []
        return [self._dialog_message_dict(r) for r in rows]

    def get_turn_messages(self, session_id: int, turn_id: int) -> list[dict]:
        sql = (
            f"""SELECT {self._MESSAGE_ROW_COLUMNS}
                FROM agent_messages m
                WHERE m.session_id = %s AND m.turn_id = %s
                ORDER BY m.id ASC"""
        )
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (session_id, turn_id))
                rows = cur.fetchall() or []
        return [self._dialog_message_dict(r) for r in rows]

    def get_session_blob_refs(self, session_id: int) -> list[str]:
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT content_ref FROM agent_messages
                       WHERE session_id = %s
                         AND content_ref IS NOT NULL AND content_ref != ''
                       UNION
                       SELECT reasoning_ref FROM agent_messages
                       WHERE session_id = %s
                         AND reasoning_ref IS NOT NULL AND reasoning_ref != ''""",
                    (session_id, session_id),
                )
                return [r[0] for r in cur.fetchall()]
        finally:
            self._pool.putconn(conn)

    @staticmethod
    def _cleanup_facts_for_deleted_messages(
        cur, user_id: str, deleted_message_ids: list[int],
    ) -> dict:
        """Delete facts/source refs for deleted messages; keep manual facts."""
        ids = sorted({int(x) for x in (deleted_message_ids or [])})
        result = {
            "deleted_facts": 0,
            "deleted_versions": 0,
            "updated_facts": 0,
        }
        if not ids:
            return result
        cur.execute(
            """SELECT fact_id FROM agent_facts
               WHERE user_id = %s
                 AND cardinality(source_message_ids) > 0
                 AND source_message_ids <@ %s::bigint[]""",
            (user_id, ids),
        )
        gone = [str(r[0]) for r in (cur.fetchall() or []) if r]
        if gone:
            cur.execute(
                """DELETE FROM agent_fact_versions
                   WHERE fact_id = ANY(%s::uuid[])""",
                (gone,),
            )
            deleted_versions = _rowcount(cur, len(gone))
            cur.execute(
                "DELETE FROM agent_facts WHERE fact_id = ANY(%s::uuid[])",
                (gone,),
            )
            result["deleted_versions"] = deleted_versions
            result["deleted_facts"] = _rowcount(cur, len(gone))
        cur.execute(
            """UPDATE agent_facts
               SET source_message_ids = ARRAY(
                       SELECT elem FROM unnest(source_message_ids) AS t(elem)
                       WHERE NOT (elem = ANY(%s::bigint[]))),
                   updated_at = NOW()
               WHERE user_id = %s
                 AND status = 'active'
                 AND source_message_ids && %s::bigint[]""",
            (ids, user_id, ids),
        )
        result["updated_facts"] = _rowcount(cur)
        return result

    def cleanup_dialog_history(self, now: datetime, message_days: int,
                                  tool_days: int) -> dict:
        """Delete/clear dialog rows past TTL and return IDs, refs and counts.

        Session ``agent_sessions.ttl_override_days`` overrides BOTH TTLs:
        NULL uses ``tool_days`` for tool rows / reasoning and ``message_days``
        for messages / turns; a positive value replaces both defaults;
        ``0`` means forever (never expire). Blob refs are collected before
        deletion so DialogHistory can remove the objects afterwards.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT m.id, m.content_ref, m.reasoning_ref,
                              m.user_id, m.session_id
                       FROM agent_messages m
                       JOIN agent_sessions s ON s.id = m.session_id
                       WHERE m.role = 'tool'
                         AND COALESCE(s.ttl_override_days, %s) > 0
                         AND m.created_at < %s::timestamptz
                             - (COALESCE(s.ttl_override_days, %s)
                                * INTERVAL '1 day')""",
                    (tool_days, now, tool_days),
                )
                tool_rows = cur.fetchall() or []
                cur.execute(
                    """SELECT m.id, m.reasoning_ref, m.user_id, m.session_id
                       FROM agent_messages m
                       JOIN agent_sessions s ON s.id = m.session_id
                       WHERE m.role = 'assistant'
                         AND (m.reasoning IS NOT NULL
                              OR m.reasoning_ref IS NOT NULL)
                         AND COALESCE(s.ttl_override_days, %s) > 0
                         AND m.created_at < %s::timestamptz
                             - (COALESCE(s.ttl_override_days, %s)
                                * INTERVAL '1 day')""",
                    (tool_days, now, tool_days),
                )
                reasoning_rows = cur.fetchall() or []
                cur.execute(
                    """SELECT m.id, m.content_ref, m.reasoning_ref,
                              m.user_id, m.session_id
                       FROM agent_messages m
                       JOIN agent_sessions s ON s.id = m.session_id
                       WHERE COALESCE(s.ttl_override_days, %s) > 0
                         AND m.created_at < %s::timestamptz
                             - (COALESCE(s.ttl_override_days, %s)
                                * INTERVAL '1 day')""",
                    (message_days, now, message_days),
                )
                old_rows = cur.fetchall() or []

                refs: list[str] = []
                for row in tool_rows:
                    refs.extend(r for r in row[1:3] if r)
                for row in reasoning_rows:
                    if len(row) > 1 and row[1]:
                        refs.append(row[1])
                for row in old_rows:
                    refs.extend(r for r in row[1:3] if r)
                blob_refs = list(dict.fromkeys(refs))

                deleted_ids = sorted(
                    {r[0] for r in tool_rows} | {r[0] for r in old_rows})
                deleted_set = set(deleted_ids)
                cleared_ids = [
                    r[0] for r in reasoning_rows if r[0] not in deleted_set]
                if cleared_ids:
                    cur.execute(
                        """UPDATE agent_messages
                           SET reasoning = NULL, reasoning_ref = NULL
                           WHERE id = ANY(%s)""",
                        (cleared_ids,),
                    )
                counts = {
                    "deleted_retrieval_chunks": 0,
                    "deleted_context_blocks": 0,
                    "deleted_deadletters": 0,
                    "deleted_old_memories": 0,
                    "deleted_facts": 0,
                    "deleted_fact_versions": 0,
                    "updated_facts": 0,
                }
                if deleted_ids:
                    sessions: set[int] = set()
                    by_user: dict[str, list[int]] = {}
                    for row in [*tool_rows, *old_rows]:
                        if not row:
                            continue
                        uid = str(row[3]) if len(row) > 3 and row[3] else "owner"
                        sid = row[4] if len(row) > 4 else None
                        if sid is not None:
                            sessions.add(int(sid))
                        by_user.setdefault(uid, []).append(int(row[0]))
                    session_ids = sorted(sessions)
                    cur.execute(
                        """DELETE FROM retrieval_chunks
                           WHERE session_id = ANY(%s)
                             AND (source_message_ids && %s::bigint[]
                                  OR message_start_id = ANY(%s::bigint[])
                                  OR message_end_id = ANY(%s::bigint[]))""",
                        (session_ids, deleted_ids, deleted_ids, deleted_ids),
                    )
                    counts["deleted_retrieval_chunks"] = _rowcount(cur)
                    cur.execute(
                        """DELETE FROM context_blocks b
                           WHERE b.session_id = ANY(%s)
                             AND EXISTS (
                                 SELECT 1 FROM unnest(%s::bigint[]) AS d(mid)
                                 WHERE b.message_start_id IS NOT NULL
                                   AND b.message_end_id IS NOT NULL
                                   AND d.mid BETWEEN b.message_start_id
                                                 AND b.message_end_id)""",
                        (session_ids, deleted_ids),
                    )
                    counts["deleted_context_blocks"] = _rowcount(cur)
                    cur.execute(
                        """DELETE FROM agent_memory_deadletter dl
                           WHERE dl.session_id = ANY(%s)
                             AND (dl.message_start_id = ANY(%s::bigint[])
                                  OR dl.message_end_id = ANY(%s::bigint[]))""",
                        (session_ids, deleted_ids, deleted_ids),
                    )
                    counts["deleted_deadletters"] = _rowcount(cur)
                    cur.execute(
                        """DELETE FROM agent_memories mem
                           USING agent_sessions s
                           WHERE s.id = ANY(%s)
                             AND mem.session_id = s.id::text
                             AND COALESCE(s.ttl_override_days, %s) > 0
                             AND mem.created_at < %s::timestamptz
                                 - (COALESCE(s.ttl_override_days, %s)
                                    * INTERVAL '1 day')""",
                        (session_ids, message_days, now, message_days),
                    )
                    counts["deleted_old_memories"] = _rowcount(cur)
                    for uid, mids in by_user.items():
                        res = self._cleanup_facts_for_deleted_messages(
                            cur, uid, mids)
                        counts["deleted_facts"] += res["deleted_facts"]
                        counts["deleted_fact_versions"] += res["deleted_versions"]
                        counts["updated_facts"] += res["updated_facts"]
                    cur.execute(
                        "DELETE FROM agent_messages WHERE id = ANY(%s)",
                        (deleted_ids,),
                    )
                cur.execute(
                    """DELETE FROM agent_turns t
                       USING agent_sessions s
                       WHERE t.session_id = s.id
                         AND COALESCE(s.ttl_override_days, %s) > 0
                         AND t.started_at < %s::timestamptz
                             - (COALESCE(s.ttl_override_days, %s)
                                * INTERVAL '1 day')""",
                    (message_days, now, message_days),
                )
                return {
                    "deleted_message_ids": deleted_ids,
                    "cleared_reasoning_message_ids": cleared_ids,
                    "blob_refs": blob_refs,
                    **counts,
                }

    def reconcile_interrupted_turns(self) -> int:
        """Mark leftover ``running`` turns as ``interrupted``; return count.

        Single-process / single-daemon assumption: called at daemon startup
        to reconcile turns left running by a previous crash. Multiple
        processes/daemons sharing one DB would also interrupt other live
        workers' running turns.
        """
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE agent_turns
                       SET state = 'interrupted', ended_at = NOW()
                       WHERE state = 'running'"""
                )
                return cur.rowcount
        finally:
            self._pool.putconn(conn)

    # ── P1: facts / retrieval / deadletter / migration / handover ──

    def list_fact_signatures(self, user_id: str) -> list[dict]:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT scope, content FROM agent_facts
                       WHERE user_id = %s""",
                    (user_id,),
                )
                rows = cur.fetchall() or []
        return [{"scope": r[0], "content": r[1]} for r in rows]

    def list_chunk_signatures(self, user_id: str,
                              source_kind: str = "legacy_summary") -> list[dict]:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT session_id, agent_id, content,
                              offset_start, offset_end
                       FROM retrieval_chunks
                       WHERE user_id = %s AND source_kind = %s""",
                    (user_id, source_kind),
                )
                rows = cur.fetchall() or []
        return [
            {"session_id": int(r[0]), "agent_id": str(r[1] or "__user__"),
             "content": r[2], "offset_start": int(r[3] or 0),
             "offset_end": int(r[4] or 0)}
            for r in rows
        ]

    def list_active_facts(self, user_id: str, scopes: list[str]) -> list[dict]:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT fact_id, user_id, scope, content, status,
                              source_message_ids, version, superseded_by,
                              conflict_flag, created_at, updated_at
                       FROM agent_facts
                       WHERE user_id = %s
                         AND scope = ANY(%s)
                         AND status = 'active'
                       ORDER BY created_at ASC, fact_id ASC""",
                    (user_id, list(scopes or [])),
                )
                rows = cur.fetchall() or []
        return [
            {
                "fact_id": str(r[0]), "user_id": r[1], "scope": r[2],
                "content": r[3], "status": r[4],
                "source_message_ids": list(r[5] or []),
                "version": r[6], "superseded_by": str(r[7]) if r[7] else None,
                "conflict_flag": bool(r[8]),
                "created_at": r[9].isoformat() if r[9] else None,
                "updated_at": r[10].isoformat() if r[10] else None,
            }
            for r in rows
        ]

    @staticmethod
    def _validate_fact_op(op: dict) -> dict:
        if not isinstance(op, dict):
            raise ValueError("fact operation must be a dict")
        kind = op.get("op")
        if kind not in ("add", "conflict", "update", "supersede",
                        "consolidate", "legacy"):
            raise ValueError(f"invalid fact op: {kind!r}")
        scope = str(op.get("scope") or "").strip()
        if not scope:
            raise ValueError("fact scope required")
        content = str(op.get("content") or "").strip()
        if kind != "consolidate" and not content:
            raise ValueError("fact content required")
        reason = str(op.get("reason") or "")
        sources = [int(x) for x in (op.get("source_message_ids") or [])]
        return {"op": kind, "scope": scope, "content": content,
                "reason": reason, "source_message_ids": sources,
                "fact_id": str(op.get("fact_id") or ""),
                "fact_ids": [str(x) for x in (op.get("fact_ids") or [])],
                "conflict_flag": bool(op.get("conflict_flag", kind == "conflict"))}

    def _apply_fact_operations_cur(
        self, cur, user_id: str, operations: list[dict],
    ) -> dict:
        applied = 0
        conflicts = 0
        fact_ids: list[str] = []
        for raw in operations:
                    op = self._validate_fact_op(raw)
                    kind = op["op"]
                    if kind in ("add", "conflict", "legacy"):
                        cur.execute(
                            """INSERT INTO agent_facts
                               (user_id, scope, content, status,
                                source_message_ids, version, conflict_flag)
                               SELECT %s, %s, %s, 'active', %s, 1, %s
                               WHERE NOT EXISTS (
                                   SELECT 1 FROM agent_facts
                                   WHERE user_id = %s AND scope = %s
                                     AND content = %s AND status = 'active')
                               RETURNING fact_id""",
                            (user_id, op["scope"], op["content"],
                             op["source_message_ids"], op["conflict_flag"],
                             user_id, op["scope"], op["content"]),
                        )
                        row = cur.fetchone()
                        if not row:
                            continue
                        fid = str(row[0])
                        version_op = "legacy" if kind == "legacy" else "add"
                        cur.execute(
                            """INSERT INTO agent_fact_versions
                               (fact_id, version, content, status,
                                source_message_ids, op, reason)
                               VALUES (%s, 1, %s, 'active', %s, %s, %s)""",
                            (fid, op["content"], op["source_message_ids"],
                             version_op, op["reason"]),
                        )
                        applied += 1
                        conflicts += int(op["conflict_flag"])
                        fact_ids.append(fid)
                    elif kind == "update":
                        if not op["fact_id"]:
                            raise ValueError("update requires fact_id")
                        cur.execute(
                            """SELECT fact_id, scope, status, version,
                                      content, source_message_ids
                               FROM agent_facts
                               WHERE fact_id = %s AND user_id = %s
                                 AND scope = %s FOR UPDATE""",
                            (op["fact_id"], user_id, op["scope"]),
                        )
                        row = cur.fetchone()
                        if not row or row[2] != "active":
                            raise ValueError("fact not found or superseded")
                        new_version = int(row[3]) + 1
                        cur.execute(
                            """UPDATE agent_facts
                               SET content = %s, source_message_ids = %s,
                                   version = %s, conflict_flag = %s,
                                   updated_at = NOW()
                               WHERE fact_id = %s""",
                            (op["content"], op["source_message_ids"],
                             new_version, op["conflict_flag"], op["fact_id"]),
                        )
                        cur.execute(
                            """INSERT INTO agent_fact_versions
                               (fact_id, version, content, status,
                                source_message_ids, op, reason)
                               VALUES (%s, %s, %s, 'active', %s, 'update', %s)""",
                            (op["fact_id"], new_version, op["content"],
                             op["source_message_ids"], op["reason"]),
                        )
                        applied += 1
                        conflicts += int(op["conflict_flag"])
                        fact_ids.append(op["fact_id"])
                    elif kind == "supersede":
                        if not op["fact_id"] or not op["content"]:
                            raise ValueError("supersede requires fact_id+content")
                        cur.execute(
                            """SELECT fact_id, scope, status, version,
                                      content, source_message_ids
                               FROM agent_facts
                               WHERE fact_id = %s AND user_id = %s
                                 AND scope = %s FOR UPDATE""",
                            (op["fact_id"], user_id, op["scope"]),
                        )
                        old = cur.fetchone()
                        if not old or old[2] != "active":
                            raise ValueError("fact not found or superseded")
                        cur.execute(
                            """INSERT INTO agent_facts
                               (user_id, scope, content, status,
                                source_message_ids, version, conflict_flag)
                               VALUES (%s, %s, %s, 'active', %s, 1, false)
                               RETURNING fact_id""",
                            (user_id, op["scope"], op["content"],
                             op["source_message_ids"]),
                        )
                        fid = str(cur.fetchone()[0])
                        cur.execute(
                            """UPDATE agent_facts
                               SET status = 'superseded', superseded_by = %s,
                                   version = %s, updated_at = NOW()
                               WHERE fact_id = %s""",
                            (fid, int(old[3]) + 1, op["fact_id"]),
                        )
                        cur.execute(
                            """INSERT INTO agent_fact_versions
                               (fact_id, version, content, status,
                                source_message_ids, op, reason)
                               VALUES (%s, %s, %s, 'superseded', %s,
                                       'supersede', %s)""",
                            (op["fact_id"], int(old[3]) + 1, old[4],
                             list(old[5] or []), op["reason"]),
                        )
                        cur.execute(
                            """INSERT INTO agent_fact_versions
                               (fact_id, version, content, status,
                                source_message_ids, op, reason)
                               VALUES (%s, 1, %s, 'active', %s,
                                       'supersede', %s)""",
                            (fid, op["content"], op["source_message_ids"],
                             op["reason"]),
                        )
                        applied += 1
                        fact_ids.extend([op["fact_id"], fid])
                    elif kind == "consolidate":
                        if not op["fact_ids"] or not op["content"]:
                            raise ValueError("consolidate requires fact_ids+content")
                        olds = []
                        for old_id in op["fact_ids"]:
                            cur.execute(
                                """SELECT fact_id, scope, status, version,
                                          content, source_message_ids
                                   FROM agent_facts
                                   WHERE fact_id = %s AND user_id = %s
                                     AND scope = %s FOR UPDATE""",
                                (old_id, user_id, op["scope"]),
                            )
                            old = cur.fetchone()
                            if not old or old[2] != "active":
                                raise ValueError("consolidate fact invalid")
                            olds.append(old)
                        cur.execute(
                            """INSERT INTO agent_facts
                               (user_id, scope, content, status,
                                source_message_ids, version, conflict_flag)
                               VALUES (%s, %s, %s, 'active', %s, 1, false)
                               RETURNING fact_id""",
                            (user_id, op["scope"], op["content"],
                             op["source_message_ids"]),
                        )
                        fid = str(cur.fetchone()[0])
                        for old in olds:
                            old_id = str(old[0])
                            cur.execute(
                                """UPDATE agent_facts
                                   SET status = 'superseded', superseded_by = %s,
                                       version = %s, updated_at = NOW()
                                   WHERE fact_id = %s""",
                                (fid, int(old[3]) + 1, old_id),
                            )
                            cur.execute(
                                """INSERT INTO agent_fact_versions
                                   (fact_id, version, content, status,
                                    source_message_ids, op, reason)
                                   VALUES (%s, %s, %s, 'superseded', %s,
                                           'consolidate', %s)""",
                                (old_id, int(old[3]) + 1, old[4],
                                 list(old[5] or []), op["reason"]),
                            )
                            fact_ids.append(old_id)
                        cur.execute(
                            """INSERT INTO agent_fact_versions
                               (fact_id, version, content, status,
                                source_message_ids, op, reason)
                               VALUES (%s, 1, %s, 'active', %s,
                                       'consolidate', %s)""",
                            (fid, op["content"], op["source_message_ids"],
                             op["reason"]),
                        )
                        applied += 1
                        fact_ids.append(fid)
        return {"applied": applied, "conflicts": conflicts,
                "fact_ids": fact_ids}

    def apply_fact_operations(self, user_id: str, operations: list[dict]) -> dict:
        if not user_id:
            raise ValueError("user_id required")
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                return self._apply_fact_operations_cur(cur, user_id, operations)

    def commit_extraction_batch(
        self, session_id: int, last_message_id: int,
        chunks: list[dict] | None = None,
        fact_operation_groups: list[dict] | None = None,
    ) -> dict:
        """Commit facts + chunks + cursor in one transaction (idempotent)."""
        applied = 0
        conflicts = 0
        fact_ids: list[str] = []
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                for group in fact_operation_groups or []:
                    if not isinstance(group, dict):
                        continue
                    user_id = str(group.get("user_id") or "owner")
                    operations = group.get("operations") or []
                    if not operations:
                        continue
                    res = self._apply_fact_operations_cur(
                        cur, user_id, operations)
                    applied += int(res.get("applied", 0))
                    conflicts += int(res.get("conflicts", 0))
                    fact_ids.extend(res.get("fact_ids") or [])
                inserted = self._insert_chunks_cur(cur, chunks)
                cur.execute(
                    """INSERT INTO memory_extract_cursor (session_id, last_message_id)
                       VALUES (%s, %s)
                       ON CONFLICT (session_id) DO UPDATE
                       SET last_message_id = GREATEST(
                           memory_extract_cursor.last_message_id,
                           EXCLUDED.last_message_id)""",
                    (session_id, last_message_id),
                )
        return {"applied": applied, "conflicts": conflicts,
                "fact_ids": fact_ids, "chunks_inserted": inserted}

    def record_deadletter(self, kind: str, session_id: int | None, scope: str,
                          reason: str, attempts: int,
                          payload_ref: str = "",
                          message_start_id: int | None = None,
                          message_end_id: int | None = None) -> int:
        if kind not in ("extract", "consolidate"):
            raise ValueError(f"invalid deadletter kind: {kind!r}")
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO agent_memory_deadletter
                       (kind, session_id, scope, message_start_id,
                        message_end_id, reason, attempts, payload_ref)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       RETURNING id""",
                    (kind, session_id, scope or "", message_start_id,
                     message_end_id, reason, attempts, payload_ref),
                )
                return int(cur.fetchone()[0])

    def list_deadletters(self, limit: int = 100,
                         unreplayed_only: bool = True) -> list[dict]:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                where = "WHERE replayed_at IS NULL" if unreplayed_only else ""
                cur.execute(
                    f"""SELECT id, kind, session_id, scope, message_start_id,
                               message_end_id, reason, attempts, payload_ref,
                               created_at, replayed_at
                        FROM agent_memory_deadletter
                        {where}
                        ORDER BY id ASC LIMIT %s""",
                    (limit,),
                )
                rows = cur.fetchall() or []
        return [
            {
                "id": r[0], "kind": r[1], "session_id": r[2], "scope": r[3],
                "message_start_id": r[4], "message_end_id": r[5],
                "reason": r[6], "attempts": r[7], "payload_ref": r[8],
                "created_at": r[9].isoformat() if r[9] else None,
                "replayed_at": r[10].isoformat() if r[10] else None,
            }
            for r in rows
        ]

    def mark_deadletter_replayed(self, deadletter_id: int) -> None:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE agent_memory_deadletter
                       SET replayed_at = NOW() WHERE id = %s""",
                    (deadletter_id,),
                )

    def get_migration_state(self, name: str) -> bool:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM agent_migration_state WHERE name = %s",
                    (name,),
                )
                return cur.fetchone() is not None

    def set_migration_state(self, name: str) -> None:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO agent_migration_state (name)
                       VALUES (%s) ON CONFLICT (name) DO NOTHING""",
                    (name,),
                )

    def get_last_fact_consolidation(self, user_id: str,
                                    scope: str) -> dict | None:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT created_at FROM agent_context_events
                       WHERE event = 'fact_consolidate'
                         AND user_id = %s AND detail->>'scope' = %s
                       ORDER BY created_at DESC LIMIT 1""",
                    (user_id, scope),
                )
                row = cur.fetchone()
        if not row:
            return None
        created = row[0] if not isinstance(row, (list, tuple)) else row[0]
        return {"created_at": created.isoformat() if created else None}

    def list_legacy_memories(self, memory_type: str | None = None) -> list[dict]:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                sql = """SELECT id, session_id, memory_id, memory_type,
                                content, created_at
                         FROM agent_memories"""
                params: list = []
                if memory_type:
                    sql += " WHERE memory_type = %s"
                    params.append(memory_type)
                sql += " ORDER BY created_at ASC, id ASC"
                cur.execute(sql, tuple(params))
                rows = cur.fetchall() or []
        return [
            {
                "id": str(r[0]), "session_id": str(r[1]) if r[1] is not None else "",
                "memory_id": r[2], "memory_type": r[3], "content": r[4],
                "created_at": r[5].isoformat() if hasattr(r[5], "isoformat") else r[5],
            }
            for r in rows
        ]

    @staticmethod
    def _insert_chunks_cur(cur, chunks: list[dict] | None) -> int:
        count = 0
        for c in chunks or []:
            embedding = c.get("embedding")
            emb = _vec_to_str(embedding) if embedding else None
            tokens = str(c.get("search_tokens") or "")
            cur.execute(
                """INSERT INTO retrieval_chunks
                   (user_id, session_id, agent_id, source_kind,
                    source_message_ids, message_start_id, message_end_id,
                    offset_start, offset_end, content, search_tokens,
                    token_count, embedding, embedding_model, tsv)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                           %s, %s, %s, %s::vector, %s,
                           to_tsvector('simple', %s))
                   ON CONFLICT DO NOTHING""",
                (
                    c.get("user_id", "owner"), int(c["session_id"]),
                    str(c.get("agent_id") or "0"), c["source_kind"],
                    [int(x) for x in (c.get("source_message_ids") or [])],
                    c.get("message_start_id"), c.get("message_end_id"),
                    int(c.get("offset_start") or 0),
                    int(c.get("offset_end") or 0),
                    c["content"], tokens, int(c.get("token_count") or 0),
                    emb, str(c.get("embedding_model") or ""), tokens,
                ),
            )
            rowcount = getattr(cur, "rowcount", None)
            count += rowcount if isinstance(rowcount, int) else 1
        return count

    def insert_retrieval_chunks(self, chunks: list[dict]) -> int:
        if not chunks:
            return 0
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                return self._insert_chunks_cur(cur, chunks)

    def search_retrieval_chunks(self, user_id: str,
                                session_ids: list[int] | None,
                                tokens: list[str], limit: int,
                                source_kind: str | None = None) -> list[dict]:
        if session_ids is not None and not session_ids:
            return []
        query_text = " ".join(t for t in (tokens or []) if t)
        if not query_text:
            return []
        sql = """SELECT chunk_id, user_id, session_id, agent_id, source_kind,
                        source_message_ids, message_start_id, message_end_id,
                        offset_start, offset_end, content, token_count,
                        created_at,
                        ts_rank(tsv, plainto_tsquery('simple', %s)) AS score
                 FROM retrieval_chunks
                 WHERE user_id = %s"""
        params: list = [query_text, user_id]
        if session_ids is not None:
            sql += " AND session_id = ANY(%s)"
            params.append(list(session_ids))
        if source_kind is not None:
            sql += " AND source_kind = %s"
            params.append(source_kind)
        sql += """ AND tsv @@ plainto_tsquery('simple', %s)
                   ORDER BY score DESC, created_at DESC
                   LIMIT %s"""
        params.extend([query_text, limit])
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall() or []
        return [
            {
                "chunk_id": str(r[0]), "user_id": r[1], "session_id": r[2],
                "agent_id": r[3], "source_kind": r[4],
                "source_message_ids": list(r[5] or []),
                "message_start_id": r[6], "message_end_id": r[7],
                "offset_start": r[8], "offset_end": r[9],
                "content": r[10], "token_count": r[11],
                "created_at": r[12].isoformat() if r[12] else None,
                "score": float(r[13] or 0.0) if len(r) > 13 else 0.0,
            }
            for r in rows
        ]

    def search_retrieval_chunks_semantic(
        self, user_id: str,
        session_ids: list[int] | None,
        query_embedding: list[float], limit: int,
        source_kind: str | None = None,
    ) -> list[dict]:
        if session_ids is not None and not session_ids:
            return []
        if not query_embedding:
            return []
        query_vector = _vec_to_str(query_embedding)
        sql = """SELECT chunk_id, user_id, session_id, agent_id, source_kind,
                        source_message_ids, message_start_id, message_end_id,
                        offset_start, offset_end, content, token_count,
                        created_at,
                        1 - (embedding <=> %s::vector) AS score
                 FROM retrieval_chunks
                 WHERE user_id = %s AND embedding IS NOT NULL"""
        params: list = [query_vector, user_id]
        if session_ids is not None:
            sql += " AND session_id = ANY(%s)"
            params.append(list(session_ids))
        if source_kind is not None:
            sql += " AND source_kind = %s"
            params.append(source_kind)
        sql += """ ORDER BY embedding <=> %s::vector, created_at DESC
                   LIMIT %s"""
        params.extend([query_vector, limit])
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall() or []
        return [
            {
                "chunk_id": str(r[0]), "user_id": r[1], "session_id": r[2],
                "agent_id": r[3], "source_kind": r[4],
                "source_message_ids": list(r[5] or []),
                "message_start_id": r[6], "message_end_id": r[7],
                "offset_start": r[8], "offset_end": r[9],
                "content": r[10], "token_count": r[11],
                "created_at": r[12].isoformat() if r[12] else None,
                "score": float(r[13] or 0.0) if len(r) > 13 else 0.0,
            }
            for r in rows
        ]

    def get_retrieval_chunks_without_embedding(
        self, limit: int = 50,
    ) -> list[dict]:
        sql = """SELECT chunk_id, content, source_kind, session_id, user_id,
                        created_at
                 FROM retrieval_chunks
                 WHERE embedding IS NULL AND content <> ''
                 ORDER BY created_at ASC, chunk_id ASC
                 LIMIT %s"""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (int(limit),))
                rows = cur.fetchall() or []
        return [
            {
                "chunk_id": str(r[0]), "content": r[1],
                "source_kind": r[2], "session_id": r[3],
                "user_id": r[4],
                "created_at": r[5].isoformat() if r[5] else None,
            }
            for r in rows
        ]

    def update_retrieval_chunk_embeddings(
        self, rows: list[tuple[str, list[float], str]],
    ) -> int:
        if not rows:
            return 0
        total = 0
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                for chunk_id, embedding, model in rows:
                    cur.execute(
                        """UPDATE retrieval_chunks
                           SET embedding = %s::vector, embedding_model = %s
                           WHERE chunk_id = %s""",
                        (_vec_to_str(embedding), str(model or ""), chunk_id),
                    )
                    rowcount = getattr(cur, "rowcount", 0)
                    if isinstance(rowcount, int) and rowcount > 0:
                        total += rowcount
        return total

    def search_dialog_history(self, user_id: str,
                             session_ids: list[int] | None,
                             query: str, limit: int) -> list[dict]:
        if session_ids is not None and not session_ids:
            return []
        sql = """SELECT id, session_id, turn_id, role, agent_id, user_id,
                        content, content_ref, tool_name, tool_call_id,
                        token_count, created_at
                 FROM agent_messages
                 WHERE user_id = %s"""
        params: list = [user_id]
        if session_ids is not None:
            sql += " AND session_id = ANY(%s)"
            params.append(list(session_ids))
        sql += " AND content ILIKE %s ORDER BY created_at DESC LIMIT %s"
        params.extend([f"%{query}%", limit])
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall() or []
        return [
            {
                "id": r[0], "session_id": r[1], "turn_id": r[2],
                "role": r[3], "agent_id": r[4], "user_id": r[5],
                "content": r[6], "content_ref": r[7], "tool_name": r[8],
                "tool_call_id": r[9], "token_count": r[10],
                "created_at": r[11].isoformat() if r[11] else None,
            }
            for r in rows
        ]

    def reset_extraction_cursor(self, session_id: int,
                                before_message_id: int) -> None:
        """Rewind a session cursor for dead-letter replay (best effort)."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE memory_extract_cursor
                       SET last_message_id = %s
                       WHERE session_id = %s""",
                    (max(0, int(before_message_id) - 1), session_id),
                )

    def commit_extraction_progress(self, session_id: int, last_message_id: int,
                                   chunks: list[dict] | None = None) -> None:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                self._insert_chunks_cur(cur, chunks)
                cur.execute(
                    """INSERT INTO memory_extract_cursor (session_id, last_message_id)
                       VALUES (%s, %s)
                       ON CONFLICT (session_id) DO UPDATE
                       SET last_message_id = GREATEST(
                           memory_extract_cursor.last_message_id,
                           EXCLUDED.last_message_id)""",
                    (session_id, last_message_id),
                )

    _DIALOG_RETURN = """id, session_id, turn_id, role, agent_id, user_id,
                      model_version, content, content_ref, tool_calls,
                      tool_call_id, tool_name, reasoning, reasoning_ref,
                      token_count, redacted, created_at"""

    @staticmethod
    def _dialog_row(r) -> dict:
        return {
            "id": r[0], "session_id": r[1], "turn_id": r[2],
            "role": r[3], "agent_id": r[4], "user_id": r[5],
            "model_version": r[6], "content": r[7], "content_ref": r[8],
            "tool_calls": r[9], "tool_call_id": r[10], "tool_name": r[11],
            "reasoning": r[12], "reasoning_ref": r[13],
            "token_count": r[14], "redacted": r[15],
            "created_at": r[16].isoformat() if r[16] else None,
        }

    def get_sessions_with_pending_dialog_messages(self) -> list[dict]:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """WITH latest AS (
                           SELECT session_id, MAX(id) AS max_id
                           FROM agent_messages
                           GROUP BY session_id
                       )
                       SELECT l.session_id, l.max_id,
                              COALESCE(c.last_message_id, 0)
                       FROM latest l
                       LEFT JOIN memory_extract_cursor c
                              ON c.session_id = l.session_id
                       WHERE COALESCE(c.last_message_id, 0) < l.max_id
                       ORDER BY l.session_id"""
                )
                rows = cur.fetchall() or []
        return [
            {"session_id": r[0], "max_id": r[1], "last_message_id": r[2]}
            for r in rows
        ]

    def get_dialog_messages_since(self, session_id: int, last_message_id: int,
                                limit: int = 200) -> list[dict]:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""SELECT {self._DIALOG_RETURN}
                        FROM agent_messages
                        WHERE session_id = %s AND id > %s
                        ORDER BY id ASC LIMIT %s""",
                    (session_id, last_message_id, limit),
                )
                rows = cur.fetchall() or []
        return [self._dialog_row(r) for r in rows]

    def get_dialog_messages_by_ids(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""SELECT {self._DIALOG_RETURN}
                        FROM agent_messages
                        WHERE id = ANY(%s) ORDER BY id ASC""",
                    (list(ids),),
                )
                rows = cur.fetchall() or []
        return [self._dialog_row(r) for r in rows]

    def get_dialog_messages_between(self, session_id: int, start_id: int,
                                  end_id: int,
                                  limit: int | None = None) -> list[dict]:
        sql = f"""SELECT {self._DIALOG_RETURN}
                  FROM agent_messages
                  WHERE session_id = %s AND id BETWEEN %s AND %s
                  ORDER BY id ASC"""
        params: list = [session_id, start_id, end_id]
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall() or []
        return [self._dialog_row(r) for r in rows]

    def get_session_acl_row(self, session_id: int) -> dict | None:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, user_id, owner_agent_id, is_main
                       FROM agent_sessions WHERE id = %s""",
                    (session_id,),
                )
                r = cur.fetchone()
        if not r:
            return None
        return {"id": r[0], "session_id": r[0],
                "user_id": r[1] or "owner",
                "owner_agent_id": str(r[2] or "0"),
                "is_main": bool(r[3])}

    def list_sessions_for_retrieval(self, user_id: str,
                                    owner_agent_id: str) -> list[dict]:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, owner_agent_id, is_main
                       FROM agent_sessions
                       WHERE user_id = %s AND owner_agent_id = %s
                       ORDER BY id ASC""",
                    (user_id, owner_agent_id),
                )
                rows = cur.fetchall() or []
        return [
            {"id": r[0], "owner_agent_id": str(r[1] or "0"),
             "is_main": bool(r[2])}
            for r in rows
        ]

    def handover_session(self, session_id: int, target_agent_id: str,
                         from_agent_id: str, actor: str) -> dict:
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, is_main, owner_agent_id, user_id, title
                       FROM agent_sessions WHERE id = %s FOR UPDATE""",
                    (session_id,),
                )
                row = cur.fetchone()
                if not row:
                    raise ValueError("session not found")
                if bool(row[1]):
                    raise ValueError("main session cannot be handed over")
                old_owner = str(row[2] or "0")
                if from_agent_id is not None and str(from_agent_id) != old_owner:
                    raise ValueError("session owner mismatch")
                cur.execute(
                    "SELECT 1 FROM agent_definitions WHERE id = %s",
                    (target_agent_id,),
                )
                if cur.fetchone() is None:
                    raise ValueError("unknown target agent")
                cur.execute(
                    """UPDATE agent_sessions
                       SET owner_agent_id = %s, updated_at = NOW()
                       WHERE id = %s
                       RETURNING id, owner_agent_id, is_main, user_id, title""",
                    (target_agent_id, session_id),
                )
                updated = cur.fetchone()
                detail = {"from_agent_id": old_owner,
                          "to_agent_id": target_agent_id,
                          "actor": actor}
                cur.execute(
                    """INSERT INTO agent_context_events
                       (session_id, event, detail, user_id, agent_id)
                       VALUES (%s, 'session_handover', %s, %s, %s)""",
                    (str(session_id), psycopg2.extras.Json(detail),
                     row[3] or "owner", old_owner),
                )
        return {
            "session_id": session_id,
            "owner_agent_id": str(updated[1]) if updated else target_agent_id,
            "from_agent_id": old_owner,
            "user_id": row[3] or "owner",
        }

    def get_recent_memories(self, memory_id: str, limit: int = 5,
                            memory_type: str | None = None) -> list[dict]:
        """返回该 ``memory_id`` 最近 ``limit`` 条记忆（新到旧序）。

        ``memory_type`` 非空时只返回该类型（如 ``"summary"``）。
        行形状 ``{id, session_id, memory_type, content, created_at}``。
        """
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, session_id, memory_type, content, created_at
                       FROM agent_memories
                       WHERE memory_id = %s
                         AND (%s IS NULL OR memory_type = %s)
                       ORDER BY created_at DESC, id DESC
                       LIMIT %s""",
                    (memory_id, memory_type, memory_type, limit),
                )
                rows = cur.fetchall()
                return [
                    {
                        "id": r[0], "session_id": r[1], "memory_type": r[2],
                        "content": r[3],
                        "created_at": r[4].isoformat() if r[4] else None,
                    }
                    for r in rows
                ]
        finally:
            self._pool.putconn(conn)

    # ── Memory extraction (session cursor) ──────────────────────────

    def get_sessions_with_new_messages(self) -> list[dict]:
        """返回有新消息待提炼的 session（含当前游标）。

        行形状 ``{session_id, max_id, last_message_id}``；无游标行按 0 计。
        """
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """WITH latest AS (
                           SELECT session_id, MAX(id) AS max_id
                           FROM agent_messages
                           WHERE role IN ('user', 'assistant')
                           GROUP BY session_id
                       )
                       SELECT l.session_id, l.max_id,
                              COALESCE(c.last_message_id, 0)
                       FROM latest l
                       LEFT JOIN memory_extract_cursor c
                              ON c.session_id = l.session_id
                       WHERE COALESCE(c.last_message_id, 0) < l.max_id
                       ORDER BY l.session_id"""
                )
                return [
                    {"session_id": r[0], "max_id": r[1], "last_message_id": r[2]}
                    for r in cur.fetchall()
                ]
        finally:
            self._pool.putconn(conn)

    def get_session_messages_since(self, session_id: int, after_id: int,
                                   limit: int = 200) -> list[dict]:
        """取 session 内 ``id > after_id`` 的消息（ASC）。

        **不过滤 agent_id**：混会话的完整上下文都进提炼输入。
        """
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, session_id, role, agent_id, model_version, content, created_at
                       FROM agent_messages
                       WHERE session_id = %s AND id > %s
                         AND role IN ('user', 'assistant')
                       ORDER BY id ASC
                       LIMIT %s""",
                    (session_id, after_id, limit),
                )
                return [
                    {
                        "id": r[0], "session_id": r[1], "role": r[2],
                        "agent_id": r[3], "model_version": r[4],
                        "content": r[5],
                        "created_at": r[6].isoformat() if r[6] else None,
                    }
                    for r in cur.fetchall()
                ]
        finally:
            self._pool.putconn(conn)

    def commit_memory_extraction(self, session_id: int, last_message_id: int,
                                 records: list[dict]) -> None:
        """单事务提交 fact 批次 + 游标推进。

        零 fact 也必须调用（只推游标），否则同一批消息会被永久重提炼。
        ON CONFLICT 忽略逐字重复；GREATEST 防游标倒退。
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                if records:
                    psycopg2.extras.execute_values(
                        cur,
                        """
                        INSERT INTO agent_memories
                            (session_id, memory_id, memory_type, content,
                             created_at, embedding)
                        VALUES %s
                        ON CONFLICT (memory_id, content) DO NOTHING
                        """,
                        [
                            (
                                r["session_id"], r["memory_id"],
                                r.get("memory_type", "fact"), r["content"],
                                r.get("created_at"),
                                _vec_to_str(r["embedding"])
                                if r.get("embedding") else None,
                            )
                            for r in records
                        ],
                        template="(%s, %s, %s, %s, %s, %s::vector)",
                    )
                cur.execute(
                    """INSERT INTO memory_extract_cursor (session_id, last_message_id)
                       VALUES (%s, %s)
                       ON CONFLICT (session_id) DO UPDATE
                       SET last_message_id = GREATEST(
                           memory_extract_cursor.last_message_id,
                           EXCLUDED.last_message_id)""",
                    (session_id, last_message_id),
                )

    # ── Memory semantic search ──────────────────────────────────────

    def search_memories_semantic(self, query_embedding: list[float],
                                 memory_ids: list[str],
                                 top_k: int = 5) -> list[dict]:
        """向量近邻检索（余弦距离），范围 = 给定 memory_id 集合。

        embedding 为 NULL 的行不参与（回填完成前按词面检索兜底）。
        """
        q = _vec_to_str(query_embedding)
        conn = self._pool.getconn()
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """SELECT id, session_id, memory_type, content, created_at
                       FROM agent_memories
                       WHERE memory_id = ANY(%s) AND embedding IS NOT NULL
                       ORDER BY embedding <=> %s::vector
                       LIMIT %s""",
                    (memory_ids, q, top_k),
                )
                return [dict(r) for r in cur.fetchall()]
        finally:
            self._pool.putconn(conn)

    def get_memories_without_embedding(self, limit: int = 50) -> list[dict]:
        """返回尚未计算 embedding 的记忆（回填用）。"""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, content
                       FROM agent_memories
                       WHERE embedding IS NULL
                       ORDER BY created_at ASC
                       LIMIT %s""",
                    (limit,),
                )
                return [{"id": r[0], "content": r[1]} for r in cur.fetchall()]
        finally:
            self._pool.putconn(conn)

    def update_memory_embeddings(self, rows: list[tuple]) -> None:
        """回填 embedding；``rows`` 为 ``[(row_id, embedding), ...]``。

        注意 ``row_id`` 是 ``agent_memories.id``（行 UUID），不是 ``memory_id``。
        """
        if not rows:
            return
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                for mid, embedding in rows:
                    cur.execute(
                        "UPDATE agent_memories SET embedding = %s::vector WHERE id = %s",
                        (_vec_to_str(embedding), mid),
                    )

    # ── Knowledge base (Phase 3, pgvector) ───────────────────────────

    def ingest_knowledge(self, chunks: list[dict]) -> int:
        """批量写入知识切片。

        每个 chunk::

            {"source": str, "namespace": str, "content": str,
             "embedding": list[float], "metadata": dict}

        embedding 以 pgvector 字面量字符串插入（``::vector`` 强制转换）。
        返回插入行数。
        """
        if not chunks:
            return 0
        rows = [
            (
                c["source"],
                c.get("namespace", ""),
                c["content"],
                _vec_to_str(c["embedding"]),
                psycopg2.extras.Json(c.get("metadata") or {}),
            )
            for c in chunks
        ]
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO knowledge_chunks
                        (source, namespace, content, embedding, metadata)
                    VALUES %s
                    """,
                    rows,
                    template="(%s, %s, %s, %s::vector, %s)",
                )
        return len(rows)

    def search_knowledge(
        self, query_embedding: list[float], namespace: str, top_k: int = 5
    ) -> list[dict]:
        """向量近邻检索（余弦距离），返回 Top-K 切片。

        返回每条 ``{id, source, namespace, content, metadata, similarity}``，
        ``similarity = 1 - 余弦距离``（越大越相关，范围 0~1）。
        """
        q = _vec_to_str(query_embedding)
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT id, source, namespace, content, metadata,
                           1 - (embedding <=> %s::vector) AS similarity
                    FROM knowledge_chunks
                    WHERE namespace = %s
                    ORDER BY embedding <=> %s::vector
                    LIMIT %s
                    """,
                    (q, namespace, q, top_k),
                )
                return [dict(r) for r in cur.fetchall()]

    def delete_knowledge(self, namespace: str) -> int:
        """按命名空间清空知识切片，返回删除行数。"""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM knowledge_chunks WHERE namespace = %s",
                    (namespace,),
                )
                return cur.rowcount

    def count_knowledge(self, namespace: str = "") -> int:
        """统计切片数；namespace 为空则统计全部。"""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                if namespace:
                    cur.execute(
                        "SELECT COUNT(*) FROM knowledge_chunks WHERE namespace = %s",
                        (namespace,),
                    )
                else:
                    cur.execute("SELECT COUNT(*) FROM knowledge_chunks")
                return cur.fetchone()[0]

    # ── AgentDefinition CRUD ──────────────────────────────────────────

    def create_agent_definition(self, defn: AgentDefinition) -> str:
        """写入角色定义，返回 id。"""
        defn.id = defn.id or str(uuid4())
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO agent_definitions (id, name, description, system_prompt, tools, knowledge_id, metadata) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (defn.id, defn.name, defn.description, defn.system_prompt,
                     json.dumps(defn.tools), defn.knowledge_id, json.dumps(defn.metadata)),
                )
        return defn.id

    def get_agent_definition(self, id: str) -> AgentDefinition | None:
        """按 ID 查询角色定义。"""
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM agent_definitions WHERE id = %s", (id,))
                row = cur.fetchone()
        if not row:
            return None
        row["tools"] = json.loads(row["tools"]) if isinstance(row["tools"], str) else (row["tools"] or [])
        row["metadata"] = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else (row["metadata"] or {})
        return AgentDefinition(**row)

    def list_agent_definitions(self) -> list[AgentDefinition]:
        """列出所有角色定义。"""
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM agent_definitions ORDER BY created_at DESC")
                rows = cur.fetchall()
        result = []
        for row in rows:
            row["tools"] = json.loads(row["tools"]) if isinstance(row["tools"], str) else (row["tools"] or [])
            row["metadata"] = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else (row["metadata"] or {})
            result.append(AgentDefinition(**row))
        return result

    def update_agent_definition(self, defn: AgentDefinition) -> bool:
        """更新角色定义。"""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE agent_definitions SET name=%s, description=%s, system_prompt=%s, "
                    "tools=%s, knowledge_id=%s, metadata=%s, updated_at=NOW() WHERE id=%s",
                    (defn.name, defn.description, defn.system_prompt,
                     json.dumps(defn.tools), defn.knowledge_id, json.dumps(defn.metadata), defn.id),
                )
                updated = cur.rowcount
        return updated > 0

    def delete_agent_definition(self, id: str) -> bool:
        """删除角色定义。"""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM agent_definitions WHERE id = %s", (id,))
                deleted = cur.rowcount
        return deleted > 0

    # ── AgentKnowledge CRUD ───────────────────────────────────────────

    def create_agent_knowledge(self, kb: AgentKnowledge) -> str:
        """创建知识库定义，自动生成 namespace。"""
        kb.id = kb.id or str(uuid4())
        kb.namespace = kb.namespace or f"kb_{kb.id}"
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO agent_knowledge (id, name, description, namespace) VALUES (%s, %s, %s, %s)",
                    (kb.id, kb.name, kb.description, kb.namespace),
                )
        return kb.id

    def get_agent_knowledge(self, id: str) -> AgentKnowledge | None:
        """按 ID 查询知识库。"""
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT * FROM agent_knowledge WHERE id = %s", (id,))
                row = cur.fetchone()
        return AgentKnowledge(**row) if row else None

    def list_agent_knowledge(self) -> list[AgentKnowledge]:
        """列出所有知识库（含切片计数）。"""
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""
                    SELECT k.*, COALESCE(c.cnt, 0) AS chunk_count
                    FROM agent_knowledge k
                    LEFT JOIN (SELECT namespace, COUNT(*) AS cnt FROM knowledge_chunks GROUP BY namespace) c
                        ON k.namespace = c.namespace
                    ORDER BY k.created_at DESC
                """)
                rows = cur.fetchall()
        result = []
        for row in rows:
            chunk_count = row.pop("chunk_count", 0)
            kb = AgentKnowledge(**row)
            kb._chunk_count = chunk_count
            result.append(kb)
        return result

    def delete_agent_knowledge(self, id: str) -> bool:
        """删除知识库（同时清理切片）。"""
        kb = self.get_agent_knowledge(id)
        if not kb:
            return False
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM knowledge_chunks WHERE namespace = %s", (kb.namespace,))
                cur.execute("DELETE FROM agent_knowledge WHERE id = %s", (id,))
        return True

    # ── Agent sessions by agent_id ────────────────────────────────────

    def get_agent_sessions_by_agent(self, agent_id: str, limit: int = 20, offset: int = 0) -> list[dict]:
        """按 agent_id 获取会话列表（按 updated_at 倒序）。"""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, title, message_count, created_at, updated_at
                       FROM agent_sessions
                       WHERE agent_id = %s
                       ORDER BY updated_at DESC
                       LIMIT %s OFFSET %s""",
                    (agent_id, limit, offset),
                )
                rows = cur.fetchall()
                return [
                    {
                        "id": r[0], "title": r[1], "message_count": r[2],
                        "created_at": r[3].isoformat() if r[3] else None,
                        "updated_at": r[4].isoformat() if r[4] else None,
                    }
                    for r in rows
                ]

    def _schema_ready(self) -> bool:
        """Check whether the schema tables already exist."""
        conn = self._pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT EXISTS (
                        SELECT FROM information_schema.tables
                        WHERE table_schema = 'public'
                          AND table_name = 'news_articles'
                    )"""
                )
                return cur.fetchone()[0]
        finally:
            self._pool.putconn(conn)

    @property
    def is_connected(self) -> bool:
        return self._pool is not None

    # ── Connection context manager ─────────────────────────────────

    @contextmanager
    def get_conn(self):
        """Yield a connection from the pool with auto commit/rollback."""
        if self._pool is None:
            raise RuntimeError("PostgreSQL not connected. Call connect() first.")
        conn = self._pool.getconn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._pool.putconn(conn)

    # ── Save news data ─────────────────────────────────────────────

    def save_news_data(
        self,
        news_data,           # NewsData from news.models
        source_tiers: Optional[Dict[str, Dict[str, int]]] = None,
        crawled_from: str = "local",
        skip_existing: bool = False,
    ) -> Dict[str, int]:
        """Save NewsData to PostgreSQL with batch UPSERT logic.

        Items are partitioned by ON CONFLICT target (hotlist / rss /
        manual / fallback) and inserted in batches using
        ``execute_values``.

        Dedup: hotlist on (source_id, url), rss on (source_id, guid),
        manual on (source_id, url).
        Content is preserved via CASE WHEN on conflict for rss;
        hotlist only backfills content when the existing row is empty;
        manual always overwrites content.
        """
        if source_tiers is None:
            source_tiers = {}

        # Partition items by conflict-target type
        hotlist_rows: List[Tuple] = []
        rss_rows: List[Tuple] = []
        manual_rows: List[Tuple] = []
        fallback_rows: List[Tuple] = []

        for source_id, news_list in news_data.items.items():
            tier_info = source_tiers.get(source_id, {})
            tier = tier_info.get("tier", 4)
            priority = tier_info.get("priority", 0)

            for item in news_list:
                row = self._build_row(
                    item, source_id, tier, priority, crawled_from,
                )
                if item.source_type == "hotlist" and item.url:
                    hotlist_rows.append(row)
                elif item.source_type == "rss" and item.guid:
                    rss_rows.append(row)
                elif item.source_type == "manual" and item.url:
                    manual_rows.append(row)
                else:
                    fallback_rows.append(row)

        t0 = time.time()
        processed = 0
        skipped = 0

        with self.get_conn() as conn:
            with conn.cursor() as cur:
                if hotlist_rows:
                    sql = _HOTLIST_INSERT_SQL  # backfill content only when empty
                    n, s = self._execute_batch(
                        cur, sql, hotlist_rows,
                        on_page_success=lambda c, rows: self._register_rows(
                            c, "hotlist", rows, {}),
                    )
                    processed += n
                    skipped += s

                if rss_rows:
                    if skip_existing:
                        n, s = self._execute_batch(
                            cur, _RSS_INSERT_SKIP_SQL, rss_rows)
                    else:
                        old_state = self._query_rss_old_content_state(
                            cur, rss_rows)
                        n, s = self._execute_batch(
                            cur, _RSS_INSERT_SQL, rss_rows,
                            on_page_success=lambda c, rows, st=old_state:
                                self._register_rows(c, "rss", rows, st),
                        )
                    processed += n
                    skipped += s

                if manual_rows:
                    if skip_existing:
                        n, s = self._execute_batch(
                            cur, _MANUAL_INSERT_SKIP_SQL, manual_rows)
                    else:
                        n, s = self._execute_batch(
                            cur, _MANUAL_INSERT_SQL, manual_rows,
                            on_page_success=lambda c, rows: self._register_rows(
                                c, "manual", rows, {}),
                        )
                    processed += n
                    skipped += s

                if fallback_rows:
                    n, s = self._execute_batch(
                        cur, _FALLBACK_INSERT_SQL, fallback_rows,
                        on_page_success=lambda c, rows: self._register_rows(
                            c, "fallback", rows, {}),
                    )
                    processed += n
                    skipped += s

        elapsed = time.time() - t0
        msg = (
            f"[DB] Saved {processed} items in {elapsed:.2f}s"
            f" (crawled_from={crawled_from})"
        )
        if skipped:
            msg += f", skipped {skipped}"
        print(msg)
        return {"processed": processed, "skipped": skipped}

    # ── Batch helpers ──────────────────────────────────────────────

    @staticmethod
    def _build_row(
        item,
        source_id: str,
        tier: int,
        priority: int,
        crawled_from: str,
    ) -> Tuple:
        """Convert a NewsItem into a 21-element tuple for batch INSERT."""
        ts_published = _to_timestamptz(item.published_at, None)
        ts_crawled = _to_timestamptz(item.crawled_at, None)

        return (
            item.title,
            source_id,
            item.source_name,
            item.source_type,
            tier,
            priority,
            item.url,
            item.mobile_url,
            item.rank,
            item.guid,
            ts_published,
            ts_crawled,
            item.summary,
            item.author,
            item.content,
            item.category if item.category else None,
            item.tags if item.tags else [],
            crawled_from,
            json.dumps(item.ranks) if item.ranks else '[]',
            item.heat_score,
            item.sentiment_score,
        )

    @staticmethod
    def _query_rss_old_content_state(
        cur, rows: List[Tuple],
    ) -> Dict[Tuple[str, str], bool]:
        """Return ``{(source_id, guid): old_content_is_empty}`` for RSS rows."""
        source_ids = sorted({r[1] for r in rows if r[1]})
        guids = sorted({r[9] for r in rows if r[9]})
        if not source_ids or not guids:
            return {}
        cur.execute(
            """SELECT source_id, guid, content FROM news_articles
               WHERE source_id = ANY(%s) AND guid = ANY(%s)
                 AND source_type = 'rss' AND guid != ''""",
            (source_ids, guids),
        )
        return {
            (r[0], r[1]): (r[2] is None or r[2] == "")
            for r in cur.fetchall() or []
        }

    @staticmethod
    def _origin_registration_contents(
        partition: str,
        rows: List[Tuple],
        old_rss_state: Dict[Tuple[str, str], bool],
    ) -> List[Tuple[str, str]]:
        """Return ``(referer, content)`` pairs that wrote content this batch."""
        if partition == "rss":
            out: List[Tuple[str, str]] = []
            for row in rows:
                source_id, guid, url, content = row[0], row[1], row[2], row[3]
                old_empty = old_rss_state.get((source_id, guid))
                if old_empty is False:
                    continue
                out.append((url, content))
            return out
        if partition in ("hotlist", "manual", "fallback"):
            return [(row[0], row[1]) for row in rows]
        return []

    def _register_rows(
        self,
        cur,
        partition: str,
        rows: List[Tuple],
        old_rss_state: Dict[Tuple[str, str], bool],
    ) -> None:
        """Extract remote image URLs from written rows and register them."""
        try:
            items: List[Tuple[str, str]] = []
            for referer, content in self._origin_registration_contents(
                partition, rows, old_rss_state,
            ):
                for url in extract_remote_image_urls(content or ""):
                    items.append((url, referer or ""))
            if not items:
                return
            self._insert_image_origins(cur, items)
        except ImageOriginRegistrationError:
            raise
        except Exception as e:
            raise ImageOriginRegistrationError(str(e)) from e

    def _register_content_urls(
        self, cur, content: str, referer: str,
    ) -> None:
        """Register remote image URLs from one article write."""
        try:
            urls = extract_remote_image_urls(content or "")
            if not urls:
                return
            self._insert_image_origins(
                cur, [(u, referer or "") for u in urls])
        except ImageOriginRegistrationError:
            raise
        except Exception as e:
            raise ImageOriginRegistrationError(str(e)) from e

    def _execute_batch(
        self,
        cur,
        sql: str,
        items: List[Tuple],
        page_size: int = 100,
        on_page_success: Optional[Callable[[Any, List[Tuple]], None]] = None,
    ) -> Tuple[int, int]:
        """Execute batch INSERT via ``execute_values``.

        On batch failure, retries with progressively smaller sub-batches
        (100 → 10 → 1). Each page is its own transaction (``with conn:``
        commits on success, rolls back on error). When *on_page_success*
        is given, the page INSERT uses ``RETURNING`` and the callback runs
        in the same transaction before commit.

        Returns:
            ``(processed, skipped)`` counts.
        """
        processed = 0
        skipped = 0
        conn = cur.connection

        for i in range(0, len(items), page_size):
            batch = items[i:i + page_size]
            n, s = self._execute_batch_retry(
                cur, conn, sql, batch, page_size,
                on_page_success=on_page_success,
            )
            processed += n
            skipped += s

        return processed, skipped

    def _execute_batch_retry(
        self,
        cur,
        conn,
        sql: str,
        batch: List[Tuple],
        page_size: int,
        on_page_success: Optional[Callable[[Any, List[Tuple]], None]] = None,
    ) -> Tuple[int, int]:
        """Attempt a batch INSERT; on failure, divide and retry.

        ``with conn:`` is a whole-transaction commit/rollback (not a
        savepoint): each successful page commits on exit, and a failed
        page rolls back entirely before sub-batch retries. A callback
        error is wrapped as :class:`ImageOriginRegistrationError` and
        re-raised (never swallowed by the ``psycopg2.Error`` retry path),
        rolling back the page's article INSERT with it.
        """
        try:
            with conn:  # page transaction — commit on exit, rollback on error
                if on_page_success is not None:
                    returned = psycopg2.extras.execute_values(
                        cur, sql, batch, page_size=page_size, fetch=True,
                    )
                    try:
                        on_page_success(cur, returned or [])
                    except ImageOriginRegistrationError:
                        raise
                    except Exception as e:
                        raise ImageOriginRegistrationError(str(e)) from e
                else:
                    psycopg2.extras.execute_values(
                        cur, sql, batch, page_size=page_size,
                    )
            return len(batch), 0
        except psycopg2.Error as e:
            if page_size <= 1:
                print(f"[DB]   Row failed: {e}")
                return 0, 1

            # Batch failed — divide into smaller sub-batches.
            # Each sub-batch gets its own page transaction via recursion.
            next_size = max(1, min(10, page_size // 10))
            print(
                f"[DB] Batch of {len(batch)} failed: {e}"
                f" — retrying with page_size={next_size}"
            )
            processed = 0
            skipped = 0
            for j in range(0, len(batch), next_size):
                sub = batch[j:j + next_size]
                n, s = self._execute_batch_retry(
                    cur, conn, sql, sub, next_size,
                    on_page_success=on_page_success,
                )
                processed += n
                skipped += s
            return processed, skipped

    # ── Query methods ──────────────────────────────────────────────

    def get_urls_with_content(self, urls: List[str]) -> set:
        """Return the subset of *urls* that already have non-empty content.

        Used before content enrichment to skip downloading articles
        that have already been fetched and parsed.
        """
        if not urls:
            return set()
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT url FROM news_articles
                       WHERE url = ANY(%s)
                         AND content IS NOT NULL
                         AND content != ''""",
                    (urls,),
                )
                return {row[0] for row in cur.fetchall()}

    def get_recent_news(
        self,
        limit: int = 50,
        offset: int = 0,
        tier: Optional[int] = None,
        category: Optional[str] = None,
        min_confidence: Optional[int] = None,
        sentiment: Optional[str] = None,
        keywords: Optional[List[str]] = None,
        search: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        order_by: Optional[str] = None,
        source_names: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Return recent news articles with optional filters.

        Args:
            order_by: 排序键（created=抓取时间默认, heat=热度, sentiment=情绪）。
        """
        try:
            order_clause = _RECENT_NEWS_ORDER_BY[order_by or "created"]
        except KeyError:
            raise ValueError(
                f"Unsupported order_by: {order_by!r} "
                f"(supported: {', '.join(_RECENT_NEWS_ORDER_BY)})"
            )
        conditions = ["TRUE"]
        params: List[Any] = []

        if tier is not None:
            conditions.append("tier = %s")
            params.append(tier)
        if category is not None:
            conditions.append("category = %s")
            params.append(category)
        if min_confidence is not None:
            conditions.append("(confidence IS NULL OR confidence >= %s)")
            params.append(min_confidence)
        else:
            conditions.append("(confidence IS NULL OR confidence >= 20)")
        if sentiment == "positive":
            conditions.append("sentiment_score >= 67")
        elif sentiment == "negative":
            conditions.append("sentiment_score <= 33")
        elif sentiment == "neutral":
            conditions.append("sentiment_score > 33 AND sentiment_score < 67")
        if keywords:
            for kw in keywords:
                conditions.append(
                    "(a.title || ' ' || COALESCE(a.summary, '')"
                    " || ' ' || COALESCE(a.content, '')"
                    " || ' ' || array_to_string(a.tags, ' ')) ILIKE %s"
                )
                params.append(f"%{kw}%")
        if search is not None:
            if _contains_cjk(search):
                conditions.append(f"{_SEARCH_TEXT_DISTILLED} ILIKE %s")
                params.append(f"%{search}%")
            else:
                conditions.append(
                    f"to_tsvector('simple', {_SEARCH_TEXT_DISTILLED})"
                    " @@ plainto_tsquery('simple', %s)"
                )
                params.append(search)
        # Date filtering: crawled_at within [date_from, date_to] inclusive full days
        if date_from is not None:
            conditions.append("COALESCE(crawled_at, created_at) >= %s::date")
            params.append(date_from)
        if date_to is not None:
            conditions.append("COALESCE(crawled_at, created_at) < %s::date + interval '1 day'")
            params.append(date_to)
        if source_names:
            conditions.append("source_name = ANY(%s)")
            params.append(list(source_names))

        where = " AND ".join(conditions)
        # 仅搜索请求挂提炼副表（sha256 水合有代价）；无搜索 SQL 与现状等价
        distill_join = _DISTILLED_FRESH_LEFT if search is not None else ""

        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    f"""SELECT a.id, a.title, a.source_id, a.source_name, a.source_type,
                               a.tier, a.priority, a.url, a.mobile_url, a.summary,
                               a.tags, a.heat_score, a.sentiment_score,
                               a.crawled_from, a.is_analyzed,
                               a.published_at, a.created_at
                        FROM news_articles a {distill_join}
                        WHERE {where}
                        ORDER BY {order_clause}
                        LIMIT %s OFFSET %s""",
                    params + [limit, offset],
                )
                return cur.fetchall()

    def get_news_in_window(
        self, start: str, end: str, limit: int = 30,
        *, source_id_blacklist: Optional[List[str]] = None,
        include_distilled: bool = True,
        distilled_only: bool = False,
        stall_threshold_hours: float = 3.0,
        stall_skip_sources: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """时间窗口内的新闻（通用读路径，微信定时推送等调用方共用）。

        时间列取 ``COALESCE(crawled_at, created_at)``，窗口为
        ``[start, end)``；按热度倒序（created_at 决胜）。
        *source_id_blacklist* 在 LIMIT **之前**过滤（下推 SQL，被过滤
        源不占名额）；空列表不拼子句。*include_distilled* 时 LEFT JOIN
        新鲜提炼行（content_hash 水合，stale 行不泄漏），附加
        ``distill_summary / event_type / key_facts`` 三列；无提炼行的
        条目照常返回（提炼字段为 NULL）。
        *distilled_only* 仅返回有新鲜提炼行的条目；若检测到提炼停摆
        （积压超过 *stall_threshold_hours*）则自动回退 title-only。
        """
        conditions = [
            "COALESCE(crawled_at, created_at) >= %s",
            "COALESCE(crawled_at, created_at) < %s",
        ]
        params: List[Any] = [start, end]
        if source_id_blacklist:
            conditions.append("NOT (source_id = ANY(%s))")
            params.append(list(source_id_blacklist))
        if distilled_only and not self.distill_stalled(
                stall_threshold_hours, skip_sources=stall_skip_sources):
            conditions.append("d.url IS NOT NULL")

        distilled_cols = (", d.summary AS distill_summary"
                          ", d.event_type, d.key_facts"
                          ) if include_distilled else ""
        join = _DISTILLED_FRESH_LEFT if (include_distilled or distilled_only) else ""

        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    f"""SELECT a.id, a.title, a.source_id, a.source_name,
                               a.source_type, a.tier, a.priority, a.url,
                               a.mobile_url, a.summary, a.tags, a.heat_score,
                               a.sentiment_score, a.crawled_from,
                               a.is_analyzed, a.published_at, a.created_at
                               {distilled_cols}
                        FROM news_articles a
                        {join}
                        WHERE {' AND '.join(conditions)}
                        ORDER BY heat_score DESC NULLS LAST, created_at DESC NULLS LAST
                        LIMIT %s""",
                    params + [limit],
                )
                return cur.fetchall()

    # ═════════════════════════════════════════════════════════════════
    # 新闻提炼派生层（news_distilled / news_embeddings）
    # ═════════════════════════════════════════════════════════════════

    def _upsert_distilled_rows(self, cur, rows: List[Dict[str, Any]]) -> int:
        """在当前事务的 cursor 上批量 UPSERT news_distilled 行。"""
        data = [
            (
                r["url"], r["content_hash"], r.get("summary"),
                r.get("event_type"),
                psycopg2.extras.Json(r.get("entities") or []),
                psycopg2.extras.Json(r.get("key_facts") or []),
                r.get("significance"), r.get("model"),
            )
            for r in rows
        ]
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO news_distilled
                (url, content_hash, summary, event_type,
                 entities, key_facts, significance, model,
                 distilled_at)
            VALUES %s
            ON CONFLICT (url) DO UPDATE SET
                content_hash = EXCLUDED.content_hash,
                summary = EXCLUDED.summary,
                event_type = EXCLUDED.event_type,
                entities = EXCLUDED.entities,
                key_facts = EXCLUDED.key_facts,
                significance = EXCLUDED.significance,
                model = EXCLUDED.model,
                distilled_at = NOW()
            """,
            data,
            template="(%s, %s, %s, %s, %s, %s, %s, %s, NOW())",
        )
        return len(data)

    def upsert_distilled(self, rows: List[Dict[str, Any]]) -> int:
        """批量写入提炼行，按 url UPSERT（refetch 重提炼就地覆盖）。

        每个 row::

            {"url": str, "content_hash": str, "summary": str|None,
             "event_type": str|None, "entities": list, "key_facts": list,
             "significance": int|None, "model": str|None}

        个别字段坏已由调用方置 NULL——整行照存，部分成功好过反复重烧。
        """
        if not rows:
            return 0
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                return self._upsert_distilled_rows(cur, rows)

    def apply_distill_result(
        self, url: str, content_hash: str, result: Dict[str, Any],
    ) -> bool:
        """单篇提炼结果事务：hash 守卫 COALESCE 覆盖主表 + upsert distilled。

        守卫 UPDATE 影响 0 行（正文已被 refetch 改写）→ 不写任何表，
        返回 False，交由下批 content_hash 失配自愈重提炼。
        """
        # keywords 坏值被归一为 []——空列表会清空 jieba tags，转 None 走 COALESCE
        summary_val = result.get("summary") or None
        tags_val = result.get("keywords") or None
        sentiment_val = result.get("sentiment")
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE news_articles
                       SET summary = COALESCE(%s, summary),
                           tags = COALESCE(%s, tags),
                           sentiment_score = COALESCE(%s, sentiment_score)
                       WHERE url = %s
                         AND encode(sha256(convert_to(left(content, 4000), 'UTF8')), 'hex') = %s
                       RETURNING id""",
                    (summary_val, tags_val, sentiment_val, url, content_hash),
                )
                if cur.fetchone() is None:
                    return False
                self._upsert_distilled_rows(cur, [{
                    "url": url,
                    "content_hash": content_hash,
                    "summary": result.get("summary"),
                    "event_type": result.get("event_type"),
                    "entities": result.get("entities") or [],
                    "key_facts": result.get("key_facts") or [],
                    "significance": result.get("significance"),
                    "model": result.get("model"),
                }])
                return True

    def upsert_news_embeddings(self, rows: List[Tuple[str, Any]]) -> int:
        """批量写入整篇新闻向量，按 url UPSERT。

        每个 row 为 ``(url, embedding)``，embedding 是浮点向量列表。
        """
        if not rows:
            return 0
        data = [(url, _vec_to_str(vec)) for url, vec in rows]
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                psycopg2.extras.execute_values(
                    cur,
                    """
                    INSERT INTO news_embeddings (url, embedding)
                    VALUES %s
                    ON CONFLICT (url) DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        embedded_at = NOW()
                    """,
                    data,
                    template="(%s, %s::vector)",
                )
        return len(data)

    def get_news_content(self, url: str) -> Optional[Dict[str, Any]]:
        """按 URL 读单篇正文字段（distill 重试用）。

        只取提炼所需列；无正文（正文抓取尚未成功）返回 None。
        """
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """SELECT url, title, source_name, published_at, content
                       FROM news_articles
                       WHERE url = %s
                         AND content IS NOT NULL
                         AND content != ''
                       LIMIT 1""",
                    (url,),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def get_missing_distilled_articles(
        self,
        days: Optional[int] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: Optional[int] = None,
        skip_sources: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """返回"有正文但无新鲜提炼行、且无 pending/failed distill 任务"的文章。

        新鲜 = news_distilled 行存在且 content_hash 与当前正文一致；缺行
        （daemon 停机漏提炼 / cloud sync 合并的新行）与 refetch 后哈希失配
        （§4.5 提炼过期）都算待补。排除 pending(已排队)与 failed(重试打满)
        对齐 :meth:`get_missing_content_articles` 语义。

        Args:
            days: 近 N 天窗口（daemon backfill 用，与 failure 保留期对齐）。
            date_from / date_to: YYYY-MM-DD 日期范围（CLI 存量回填用）。
            limit: 批量上限；``None`` 表示不限。
            skip_sources: 提炼黑名单源名列表——黑名单文章不提炼，
                必须在此排除，否则 backfill 每轮都会捡回烧 LLM。
        """
        conds = ["content IS NOT NULL", "content != ''", "COALESCE(url, '') != ''"]
        params: List[Any] = []
        if days is not None:
            conds.append("created_at >= NOW() - make_interval(days => %s)")
            params.append(days)
        if date_from:
            conds.append("created_at >= %s::date")
            params.append(date_from)
        if date_to:
            conds.append("created_at < %s::date + interval '1 day'")
            params.append(date_to)
        if skip_sources:
            conds.append("a.source_name != ALL(%s)")
            params.append(skip_sources)
        sql = f"""
            SELECT url, source_id, source_type, source_name, title,
                   published_at, content
            FROM news_articles a
            WHERE {" AND ".join(conds)}
              AND NOT EXISTS (
                  SELECT 1 FROM news_distilled d
                  WHERE d.url = a.url
                    AND d.content_hash = encode(
                        sha256(convert_to(left(a.content, 4000), 'UTF8')),
                        'hex'))
              AND NOT EXISTS (
                  SELECT 1 FROM failed_tasks ft
                  WHERE ft.task_type = 'distill'
                    AND ft.context->>'url' = a.url
                    AND ft.status IN ('pending', 'failed'))
            ORDER BY created_at DESC"""
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall()
                return [
                    {
                        "url": r[0],
                        "source_id": r[1],
                        "source_type": r[2],
                        "source_name": r[3],
                        "title": r[4],
                        "published_at": str(r[5]) if r[5] else "",
                        "content": r[6] or "",
                    }
                    for r in rows
                ]

    def distill_stalled(
        self,
        threshold_hours: float,
        skip_sources: Optional[List[str]] = None,
        window_days: float = 7,
    ) -> bool:
        """是否存在超阈值的未提炼积压（停摆信号，排除 skip_sources 黑名单源）。

        只统计 ``window_days`` 滚动窗口内创建的文章（与候选读取/回填同口径），
        避免历史存量 backlog 让停摆判定永远为 True。
        """
        conds = [
            "a.content IS NOT NULL",
            "a.content != ''",
            "COALESCE(a.url, '') != ''",
            "a.created_at >= NOW() - make_interval(days => %s)",
        ]
        params: List[Any] = [window_days]
        if skip_sources:
            conds.append("a.source_name != ALL(%s)")
            params.append(list(skip_sources))
        sql = f"""
            SELECT EXISTS(
                SELECT 1 FROM news_articles a
                WHERE {" AND ".join(conds)}
                  AND NOT EXISTS (
                      SELECT 1 FROM news_distilled d
                      WHERE d.url = a.url AND d.content_hash = encode(
                          sha256(convert_to(left(a.content, 4000), 'UTF8')), 'hex'))
                  AND COALESCE(a.published_at, a.created_at)
                      < NOW() - make_interval(hours => %s))"""
        params.append(threshold_hours)
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                row = cur.fetchone()
                return bool(row and row[0])

    def check_embedding_dim(self, expected_dim: int) -> Optional[str]:
        """校验 news_embeddings.embedding 列维度；一致或表不存在返回 None。"""
        try:
            with self.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT format_type(atttypid, atttypmod) "
                        "FROM pg_attribute "
                        "WHERE attrelid = 'news_embeddings'::regclass "
                        "AND attname = 'embedding' AND NOT attisdropped")
                    row = cur.fetchone()
        except psycopg2.Error:
            return None
        if not row:
            return None
        col_type = row[0] or ""
        m = re.match(r"vector\((\d+)\)", str(col_type))
        if m and int(m.group(1)) != expected_dim:
            return (
                f"news_embeddings.embedding 列维度过期：库中 {col_type}，"
                f"配置 embedding_dim={expected_dim}——换 embedding 模型须 "
                f"DROP 重建三表")
        return None

    def get_missing_embedding_articles(self, limit: int) -> List[Dict[str, Any]]:
        """有新鲜提炼行但缺向量的文章（反连接补齐用）。"""
        sql = """
            SELECT a.url, a.title, a.source_name, a.published_at, a.content,
                   d.summary
            FROM news_articles a
            JOIN news_distilled d ON d.url = a.url
              AND d.content_hash = encode(
                  sha256(convert_to(left(a.content, 4000), 'UTF8')), 'hex')
            WHERE NOT EXISTS (
                SELECT 1 FROM news_embeddings e WHERE e.url = a.url)
            ORDER BY d.distilled_at ASC
            LIMIT %s"""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (limit,))
                rows = cur.fetchall()
                return [
                    {
                        "url": r[0],
                        "title": r[1],
                        "source_name": r[2],
                        "published_at": str(r[3]) if r[3] else "",
                        "content": r[4] or "",
                        "summary": r[5] or "",
                    }
                    for r in rows
                ]

    def search_news(
        self,
        query: str,
        query_embedding: Optional[List[float]] = None,
        days: int = 0,
        event_type: str = "",
        start: str = "",
        end: str = "",
        limit: int = 30,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """双通道语义检索：向量近邻 + 词面 ILIKE，Python 侧 RRF 融合。

        RRF 放 Python 不放 SQL：可单测、可调权，向量通道不可用时
        自动降级纯词面单通道（mode="keyword-only"）。水合 LEFT JOIN 新鲜
        提炼行（content_hash 校验）：无提炼行的命中照样返回——主表字段
        照常、提炼字段置 NULL、摘要回退站点原文；摘要副表优先。

        Args:
            query: 查询语句（CJK 按空白拆词 OR 匹配 title/summary/content）
            query_embedding: 查询向量；``None`` 时只走词面通道
            days: 近 N 天窗口；``0`` 或负数 = 不限时间（全量历史）
            event_type: 只返回有该类提炼行的文章（空 = 不过滤）
            start: 窗口起点 ``YYYY-MM-DD HH:MM``（空 = 不加条件；
                与 days 并存时取交集）
            end: 窗口终点 ``YYYY-MM-DD HH:MM``（不含；空 = 不加条件）
            limit: 返回条数上限（钳制到 1-100）
            offset: 起始偏移（翻页；``total``/``next_offset`` 供步进）
        """
        limit = max(1, min(limit, 100))
        offset = max(0, offset)

        # ① 向量通道
        vec_urls: List[str] = []
        if query_embedding is not None:
            try:
                q = _vec_to_str(query_embedding)
                vec_sql = (
                    """SELECT e.url
                       FROM news_embeddings e
                       JOIN news_articles a ON a.url = e.url
                       WHERE 1=1"""
                )
                vec_params: List[Any] = []
                if days > 0:
                    vec_sql += (" AND COALESCE(a.published_at, a.created_at)"
                                " >= NOW() - make_interval(days => %s)")
                    vec_params.append(days)
                if start:
                    vec_sql += (" AND COALESCE(a.published_at, a.created_at)"
                                " >= %s")
                    vec_params.append(start)
                if end:
                    vec_sql += (" AND COALESCE(a.published_at, a.created_at)"
                                " < %s")
                    vec_params.append(end)
                vec_sql += " ORDER BY e.embedding <=> %s::vector LIMIT 100"
                vec_params.append(q)
                with self.get_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute(vec_sql, tuple(vec_params))
                        vec_urls = [r[0] for r in cur.fetchall()]
            except Exception as exc:
                print(f"[DB] vector channel failed, degrade to keyword: {exc}")
                vec_urls = []

        # ② 词面通道（CJK OR-ILIKE 语义 + 可选时间窗）
        fields = (
            "title || ' ' || COALESCE(summary, '')"
            " || ' ' || COALESCE(content, '')"
        )
        if _contains_cjk(query):
            keywords = [kw for kw in query.split() if kw] or [query]
            condition = "(" + " OR ".join(
                f"({fields}) ILIKE %s" for _ in keywords) + ")"
            params: List[Any] = [f"%{kw}%" for kw in keywords]
        else:
            condition = (
                f"to_tsvector('simple', {fields})"
                " @@ plainto_tsquery('simple', %s)"
            )
            params = [query]
        if days > 0:
            condition += (" AND COALESCE(published_at, created_at)"
                          " >= NOW() - make_interval(days => %s)")
            params.append(days)
        if start:
            condition += " AND COALESCE(published_at, created_at) >= %s"
            params.append(start)
        if end:
            condition += " AND COALESCE(published_at, created_at) < %s"
            params.append(end)
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""SELECT url FROM news_articles
                        WHERE {condition}
                        ORDER BY heat_score DESC NULLS LAST
                        LIMIT 100""",
                    tuple(params),
                )
                kw_urls = [r[0] for r in cur.fetchall()]

        mode = "vector+keyword" if vec_urls else "keyword-only"

        # ③ RRF 融合：score = Σ 1/(60+rank)，双通道命中额外加 1.0
        # （相当于多一条 rank-0 通道，显著加权）
        scores: Dict[str, float] = {}
        for urls in (vec_urls, kw_urls):
            for rank, url in enumerate(urls):
                scores[url] = scores.get(url, 0.0) + 1.0 / (60 + rank)
        both = set(vec_urls) & set(kw_urls)
        for url in both:
            scores[url] += 1.0
        if not scores:
            return {"mode": mode, "total": 0, "next_offset": None,
                    "items": []}
        candidates = sorted(scores, key=scores.get, reverse=True)

        # ④ 水合（LEFT JOIN：无提炼行的命中也返回）+ event_type/窗口过滤
        hydrate_sql = f"""
            SELECT a.url, a.title, {_SUMMARY_HYDRATE},
                   d.event_type, d.entities, d.key_facts,
                   d.significance, a.heat_score, a.sentiment_score,
                   a.published_at, a.source_name
            FROM news_articles a
            {_DISTILLED_FRESH_LEFT}
            WHERE a.url = ANY(%s)"""
        hparams: List[Any] = [candidates]
        if event_type:
            hydrate_sql += " AND d.event_type = %s"
            hparams.append(event_type)
        if start:
            hydrate_sql += (" AND COALESCE(a.published_at, a.created_at)"
                            " >= %s")
            hparams.append(start)
        if end:
            hydrate_sql += (" AND COALESCE(a.published_at, a.created_at)"
                            " < %s")
            hparams.append(end)
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(hydrate_sql, tuple(hparams))
                by_url = {r["url"]: dict(r) for r in cur.fetchall()}

        filtered = [by_url[u] for u in candidates if u in by_url]
        # total 按水合过滤后的命中数：候选被 event_type/窗口淘汰时不虚高
        total = len(filtered)
        next_offset = offset + limit if offset + limit < total else None
        items = filtered[offset:offset + limit]
        # total/next_offset 前置：即使 items 超长被展平层截断，分页元数据也不丢
        return {"mode": mode, "total": total, "next_offset": next_offset,
                "items": items}

    def get_entity_news(
        self,
        entity: str,
        days: int = 7,
        limit: int = 20,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """实体新闻时间线（旧→新）。实体名已由 LLM 归一，GIN 点查。

        返回 ``{"items": [...], "total": N, "next_offset": M}``；
        limit 钳制 1-100。
        """
        limit = max(1, min(limit, 100))
        offset = max(0, offset)
        entity_filter = psycopg2.extras.Json([{"name": entity}])
        base = f"""
            FROM news_articles a
            {_DISTILLED_FRESH_JOIN}
            WHERE COALESCE(a.published_at, a.created_at)
                  >= NOW() - make_interval(days => %s)
              AND d.entities @> %s"""
        params: List[Any] = [days, entity_filter]
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(f"SELECT COUNT(*) AS n {base}", tuple(params))
                total = int(cur.fetchone()["n"])
                cur.execute(
                    f"""SELECT a.title, {_SUMMARY_HYDRATE},
                               a.published_at, a.url, a.source_name,
                               a.sentiment_score, d.significance
                        {base}
                        ORDER BY a.published_at
                        LIMIT %s OFFSET %s""",
                    tuple(params) + (limit, offset),
                )
                items = [dict(r) for r in cur.fetchall()]
        next_offset = offset + limit if offset + limit < total else None
        return {"total": total, "next_offset": next_offset, "items": items}

    def get_market_summary(
        self,
        topic: str = "",
        days: int = 1,
    ) -> Dict[str, Any]:
        """当日/近 N 天市场汇总——SQL 现算聚合，零预存、零 LLM token。

        返回 ``{"stats": [...], "must_read": [...]}``；stats 按 event_type
        分组统计，must_read 按 significance 排序的必读清单。
        """
        topic_cond = ""
        params: List[Any] = [days]
        if topic:
            topic_cond = " AND (a.title ILIKE %s OR d.entities @> %s)"
            params += [f"%{topic}%", psycopg2.extras.Json([{"name": topic}])]

        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    f"""SELECT d.event_type, COUNT(*) AS n,
                               ROUND(AVG(a.sentiment_score)) AS avg_sentiment,
                               ROUND(AVG(d.significance)) AS avg_significance
                        FROM news_articles a
                        {_DISTILLED_FRESH_JOIN}
                        WHERE COALESCE(a.published_at, a.created_at)
                              >= NOW() - make_interval(days => %s)
                              {topic_cond}
                        GROUP BY d.event_type
                        ORDER BY n DESC""",
                    tuple(params),
                )
                stats = []
                for r in cur.fetchall():
                    r = dict(r)
                    stats.append({
                        "event_type": r["event_type"],
                        "count": int(r["n"]),
                        "avg_sentiment": int(r["avg_sentiment"] or 50),
                        "avg_significance": int(r["avg_significance"] or 0),
                    })

                cur.execute(
                    f"""SELECT a.title, {_SUMMARY_HYDRATE}, d.key_facts,
                               d.significance, a.url
                        FROM news_articles a
                        {_DISTILLED_FRESH_JOIN}
                        WHERE COALESCE(a.published_at, a.created_at)
                              >= NOW() - make_interval(days => %s)
                              {topic_cond}
                        ORDER BY d.significance DESC NULLS LAST
                        LIMIT 10""",
                    tuple(params),
                )
                must_read = [dict(r) for r in cur.fetchall()]

        return {"stats": stats, "must_read": must_read}

    def get_news_count(
        self,
        tier: Optional[int] = None,
        category: Optional[str] = None,
        min_confidence: Optional[int] = None,
        sentiment: Optional[str] = None,
        keywords: Optional[List[str]] = None,
        search: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        source_names: Optional[List[str]] = None,
    ) -> int:
        """Return total count of news articles matching filters."""
        conditions: List[str] = []
        params: List[Any] = []

        if min_confidence is not None:
            conditions.append("(confidence IS NULL OR confidence >= %s)")
            params.append(min_confidence)
        else:
            conditions.append("(confidence IS NULL OR confidence >= 20)")

        if tier is not None:
            conditions.append("tier = %s")
            params.append(tier)
        if category is not None:
            conditions.append("category = %s")
            params.append(category)
        if sentiment == "positive":
            conditions.append("sentiment_score >= 67")
        elif sentiment == "negative":
            conditions.append("sentiment_score <= 33")
        elif sentiment == "neutral":
            conditions.append("sentiment_score > 33 AND sentiment_score < 67")
        if keywords:
            for kw in keywords:
                conditions.append(
                    "(a.title || ' ' || COALESCE(a.summary, '')"
                    " || ' ' || COALESCE(a.content, '')"
                    " || ' ' || array_to_string(a.tags, ' ')) ILIKE %s"
                )
                params.append(f"%{kw}%")
        if search is not None:
            if _contains_cjk(search):
                conditions.append(f"{_SEARCH_TEXT_DISTILLED} ILIKE %s")
                params.append(f"%{search}%")
            else:
                conditions.append(
                    f"to_tsvector('simple', {_SEARCH_TEXT_DISTILLED})"
                    " @@ plainto_tsquery('simple', %s)"
                )
                params.append(search)
        if date_from is not None:
            conditions.append("COALESCE(crawled_at, created_at) >= %s::date")
            params.append(date_from)
        if date_to is not None:
            conditions.append("COALESCE(crawled_at, created_at) < %s::date + interval '1 day'")
            params.append(date_to)
        if source_names:
            conditions.append("source_name = ANY(%s)")
            params.append(list(source_names))

        where = " AND ".join(conditions)
        # 仅搜索请求挂提炼副表；无搜索 SQL 与现状等价
        distill_join = _DISTILLED_FRESH_LEFT if search is not None else ""

        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) FROM news_articles a {distill_join} WHERE {where}",
                    params,
                )
                return cur.fetchone()[0]

    def get_sentiment_counts(
        self,
        tier: Optional[int] = None,
        keywords: Optional[List[str]] = None,
        search: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        source_names: Optional[List[str]] = None,
    ) -> Dict[str, int]:
        """Return {positive, negative, neutral} counts for sentiment bar."""
        conditions = ["(confidence IS NULL OR confidence >= 20)"]
        params: List[Any] = []

        if tier is not None:
            conditions.append("tier = %s")
            params.append(tier)
        if keywords:
            for kw in keywords:
                conditions.append(
                    "(title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, '')"
                    " || ' ' || array_to_string(tags, ' ')) ILIKE %s"
                )
                params.append(f"%{kw}%")
        if search is not None:
            if _contains_cjk(search):
                conditions.append(
                    "(title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, '')) ILIKE %s"
                )
                params.append(f"%{search}%")
            else:
                conditions.append(
                    "to_tsvector('simple', title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, ''))"
                    " @@ plainto_tsquery('simple', %s)"
                )
                params.append(search)
        if date_from is not None:
            conditions.append("COALESCE(crawled_at, created_at) >= %s::date")
            params.append(date_from)
        if date_to is not None:
            conditions.append("COALESCE(crawled_at, created_at) < %s::date + interval '1 day'")
            params.append(date_to)
        if source_names:
            conditions.append("source_name = ANY(%s)")
            params.append(list(source_names))

        where = " AND ".join(conditions)

        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    f"""SELECT
                          COUNT(*) FILTER (WHERE sentiment_score >= 67) AS positive,
                          COUNT(*) FILTER (WHERE sentiment_score <= 33) AS negative,
                          COUNT(*) FILTER (WHERE sentiment_score > 33 AND sentiment_score < 67) AS neutral
                        FROM news_articles WHERE {where}""",
                    params,
                )
                return dict(cur.fetchone())

    def get_keyword_counts(
        self,
        tier: Optional[int] = None,
        sentiment: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 30,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        source_names: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Return [{tag, cnt}] for keyword cloud, sorted by frequency."""
        conditions = ["(confidence IS NULL OR confidence >= 20)"]
        params: List[Any] = []

        if tier is not None:
            conditions.append("tier = %s")
            params.append(tier)
        if sentiment == "positive":
            conditions.append("sentiment_score >= 67")
        elif sentiment == "negative":
            conditions.append("sentiment_score <= 33")
        elif sentiment == "neutral":
            conditions.append("sentiment_score > 33 AND sentiment_score < 67")
        if search is not None:
            if _contains_cjk(search):
                conditions.append(
                    "(title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, '')) ILIKE %s"
                )
                params.append(f"%{search}%")
            else:
                conditions.append(
                    "to_tsvector('simple', title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, ''))"
                    " @@ plainto_tsquery('simple', %s)"
                )
                params.append(search)
        if date_from is not None:
            conditions.append("COALESCE(crawled_at, created_at) >= %s::date")
            params.append(date_from)
        if date_to is not None:
            conditions.append("COALESCE(crawled_at, created_at) < %s::date + interval '1 day'")
            params.append(date_to)
        if source_names:
            conditions.append("source_name = ANY(%s)")
            params.append(list(source_names))

        where = " AND ".join(conditions)

        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    f"""SELECT unnest(tags) AS tag, COUNT(*) AS cnt
                        FROM news_articles WHERE {where}
                        GROUP BY tag ORDER BY cnt DESC LIMIT %s""",
                    params + [limit],
                )
                return cur.fetchall()

    def get_high_impact_count(
        self,
        tier: Optional[int] = None,
        keywords: Optional[List[str]] = None,
        sentiment: Optional[str] = None,
        search: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        source_names: Optional[List[str]] = None,
    ) -> int:
        """Return count of high-heat articles (proxy for 'immediate impact')."""
        conditions = [
            "(confidence IS NULL OR confidence >= 20)",
            "heat_score >= 80",
        ]
        params: List[Any] = []

        if tier is not None:
            conditions.append("tier = %s")
            params.append(tier)
        if sentiment == "positive":
            conditions.append("sentiment_score >= 67")
        elif sentiment == "negative":
            conditions.append("sentiment_score <= 33")
        elif sentiment == "neutral":
            conditions.append("sentiment_score > 33 AND sentiment_score < 67")
        if keywords:
            for kw in keywords:
                conditions.append(
                    "(title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, '')"
                    " || ' ' || array_to_string(tags, ' ')) ILIKE %s"
                )
                params.append(f"%{kw}%")
        if search is not None:
            if _contains_cjk(search):
                conditions.append(
                    "(title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, '')) ILIKE %s"
                )
                params.append(f"%{search}%")
            else:
                conditions.append(
                    "to_tsvector('simple', title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, ''))"
                    " @@ plainto_tsquery('simple', %s)"
                )
                params.append(search)
        # Use date parameters instead of hardcoded CURRENT_DATE
        if date_from is not None:
            conditions.append("COALESCE(crawled_at, created_at) >= %s::date")
            params.append(date_from)
        if date_to is not None:
            conditions.append("COALESCE(crawled_at, created_at) < %s::date + interval '1 day'")
            params.append(date_to)
        # Fall back to today when no date params given (backward compatible)
        if date_from is None and date_to is None:
            conditions.append("COALESCE(crawled_at, created_at) >= CURRENT_DATE")
        if source_names:
            conditions.append("source_name = ANY(%s)")
            params.append(list(source_names))

        where = " AND ".join(conditions)

        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) FROM news_articles WHERE {where}",
                    params,
                )
                return cur.fetchone()[0]

    def get_latest_cloud_sync_date(self):
        """Return the latest ``created_at`` timestamp for cloud-synced
        records, or None if no cloud records exist.

        Used by :meth:`Crawler.sync_from_cloud` to decide which cloud
        storage files need to be downloaded and which rows are incremental.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT MAX(created_at)
                       FROM news_articles
                       WHERE crawled_from = 'cloud'"""
                )
                row = cur.fetchone()
                if row and row[0] is not None:
                    return row[0]  # datetime with timezone
                return None

    def get_news_by_id(self, article_id: int) -> Optional[Dict[str, Any]]:
        """Return a single article by ID, including content."""
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT * FROM news_articles WHERE id = %s",
                    (article_id,),
                )
                article = cur.fetchone()
                if article:
                    article["images"] = []
                return article

    def get_stats(self, date_from: Optional[str] = None, date_to: Optional[str] = None,
                  search: Optional[str] = None,
                  tier: Optional[int] = None,
                  sentiment: Optional[str] = None,
                  keywords: Optional[List[str]] = None) -> Dict[str, Any]:
        """Return dashboard stats: counts by tier, source, and today's new.

        向下级联口径：主统计（tier 计数/总数/今日）= 日期+搜索+情绪+关键字
        （不含 tier、不含源，选源/选 tier 后其它档计数不收窄）；by_source =
        日期+搜索+tier+情绪+关键字（不含源，源列表随层级收窄）。
        """
        conditions = ["(confidence IS NULL OR confidence >= 20)"]
        params: list = []
        if date_from:
            conditions.append("COALESCE(crawled_at, created_at) >= %s::date")
            params.append(date_from)
        if date_to:
            conditions.append("COALESCE(crawled_at, created_at) < %s::date + interval '1 day'")
            params.append(date_to)
        if search is not None:
            if _contains_cjk(search):
                conditions.append(
                    "(title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, '')) ILIKE %s"
                )
                params.append(f"%{search}%")
            else:
                conditions.append(
                    "to_tsvector('simple', title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, ''))"
                    " @@ plainto_tsquery('simple', %s)"
                )
                params.append(search)
        if sentiment == "positive":
            conditions.append("sentiment_score >= 67")
        elif sentiment == "negative":
            conditions.append("sentiment_score <= 33")
        elif sentiment == "neutral":
            conditions.append("sentiment_score > 33 AND sentiment_score < 67")
        if keywords:
            for kw in keywords:
                conditions.append(
                    "(title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, '')"
                    " || ' ' || array_to_string(tags, ' ')) ILIKE %s"
                )
                params.append(f"%{kw}%")
        # 主统计 = 日期+搜索+情绪+关键字（不含 tier、不含源）。
        where_clause = " WHERE " + " AND ".join(conditions)

        # by_source = 日期+搜索+tier+情绪+关键字（不含源），独立拼装避免污染主统计。
        source_conditions = list(conditions)
        source_params = list(params)
        if tier is not None:
            source_conditions.append("tier = %s")
            source_params.append(tier)
        source_where_clause = " WHERE " + " AND ".join(source_conditions)

        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    f"""SELECT
                         COUNT(*) FILTER (WHERE tier = 1) AS t1_count,
                         COUNT(*) FILTER (WHERE tier = 2) AS t2_count,
                         COUNT(*) FILTER (WHERE tier = 3) AS t3_count,
                         COUNT(*) FILTER (WHERE tier = 4) AS t4_count,
                         COUNT(*) AS total_count,
                         COUNT(*) FILTER (WHERE COALESCE(crawled_at, created_at) >= CURRENT_DATE
                                          AND COALESCE(crawled_at, created_at) < CURRENT_DATE + interval '1 day')
                           AS today_count
                       FROM news_articles{where_clause}""",
                    params,
                )
                stats = dict(cur.fetchone())

                cur.execute(
                    f"SELECT source_name, COUNT(*) AS cnt FROM news_articles{source_where_clause} GROUP BY source_name ORDER BY cnt DESC",
                    source_params,
                )
                stats["by_source"] = cur.fetchall()

                return stats

    def get_today_count(
        self,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        search: Optional[str] = None,
    ) -> int:
        """今日新增文章数（只按日期范围+搜索词，不含任何 facet）。"""
        conditions = [
            "(confidence IS NULL OR confidence >= 20)",
            "COALESCE(crawled_at, created_at) >= CURRENT_DATE",
            "COALESCE(crawled_at, created_at) < CURRENT_DATE + interval '1 day'",
        ]
        params: List[Any] = []
        if date_from is not None:
            conditions.append("COALESCE(crawled_at, created_at) >= %s::date")
            params.append(date_from)
        if date_to is not None:
            conditions.append("COALESCE(crawled_at, created_at) < %s::date + interval '1 day'")
            params.append(date_to)
        if search is not None:
            if _contains_cjk(search):
                conditions.append(
                    "(title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, '')) ILIKE %s"
                )
                params.append(f"%{search}%")
            else:
                conditions.append(
                    "to_tsvector('simple', title || ' ' || COALESCE(summary, '')"
                    " || ' ' || COALESCE(content, ''))"
                    " @@ plainto_tsquery('simple', %s)"
                )
                params.append(search)

        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) FROM news_articles WHERE {' AND '.join(conditions)}",
                    params,
                )
                return cur.fetchone()[0]

    def get_article_by_url(self, url: str) -> Optional[Dict[str, Any]]:
        """Return the first article matching *url*, or None."""
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT id, title, url FROM news_articles WHERE url = %s ORDER BY id LIMIT 1",
                    (url,),
                )
                return cur.fetchone()

    def get_articles_without_content(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Return articles where content is NULL/empty, ordered by priority."""
        with self.get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """SELECT id, title, url, source_name, tier
                       FROM news_articles
                       WHERE (content IS NULL OR content = '')
                         AND url != ''
                       ORDER BY tier ASC, priority DESC
                       LIMIT %s""",
                    (limit,),
                )
                return cur.fetchall()

    def update_article_content(self, article_id: int, content: str) -> bool:
        """Update an article's content field directly. Returns True if a row was updated."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE news_articles
                       SET content = %s, updated_at = NOW()
                       WHERE id = %s
                       RETURNING url""",
                    (content, article_id),
                )
                if cur.rowcount <= 0:
                    return False
                row = cur.fetchone()
                self._register_content_urls(
                    cur, content, row[0] if row else "")
                return True

    def update_article_full(
        self,
        article_id: int,
        title: str = "",
        content: str = "",
        published_at=None,
        author: str = "",
        summary: str = "",
        category: str = "",
        tags: list | None = None,
    ) -> bool:
        """Update all content and metadata fields after a refetch.

        Unlike the UPSERT path (which preserves non-empty content on
        conflict), this unconditionally overwrites every field so the
        DB stays consistent with what the parser extracted — including
        ``published_at`` which drives the ``/media/`` image path
        resolution in the web layer.
        """
        # Normalise published_at so the SQL parameter stays type-safe.
        #
        # psycopg2 binds Python datetime → timestamptz, and None → NULL.
        # The SQL uses plain COALESCE(%s, published_at): when the value is
        # NULL the column keeps its existing value; when it is a datetime
        # it replaces the column.  This avoids the NULLIF(%s, '') pattern
        # which breaks when psycopg2 and PostgreSQL disagree on the
        # parameter type (text ↔ timestamptz mismatch).
        if isinstance(published_at, str):
            published_at = _to_timestamptz(published_at, None)
        elif not isinstance(published_at, datetime):
            published_at = None

        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE news_articles
                       SET title = COALESCE(NULLIF(%s, ''), title),
                           content = %s,
                           published_at = COALESCE(%s, published_at),
                           author = COALESCE(NULLIF(%s, ''), author),
                           summary = COALESCE(NULLIF(%s, ''), summary),
                           category = COALESCE(NULLIF(%s, ''), category),
                           tags = COALESCE(%s, tags),
                           updated_at = NOW()
                       WHERE id = %s
                       RETURNING url""",
                    (title, content, published_at, author, summary,
                     category, tags, article_id),
                )
                if cur.rowcount <= 0:
                    return False
                row = cur.fetchone()
                self._register_content_urls(
                    cur, content, row[0] if row else "")
                return True

    def delete_news(self, article_id: int) -> bool:
        """Delete an article by ID.

        Returns True if a row was deleted, False if no article had that ID.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM news_articles WHERE id = %s", (article_id,))
                return cur.rowcount > 0

    def delete_empty_article_by_url(self, url: str) -> bool:
        """Delete an empty-content article and its derived rows in fixed order.

        ``delete_news`` only removes news_articles; there are no cascades for
        news_distilled / news_embeddings / failed_tasks / image_origins.
        The guarded article DELETE runs first so a concurrent content write
        yields zero deletes of derived rows.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM news_articles WHERE url = %s "
                    "AND (content IS NULL OR TRIM(content) = '')",
                    (url,),
                )
                if cur.rowcount <= 0:
                    return False
                cur.execute("DELETE FROM news_distilled WHERE url = %s", (url,))
                cur.execute("DELETE FROM news_embeddings WHERE url = %s", (url,))
                cur.execute(
                    "DELETE FROM failed_tasks WHERE context->>'url' = %s", (url,))
                cur.execute("DELETE FROM image_origins WHERE referer = %s", (url,))
                return True

    def set_sentiment_score(self, article_id: int, score: int) -> bool:
        """Set the sentiment score for an article (user override).

        Args:
            article_id: Article ID.
            score: Sentiment score (0, 30, 60, 80, 100).

        Returns:
            True if the article was found and updated, False otherwise.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE news_articles SET sentiment_score = %s WHERE id = %s",
                    (score, article_id),
                )
                return cur.rowcount > 0

    # ── Failed tasks (failure recording & lazy retry) ──────────────

    def record_failure(
        self,
        task_type: str,
        context: dict,
        max_retry: int = 3,
    ) -> Optional[int]:
        """Record a failed task for later retry.

        Uses ``INSERT ... ON CONFLICT DO NOTHING`` so duplicate pending
        tasks for the same URL + task_type are silently ignored. Missing
        ``url`` is normalised to ``''`` so no-url tasks dedupe too (the
        conflict target must match the ``idx_failed_tasks_dedup``
        expression exactly).

        Returns:
            The new task ``id``, or ``None`` if a pending task for the
            same URL + task_type already exists.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO failed_tasks (task_type, context, max_retry)
                       VALUES (%s, %s, %s)
                       ON CONFLICT (task_type, COALESCE(context->>'url', ''))
                       WHERE status = 'pending'
                       DO NOTHING
                       RETURNING id""",
                    (task_type, json.dumps(context), max_retry),
                )
                row = cur.fetchone()
                return row[0] if row else None

    def get_missing_content_articles(self, days: int, limit: int) -> List[Dict[str, Any]]:
        """Return recent content-less articles that have NO pending/failed
        content_fetch task — the backfill candidates.

        排除 pending(已排队)与 failed(重试打满)两类记录:pending 不需要
        重复排队,failed 若每轮重新记录会让退避失效。**completed 记录不
        作为跳过依据** —— 旧版"先标完成、后落库"在 persist 被中断时会留下
        "任务 completed 但正文为空"的孤儿,必须能被补录自愈。按天窗口与
        :meth:`cleanup_expired_failures` 的保留期对齐,任务清理后文章
        也同步出窗,不会反复补录。
        """
        sql = """SELECT url, source_id, source_type, source_name, title,
                        guid, mobile_url, published_at, rank
                 FROM news_articles
                 WHERE (content IS NULL OR content = '')
                   AND COALESCE(url, '') != ''
                   AND created_at >= NOW() - make_interval(days => %s)
                   AND NOT EXISTS (
                       SELECT 1 FROM failed_tasks ft
                       WHERE ft.task_type = 'content_fetch'
                         AND ft.context->>'url' = news_articles.url
                         AND ft.status IN ('pending', 'failed')
                   )
                 ORDER BY created_at DESC
                 LIMIT %s"""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (days, limit))
                rows = cur.fetchall()
                return [
                    {
                        "url": r[0],
                        "source_id": r[1],
                        "source_type": r[2],
                        "source_name": r[3],
                        "title": r[4],
                        "guid": r[5],
                        "mobile_url": r[6],
                        "published_at": str(r[7]) if r[7] else "",
                        "rank": r[8] or 0,
                    }
                    for r in rows
                ]

    def get_pending_failures(
        self,
        task_type: Optional[str] = None,
        limit: Optional[int] = None,
        backoff_base_minutes: int = 60,
    ) -> List[Dict[str, Any]]:
        """Claim pending failed tasks due for retry, with exponential backoff.

        Retries a pending task only once ``backoff_base_minutes * 2^retry_times``
        minutes have passed since its last attempt (``last_retry``, or
        ``created_at`` for a freshly recorded failure).  This stops the
        hourly crawl from re-hammering the same backlog every cycle — the
        immediate trigger for WAF frequency-based challenges.

        Claiming is atomic: the SELECT uses ``FOR UPDATE SKIP LOCKED`` and
        the UPDATE bumps ``last_retry`` in the same statement, so a
        concurrent caller (daemon + hourly CLI) cannot pick up the same
        task — the backoff window is pushed forward by the bump.  A task
        claimed then crashed is reclaimable once that window expires.

        Newest tasks come first so recent failures are retried before
        older ones; tasks older than the retention window are cleaned
        up by :meth:`cleanup_expired_failures` instead of retried.

        Args:
            task_type: Optional filter.  When ``None``, returns all types.
            limit: Optional cap on the number of tasks returned.
            backoff_base_minutes: Base backoff in minutes; doubles each retry.
        """
        sql = """UPDATE failed_tasks
                 SET last_retry = NOW(), updated_at = NOW()
                 WHERE id IN (
                     SELECT id FROM failed_tasks
                     WHERE status = 'pending'
                       AND retry_times < max_retry
                       AND COALESCE(last_retry, created_at)
                           < NOW() - make_interval(
                               mins => (%s * POWER(2, retry_times))::int)"""
        params: list = [backoff_base_minutes]
        if task_type:
            sql += " AND task_type = %s"
            params.append(task_type)
        sql += " ORDER BY created_at DESC"
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        sql += """
                     FOR UPDATE SKIP LOCKED
                 )
                 RETURNING id, task_type, context, retry_times, max_retry,
                           last_retry, status, created_at, updated_at"""

        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = cur.fetchall()
                return [
                    {
                        "id": r[0],
                        "task_type": r[1],
                        "context": r[2],
                        "retry_times": r[3],
                        "max_retry": r[4],
                        "last_retry": r[5],
                        "status": r[6],
                        "created_at": r[7],
                        "updated_at": r[8],
                    }
                    for r in rows
                ]

    def article_has_content(self, url: str) -> bool:
        """Check whether any article with *url* already has non-empty content.

        Used to skip content_fetch retry when the article was already
        fetched successfully through the normal crawl path.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT 1 FROM news_articles
                       WHERE url = %s
                         AND content IS NOT NULL
                         AND content != ''
                       LIMIT 1""",
                    (url,),
                )
                return cur.fetchone() is not None

    def article_has_content_by_guid(self, source_id: str, guid: str) -> bool:
        """Check whether an article with ``(source_id, guid)`` has content.

        Used for no-URL RSS inline items, whose identity is (source_id, guid).
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT 1 FROM news_articles
                       WHERE source_id = %s
                         AND guid = %s
                         AND content IS NOT NULL
                         AND content != ''
                       LIMIT 1""",
                    (source_id, guid),
                )
                return cur.fetchone() is not None

    def mark_failure_completed(self, task_id: int) -> None:
        """Mark a failed task as successfully retried."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE failed_tasks
                       SET status = 'completed',
                           updated_at = NOW()
                       WHERE id = %s
                         AND status = 'pending'""",
                    (task_id,),
                )

    def mark_failure_retried(
        self, task_id: int, error: str = "", error_kind: str = "",
    ) -> None:
        """Increment retry_times and set last_retry.

        If retry_times reaches max_retry after increment, set status to
        ``'failed'`` (permanent). ``error_kind`` is merged only when
        non-empty, so legacy callers don't clear an existing kind.
        """
        context_merge = (
            "COALESCE(context, '{}'::jsonb) "
            "|| jsonb_build_object('error', %s)")
        params: Tuple[Any, ...] = (error,)
        if error_kind:
            context_merge += " || jsonb_build_object('error_kind', %s)"
            params = (error, error_kind)
        params = params + (task_id,)
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""UPDATE failed_tasks
                       SET retry_times = retry_times + 1,
                           last_retry = NOW(),
                           updated_at = NOW(),
                           context = {context_merge},
                           status = CASE
                               WHEN retry_times + 1 >= max_retry
                               THEN 'failed'
                               ELSE 'pending'
                           END
                       WHERE id = %s
                         AND status = 'pending'""",
                    params,
                )

    def list_failure_records(
        self,
        days: int,
        task_types: Tuple[str, ...] = ("content_fetch", "image_download"),
    ) -> List[dict]:
        """Read-only failure-task rows within the recent *days* window."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT task_type, status, context FROM failed_tasks
                       WHERE task_type = ANY(%s)
                         AND created_at >= NOW() - make_interval(days => %s)""",
                    (list(task_types), days),
                )
                rows = cur.fetchall() or []
        return [
            {"task_type": r[0], "status": r[1], "context": r[2]}
            for r in rows
        ]

    def list_articles_for_audit(self, days: int) -> List[dict]:
        """Read-only article rows within the recent *days* window for parser-audit.

        Excludes rows with empty URL: RSS inline articles bypass the parser
        registry (spec §7), so audit does not count that path.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT source_id, content, created_at FROM news_articles
                       WHERE created_at >= NOW() - make_interval(days => %s)
                         AND COALESCE(url, '') <> ''""",
                    (days,),
                )
                rows = cur.fetchall() or []
        return [
            {"source_id": r[0], "content": r[1], "created_at": r[2]}
            for r in rows
        ]

    def list_failure_urls(
        self,
        task_type: str,
        statuses: Tuple[str, ...] = ("pending", "failed"),
    ) -> set[str]:
        """Return the set of ``context->>'url'`` for matching failed tasks."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT DISTINCT context->>'url'
                       FROM failed_tasks
                       WHERE task_type = %s
                         AND status = ANY(%s)
                         AND COALESCE(context->>'url', '') != ''""",
                    (task_type, list(statuses)),
                )
                return {r[0] for r in cur.fetchall() if r[0]}

    # ── Image origins (remote image URL -> local storage key) ──────

    @staticmethod
    def _insert_image_origins(
        cur, items: Sequence[Tuple[str, str]],
    ) -> int:
        """Normalize/dedupe ``(raw_url, referer)`` and insert pending rows.

        Empty or non-remote items are skipped. Returns inserted row count.
        """
        rows: List[Tuple[str, str, str]] = []
        seen: set = set()
        for raw_url, referer in items:
            canonical = normalize_image_url(raw_url)
            if not canonical or not is_valid_media_url(canonical):
                continue
            url_hash = image_url_hash(canonical)
            if url_hash in seen:
                continue
            seen.add(url_hash)
            rows.append((url_hash, canonical, referer or ""))
        if not rows:
            return 0
        returned = psycopg2.extras.execute_values(
            cur,
            """INSERT INTO image_origins
                   (original_url_hash, original_url, referer)
               VALUES %s
               ON CONFLICT (original_url_hash) DO NOTHING
               RETURNING original_url_hash""",
            rows,
            fetch=True,
        )
        return len(returned or [])

    def record_image_urls(
        self, items: Sequence[Tuple[str, str]],
    ) -> int:
        """Register remote image URLs as pending (``storage_key IS NULL``)."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                return self._insert_image_origins(cur, items)

    def get_image_local_keys(
        self, url_hashes: Sequence[str],
    ) -> Dict[str, str]:
        """Return ``{original_url_hash: storage_key}`` for mapped hashes."""
        if not url_hashes:
            return {}
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT original_url_hash, storage_key FROM image_origins
                       WHERE original_url_hash = ANY(%s)
                         AND storage_key IS NOT NULL""",
                    (list(url_hashes),),
                )
                return {r[0]: r[1] for r in cur.fetchall() or []}

    def get_pending_image_origins(self) -> List[Dict[str, Any]]:
        """Return rows awaiting download (``storage_key IS NULL``)."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT original_url_hash, original_url, referer
                       FROM image_origins
                       WHERE storage_key IS NULL
                       ORDER BY created_at"""
                )
                return [
                    {
                        "original_url_hash": r[0],
                        "original_url": r[1],
                        "referer": r[2],
                    }
                    for r in cur.fetchall() or []
                ]

    def get_image_origins_by_hashes(
        self, url_hashes: Sequence[str],
    ) -> List[Dict[str, Any]]:
        """Return image_origins rows for the given hashes."""
        if not url_hashes:
            return []
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT original_url_hash, original_url, referer,
                              storage_key
                       FROM image_origins
                       WHERE original_url_hash = ANY(%s)""",
                    (list(url_hashes),),
                )
                return [
                    {
                        "original_url_hash": r[0],
                        "original_url": r[1],
                        "referer": r[2],
                        "storage_key": r[3],
                    }
                    for r in cur.fetchall() or []
                ]

    def set_image_origin_storage_key(
        self, url_hash: str, storage_key: str,
    ) -> bool:
        """Set storage_key for one origin row; warn on key collision."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT original_url_hash FROM image_origins
                       WHERE storage_key = %s AND original_url_hash <> %s
                       LIMIT 1""",
                    (storage_key, url_hash),
                )
                other = cur.fetchone()
                if other:
                    logger.warning(
                        "image_origins storage_key collision: %s already "
                        "belongs to %s, reassigning to %s",
                        storage_key, other[0], url_hash,
                    )
                cur.execute(
                    """UPDATE image_origins
                       SET storage_key = %s, updated_at = NOW()
                       WHERE original_url_hash = %s""",
                    (storage_key, url_hash),
                )
                return cur.rowcount > 0

    def clear_missing_image_origins(
        self, url_hashes: Sequence[str],
    ) -> int:
        """Reset storage_key to NULL for rows whose S3 object is missing."""
        if not url_hashes:
            return 0
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE image_origins
                       SET storage_key=NULL, updated_at=NOW()
                       WHERE original_url_hash = ANY(%s)
                         AND storage_key IS NOT NULL""",
                    (list(url_hashes),),
                )
                return cur.rowcount

    def list_mapped_image_origins(
        self, days: Optional[int] = None,
    ) -> List[Tuple[str, str]]:
        """Return ``(hash, storage_key)`` for mapped rows, optionally recent."""
        sql = """SELECT original_url_hash, storage_key
                 FROM image_origins
                 WHERE storage_key IS NOT NULL"""
        params: Tuple[Any, ...] = ()
        if days is not None:
            sql += "\n  AND updated_at >= NOW() - make_interval(days => %s)"
            params = (days,)
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return [(r[0], r[1]) for r in cur.fetchall() or []]

    def get_article_contents_by_urls(
        self, urls: Sequence[str],
    ) -> List[Tuple[str, str]]:
        """Return ``(url, content)`` for articles matching *urls*."""
        if not urls:
            return []
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT url, content FROM news_articles
                       WHERE url = ANY(%s)""",
                    (list(urls),),
                )
                return [(r[0], r[1]) for r in cur.fetchall() or []]

    def get_article_contents_for_image_seed(
        self, days: int,
    ) -> List[Tuple[str, str]]:
        """Return ``(url, content)`` for recent non-empty articles."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT url, content FROM news_articles
                       WHERE updated_at >= NOW() - make_interval(days => %s)
                         AND content IS NOT NULL AND content <> ''""",
                    (days,),
                )
                return [(r[0], r[1]) for r in cur.fetchall() or []]

    def get_legacy_image_articles(
        self, after_id: int, limit: int,
    ) -> List[Tuple[int, str, datetime, datetime, str]]:
        """Return ``(id, url, created_at, updated_at, content)`` past *after_id*."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT a.id, a.url, a.created_at, a.updated_at, a.content
                       FROM news_articles a
                       WHERE a.id > %s AND a.content LIKE %s
                       ORDER BY a.id
                       LIMIT %s""",
                    (after_id, "%images/%", limit),
                )
                return list(cur.fetchall() or [])

    def apply_legacy_image_updates(
        self,
        updates: List[Tuple[int, str, str, Optional[str], Optional[str], Optional[str]]],
    ) -> Tuple[int, int, List[int]]:
        """Update article content with old-content lock; refresh matching hashes."""
        if not updates:
            return (0, 0, [])
        articles_updated = 0
        hashes_updated = 0
        conflict_ids: List[int] = []
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                for article_id, old_content, new_content, url, old_hash, new_hash in updates:
                    cur.execute(
                        "UPDATE news_articles SET content = %s WHERE id = %s AND content = %s",
                        (new_content, article_id, old_content),
                    )
                    if cur.rowcount != 1:
                        conflict_ids.append(article_id)
                        continue
                    articles_updated += 1
                    if old_hash is not None:
                        cur.execute(
                            "UPDATE news_distilled SET content_hash = %s WHERE url = %s AND content_hash = %s",
                            (new_hash, url, old_hash),
                        )
                        if cur.rowcount == 1:
                            hashes_updated += 1
        return (articles_updated, hashes_updated, conflict_ids)

    def list_failure_contexts(
        self,
        task_type: str,
        statuses: Tuple[str, ...] = ("pending", "failed"),
    ) -> List[Dict[str, Any]]:
        """Return ``[{"id", "context"}]`` for failed_tasks of *task_type*."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, context FROM failed_tasks
                       WHERE task_type = %s AND status = ANY(%s)""",
                    (task_type, list(statuses)),
                )
                return [
                    {"id": r[0], "context": r[1] or {}}
                    for r in cur.fetchall() or []
                ]

    def mark_failures_completed(self, task_ids: Sequence[int]) -> None:
        """Mark pending/failed tasks as completed."""
        if not task_ids:
            return
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE failed_tasks
                       SET status = 'completed', updated_at = NOW()
                       WHERE id = ANY(%s)
                         AND status IN ('pending','failed')""",
                    (list(task_ids),),
                )

    def find_articles_by_image_urls(self, urls: List[str]) -> List[int]:
        """Batch variant of :meth:`find_articles_by_image_url`.

        Returns distinct article ids whose content contains any of *urls*,
        using a single query instead of one full-table scan per URL.
        """
        if not urls:
            return []
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT DISTINCT a.id
                       FROM news_articles a,
                            unnest(%s::text[]) AS u(url)
                       WHERE position(u.url in a.content) > 0
                       ORDER BY a.id""",
                    (list(urls),),
                )
                return [r[0] for r in cur.fetchall()]

    def apply_image_updates(
        self,
        article_id: int,
        mapping: Dict[str, str],
        image_storage: Any,
    ) -> bool:
        """Apply downloaded image paths to one article in a single transaction.

        Locks the article row (``SELECT ... FOR UPDATE``), normalizes legacy
        bare ``images/...`` targets via storage existence checks, replaces
        the given remote URLs, and refreshes ``news_distilled.content_hash``
        in the same transaction. Returns True when content actually changed.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT content, updated_at, created_at, url
                       FROM news_articles
                       WHERE id = %s
                       FOR UPDATE""",
                    (article_id,),
                )
                row = cur.fetchone()
                if not row:
                    return False
                content, updated_at, created_at, url = row
                if not content:
                    return False

                candidate_dates: List[str] = []
                for dt in (updated_at, created_at):
                    if dt is not None:
                        d = dt.strftime("%Y-%m-%d")
                        if d not in candidate_dates:
                            candidate_dates.append(d)
                cur.execute(
                    """SELECT DISTINCT context->>'target_dir'
                       FROM failed_tasks
                       WHERE task_type = 'image_download'
                         AND (context->>'article_url' = %s
                              OR context->>'url' = ANY(%s))""",
                    (url or "", list(mapping.keys())),
                )
                for (target_dir,) in cur.fetchall():
                    m = _DATE_IN_PATH_RE.search(target_dir or "")
                    if m and m.group(1) not in candidate_dates:
                        candidate_dates.append(m.group(1))

                new_content, changed, unresolved = rewrite_article_image_content(
                    content, mapping, image_storage, candidate_dates,
                )
                if not changed:
                    return False

                if unresolved:
                    # Keep original updated_at so legacy path resolution date
                    # is not shifted while an unresolved bare path remains.
                    cur.execute(
                        """UPDATE news_articles
                           SET content = %s
                           WHERE id = %s""",
                        (new_content, article_id),
                    )
                else:
                    cur.execute(
                        """UPDATE news_articles
                           SET content = %s,
                               updated_at = NOW()
                           WHERE id = %s""",
                        (new_content, article_id),
                    )
                content_hash = hashlib.sha256(
                    new_content[:4000].encode("utf-8")).hexdigest()
                cur.execute(
                    """UPDATE news_distilled
                       SET content_hash = %s
                       WHERE url = %s""",
                    (content_hash, url),
                )
                return True

    def cleanup_expired_failures(self, retention_days: int = 7) -> int:
        """Delete failed tasks older than *retention_days* (any status).

        Old tasks are stale news - retrying them is pointless, and the
        ``failed_tasks`` table would otherwise grow without bound.

        Returns:
            Number of rows deleted.
        """
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """DELETE FROM failed_tasks
                       WHERE created_at < NOW() - (%s * INTERVAL '1 day')""",
                    (retention_days,),
                )
                return cur.rowcount

    def find_articles_by_image_url(self, image_url: str) -> List[int]:
        """Return article IDs whose content contains *image_url*."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id FROM news_articles
                       WHERE position(%s in content) > 0""",
                    (image_url,),
                )
                return [r[0] for r in cur.fetchall()]

    def update_article_image_url(
        self,
        article_id: int,
        old_url: str,
        new_path: str,
    ) -> None:
        """Replace *old_url* with *new_path* in an article's content."""
        with self.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE news_articles
                       SET content = REPLACE(content, %s, %s),
                           updated_at = NOW()
                       WHERE id = %s""",
                    (old_url, new_path, article_id),
                )
