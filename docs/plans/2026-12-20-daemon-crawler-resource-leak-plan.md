# NewsRadar daemon Crawler 资源泄漏修复 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 每轮 Crawl/Sync job 结束（正常或异常）后释放该轮 `Crawler` 自建的线程池、crawl4ai 浏览器与事件循环、session、sqlite、embedding client，同时保持每轮新建 Crawler 以拿到全新 WAF 浏览器 profile。

**Architecture:** 把 `Crawler.stop()` 定义成终态清理（幂等、线程安全、永不抛异常），线程/socket/浏览器类懒创建在 stop 后拒绝新建；crawl4ai 创建与回收路径检查停止态防复活；`main.py` 的两个 job 在 worker 线程 finally 里调用 `stop()`。

**Tech Stack:** Python 3.13 / uv / pytest / pytest-asyncio / threading / concurrent.futures / crawl4ai（测试 mock）/ openai SDK（测试 mock）

**Spec:** `docs/specs/2026-12-20-daemon-crawler-resource-leak.md`（主 checkout 路径 `/Users/llianc62/ws/NewsRadar/docs/specs/2026-12-20-daemon-crawler-resource-leak.md`，实施前随 Task 0 复制进分支；两份文档一起读）

## Global Constraints

- WAF 行为不变：每轮 job 仍新建 `Crawler`、每轮全新浏览器 profile；不得改成常驻复用 crawl4ai 实例。
- `stop()` 是终态：幂等、线程安全、永不向调用方抛异常；`_stop_lock` 只圈「检查并置 `_stopped = True`」声明清理权，清理在锁外逐项 `try/except Exception`，失败只打印 `[Crawler] stop error (...)`，每项关完置 None（`_pg_db` 除外）。
- `stop()` 绝不关闭注入的 `_pg_db`（daemon 共享 PostgreSQL 池）。
- `stop()` 之后 `session()`、`_get_executor()`、`_get_image_processor()` 抛 `RuntimeError("Crawler stopped")`；三者「检查 `_stopped` + 创建 + 赋值」整段在 `_stop_lock` 内（消除与 stop() 的 TOCTOU）。`_get_pg_db()`、`_get_analyzer()`、`_get_embedding_client()` 不限制（drain 仍需/随对象 GC）。
- `_stopping()` 返回 `self._stopped or (self._stop_event is not None and self._stop_event.is_set())`。
- `_ensure_crawl4ai()`、`_recycle_crawl4ai()` 在停止态不创建/不重建浏览器；`_download_with_crawl4ai()` 在 `_ensure_crawl4ai()` 返回后若 `self._crawl4ai_crawler is None` 直接返回 `(None, "stopped")`。
- `_close_crawl4ai()` 只能在持有 `_crawl4ai_lock` 时调用（`_recycle_crawl4ai`、`stop()`、`close()` 三处各自持锁）。
- `main.py` 的资源释放在传给 `scheduler.run_blocking` 的 worker callable 的 `finally` 里执行；不改 `daemon.py` 的 `_job_thread`（共享 `batch_crawler` 也走它）。
- 不改 web refetch / `batch_crawler` 的常驻共享；不改 `Crawler.close()` 对 `_pg_db` 的既有行为；S3 client 不做 close。
- 测试命令 `uv run pytest <path> -v`；释放/浏览器测试用 mock 或 fake loop，**红灯步骤也不得启动真实浏览器**（`_ensure_crawl4ai` 在红灯用例里用 monkeypatch 挡住创建入口）、不连 PG/LLM。
- 提交信息中文、带 `docs:` / `feat:` / `fix:` / `test:` 前缀，每个任务末尾一次 commit。

## Review Focus

（spec 隐含、最可能咬人的失败模式；每条都在下方所属任务里有测试钉住）

1. **stop 落在 `_ensure_crawl4ai` 进行中**：`_ensure_crawl4ai()` 返回后 `_crawl4ai_crawler` 为 None，`_download_with_crawl4ai()` 必须返回 `(None, "stopped")`，不能靠 `None.arun` 报 AttributeError 把真实错误当返回值 —— Task 3 `test_download_crawl4ai_returns_stopped_when_stopped_during_ensure`。
2. **stop 后 worker 线程再取懒资源**：`session()` / `_get_executor()` / `_get_image_processor()` 必须抛 `RuntimeError("Crawler stopped")`，不能静默新建永不回收的池/session —— Task 2 `test_lazy_getters_refuse_creation_after_stop`。
3. **清理项抛异常**：其余项仍被清理，`stop()` 不外抛，失败项仍被置 None —— Task 2 `test_stop_isolates_step_errors`。
4. **只置 `_stopped`（不置 stop_event）**：`_stopping()` 必须为 True，在途重试循环与 recycle 都要认账 —— Task 2 `test_stopping_true_after_stop_even_without_stop_event` + Task 3 `test_stop_during_inflight_arun_does_not_resurrect_browser`。
5. **两个线程同时调 stop()**：只清理一次，后到者立即返回 —— Task 2 `test_stop_concurrent_calls_clean_only_once`。

---

### Task 0: 文档入库

**Files:**
- Create: `docs/specs/2026-12-20-daemon-crawler-resource-leak.md`
- Create: `docs/plans/2026-12-20-daemon-crawler-resource-leak-plan.md`

**Interfaces:**
- Consumes: 主 checkout 的 `/Users/llianc62/ws/NewsRadar/docs/specs/2026-12-20-daemon-crawler-resource-leak.md` 与 `/Users/llianc62/ws/NewsRadar/docs/plans/2026-12-20-daemon-crawler-resource-leak-plan.md`
- Produces: 工作分支内可读的两份文档

- [ ] **Step 1: 复制两份文档进 worktree 并提交**

Run:
```bash
mkdir -p docs/specs docs/plans
cp /Users/llianc62/ws/NewsRadar/docs/specs/2026-12-20-daemon-crawler-resource-leak.md docs/specs/
cp /Users/llianc62/ws/NewsRadar/docs/plans/2026-12-20-daemon-crawler-resource-leak-plan.md docs/plans/
git add docs/specs/2026-12-20-daemon-crawler-resource-leak.md docs/plans/2026-12-20-daemon-crawler-resource-leak-plan.md
git commit -m "docs: 添加 daemon Crawler 资源泄漏修复设计/实施文档"
```

---

### Task 1: `EmbeddingClient.close()`

**Files:**
- Modify: `agent/knowledge/embedding.py:51-65`（`embed()` 之后新增 `close()`）
- Test: `tests/test_knowledge_engine.py`（`TestEmbeddingClient` 类内追加用例）

**Interfaces:**
- Consumes: `EmbeddingClient.__init__` 里的 `self._client`（`openai.OpenAI` 实例）
- Produces: `EmbeddingClient.close(self) -> None` —— 供 Task 2 的 `Crawler.stop()` 调用

- [ ] **Step 1: 写失败测试**

在 `tests/test_knowledge_engine.py` 的 `TestEmbeddingClient` 类里追加：

```python
    def test_close_closes_underlying_client(self):
        with patch("openai.OpenAI") as MockOpenAI:
            client_obj = MagicMock()
            MockOpenAI.return_value = client_obj
            client = EmbeddingClient(api_key="k")
            client.close()
            client_obj.close.assert_called_once()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_knowledge_engine.py::TestEmbeddingClient::test_close_closes_underlying_client -v`
Expected: FAIL with `AttributeError: 'EmbeddingClient' object has no attribute 'close'`

- [ ] **Step 3: 实现 `EmbeddingClient.close(self) -> None`**

在 `agent/knowledge/embedding.py` 的 `embed()` 方法之后新增：

```python
    def close(self) -> None:
        """Release the underlying OpenAI/httpx connection pool."""
        self._client.close()
```

（只调 `self._client.close()`，不额外判断/捕获；`Crawler.stop()` 的逐项 try/except 负责兜底。）

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_knowledge_engine.py -v`
Expected: 全 PASS（含新用例）

- [ ] **Step 5: Commit**

```bash
git add agent/knowledge/embedding.py tests/test_knowledge_engine.py
git commit -m "feat(knowledge): EmbeddingClient 增加 close()"
```

---

### Task 2: `Crawler.stop()` 终态清理 + 懒创建拒绝新建（含锁防竞态）

**Files:**
- Modify: `news/crawler.py:100-181`（`__init__` 末尾新增 `_stopped` / `_stop_lock`）
- Modify: `news/crawler.py:185-187`（`_stopping`）
- Modify: `news/crawler.py:204-222`（`session`）
- Modify: `news/crawler.py:245-256`（`_get_executor`、`_get_image_processor`）
- Modify: `news/crawler.py:2028-2062`（`stop`、`close`）
- Test: `tests/test_crawler_stop.py`（追加在文件末尾 + 修改现有 `test_stop_does_not_hang_batch_parse` 一处）

**Interfaces:**
- Consumes: `EmbeddingClient.close() -> None`（Task 1）
- Produces:
  - 实例字段 `Crawler._stopped: bool`（初始 False）、`Crawler._stop_lock: threading.Lock`
  - `Crawler._stopping(self) -> bool`
  - `Crawler.stop(self) -> None`（终态、幂等、线程安全、不抛异常；清理 executor / image_processor / crawl4ai / session / sqlite / embedding_client，不碰 `_pg_db`）
  - `session()`、`_get_executor()`、`_get_image_processor()`：在 `_stop_lock` 内检查 `_stopped`（真则抛 `RuntimeError("Crawler stopped")`）并创建赋值
  - `_close_crawl4ai()` 约定：调用方持 `_crawl4ai_lock`（本任务把 `stop()`、`close()` 两处调用改成持锁；Task 3 的 `_recycle_crawl4ai` 原已持锁）

- [ ] **Step 1: 写失败测试**

在 `tests/test_crawler_stop.py` 文件末尾追加：

```python
def test_stop_closes_all_owned_resources_but_not_injected_pg_db():
    c = _make_crawler(stop_event=threading.Event())
    shared_pg = MagicMock()
    c._pg_db = shared_pg
    c._executor = MagicMock()
    c._image_processor = MagicMock()
    c._session = MagicMock()
    c._sqlite = MagicMock()
    c._embedding_client = MagicMock()

    c.stop()

    c._executor.shutdown.assert_called_once_with(wait=False)
    c._image_processor.stop.assert_called_once()
    c._session.close.assert_called_once()
    c._sqlite.cleanup.assert_called_once()
    c._embedding_client.close.assert_called_once()
    shared_pg.close.assert_not_called()
    assert c._pg_db is shared_pg
    assert c._executor is None
    assert c._image_processor is None
    assert c._session is None
    assert c._sqlite is None
    assert c._embedding_client is None


def test_stop_closes_crawl4ai_under_lock(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    observed = {}

    def fake_close():
        observed["locked"] = c._crawl4ai_lock.locked()

    monkeypatch.setattr(c, "_close_crawl4ai", fake_close)

    c.stop()

    assert observed == {"locked": True}


def test_stop_is_idempotent():
    c = _make_crawler(stop_event=threading.Event())
    c._executor = MagicMock()
    c._session = MagicMock()

    c.stop()
    c.stop()

    c._executor.shutdown.assert_called_once()
    c._session.close.assert_called_once()


def test_stop_concurrent_calls_clean_only_once():
    c = _make_crawler(stop_event=threading.Event())
    entered = threading.Event()
    release = threading.Event()

    def slow_shutdown(wait=False):
        entered.set()
        release.wait(1.0)

    c._executor = MagicMock()
    c._executor.shutdown.side_effect = slow_shutdown
    c._session = MagicMock()

    t1 = threading.Thread(target=c.stop)
    t1.start()
    assert entered.wait(2), "第一个 stop() 未进入清理"
    c.stop()  # 第二个调用应立刻返回，不进入清理
    assert c._session.close.call_count == 0
    release.set()
    t1.join(5)
    assert not t1.is_alive()
    assert c._executor.shutdown.call_count == 1
    assert c._session.close.call_count == 1


def test_stop_isolates_step_errors(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    c._executor = MagicMock()
    c._executor.shutdown.side_effect = RuntimeError("boom")
    c._image_processor = MagicMock()
    c._session = MagicMock()

    def dead_browser():
        raise RuntimeError("dead browser")

    monkeypatch.setattr(c, "_close_crawl4ai", dead_browser)

    c.stop()  # 不得抛出

    c._image_processor.stop.assert_called_once()
    c._session.close.assert_called_once()
    assert c._executor is None
    assert c._image_processor is None
    assert c._session is None


def test_lazy_getters_refuse_creation_after_stop():
    c = _make_crawler(stop_event=threading.Event())
    c.stop()

    with pytest.raises(RuntimeError, match="Crawler stopped"):
        c.session()
    with pytest.raises(RuntimeError, match="Crawler stopped"):
        c._get_executor()
    with pytest.raises(RuntimeError, match="Crawler stopped"):
        c._get_image_processor()


def test_stopping_true_after_stop_even_without_stop_event():
    c = _make_crawler(stop_event=None)
    assert c._stopping() is False
    c.stop()
    assert c._stopping() is True


def test_getter_racing_stop_shuts_down_created_pool(monkeypatch):
    """getter 与 stop 受控交错：stop 之后刚创建的池也必须被回收，不泄漏。"""
    c = _make_crawler(stop_event=threading.Event())
    constructed = threading.Event()
    shutdowns = []

    class _FakeExecutor:
        def __init__(self, max_workers=None):
            constructed.set()
            time.sleep(0.2)

        def shutdown(self, wait=False):
            shutdowns.append(wait)

    monkeypatch.setattr("news.crawler.ThreadPoolExecutor", _FakeExecutor)

    got = {}
    t = threading.Thread(target=lambda: got.setdefault("ex", c._get_executor()))
    t.start()
    assert constructed.wait(2), "getter 未开始构造"
    c.stop()
    t.join(5)

    assert not t.is_alive()
    assert shutdowns == [False]
    assert c._executor is None
```

同时修改 `tests/test_crawler_stop.py` 现有 `test_stop_does_not_hang_batch_parse`：在 `c = _make_crawler(stop_event=threading.Event())` 之后加一行（预建池，避免 0.05s 定时器先于 `_get_executor()` 触发时工作线程死于新的 RuntimeError）：

```python
    c._executor = ThreadPoolExecutor(max_workers=2)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_crawler_stop.py -v -k "stop_closes_all or crawl4ai_under_lock or idempotent or concurrent or isolates or lazy_getters or stopping_true or getter_racing"`
Expected: FAIL（缺 `_stopped`/`_stop_lock`，`stop()` 未关 session、未置 None，getter 不抛/无锁；红灯 `concurrent` 最多慢约 1 秒）

- [ ] **Step 3: 实现**

`news/crawler.py`：

1. `__init__` 末尾（`self._crawl4ai_arun_lock = threading.Lock()` 之后）新增：
```python
        # 终态标记与清理权锁：stop() 之后一切懒创建拒绝新建
        self._stopped = False
        self._stop_lock = threading.Lock()
```

2. `_stopping(self) -> bool` 改为：
```python
    def _stopping(self) -> bool:
        """是否已停止（stop() 终态或 daemon 关闭信号）。"""
        return self._stopped or (
            self._stop_event is not None and self._stop_event.is_set())
```

3. `session(self)` 整体改为（创建逻辑原样放进 `with self._stop_lock:` 内）：
```python
    def session(self) -> requests.Session:
        with self._stop_lock:
            if self._stopped:
                raise RuntimeError("Crawler stopped")
            if self._session is None:
                self._session = requests.Session()
                adapter = HTTPAdapter(pool_maxsize=self.max_workers,
                                      pool_connections=self.max_workers)
                self._session.mount("http://", adapter)
                self._session.mount("https://", adapter)
                self._session.headers.update({
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko)"
                    ),
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                })
                self._session.hooks["response"].append(self._hook_response_encoding)
            return self._session
```
（保留原有关于 pool 大小的注释即可；关键点：检查 `_stopped` + 创建 + 赋值都在 `_stop_lock` 内。）

4. `_get_executor(self)` 改为：
```python
    def _get_executor(self) -> ThreadPoolExecutor:
        with self._stop_lock:
            if self._stopped:
                raise RuntimeError("Crawler stopped")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=self.max_workers)
            return self._executor
```
`_get_image_processor(self)` 同结构：
```python
    def _get_image_processor(self) -> ImageProcessor:
        with self._stop_lock:
            if self._stopped:
                raise RuntimeError("Crawler stopped")
            if self._image_processor is None:
                self._image_processor = ImageProcessor(
                    max_workers=MAX_IMAGE_PROCESSOR_WORKERS,
                    stop_event=self._stop_event,
                )
            return self._image_processor
```
（`stop()` 不调用这三个 getter，锁内无重入，不死锁。）

5. `stop(self) -> None` 整体替换为：
```python
    def stop(self) -> None:
        """停止并释放本实例自建的资源（终态、幂等、线程安全、不抛异常）。

        与 :meth:`close` 区分：不 ``join`` 在途 worker，也不碰注入的共享
        ``pg_db`` —— DB 生命周期归 daemon。stop 后懒创建一律拒绝新建。
        """
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True

        # 清理在锁外逐项执行：任何一项失败只记日志，不向调用方抛异常。
        if self._executor is not None:
            try:
                # 不能 cancel_futures=True：直接取消排队 future 不会唤醒
                # as_completed 的 waiter，会让正在 drain 的批次永久阻塞。
                # 排队任务由 worker 入口的 _stopping() 检查秒退。
                self._executor.shutdown(wait=False)
            except Exception as e:
                print(f"[Crawler] stop error (executor): {e}")
            self._executor = None
        if self._image_processor is not None:
            try:
                self._image_processor.stop()
            except Exception as e:
                print(f"[Crawler] stop error (image_processor): {e}")
            self._image_processor = None
        # shortcut: _close_crawl4ai 内部最多等 30s close + 10s join，挂在坏浏览器
        # 上会突破关闭时间上界；真遇到再改为后台线程回收。
        with self._crawl4ai_lock:
            try:
                self._close_crawl4ai()
            except Exception as e:
                print(f"[Crawler] stop error (crawl4ai): {e}")
        if self._session is not None:
            try:
                self._session.close()
            except Exception as e:
                print(f"[Crawler] stop error (session): {e}")
            self._session = None
        if self._sqlite is not None:
            try:
                # daemon 路径 _sqlite 为空（走 POSTGRESQL）；与 close() 对称清理
                self._sqlite.cleanup()
            except Exception as e:
                print(f"[Crawler] stop error (sqlite): {e}")
            self._sqlite = None
        if self._embedding_client is not None:
            try:
                self._embedding_client.close()
            except Exception as e:
                print(f"[Crawler] stop error (embedding_client): {e}")
            self._embedding_client = None
```

6. `close(self) -> None` 末尾的 `self._close_crawl4ai()` 改为：
```python
        with self._crawl4ai_lock:
            self._close_crawl4ai()
```
其余不动（`close()` 仍按现状关 `_pg_db`）。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_crawler_stop.py -v`
Expected: 全 PASS（新旧用例均过）

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py tests/test_crawler_stop.py
git commit -m "fix(crawler): stop() 终态清理自身资源并拒绝停止后懒创建"
```

---

### Task 3: crawl4ai 停止后不复活

**Files:**
- Modify: `news/crawler.py:569-612`（`_ensure_crawl4ai`）
- Modify: `news/crawler.py:614-628`（`_recycle_crawl4ai`）
- Modify: `news/crawler.py:648-670`（`_download_with_crawl4ai`）
- Modify: `news/crawler.py:2064`（`_close_crawl4ai` docstring 注明调用方须持 `_crawl4ai_lock`）
- Test: `tests/test_crawler_stop.py`（追加）

**Interfaces:**
- Consumes: `Crawler._stopping() -> bool`、`Crawler._stopped`、`Crawler._close_crawl4ai()`（调用方持 `_crawl4ai_lock`）、`Crawler._crawl4ai_lock`、`Crawler._crawl4ai_crawler`
- Produces:
  - `_ensure_crawl4ai(self) -> None`：停止态（`_stopping()`）不创建，`_crawl4ai_crawler` 保持 None
  - `_recycle_crawl4ai(self) -> None`：关闭旧浏览器后若 `_stopping()` 直接返回，不重建
  - `_download_with_crawl4ai(self, url: str, timeout: int) -> tuple[Optional[str], str]`：`_ensure_crawl4ai()` 后 `_crawl4ai_crawler is None` 时返回 `(None, "stopped")`

- [ ] **Step 1: 写失败测试**

在 `tests/test_crawler_stop.py` 文件末尾追加（若顶部没有 `import asyncio`，在 `import threading` 前补上）：

```python
def test_ensure_crawl4ai_does_not_create_after_stop(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    c.stop()

    def _boom():
        raise AssertionError("stop 后不得创建 crawl4ai 事件循环")

    monkeypatch.setattr("news.crawler.asyncio.new_event_loop", _boom)

    c._ensure_crawl4ai()

    assert c._crawl4ai_crawler is None
    assert c._crawl4ai_loop is None
    assert c._crawl4ai_loop_thread is None


def test_recycle_closes_old_browser_but_does_not_rebuild_after_stop(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    c._crawl4ai_crawler = MagicMock()
    c._stopped = True
    closed = MagicMock()
    ensured = MagicMock()
    monkeypatch.setattr(c, "_close_crawl4ai", closed)
    monkeypatch.setattr(c, "_ensure_crawl4ai", ensured)

    c._recycle_crawl4ai()

    closed.assert_called_once()
    ensured.assert_not_called()


def test_download_crawl4ai_returns_stopped_when_stopped_during_ensure(monkeypatch):
    c = _make_crawler(stop_event=threading.Event())
    c.max_retry = 1

    def fake_ensure():
        c._crawl4ai_crawler = None

    monkeypatch.setattr(c, "_ensure_crawl4ai", fake_ensure)

    assert c._download_with_crawl4ai("https://www.huxiu.com/a.html", 30) == (None, "stopped")


def test_stop_during_inflight_arun_does_not_resurrect_browser(monkeypatch):
    """arun 在途时 stop → 重试路径回收旧浏览器后不重建，crawl4ai 资源最终为 None。"""
    c = _make_crawler(stop_event=threading.Event())
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    started = threading.Event()
    release = threading.Event()

    class _SlowCrawler:
        async def arun(self, url, config):
            started.set()
            release.wait(5)
            raise RuntimeError("browser closed")

        async def close(self):
            return None

    c._crawl4ai_loop = loop
    c._crawl4ai_loop_thread = loop_thread
    c._crawl4ai_crawler = _SlowCrawler()

    rebuild_calls = []

    def spy_ensure():
        if c._stopped:
            rebuild_calls.append(1)

    monkeypatch.setattr(c, "_ensure_crawl4ai", spy_ensure)

    result = {}

    def _run_download():
        result["value"] = c._download_with_crawl4ai(
            "https://www.huxiu.com/a.html", 30)

    download_thread = threading.Thread(target=_run_download, daemon=True)
    download_thread.start()
    assert started.wait(5), "arun 未启动"
    stop_thread = threading.Thread(target=c.stop, daemon=True)
    stop_thread.start()
    deadline = time.time() + 5
    while not c._stopped and time.time() < deadline:
        time.sleep(0.01)
    release.set()
    download_thread.join(10)
    stop_thread.join(10)

    assert not download_thread.is_alive()
    assert not stop_thread.is_alive()
    assert result["value"] == (None, "stopped")
    assert rebuild_calls == []
    assert c._crawl4ai_crawler is None
    assert c._crawl4ai_loop_thread is None
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_crawler_stop.py -v -k "ensure_crawl4ai_does_not_create or recycle_closes_old or stopped_during_ensure or inflight_arun"`
Expected: 至少前三项 FAIL：
- `ensure_crawl4ai_does_not_create_after_stop` → FAIL `AssertionError: stop 后不得创建 crawl4ai 事件循环`（被 monkeypatch 挡住，不会启动真实浏览器）
- `recycle_closes_old_browser_but_does_not_rebuild_after_stop` → FAIL `ensured` 被调用
- `download_crawl4ai_returns_stopped_when_stopped_during_ensure` → FAIL 返回值是 `(None, "'NoneType' object has no attribute 'arun'")` 而非 `(None, "stopped")`
- `inflight_arun` 视时序可能红也可能绿（实现前 stop 先清掉 crawler 时 recycle 会早退）；其主行为由上面确定性用例钉住，实现后必须绿。

- [ ] **Step 3: 实现**

`news/crawler.py`：

1. `_ensure_crawl4ai()` 的 `with self._crawl4ai_lock:` 块内，第二个 `if self._crawl4ai_crawler is not None: return` 之后、`os.environ.setdefault(...)` 之前加：
```python
            if self._stopping():
                return
```

2. `_recycle_crawl4ai()` 在 `with self._crawl4ai_lock:` 块结束之后、`self._ensure_crawl4ai()` 之前加：
```python
            if self._stopping():
                return  # 终态：只关旧浏览器，不重建
```
（位置：与 `with self._crawl4ai_lock:` 同级缩进，在 `with self._crawl4ai_arun_lock:` 块内。）

3. `_download_with_crawl4ai()` 里 `self._ensure_crawl4ai()` 之后立即加：
```python
        if self._crawl4ai_crawler is None:
            return None, "stopped"
```

4. `_close_crawl4ai()` 的 docstring 首行补一句：调用方必须持有 `_crawl4ai_lock`（英文 `Caller must hold _crawl4ai_lock.` 或中文均可），写明约定。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_crawler_stop.py tests/test_crawler_crawl4ai.py -v`
Expected: 全 PASS（新旧用例均过）

- [ ] **Step 5: Commit**

```bash
git add news/crawler.py tests/test_crawler_stop.py
git commit -m "fix(crawler): 停止态下 crawl4ai 不再创建/重建浏览器"
```

---

### Task 4: `main.py` 两个 job 结束释放本轮 Crawler

**Files:**
- Modify: `main.py:72-82`（`_crawl_job`、`_sync_job`）
- Test: `tests/test_main_daemon.py`（末尾追加；文件顶部 import 区补 `import threading`，若尚无）

**Interfaces:**
- Consumes: `Crawler.stop() -> None`（Task 2）；`TaskScheduler.run_blocking(crawler, work)`（现有 `daemon.py:177-181`）
- Produces: `NewsRadarDaemon._crawl_job(self) -> dict`、`NewsRadarDaemon._sync_job(self) -> dict`：每轮新建 `Crawler`，在传给 `run_blocking` 的 worker callable 的 `finally` 里调 `crawler.stop()`，job 异常原样上抛

- [ ] **Step 1: 写失败测试**

在 `tests/test_main_daemon.py` 末尾追加（顶部补 `import threading`）：

```python
class _RunNowScheduler:
    """最小 scheduler：run_blocking 用 to_thread 真在 worker 线程里执行 work。"""

    def __init__(self):
        self.stop_event = threading.Event()
        self.seen = []

    async def run_blocking(self, crawler, work):
        self.seen.append(crawler)
        return await asyncio.to_thread(work)


def _job_daemon():
    from main import NewsRadarDaemon

    daemon = object.__new__(NewsRadarDaemon)
    daemon.config = {}
    daemon.db = MagicMock()
    daemon._scheduler = _RunNowScheduler()
    return daemon


@pytest.mark.asyncio
async def test_crawl_job_stops_fresh_crawler_each_run(monkeypatch):
    events = []
    created = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)
            self.cycle_tid = None
            self.stop_tid = None
            events.append("init")

        def crawl_cycle(self):
            events.append("cycle")
            self.cycle_tid = threading.get_ident()
            return {"success": True, "summary": "ok", "count": 1}

        def stop(self):
            events.append("stop")
            self.stop_tid = threading.get_ident()

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    loop_tid = threading.get_ident()

    first = await daemon._crawl_job()
    second = await daemon._crawl_job()

    assert first == second == {"success": True, "summary": "ok", "count": 1}
    assert events == ["init", "cycle", "stop", "init", "cycle", "stop"]
    assert len(created) == 2 and created[0] is not created[1]
    assert daemon._scheduler.seen == created
    for cr in created:
        assert cr.stop_tid == cr.cycle_tid, "stop() 必须在 worker 线程执行"
        assert cr.stop_tid != loop_tid, "stop() 不得在 event loop 线程执行"


@pytest.mark.asyncio
async def test_sync_job_stops_fresh_crawler_each_run(monkeypatch):
    events = []
    created = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)
            self.cycle_tid = None
            self.stop_tid = None
            events.append("init")

        def sync_cycle(self):
            events.append("cycle")
            self.cycle_tid = threading.get_ident()
            return {"success": True, "summary": "ok", "count": 0}

        def stop(self):
            events.append("stop")
            self.stop_tid = threading.get_ident()

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    loop_tid = threading.get_ident()

    await daemon._sync_job()

    assert events == ["init", "cycle", "stop"]
    assert daemon._scheduler.seen == created
    assert created[0].stop_tid == created[0].cycle_tid
    assert created[0].stop_tid != loop_tid


@pytest.mark.asyncio
async def test_crawl_job_stops_crawler_when_cycle_raises(monkeypatch):
    stopped = []
    created = []
    cycle_tid = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)

        def crawl_cycle(self):
            cycle_tid.append(threading.get_ident())
            raise RuntimeError("boom")

        def stop(self):
            stopped.append(threading.get_ident())

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    loop_tid = threading.get_ident()

    with pytest.raises(RuntimeError, match="boom"):
        await daemon._crawl_job()

    assert daemon._scheduler.seen == created
    assert stopped == cycle_tid
    assert stopped != [loop_tid]


@pytest.mark.asyncio
async def test_sync_job_stops_crawler_when_cycle_raises(monkeypatch):
    stopped = []
    created = []
    cycle_tid = []

    class _FakeCrawler:
        def __init__(self, *args, **kwargs):
            created.append(self)

        def sync_cycle(self):
            cycle_tid.append(threading.get_ident())
            raise RuntimeError("boom")

        def stop(self):
            stopped.append(threading.get_ident())

    monkeypatch.setattr("main.Crawler", _FakeCrawler)
    daemon = _job_daemon()
    loop_tid = threading.get_ident()

    with pytest.raises(RuntimeError, match="boom"):
        await daemon._sync_job()

    assert daemon._scheduler.seen == created
    assert stopped == cycle_tid
    assert stopped != [loop_tid]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_main_daemon.py -v -k "fresh_crawler or when_cycle_raises"`
Expected: FAIL（`events` 缺 `"stop"`，异常用例 `stopped == []`）

- [ ] **Step 3: 实现**

`main.py` 的 `_crawl_job` / `_sync_job` 改为：

```python
    async def _crawl_job(self) -> dict:
        """Fetch news (with content) → save to PostgreSQL → retry failures."""
        crawler = Crawler(self.config, pg_db=self.db,
                          stop_event=self._scheduler.stop_event)

        def run():
            try:
                return crawler.crawl_cycle()
            finally:
                crawler.stop()

        return await self._scheduler.run_blocking(crawler, run)

    async def _sync_job(self) -> dict:
        """Sync cloud SQLite data into PostgreSQL."""
        crawler = Crawler(self.config, pg_db=self.db,
                          stop_event=self._scheduler.stop_event)

        def run():
            try:
                return crawler.sync_cycle()
            finally:
                crawler.stop()

        return await self._scheduler.run_blocking(crawler, run)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_main_daemon.py tests/test_daemon_scheduler.py -v`
Expected: 全 PASS

- [ ] **Step 5: 全量相关回归**

Run: `uv run pytest tests/test_crawler_stop.py tests/test_crawler_crawl4ai.py tests/test_crawler_images.py tests/test_main_daemon.py tests/test_daemon_scheduler.py tests/test_knowledge_engine.py -v`
Expected: 全 PASS（无 skip/xfail）

- [ ] **Step 6: Commit**

```bash
git add main.py tests/test_main_daemon.py
git commit -m "fix(main): 每轮 Crawl/Sync job 结束时释放该轮 Crawler 资源"
```
