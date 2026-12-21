# coding=utf-8
"""Concurrency-safe lazy resources and NewsItem-compatible analyzers."""

import threading
import time
from unittest.mock import MagicMock

import pytest

from news.analyzer.agent import AgentAnalyzer
from news.crawler import Crawler
from news.models import NewsItem

CFG = {"app": {"timezone": "Asia/Shanghai"}, "crawler": {},
       "storage": {"local": {"data_path": "output"}}}


def test_agent_analyzer_accepts_newsitem():
    class Stub(AgentAnalyzer):
        def __init__(self):
            self._skip_sources = frozenset()
            self._jieba = None

        def distill_batch(self, items):
            return [{"sentiment": 80, "summary": "s", "keywords": ["k"]} for _ in items]

    it = NewsItem(title="t", source_id="s", url="https://e/a", content="body")
    a = Stub()
    a.analyze_sentiment([it])
    a.analyze_keywords([it])
    assert getattr(it, "_distilled")["summary"] == "s"
    assert it.sentiment_score == 80 and it.tags == ["k"]


def test_analyze_heat_accepts_newsitem():
    from news.analyzer.jieba import JiebaAnalyzer
    it = NewsItem(title="t", source_id="s", url="https://e/a", rank=1,
                  ranks=[[1, 10]], published_at="")
    JiebaAnalyzer({"app": {"timezone": "Asia/Shanghai"}, "analyzer": {}}).analyze_heat([it])
    assert isinstance(it.heat_score, int) and it.heat_score >= 0


def test_crawler_lazy_resources_single_instance(monkeypatch):
    import news.analyzer as analyzer_mod

    calls = {"n": 0}
    lock = threading.Lock()

    def fake_create(config, db=None):
        with lock:
            calls["n"] += 1
        time.sleep(0.03)
        return object()

    monkeypatch.setattr(analyzer_mod, "create_analyzer", fake_create)
    c = Crawler(CFG, pg_db=object())
    barrier = threading.Barrier(8)

    def call():
        barrier.wait()
        c._get_analyzer()

    ts = [threading.Thread(target=call) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert calls["n"] == 1


class _ProbeAnalyzer:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.threads = []

    def analyze_sentiment(self, items):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.threads.append(threading.get_ident())
        time.sleep(0.02)
        with self.lock:
            self.active -= 1

    def analyze_keywords(self, items):
        with self.lock:
            self.threads.append(threading.get_ident())

    def analyze_heat(self, items):
        with self.lock:
            self.threads.append(threading.get_ident())


def _run_concurrent_analyze_probe(monkeypatch):
    probe = _ProbeAnalyzer()
    c = Crawler(CFG)
    monkeypatch.setattr(c, "_get_analyzer", lambda: probe)
    caller_ids = set()
    barrier = threading.Barrier(8)

    def call():
        caller_ids.add(threading.get_ident())
        barrier.wait()
        c._analyze_items([NewsItem(title="t", source_id="s",
                                   url="https://e/a", content="body")])

    ts = [threading.Thread(target=call) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    c.stop()
    return probe.threads, probe.peak, caller_ids


def test_agent_concurrent_continuations_use_single_analyzer_thread(monkeypatch):
    seen, peak, caller_ids = _run_concurrent_analyze_probe(monkeypatch)
    assert len(set(seen)) == 1 and seen[0] not in caller_ids
    assert peak == 1


def test_analyzer_worker_closed_on_stop(monkeypatch):
    c = Crawler(CFG)
    monkeypatch.setattr(c, "_get_analyzer", lambda: _ProbeAnalyzer())
    c._analyze_items([{"title": "t", "source_id": "s", "content": "x"}])
    t = c._analyzer_worker_thread
    assert t is not None and t.is_alive()
    c.stop()
    assert c._analyzer_worker_thread is None
    assert not t.is_alive()


def test_crawler_analyze_items_handles_newsitem(monkeypatch):
    from news.analyzer.jieba import JiebaAnalyzer
    c = Crawler(CFG)
    monkeypatch.setattr(c, "_get_analyzer", lambda: JiebaAnalyzer(CFG))
    it = NewsItem(title="利好", source_id="s", url="https://e/a",
                  content="市场大涨 利好 增长 " * 10)
    c._analyze_items([it])
    assert 0 <= it.sentiment_score <= 100
    assert isinstance(it.heat_score, int)
    assert isinstance(it.tags, list)
    c.stop()


# ── PG / embedding lazy init + embedding serialization ───────────


def test_get_pg_db_single_instance(monkeypatch):
    import storage.postgres as pg_mod

    calls = {"n": 0}
    lock = threading.Lock()

    class FakePG:
        def __init__(self, cfg):
            with lock:
                calls["n"] += 1
            time.sleep(0.03)

        def connect(self):
            pass

        def init_schema(self):
            pass

    monkeypatch.setattr(pg_mod, "PostgreSQL", FakePG)
    c = Crawler({**CFG, "postgresql": {"host": "localhost"}})
    barrier = threading.Barrier(8)
    results = []
    res_lock = threading.Lock()

    def call():
        barrier.wait()
        r = c._get_pg_db()
        with res_lock:
            results.append(r)

    ts = [threading.Thread(target=call) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert calls["n"] == 1
    assert len(results) == 8 and all(r is results[0] for r in results)


def test_get_pg_db_failure_not_cached(monkeypatch):
    import storage.postgres as pg_mod

    calls = {"n": 0}

    class FlakyPG:
        def __init__(self, cfg):
            calls["n"] += 1

        def connect(self):
            if calls["n"] == 1:
                raise RuntimeError("db down")

        def init_schema(self):
            pass

    monkeypatch.setattr(pg_mod, "PostgreSQL", FlakyPG)
    c = Crawler({**CFG, "postgresql": {}})
    with pytest.raises(RuntimeError):
        c._get_pg_db()
    assert c._pg_db is None
    pg = c._get_pg_db()
    assert isinstance(pg, FlakyPG) and calls["n"] == 2


def test_get_embedding_client_single_instance(monkeypatch):
    import agent.knowledge.embedding as emb_mod

    calls = {"n": 0}
    lock = threading.Lock()

    class FakeEmbed:
        def __init__(self, *a, **k):
            with lock:
                calls["n"] += 1
            time.sleep(0.03)

        def embed(self, texts):
            return [[0.1] for _ in texts]

        def close(self):
            pass

    monkeypatch.setattr(emb_mod, "EmbeddingClient", FakeEmbed)
    cfg = {**CFG, "knowledge": {
        "embedding_api_key": "k",
        "embedding_base_url": "http://localhost:11434/v1",
        "embedding_model": "nomic-embed-text",
    }}
    c = Crawler(cfg)
    barrier = threading.Barrier(8)
    results = []
    res_lock = threading.Lock()

    def call():
        barrier.wait()
        r = c._get_embedding_client()
        with res_lock:
            results.append(r)

    ts = [threading.Thread(target=call) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert calls["n"] == 1
    assert len(results) == 8 and all(r is results[0] for r in results)


def test_embedding_calls_serialized():
    c = Crawler(CFG, pg_db=MagicMock())
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    class StubEmbed:
        def embed(self, texts):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.02)
            with lock:
                state["active"] -= 1
            return [[0.1] for _ in texts]

        def close(self):
            pass

    c._embedding_client = StubEmbed()
    c._embedding_checked = True
    items = [{"url": "https://e/a", "title": "t", "source_name": "s",
              "published_at": "2026-12-01", "summary": "sum",
              "_distilled": {"summary": "llm"}}]
    barrier = threading.Barrier(6)

    def call():
        barrier.wait()
        c._persist_embeddings(items)

    ts = [threading.Thread(target=call) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    c.stop()
    assert state["peak"] == 1
    assert c._pg_db.upsert_news_embeddings.call_count == 6


def test_persist_distilled_accepts_newsitem():
    c = Crawler(CFG, pg_db=MagicMock())
    it = NewsItem(title="t", source_id="s", url="https://e/a",
                  content="正文" * 10, summary="sum")
    setattr(it, "_distilled", {"summary": "LLM", "model": "m",
                               "event_type": "other", "entities": [],
                               "key_facts": ["f"], "significance": 50})
    c._persist_distilled([it])
    rows = c._pg_db.upsert_distilled.call_args[0][0]
    assert len(rows) == 1 and rows[0]["url"] == "https://e/a"
    assert rows[0]["summary"] == "LLM"
