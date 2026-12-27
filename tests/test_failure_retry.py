# coding=utf-8
"""Tests for failure recording and retry mechanism."""

import json
from unittest.mock import MagicMock, patch

import pytest
import requests as _requests


# ═══════════════════════════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════════════════════════


@pytest.fixture
def pg_db():
    """PostgreSQL instance with mocked pool. Follows the same pattern
    as tests/test_postgres_lifecycle.py."""
    from storage.postgres import PostgreSQL

    db = PostgreSQL({
        "host": "localhost", "port": 5432, "database": "test",
        "user": "test", "password": "test",
    })
    db._pool = MagicMock()
    return db


@pytest.fixture
def mock_conn_cursor(pg_db):
    """Set up mock connection and cursor on the pg_db pool.

    Returns the mock cursor so callers can configure fetchone/fetchall.
    """
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    pg_db._pool.getconn.return_value = mock_conn
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    return mock_cursor


# ═══════════════════════════════════════════════════════════════════
# http_get_with_retry tests
# ═══════════════════════════════════════════════════════════════════


class TestHttpGetWithRetry:
    """Tests for utils.http_get_with_retry."""

    def test_retry_success_first_attempt(self):
        """Returns response on first successful attempt."""
        from utils import http_get_with_retry

        session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        session.get.return_value = mock_resp

        resp, error = http_get_with_retry(session, "http://example.com")
        assert resp is mock_resp
        assert error is None
        assert session.get.call_count == 1

    def test_retry_success_second_attempt(self):
        """Retries and succeeds on second attempt."""
        from utils import http_get_with_retry

        session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None

        import requests
        session.get.side_effect = [
            requests.ConnectionError("timeout"),
            mock_resp,
        ]

        with patch("time.sleep"):  # skip 2s backoff
            resp, error = http_get_with_retry(session, "http://example.com")
        assert resp is mock_resp
        assert error is None
        assert session.get.call_count == 2

    def test_retry_exhausted(self):
        """Returns None and error message when all retries exhausted."""
        from utils import http_get_with_retry

        session = MagicMock()
        import requests
        session.get.side_effect = requests.ConnectionError("timeout")

        with patch("time.sleep"):  # skip 2s+4s backoff
            resp, error = http_get_with_retry(session, "http://example.com")
        assert resp is None
        assert error is not None
        assert "timeout" in error
        assert session.get.call_count == 3  # MAX_IMMEDIATE_RETRIES

    def test_stop_event_aborts_before_first_attempt(self):
        """关闭信号已置位 → 不发起请求。"""
        import threading
        from utils import http_get_with_retry

        session = MagicMock()
        ev = threading.Event()
        ev.set()

        resp, error = http_get_with_retry(
            session, "http://example.com", stop_event=ev,
        )

        assert (resp, error) == (None, "stopped")
        session.get.assert_not_called()

    def test_stop_event_interrupts_backoff(self):
        """退避期间置位 → 立即放弃，不等满 2s。"""
        import threading
        import time
        import requests
        from utils import http_get_with_retry

        session = MagicMock()
        session.get.side_effect = requests.ConnectionError("timeout")
        ev = threading.Event()
        threading.Timer(0.1, ev.set).start()

        started = time.monotonic()
        resp, error = http_get_with_retry(
            session, "http://example.com", stop_event=ev,
        )
        elapsed = time.monotonic() - started

        assert (resp, error) == (None, "stopped")
        assert elapsed < 2, "退避应被 stop_event 打断"
        assert session.get.call_count == 1


# ═══════════════════════════════════════════════════════════════════
# PostgreSQL method tests
# ═══════════════════════════════════════════════════════════════════


class TestRecordFailure:
    """Tests for PostgreSQL.record_failure."""

    def test_record_failure_inserts(self, pg_db, mock_conn_cursor):
        """Normal failure recording returns a task id."""
        mock_conn_cursor.fetchone.return_value = [42]

        task_id = pg_db.record_failure(
            "content_fetch",
            {"url": "https://example.com/article/1"},
        )
        assert task_id == 42
        # Verify the INSERT was called with correct params
        call_args = mock_conn_cursor.execute.call_args[0]
        assert "INSERT INTO failed_tasks" in call_args[0]
        assert call_args[1][0] == "content_fetch"
        assert json.loads(call_args[1][1]) == {"url": "https://example.com/article/1"}

    def test_record_failure_dedup(self, pg_db, mock_conn_cursor):
        """Same URL + task_type does not create duplicate pending tasks."""
        mock_conn_cursor.fetchone.return_value = None  # ON CONFLICT DO NOTHING

        task_id = pg_db.record_failure(
            "content_fetch",
            {"url": "https://example.com/article/dedup"},
        )
        assert task_id is None  # dedup — returns None

    def test_record_failure_different_type_same_url(self, pg_db, mock_conn_cursor):
        """Same URL + different task_type creates separate records."""
        mock_conn_cursor.fetchone.side_effect = [[10], [20]]

        id1 = pg_db.record_failure("content_fetch", {"url": "https://example.com/img.jpg"})
        id2 = pg_db.record_failure("image_download", {"url": "https://example.com/img.jpg"})
        assert id1 == 10
        assert id2 == 20
        assert id1 != id2

    def test_record_failure_no_url(self, pg_db, mock_conn_cursor):
        """Context without 'url' key still works (no dedup constraint match)."""
        mock_conn_cursor.fetchone.return_value = [7]

        task_id = pg_db.record_failure(
            "content_fetch",
            {"title": "no url here"},
        )
        assert task_id == 7

    def test_record_failure_completed_then_new_pending(self, pg_db, mock_conn_cursor):
        """After marking pending as completed, a new pending can be inserted.

        With mocks, we simulate the DB state: first insert succeeds (id=1),
        mark_completed updates status, second insert with same URL+type
        also succeeds (id=3, no conflict since first is no longer pending).
        """
        mock_conn_cursor.fetchone.side_effect = [[1], [3]]

        id1 = pg_db.record_failure("content_fetch", {"url": "https://example.com/re-insert"})
        assert id1 == 1
        pg_db.mark_failure_completed(id1)
        id2 = pg_db.record_failure("content_fetch", {"url": "https://example.com/re-insert"})
        assert id2 == 3
        assert id2 != id1

    def test_record_failure_conflict_target_matches_dedup_index(
            self, pg_db, mock_conn_cursor):
        """ON CONFLICT 表达式必须与新去重索引的 COALESCE 表达式一致，
        否则 PG 报 "no unique or exclusion constraint matching"（真库发现）。"""
        mock_conn_cursor.fetchone.return_value = [1]
        pg_db.record_failure("content_fetch", {"url": "https://example.com/x"})
        sql = mock_conn_cursor.execute.call_args[0][0]
        assert "ON CONFLICT (task_type, COALESCE(context->>'url', ''))" in sql

    def test_record_failure_custom_max_retry(self, pg_db, mock_conn_cursor):
        """record_failure accepts custom max_retry parameter."""
        mock_conn_cursor.fetchone.return_value = [99]

        task_id = pg_db.record_failure(
            "content_fetch",
            {"url": "https://example.com/custom-retry"},
            max_retry=5,
        )
        assert task_id == 99
        call_args = mock_conn_cursor.execute.call_args[0]
        assert call_args[1][2] == 5  # max_retry passed as third param


class TestGetPendingFailures:
    """Tests for PostgreSQL.get_pending_failures."""

    def test_get_pending_returns_pending(self, pg_db, mock_conn_cursor):
        """Returns tasks with status='pending' and retry_times < max_retry."""
        mock_conn_cursor.fetchall.return_value = [
            (1, "content_fetch", {"url": "https://example.com/pending"},
             0, 3, None, "pending", "2026-06-21 10:00:00", "2026-06-21 10:00:00"),
        ]

        tasks = pg_db.get_pending_failures(task_type="content_fetch")
        assert len(tasks) >= 1
        assert all(t["status"] == "pending" for t in tasks)

    def test_get_pending_excludes_exceeded(self, pg_db, mock_conn_cursor):
        """Excludes tasks where retry_times >= max_retry."""
        # First call (get_pending_failures for record_failure context check):
        # No tasks initially
        # Then the task is recorded (INSERT returns id=5)
        # Then get_pending_failures returns the task
        # Then mark_failure_retried is called
        # Then get_pending_failures returns empty (task now has retry_times >= max_retry)

        # This test is simpler with direct mock: just verify the SQL query
        # filters retry_times < max_retry
        mock_conn_cursor.fetchall.return_value = []  # no pending tasks
        tasks = pg_db.get_pending_failures(task_type="content_fetch")
        # Verify the query includes retry_times < max_retry
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "retry_times < max_retry" in sql

    def test_get_pending_backoff_gating(self, pg_db, mock_conn_cursor):
        """退避门控:按 COALESCE(last_retry, created_at) + 指数退避过滤。"""
        mock_conn_cursor.fetchall.return_value = []
        pg_db.get_pending_failures(task_type="content_fetch")
        sql = mock_conn_cursor.execute.call_args[0][0]
        params = mock_conn_cursor.execute.call_args[0][1]
        assert "COALESCE(last_retry, created_at)" in sql
        assert "make_interval" in sql
        assert params[0] == 60  # 默认退避基数(分钟)

    def test_get_pending_backoff_base_parameterized(self, pg_db, mock_conn_cursor):
        """退避基数可由调用方传入(默认 60 分钟)。"""
        mock_conn_cursor.fetchall.return_value = []
        pg_db.get_pending_failures(backoff_base_minutes=30)
        params = mock_conn_cursor.execute.call_args[0][1]
        assert params[0] == 30

    def test_get_pending_all_types(self, pg_db, mock_conn_cursor):
        """Without task_type filter, returns all pending types."""
        mock_conn_cursor.fetchall.return_value = [
            (1, "content_fetch", {"url": "https://example.com/a"},
             0, 3, None, "pending", "2026-06-21 10:00:00", "2026-06-21 10:00:00"),
            (2, "image_download", {"url": "https://example.com/b.jpg"},
             0, 3, None, "pending", "2026-06-21 10:01:00", "2026-06-21 10:01:00"),
        ]

        tasks = pg_db.get_pending_failures()  # no filter
        assert len(tasks) == 2
        types = {t["task_type"] for t in tasks}
        assert "content_fetch" in types
        assert "image_download" in types

    def test_get_pending_result_structure(self, pg_db, mock_conn_cursor):
        """Each returned task dict has the expected keys."""
        mock_conn_cursor.fetchall.return_value = [
            (1, "content_fetch", {"url": "https://example.com/x"},
             0, 3, None, "pending", "2026-06-21 10:00:00", "2026-06-21 10:00:00"),
        ]

        tasks = pg_db.get_pending_failures()
        t = tasks[0]
        assert "id" in t
        assert "task_type" in t
        assert "context" in t
        assert "retry_times" in t
        assert "max_retry" in t
        assert "status" in t
        assert "created_at" in t
        assert "updated_at" in t

    def test_get_pending_empty(self, pg_db, mock_conn_cursor):
        """Returns empty list when no pending tasks."""
        mock_conn_cursor.fetchall.return_value = []
        tasks = pg_db.get_pending_failures()
        assert tasks == []

    def test_claim_is_atomic_update_with_skip_locked(self, pg_db, mock_conn_cursor):
        """领取即占坑：单条 UPDATE ... FOR UPDATE SKIP LOCKED，并 bump last_retry。"""
        mock_conn_cursor.fetchall.return_value = []
        pg_db.get_pending_failures(task_type="content_fetch")
        sql = mock_conn_cursor.execute.call_args[0][0]
        assert sql.lstrip().startswith("UPDATE failed_tasks")
        assert "last_retry = NOW()" in sql
        assert "FOR UPDATE SKIP LOCKED" in sql
        assert "RETURNING" in sql


class TestArticleHasContent:
    """Tests for PostgreSQL.article_has_content."""

    def test_article_has_content_false(self, pg_db, mock_conn_cursor):
        """Returns False when no article with the URL exists."""
        mock_conn_cursor.fetchone.return_value = None
        assert pg_db.article_has_content("https://nonexistent.example.com") is False

    def test_article_has_content_true(self, pg_db, mock_conn_cursor):
        """Returns True when an article with non-empty content exists."""
        mock_conn_cursor.fetchone.return_value = [1]
        assert pg_db.article_has_content("https://example.com/existing") is True

    def test_article_has_content_checks_sql(self, pg_db, mock_conn_cursor):
        """Verify the SQL query checks content IS NOT NULL and content != ''."""
        mock_conn_cursor.fetchone.return_value = None
        pg_db.article_has_content("https://example.com/test")
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "content IS NOT NULL" in sql
        assert "content != ''" in sql
        assert call_args[1][0] == "https://example.com/test"


    def test_article_has_content_by_guid_checks_sql(self, pg_db, mock_conn_cursor):
        mock_conn_cursor.fetchone.return_value = [1]
        assert pg_db.article_has_content_by_guid("rss-a", "g1") is True
        call_args = mock_conn_cursor.execute.call_args[0]
        sql, params = call_args[0], call_args[1]
        assert "source_id = %s" in sql and "guid = %s" in sql
        assert "content IS NOT NULL" in sql and "content != ''" in sql
        assert params == ("rss-a", "g1")

    def test_article_has_content_by_guid_false(self, pg_db, mock_conn_cursor):
        mock_conn_cursor.fetchone.return_value = None
        assert pg_db.article_has_content_by_guid("rss-a", "missing") is False


class TestMarkFailureCompleted:
    """Tests for PostgreSQL.mark_failure_completed."""

    def test_mark_failure_completed_sets_status(self, pg_db, mock_conn_cursor):
        """Sets status to 'completed' for the given task id."""
        pg_db.mark_failure_completed(42)
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "UPDATE failed_tasks" in sql
        assert "SET status = 'completed'" in sql
        assert "WHERE id = %s" in sql
        assert call_args[1][0] == 42

    def test_mark_failure_completed_only_pending(self, pg_db, mock_conn_cursor):
        """Only updates tasks with status='pending'."""
        pg_db.mark_failure_completed(7)
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "status = 'pending'" in sql

    def test_mark_failure_completed_updates_timestamp(self, pg_db, mock_conn_cursor):
        """Sets updated_at to NOW()."""
        pg_db.mark_failure_completed(10)
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "updated_at = NOW()" in sql


class TestMarkFailureRetried:
    """Tests for PostgreSQL.mark_failure_retried."""

    def test_mark_failure_retried_increments_retry_times(self, pg_db, mock_conn_cursor):
        """SQL updates retry_times = retry_times + 1."""
        pg_db.mark_failure_retried(42)
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "retry_times = retry_times + 1" in sql
        assert "last_retry = NOW()" in sql

    def test_mark_failure_retried_case_pending(self, pg_db, mock_conn_cursor):
        """When retry_times + 1 < max_retry, status stays 'pending'."""
        pg_db.mark_failure_retried(42)
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        # The CASE expression sets status based on retry_times + 1 >= max_retry
        assert "CASE" in sql
        assert "WHEN retry_times + 1 >= max_retry" in sql

    def test_mark_failure_retried_only_pending(self, pg_db, mock_conn_cursor):
        """Only updates tasks with status='pending'."""
        pg_db.mark_failure_retried(7)
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "status = 'pending'" in sql

    def test_mark_failure_retried_accepts_error(self, pg_db, mock_conn_cursor):
        """Persists the optional error into context; binds (error, task_id)."""
        pg_db.mark_failure_retried(42, error="connection timeout")
        call_args = mock_conn_cursor.execute.call_args[0]
        assert call_args[1] == ("connection timeout", 42)
        assert "jsonb_build_object('error', %s)" in call_args[0]
        assert "error_kind" not in call_args[0]

    def test_mark_failure_retried_accepts_error_kind(self, pg_db, mock_conn_cursor):
        """Empty error_kind keeps existing field; non-empty binds (error, kind, id)."""
        pg_db.mark_failure_retried(42, error="http error", error_kind="http_5xx")
        call_args = mock_conn_cursor.execute.call_args[0]
        assert "jsonb_build_object('error_kind', %s)" in call_args[0]
        assert call_args[1] == ("http error", "http_5xx", 42)


class TestCleanupExpiredFailures:
    """Tests for PostgreSQL.cleanup_expired_failures."""

    def test_cleanup_deletes_by_retention_days(self, pg_db, mock_conn_cursor):
        """SQL deletes rows older than the retention window."""
        mock_conn_cursor.rowcount = 12
        deleted = pg_db.cleanup_expired_failures(7)
        assert deleted == 12
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "DELETE FROM failed_tasks" in sql
        assert "created_at < NOW()" in sql
        assert call_args[1][0] == 7

    def test_cleanup_default_seven_days(self, pg_db, mock_conn_cursor):
        """Default retention window is 7 days."""
        mock_conn_cursor.rowcount = 0
        pg_db.cleanup_expired_failures()
        call_args = mock_conn_cursor.execute.call_args[0]
        assert call_args[1][0] == 7

    def test_cleanup_ignores_status(self, pg_db, mock_conn_cursor):
        """Cleanup applies to all statuses - no status filter in SQL."""
        mock_conn_cursor.rowcount = 0
        pg_db.cleanup_expired_failures(3)
        sql = mock_conn_cursor.execute.call_args[0][0]
        assert "status" not in sql


class TestGetPendingFailuresBatching:
    """Tests for get_pending_failures ordering and limit."""

    def test_limit_passed_to_sql(self, pg_db, mock_conn_cursor):
        """limit is appended as LIMIT with the bound parameter."""
        mock_conn_cursor.fetchall.return_value = []
        pg_db.get_pending_failures(task_type="content_fetch", limit=200)
        sql, params = mock_conn_cursor.execute.call_args[0]
        assert "LIMIT %s" in sql
        assert params[-1] == 200

    def test_no_limit_without_param(self, pg_db, mock_conn_cursor):
        """No LIMIT clause when limit is not given."""
        mock_conn_cursor.fetchall.return_value = []
        pg_db.get_pending_failures(task_type="content_fetch")
        sql, _ = mock_conn_cursor.execute.call_args[0]
        assert "LIMIT" not in sql

    def test_newest_first_ordering(self, pg_db, mock_conn_cursor):
        """Tasks are ordered newest-first so recent failures retry first."""
        mock_conn_cursor.fetchall.return_value = []
        pg_db.get_pending_failures(task_type="content_fetch")
        sql = mock_conn_cursor.execute.call_args[0][0]
        assert "ORDER BY created_at DESC" in sql


class TestMarkFailureRetriedNoCatch:
    """mark_failure_retried no longer catches UniqueViolation (dead branch)."""

    def test_unique_violation_propagates(self, pg_db, mock_conn_cursor):
        """UPDATE cannot hit the dedup index (it changes no index column):
        a UniqueViolation must surface instead of being swallowed."""
        import psycopg2.errors

        mock_conn_cursor.execute.side_effect = psycopg2.errors.UniqueViolation(
            "duplicate key value violates unique constraint "
            "\"idx_failed_tasks_dedup\"")
        with pytest.raises(psycopg2.errors.UniqueViolation):
            pg_db.mark_failure_retried(42, error="HTTP failed after retries")

    def test_other_exceptions_propagate(self, pg_db, mock_conn_cursor):
        """Non-unique errors still raise for the caller to log."""
        mock_conn_cursor.execute.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError):
            pg_db.mark_failure_retried(42)


class TestFailedTasksDedupIndex:
    """Dedup unique index must treat missing url as '' (not NULL)."""

    def test_dedup_index_dropped_then_recreated_with_coalesce(
            self, pg_db, mock_conn_cursor):
        mock_conn_cursor.fetchone.side_effect = [
            [True],    # _schema_ready: tables exist
            [True],    # migration 001
            [True],    # migration 002
            [True],    # migration 003: failed_tasks exists
            [False],   # dedup 索引守卫：仍是旧表达式 → DROP+重建
            ["jsonb"], # migration 004
            [False],   # migration 006
            [False],   # migration 007
            [True],    # migration 009
            [True],    # migration 011 embedding
            [True],    # migration 011 unique
            [True],    # migration 011 extract cursor
            [True],    # migration 012 image_origins table exists
            ["bigint"],  # migration 013: agent_messages.id bigint
            [False],   # migration 013: no legacy rows missing turn_id
        ]
        pg_db.init_schema()

        executes = [
            str(c[0][0]) for c in mock_conn_cursor.execute.call_args_list if c[0]
        ]
        drop_pos = next(
            i for i, s in enumerate(executes)
            if "DROP INDEX IF EXISTS idx_failed_tasks_dedup" in s
        )
        create_pos = next(
            i for i, s in enumerate(executes)
            if "CREATE UNIQUE INDEX idx_failed_tasks_dedup" in s
        )
        assert drop_pos < create_pos
        assert "COALESCE(context->>'url', '')" in executes[create_pos]


# ═══════════════════════════════════════════════════════════════════
# Crawler retry-loop isolation tests
# ═══════════════════════════════════════════════════════════════════


@pytest.fixture
def mock_pg():
    """MagicMock PostgreSQL backend for Crawler retry tests."""
    return MagicMock()


@pytest.fixture
def retry_crawler(mock_pg):
    """Crawler wired to a mock pg backend, no real I/O."""
    from news.crawler import Crawler

    config = {
        "crawler": {
            "max_workers": 2, "timeout": 30, "max_retry": 3,
            "retry_batch_size": 50,
            "newsnow": {"sources": []}, "rss": {"sources": []},
        },
        "storage": {},
        "app": {"timezone": "UTC"},
    }
    crawler = Crawler(config, pg_db=mock_pg)
    return crawler


def _task(task_id, url):
    return {
        "id": task_id,
        "task_type": "content_fetch",
        "context": {"url": url, "source_id": "test", "title": "t"},
        "retry_times": 0,
        "max_retry": 3,
        "last_retry": None,
        "status": "pending",
        "created_at": "2026-08-27 10:00:00",
        "updated_at": "2026-08-27 10:00:00",
    }


from concurrent.futures import Future as _Future

from news.downloader import DownloadResponse
from news.models import NewsItem

_RESULT = {"markdown": "正文内容", "title": "Parsed", "author": "A",
           "published_at": "2026-12-01 00:00:00", "summary": "S",
           "category": "C", "tags": ["t"]}


class _FakeDownloader:
    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.requests = []
        self.futures = {}

    def submit(self, req):
        self.requests.append(req)
        fut = _Future()
        self.futures[req.url] = fut
        if req.url in self.responses:
            res = self.responses[req.url]
            if res is not None:
                fut.set_result(res)
        return fut


class _FakeParser:
    def __init__(self, result=_RESULT):
        self.result = result
        self.calls = []

    def parse(self, source_id, html, url=""):
        self.calls.append((source_id, html, url))
        if self.result is None:
            return None
        return dict(self.result)


def _ok(url):
    return DownloadResponse(ok=True, html=f"<html>{url}</html>")


def _wire_retry(crawler, monkeypatch, responses=None, parser_result=_RESULT):
    dl = _FakeDownloader(responses)
    parser = _FakeParser(parser_result)
    monkeypatch.setattr(crawler, "_get_main_downloader", lambda: dl)
    monkeypatch.setattr(crawler, "_get_analyzer", lambda: None)
    monkeypatch.setattr(crawler, "parser", parser)
    return dl, parser


class TestRetryLoopIsolation:
    """One bad task must not abort the whole retry round."""

    def test_content_retry_continues_past_bad_task(self, retry_crawler, mock_pg):
        tasks = [_task(1, "https://example.com/bad"), _task(2, "https://example.com/good")]
        mock_pg.get_pending_failures.return_value = tasks

        def has_content(url):
            if url.endswith("/bad"):
                raise RuntimeError("boom")
            return False

        mock_pg.article_has_content.side_effect = has_content
        retried = retry_crawler._retry_content_fetch_failures()
        assert len(retried) == 1
        item, task_id = retried[0]
        assert isinstance(item, NewsItem)
        assert item.url == "https://example.com/good"
        assert task_id == 2
        mock_pg.mark_failure_completed.assert_not_called()

    def test_content_retry_uses_batch_limit(self, retry_crawler, mock_pg):
        """get_pending_failures is called with the configured batch size."""
        mock_pg.get_pending_failures.return_value = []
        retry_crawler._retry_content_fetch_failures()
        mock_pg.get_pending_failures.assert_called_once_with(
            task_type="content_fetch", limit=50, backoff_base_minutes=60,
        )

    def test_image_retry_moved_to_update_images(self, retry_crawler, mock_pg):
        """image_download retry is owned by Crawler.update_images(), not retry_failed_tasks."""
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = []
        mock_pg.get_missing_content_articles.return_value = []

        result = retry_crawler.retry_failed_tasks()

        task_types = [c.kwargs.get("task_type")
                      for c in mock_pg.get_pending_failures.call_args_list]
        assert task_types == ["content_fetch"]
        assert result["image_retried"] == 0
        assert result["image_success"] == 0

    def test_retry_failed_tasks_cleans_up_expired_first(self, retry_crawler, mock_pg):
        """retry_failed_tasks invokes cleanup_expired_failures each cycle."""
        mock_pg.cleanup_expired_failures.return_value = 5
        mock_pg.get_pending_failures.return_value = []
        mock_pg.get_missing_content_articles.return_value = []

        result = retry_crawler.retry_failed_tasks()

        mock_pg.cleanup_expired_failures.assert_called_once_with(7)
        assert result["content_retried"] == 0

    def test_retry_marks_completed_only_after_persist(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """根因回归:persist 成功且 DB 已有正文之后才把任务标 completed。"""
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = [
            _task(9, "https://example.com/a")]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.side_effect = [False, True]
        _wire_retry(retry_crawler, monkeypatch,
                    {"https://example.com/a": _ok("a")})
        retry_crawler._analyze_items = MagicMock()

        order = []
        mock_pg.mark_failure_completed.side_effect = (
            lambda tid: order.append(("completed", tid)))
        retry_crawler.persist = MagicMock(
            side_effect=lambda *items, output_style: order.append(("persist",)))

        result = retry_crawler.retry_failed_tasks()

        assert result["content_success"] == 1
        assert result["content_retried"] == 1
        assert order == [("persist",), ("completed", 9)]
        assert mock_pg.article_has_content.call_count == 2
        retry_crawler._analyze_items.assert_not_called()

    def test_retry_persist_without_content_does_not_mark_completed(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """回归:persist 未抛异常但 DB 仍无正文(如热榜冲突被跳过) -> 不标 completed。"""
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = [
            _task(12, "https://example.com/c")]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.return_value = False
        _wire_retry(retry_crawler, monkeypatch,
                    {"https://example.com/c": _ok("c")})
        retry_crawler.persist = MagicMock()

        result = retry_crawler.retry_failed_tasks()

        mock_pg.mark_failure_completed.assert_not_called()
        mock_pg.mark_failure_retried.assert_called_once_with(
            12, error="persist did not write content",
            error_kind="persist_failed")
        mock_pg.record_failure.assert_not_called()
        assert result["content_success"] == 0

    def test_retry_marks_only_persisted_items_completed(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """逐条校验:写回成功的那条标 completed,没写回的进重试退避。"""
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = [
            _task(1, "https://example.com/ok"),
            _task(2, "https://example.com/missing"),
        ]
        mock_pg.get_missing_content_articles.return_value = []
        # 重试前两条都无正文;persist 后只有第一条写回。
        mock_pg.article_has_content.side_effect = [False, False, True, False]
        _wire_retry(retry_crawler, monkeypatch, {
            "https://example.com/ok": _ok("ok"),
            "https://example.com/missing": _ok("missing"),
        })
        retry_crawler._analyze_items = MagicMock()
        retry_crawler.persist = MagicMock()

        result = retry_crawler.retry_failed_tasks()

        mock_pg.mark_failure_completed.assert_called_once_with(1)
        mock_pg.mark_failure_retried.assert_called_once_with(
            2, error="persist did not write content",
            error_kind="persist_failed")
        retry_crawler._analyze_items.assert_not_called()
        assert result["content_success"] == 1

    def test_retry_persist_failure_keeps_task_pending(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """persist 抛异常 -> 不标 completed/retried(任务保持 pending),不丢正文。"""
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = [
            _task(11, "https://example.com/b")]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.return_value = False
        _wire_retry(retry_crawler, monkeypatch,
                    {"https://example.com/b": _ok("b")})
        retry_crawler.persist = MagicMock(side_effect=RuntimeError("s3 down"))

        result = retry_crawler.retry_failed_tasks()

        mock_pg.mark_failure_completed.assert_not_called()
        mock_pg.mark_failure_retried.assert_not_called()
        mock_pg.record_failure.assert_not_called()
        assert result["content_success"] == 0

    def test_retry_checks_normalized_url_after_persist(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """persist 后的 article_has_content 校验用归一后的 URL。"""
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = [
            _task(21, "https://example.com/a?utm_source=x")]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.side_effect = [False, True]
        dl, _ = _wire_retry(retry_crawler, monkeypatch,
                            {"https://example.com/a": _ok("a")})
        retry_crawler.persist = MagicMock()

        result = retry_crawler.retry_failed_tasks()

        assert result["content_success"] == 1
        assert dl.requests[0].url == "https://example.com/a"
        for call_args in mock_pg.article_has_content.call_args_list:
            assert call_args[0][0] == "https://example.com/a"
        mock_pg.mark_failure_completed.assert_called_once_with(21)

    def test_retry_failure_uses_mark_failure_retried_with_error(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """parse 失败 -> mark_failure_retried(task_id, error=No content extracted)。"""
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = [
            _task(3, "https://example.com/c")]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.return_value = False
        _wire_retry(retry_crawler, monkeypatch,
                    {"https://example.com/c": _ok("c")}, parser_result=None)
        retry_crawler._analyze_items = MagicMock()
        retry_crawler.persist = MagicMock()

        result = retry_crawler.retry_failed_tasks()

        mock_pg.mark_failure_retried.assert_called_once_with(
            3, error="No content extracted", error_kind="parse_empty")
        mock_pg.mark_failure_completed.assert_not_called()
        mock_pg.record_failure.assert_not_called()
        retry_crawler._analyze_items.assert_not_called()
        retry_crawler.persist.assert_not_called()
        assert result["content_success"] == 0
        assert result["content_retried"] == 0

    def test_retry_http_failure_keeps_original_error(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """重试 HTTP 失败 -> mark_failure_retried 保留原 HTTP 错误,不 record_failure。"""
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = [
            _task(4, "https://example.com/d")]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.return_value = False
        _wire_retry(retry_crawler, monkeypatch, {
            "https://example.com/d": DownloadResponse(
                ok=False, error="503 Service Unavailable")})

        result = retry_crawler.retry_failed_tasks()

        mock_pg.mark_failure_retried.assert_called_once_with(
            4, error="503 Service Unavailable", error_kind="unknown")
        mock_pg.record_failure.assert_not_called()
        mock_pg.mark_failure_completed.assert_not_called()
        assert result["content_success"] == 0

    def test_retry_stopped_keeps_pending(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """stop 中断 -> 不 completed/retried、不 persist,任务保持 pending。"""
        import threading
        import time
        ev = threading.Event()
        retry_crawler._stop_event = ev
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = [
            _task(5, "https://example.com/stop")]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.return_value = False
        dl, _ = _wire_retry(retry_crawler, monkeypatch)  # pending future
        retry_crawler.persist = MagicMock()
        result_box = {}
        t = threading.Thread(
            target=lambda: result_box.setdefault(
                "res", retry_crawler.retry_failed_tasks()))
        t.start()
        deadline = time.monotonic() + 2
        while not dl.requests and time.monotonic() < deadline:
            time.sleep(0.005)
        assert dl.requests
        ev.set()
        t.join(2)
        assert not t.is_alive()
        mock_pg.mark_failure_completed.assert_not_called()
        mock_pg.mark_failure_retried.assert_not_called()
        mock_pg.record_failure.assert_not_called()
        retry_crawler.persist.assert_not_called()
        assert result_box["res"]["content_success"] == 0

    def test_backfill_records_first_then_batch_settles(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """backfill 先 record_failure 建 pending 再进同一批次;失败带真实错误。"""
        order = []
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = []
        mock_pg.get_missing_content_articles.return_value = [{
            "url": "https://example.com/orphan", "source_id": "test",
            "source_type": "rss", "source_name": "Test", "title": "Orphan",
            "guid": "g", "mobile_url": "", "published_at": "", "rank": 0,
        }]
        mock_pg.record_failure.side_effect = (
            lambda *a: order.append("record") or 5)
        mock_pg.article_has_content.return_value = False
        dl, _ = _wire_retry(
            retry_crawler, monkeypatch,
            {"https://example.com/orphan": _ok("o")}, parser_result=None)
        orig_submit = dl.submit

        def submit(req):
            order.append("submit")
            return orig_submit(req)

        dl.submit = submit
        retry_crawler._analyze_items = MagicMock()

        result = retry_crawler.retry_failed_tasks()

        assert order[0] == "record" and "submit" in order
        mock_pg.mark_failure_retried.assert_called_once_with(
            5, error="No content extracted", error_kind="parse_empty")
        mock_pg.mark_failure_completed.assert_not_called()
        retry_crawler._analyze_items.assert_not_called()
        assert result["content_success"] == 0


class TestRecordFailureContext:
    """Failure records should carry the error message for debugging."""

    def test_error_recorded_in_context(self, retry_crawler, mock_pg):
        """_record_content_fetch_failure stores the error string."""
        mock_pg.record_failure.return_value = 1
        item = {"url": "https://example.com/x", "source_id": "test"}

        retry_crawler._record_content_fetch_failure(item, "404 Not Found")

        context = mock_pg.record_failure.call_args[0][1]
        assert context["error"] == "404 Not Found"

    def test_failure_context_serializes_datetime_and_marker(
        self, retry_crawler, mock_pg,
    ):
        from datetime import datetime
        import json

        mock_pg.record_failure.return_value = 1
        item = {
            "url": "https://www.huxiu.com/article/555960.html",
            "source_id": "huxiu",
            "published_at": datetime(2026, 12, 25, 1, 0, 0),
            "refetch_article_id": 555960,
        }

        retry_crawler._record_content_fetch_failure(item, "WAF challenge")

        context = mock_pg.record_failure.call_args[0][1]
        assert isinstance(context["published_at"], str)
        assert context["published_at"] != ""
        assert context["refetch_article_id"] == 555960
        json.dumps(context)

    def test_failure_context_without_marker_has_no_refetch_key(
        self, retry_crawler, mock_pg,
    ):
        from datetime import datetime

        mock_pg.record_failure.return_value = 1
        item = {
            "url": "https://example.com/x",
            "source_id": "test",
            "published_at": datetime(2026, 12, 25, 1, 0, 0),
        }

        retry_crawler._record_content_fetch_failure(item, "timeout")

        context = mock_pg.record_failure.call_args[0][1]
        assert "refetch_article_id" not in context
        assert isinstance(context["published_at"], str)

    def test_parse_none_records_failure(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """正常主链路解析 None -> 记 content_fetch 失败(No content extracted)。"""
        from news.crawler import OutputStyle

        _wire_retry(retry_crawler, monkeypatch, {
            "https://example.com/parse-none":
                DownloadResponse(ok=True, html="<html><body>noise</body></html>"),
        }, parser_result=None)
        mock_pg.get_urls_with_content.return_value = set()

        class _SR:
            def fetch_all(self):
                return [NewsItem(title="t", source_id="test",
                                 source_type="rss",
                                 url="https://example.com/parse-none")]

        monkeypatch.setattr(retry_crawler, "_get_source_runner", lambda: _SR())
        retry_crawler._analyze_items = MagicMock()

        res = retry_crawler.fetch_all(OutputStyle.POSTGRESQL, with_content=True)

        assert res["persisted"] == 0 and res["failed"] == 1
        mock_pg.record_failure.assert_called_once()
        assert mock_pg.record_failure.call_args[0][0] == "content_fetch"
        assert mock_pg.record_failure.call_args[0][1]["error"] == "No content extracted"
        retry_crawler._analyze_items.assert_called_once()

    """Tests for PostgreSQL.find_articles_by_image_url."""

    def test_find_articles_by_image_url_found(self, pg_db, mock_conn_cursor):
        """Returns article IDs whose content contains the image URL."""
        mock_conn_cursor.fetchall.return_value = [[101], [202], [303]]
        result = pg_db.find_articles_by_image_url("https://example.com/img.jpg")
        assert result == [101, 202, 303]

    def test_find_articles_by_image_url_empty(self, pg_db, mock_conn_cursor):
        """Returns empty list when no articles contain the image URL."""
        mock_conn_cursor.fetchall.return_value = []
        result = pg_db.find_articles_by_image_url("https://example.com/nonexistent.jpg")
        assert result == []

    def test_find_articles_by_image_url_sql(self, pg_db, mock_conn_cursor):
        """Verifies the query uses position() for exact substring matching."""
        mock_conn_cursor.fetchall.return_value = []
        pg_db.find_articles_by_image_url("https://example.com/test.png")
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "position(" in sql
        assert call_args[1][0] == "https://example.com/test.png"


class TestUpdateArticleImageUrl:
    """Tests for PostgreSQL.update_article_image_url."""

    def test_update_article_image_url_replaces(self, pg_db, mock_conn_cursor):
        """Replaces old URL with new path in article content."""
        pg_db.update_article_image_url(
            article_id=100,
            old_url="https://example.com/old.jpg",
            new_path="/media/news/abc.jpg",
        )
        call_args = mock_conn_cursor.execute.call_args[0]
        sql = call_args[0]
        assert "REPLACE(content" in sql
        assert "UPDATE news_articles" in sql
        assert call_args[1][0] == "https://example.com/old.jpg"
        assert call_args[1][1] == "/media/news/abc.jpg"
        assert call_args[1][2] == 100


# ═══════════════════════════════════════════════════════════════════
# Backfill — 补录"无正文 + failed_tasks 无记录"的孤儿
# ═══════════════════════════════════════════════════════════════════


class TestGetMissingContentArticles:
    """Tests for PostgreSQL.get_missing_content_articles."""

    def test_backfill_sql_filters(self, pg_db, mock_conn_cursor):
        """SQL: 无正文 + 窗口 + 无 pending/failed 记录(completed 仍可补录)。"""
        mock_conn_cursor.fetchall.return_value = []
        pg_db.get_missing_content_articles(days=7, limit=50)
        sql, params = mock_conn_cursor.execute.call_args[0]
        assert "(content IS NULL OR content = '')" in sql
        assert "NOT EXISTS" in sql
        assert "task_type = 'content_fetch'" in sql
        # 只排除 pending/failed — 历史上"completed 但正文为空"的孤儿
        # 必须能被补录,否则永久卡死。
        assert "status IN ('pending', 'failed')" in sql
        assert "make_interval(days => %s)" in sql
        assert "ORDER BY created_at DESC" in sql
        assert params == (7, 50)

    def test_backfill_result_structure(self, pg_db, mock_conn_cursor):
        """返回字段与爬虫侧消费的 key 对齐,published_at 空值归一为 ''。"""
        mock_conn_cursor.fetchall.return_value = [
            ("https://e.com/1", "src", "rss", "Name", "Title",
             "g1", "", "", 5),
        ]
        rows = pg_db.get_missing_content_articles(days=7, limit=50)
        assert rows[0]["url"] == "https://e.com/1"
        assert rows[0]["rank"] == 5
        assert rows[0]["published_at"] == ""


class TestBackfillMissingContent:
    """Tests for Crawler._backfill_missing_content_failures."""

    def _row(self, url="https://example.com/orphan"):
        return {
            "url": url, "source_id": "test", "source_type": "rss",
            "source_name": "Test", "title": "Orphan", "guid": "g",
            "mobile_url": "", "published_at": "", "rank": 0,
        }

    def test_backfill_records_and_returns_candidate(self, retry_crawler, mock_pg):
        """孤儿先 record_failure 建 pending,返回 (NewsItem, task_id),不标 completed。"""
        mock_pg.get_missing_content_articles.return_value = [self._row()]
        mock_pg.record_failure.return_value = 77

        retried = retry_crawler._backfill_missing_content_failures(mock_pg)

        assert len(retried) == 1
        item, task_id = retried[0]
        assert isinstance(item, NewsItem)
        assert item.url == "https://example.com/orphan"
        assert task_id == 77
        mock_pg.record_failure.assert_called_once()
        assert mock_pg.record_failure.call_args[0][0] == "content_fetch"
        ctx = mock_pg.record_failure.call_args[0][1]
        assert ctx["error"] == "backfill: content missing"
        assert ctx["error_kind"] == "backfill_missing"
        assert mock_pg.record_failure.call_args[0][2] == retry_crawler.max_retry
        # 标完成推迟到 persist 之后。
        mock_pg.mark_failure_completed.assert_not_called()

    def test_backfill_skips_when_record_exists(self, retry_crawler, mock_pg):
        """已有记录(record_failure 返回 None)则不重试。"""
        mock_pg.get_missing_content_articles.return_value = [self._row()]
        mock_pg.record_failure.return_value = None

        retried = retry_crawler._backfill_missing_content_failures(mock_pg)

        assert retried == []

    def test_backfill_failure_enters_backoff(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        """补录后进入批次失败 -> mark_failure_retried(真实错误,进入正常退避)。"""
        mock_pg.cleanup_expired_failures.return_value = 0
        mock_pg.get_pending_failures.return_value = []
        mock_pg.get_missing_content_articles.return_value = [self._row()]
        mock_pg.record_failure.return_value = 5
        mock_pg.article_has_content.return_value = False
        _wire_retry(retry_crawler, monkeypatch, {
            "https://example.com/orphan": DownloadResponse(
                ok=False, error="HTTP failed after retries"),
        })

        result = retry_crawler.retry_failed_tasks()

        mock_pg.mark_failure_retried.assert_called_once_with(
            5, error="HTTP failed after retries", error_kind="unknown")
        mock_pg.mark_failure_completed.assert_not_called()
        assert result["content_success"] == 0

    def test_backfill_stopping_breaks(self, retry_crawler, mock_pg):
        """关闭信号置位 -> 不补录也不重试。"""
        import threading
        retry_crawler._stop_event = threading.Event()
        retry_crawler._stop_event.set()
        mock_pg.get_missing_content_articles.return_value = [self._row()]

        retried = retry_crawler._backfill_missing_content_failures(mock_pg)

        assert retried == []
        mock_pg.record_failure.assert_not_called()

    def test_backfill_query_error_nonfatal(self, retry_crawler, mock_pg):
        """查询失败不炸整轮,返回空。"""
        mock_pg.get_missing_content_articles.side_effect = RuntimeError("db down")
        assert retry_crawler._backfill_missing_content_failures(mock_pg) == []

    def test_retry_failed_tasks_runs_backfill(self, retry_crawler, mock_pg):
        """retry_failed_tasks 每轮都触发 backfill,窗口对齐 retention。"""
        mock_pg.get_pending_failures.return_value = []
        mock_pg.get_missing_content_articles.return_value = []

        result = retry_crawler.retry_failed_tasks()

        mock_pg.get_missing_content_articles.assert_called_once_with(
            days=7, limit=50)
        assert result["content_retried"] == 0

# ═══════════════════════════════════════════════════════════════════
# Integration tests (require PostgreSQL + test infrastructure)
# ═══════════════════════════════════════════════════════════════════


def _httpbin_reachable() -> bool:
    """Check if test URLs are reachable for integration tests."""
    try:
        # Content fetch test URL
        resp = _requests.get(
            "https://example.com/",
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        if resp.status_code != 200:
            return False
        # Image download test URL
        resp = _requests.get(
            "https://www.python.org/static/img/python-logo.png",
            timeout=10,
        )
        return resp.status_code == 200 and "image" in resp.headers.get("Content-Type", "")
    except Exception:
        return False


@pytest.fixture(scope="module")
def integration_pg_db():
    """PostgreSQL instance connected to a dedicated test database.

    Uses the ``PG_TEST_DATABASE`` env var if set, otherwise falls back
    to the production config.  Always keep this separate from the
    running daemon to avoid lock contention.

    Schema is initialised before tests and the pool closed afterwards.
    """
    import os
    from copy import deepcopy
    from config import load_config
    from storage.postgres import PostgreSQL

    config = load_config("config/config.yaml")
    pg_config = deepcopy(config["postgresql"])
    pg_config["database"] = os.environ.get("PG_TEST_DATABASE", "newsradar_test")
    db = PostgreSQL(pg_config)
    db.connect()
    db.init_schema()
    yield db
    db.close()


@pytest.fixture(scope="module")
def integration_crawler(integration_pg_db):
    """Crawler wired to the real PostgreSQL database.

    Shares the same ``integration_pg_db`` instance that tests use for assertions.
    """
    from config import load_config
    from news.crawler import Crawler

    config = load_config("config/config.yaml")
    # Disable retry backoff so a freshly-recorded failure is immediately
    # retryable — these tests exercise the retry flow, not the timing gate.
    config.setdefault("crawler", {})["retry_backoff_base_minutes"] = 0
    c = Crawler(config, pg_db=integration_pg_db)
    yield c
    c.close()


@pytest.mark.integration
class TestHotlistBackfillIntegration:
    """真库验证 _HOTLIST_INSERT_SQL 的正文回填语义。"""

    @staticmethod
    def _item(url, title, content):
        from news.models import NewsItem
        return NewsItem(
            title=title,
            source_id="__hotlist_backfill_test__",
            source_name="Test",
            source_type="hotlist",
            tier=2,
            priority=5,
            url=url,
            content=content,
            published_at="2026-12-21T08:00:00+08:00",
        )

    def test_hotlist_content_backfill_rules(self, integration_pg_db):
        import uuid
        from news.models import NewsData

        src = "__hotlist_backfill_test__"
        url_empty = f"https://example.com/__hotlist_backfill__/{uuid.uuid4()}"
        url_null = f"https://example.com/__hotlist_backfill__/{uuid.uuid4()}"
        urls = [url_empty, url_null]

        def save(url, title, content):
            nd = NewsData(date="2026-12-21", items={
                src: [self._item(url, title, content)],
            })
            integration_pg_db.save_news_data(
                nd, {src: {"tier": 2, "priority": 5}})

        def fetch(url):
            with integration_pg_db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT content, title FROM news_articles "
                        "WHERE url = %s", (url,))
                    return cur.fetchone()

        try:
            # 1a) 已存在 content='' 的热榜行 -> 新正文非空时回填，其余列不变
            save(url_empty, "orig-title", "")
            assert fetch(url_empty)[0] in ("", None)
            save(url_empty, "new-title", "backfilled body")
            assert fetch(url_empty) == ("backfilled body", "orig-title")

            # 2) 已存在非空正文 -> 不同正文不覆写原 content
            save(url_empty, "another-title", "should not overwrite")
            assert fetch(url_empty) == ("backfilled body", "orig-title")

            # 3) 新正文为空 -> 不清空已有正文
            save(url_empty, "empty-again", "")
            assert fetch(url_empty) == ("backfilled body", "orig-title")

            # 1b) 已存在 content 为 NULL -> 新正文非空时同样回填
            save(url_null, "null-title", "")
            with integration_pg_db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE news_articles SET content = NULL WHERE url = %s",
                        (url_null,))
            save(url_null, "null-title-2", "filled from null")
            assert fetch(url_null) == ("filled from null", "null-title")
        finally:
            with integration_pg_db.get_conn() as conn:
                with conn.cursor() as cur:
                    for url in urls:
                        cur.execute(
                            "DELETE FROM news_articles WHERE url = %s", (url,))


@pytest.mark.integration
@pytest.mark.skipif(not _httpbin_reachable(), reason="External test URLs not reachable")
class TestRetryFailedTasksIntegration:
    """End-to-end tests for retry_failed_tasks flow."""

    @staticmethod
    def _cleanup_test_data(db, urls):
        """Remove test data (articles + failed_tasks) for the given URLs."""
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                for url in urls:
                    cur.execute(
                        "DELETE FROM failed_tasks WHERE context->>'url' = %s",
                        (url,),
                    )
                    cur.execute(
                        "DELETE FROM news_articles WHERE url = %s",
                        (url,),
                    )

    def test_retry_content_fetch_flow(self, integration_pg_db, integration_crawler):
        """Pending content_fetch task -> retry -> success -> article persisted."""
        test_url = "https://example.com/"
        context = {
            "url": test_url,
            "source_id": "test",
            "source_type": "rss",
            "source_name": "Test Source",
            "title": "Test Article",
            "rank": 0,
            "guid": "test-guid-001",
            "mobile_url": "",
            "published_at": "",
        }
        try:
            integration_pg_db.record_failure("content_fetch", context)
            result = integration_crawler.retry_failed_tasks()
            assert result["content_retried"] >= 1, (
                f"Expected content_retried >= 1, got {result}"
            )
            assert integration_pg_db.article_has_content(test_url), (
                "Article should have content after successful retry"
            )
        finally:
            self._cleanup_test_data(integration_pg_db, [test_url])

    def test_update_images_flow(self, integration_pg_db, integration_crawler, tmp_path):
        """update_images(article_urls=..., force=True) downloads into image_origins
        and leaves news_articles.content untouched."""
        import tempfile
        from pathlib import Path
        from news.image_urls import image_url_hash
        from storage.files import LocalStorage

        article_url = "https://example.com/test-image-article"
        image_url = "https://www.python.org/static/img/python-logo.png"
        image_hash = image_url_hash(image_url)

        try:
            with integration_pg_db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM news_articles WHERE url = %s", (article_url,))
                    cur.execute(
                        "DELETE FROM image_origins WHERE original_url_hash = %s",
                        (image_hash,))
                    cur.execute(
                        """INSERT INTO news_articles
                           (source_id, source_name, source_type, tier, url,
                            title, content, crawled_from)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT DO NOTHING""",
                        (
                            "test", "Test Source", "rss", 4,
                            article_url, "Test Image Article",
                            f"![img]({image_url})",
                            "local",
                        ),
                    )

            with tempfile.TemporaryDirectory() as td:
                result = integration_crawler.update_images(
                    article_urls=[article_url], force=True,
                    image_storage=LocalStorage(td))
                assert result["downloaded"] >= 1 and result["applied"] >= 1, result

                with integration_pg_db.get_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT content FROM news_articles WHERE url = %s",
                            (article_url,),
                        )
                        row = cur.fetchone()
                        cur.execute(
                            "SELECT storage_key FROM image_origins "
                            "WHERE original_url_hash = %s",
                            (image_hash,),
                        )
                        origin = cur.fetchone()
                assert row is not None, "Article should exist"
                assert row[0] == f"![img]({image_url})", (
                    "Image download must not rewrite article content")
                assert origin is not None and origin[0], (
                    "image_origins.storage_key should be populated")
                assert (Path(td) / origin[0]).is_file()
        finally:
            with integration_pg_db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM image_origins WHERE original_url_hash = %s",
                        (image_hash,))
            self._cleanup_test_data(integration_pg_db, [article_url, image_url])


class TestRefetchMarkerRetry:
    """Refetch-origin failed tasks must be re-fetched even when old content exists."""

    @staticmethod
    def _marked_task(task_id, url, article_id=555960):
        task = _task(task_id, url)
        task["context"]["refetch_article_id"] = article_id
        return task

    def test_retry_without_marker_still_skips_existing_content(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        mock_pg.cleanup_expired_failures.return_value = 0
        url = "https://example.com/existing"
        mock_pg.get_pending_failures.return_value = [_task(7, url)]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.return_value = True
        dl, parser = _wire_retry(retry_crawler, monkeypatch)

        result = retry_crawler.retry_failed_tasks()

        assert result["content_retried"] == 0
        assert result["content_success"] == 0
        assert dl.requests == []
        assert parser.calls == []
        mock_pg.update_article_full.assert_not_called()
        mock_pg.save_news_data.assert_not_called()
        mock_pg.mark_failure_completed.assert_called_once_with(7)
        mock_pg.mark_failure_retried.assert_not_called()

    def test_retry_with_marker_forces_refetch_and_updates_article(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        from unittest.mock import MagicMock

        mock_pg.cleanup_expired_failures.return_value = 0
        url = "https://www.huxiu.com/article/555960.html"
        mock_pg.get_pending_failures.return_value = [
            self._marked_task(9, url, 555960)]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.return_value = True
        mock_pg.update_article_full.return_value = True
        dl, parser = _wire_retry(
            retry_crawler, monkeypatch, {url: _ok(url)})
        retry_crawler._analyze_items = MagicMock()
        persist_settled = MagicMock(wraps=retry_crawler._persist_settled)
        monkeypatch.setattr(retry_crawler, "_persist_settled", persist_settled)

        result = retry_crawler.retry_failed_tasks()

        assert result["content_retried"] == 1
        assert result["content_success"] == 1
        assert [r.url for r in dl.requests] == [url]
        assert len(parser.calls) == 1
        mock_pg.update_article_full.assert_called_once()
        args, kwargs = mock_pg.update_article_full.call_args
        assert args[0] == 555960
        assert kwargs["content"] == _RESULT["markdown"]
        assert kwargs["tags"] == ["t"]
        assert kwargs["author"] == "A"
        assert kwargs["summary"] == "S"
        assert kwargs["category"] == "C"
        assert kwargs["published_at"] == "2026-12-01 00:00:00"
        mock_pg.save_news_data.assert_not_called()
        persist_settled.assert_not_called()
        mock_pg.mark_failure_completed.assert_called_once_with(9)
        mock_pg.mark_failure_retried.assert_not_called()

    def test_retry_with_marker_parse_empty_keeps_old_content(
        self, retry_crawler, mock_pg, monkeypatch,
    ):
        mock_pg.cleanup_expired_failures.return_value = 0
        url = "https://www.huxiu.com/article/545189.html"
        mock_pg.get_pending_failures.return_value = [
            self._marked_task(10, url, 545189)]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.return_value = True
        _wire_retry(retry_crawler, monkeypatch, {url: _ok(url)},
                    parser_result=None)

        result = retry_crawler.retry_failed_tasks()

        assert result["content_success"] == 0
        mock_pg.update_article_full.assert_not_called()
        mock_pg.save_news_data.assert_not_called()
        mock_pg.mark_failure_completed.assert_not_called()
        mock_pg.mark_failure_retried.assert_called_once_with(
            10, error="No content extracted", error_kind="parse_empty")

    @pytest.mark.parametrize("failure_mode", ["false", "raises"])
    def test_retry_with_marker_update_failure_retries(
        self, retry_crawler, mock_pg, monkeypatch, failure_mode,
    ):
        mock_pg.cleanup_expired_failures.return_value = 0
        url = "https://www.huxiu.com/article/45692.html"
        mock_pg.get_pending_failures.return_value = [
            self._marked_task(11, url, 45692)]
        mock_pg.get_missing_content_articles.return_value = []
        mock_pg.article_has_content.return_value = True
        if failure_mode == "false":
            mock_pg.update_article_full.return_value = False
        else:
            mock_pg.update_article_full.side_effect = RuntimeError("db down")
        _wire_retry(retry_crawler, monkeypatch, {url: _ok(url)})

        result = retry_crawler.retry_failed_tasks()

        assert result["content_success"] == 0
        mock_pg.save_news_data.assert_not_called()
        mock_pg.mark_failure_completed.assert_not_called()
        mock_pg.mark_failure_retried.assert_called_once()
        args, kwargs = mock_pg.mark_failure_retried.call_args
        assert args[0] == 11
        assert kwargs["error_kind"] == "persist_failed"
        assert kwargs["error"]
