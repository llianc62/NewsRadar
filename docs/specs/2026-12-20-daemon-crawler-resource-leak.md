# 2026-12-20 daemon 每轮抓取 Crawler 资源泄漏修复（短设计）

## 背景与痛点

- 现象（2026-12-20 实测）：NewsRadar daemon 进程（`.venv/bin/python -u main.py`，PID 25692）physical footprint 9.5G（其中 Malloc Small 8.7G 已被压缩换出）；2423 个线程，其中 2298 个空等在 ThreadPoolExecutor worker 的 `_queue_SimpleQueue_get`；338 个后代进程：277 个 chrome-headless-shell（6.2G RSS）、59 个 Playwright node driver（511M）、2 个 MCP python 子进程。该进程已运行约 44 小时、完成 41 轮 Crawl。
- 根因：`main.py:72-82` 的 `_crawl_job` / `_sync_job` 每轮 `Crawler(...)` 新建实例，用完从不释放；`daemon.py:163-175` 的 `_job_thread` 收尾只把 crawler 从 `_active_crawlers` 移除，只有进程关闭时 `scheduler.shutdown()`（`daemon.py:130-132`）才对在跑的 crawler 调 `stop()`。
- 每个用过的 `Crawler` 懒加载 `ThreadPoolExecutor(max_workers=20)`（`news/crawler.py:245`，配置 `crawler.max_workers: 20`）和 `ImageProcessor(max_workers=20)`（`news/crawler.py:250`，`MAX_IMAGE_PROCESSOR_WORKERS=20` 在 `news/crawler.py:72`），不 shutdown 则 40 个 worker 线程永久空等；抓 WAF 站时 `_ensure_crawl4ai()`（`news/crawler.py:569`）再起一条 `loop.run_forever()` 事件循环线程 + `AsyncWebCrawler(undetected browser)`（Playwright node driver + chrome-headless-shell 进程树），线程闭包持有整个 Crawler 实例，对象和它持有的 session / analyzer / embedding client 都不被 GC；`_close_crawl4ai()` 只在 recycle / stop / close 时调用。

## 目标 / 非目标 / anti-goals

- **目标**：每轮 Crawl / Sync job 结束（正常或异常）后在 worker 线程内释放该轮 `Crawler` 自建的线程池、图片线程池、crawl4ai 浏览器及事件循环线程、requests session、sqlite、embedding client；`stop()` 是终态，之后一切资源懒创建都不再发生；线程数、子进程数、内存不随轮次增长；WAF 抓取行为与现状完全一致。
- **非目标**：不改 WAF 逻辑、`_WAF_DOMAINS`、`_recycle_crawl4ai` 的换 profile 重试流程和浏览器策略；不改 web refetch（`main.py:165`）和批量提炼 `batch_crawler`（`main.py:183`）这两个已常驻共享的 Crawler；不修改 `Crawler.close()` 关共享 `_pg_db` 的现有行为（记为遗留）；不在代码里处理当前进程已泄漏的存量资源（部署重启时另行确认清理）。
- **anti-goals**：crawl4ai 浏览器被跨轮保留（会在 WAF 站点被按浏览器 profile 拉黑，属失败）；shutdown 竞争中 `stop()` 后 crawl4ai 浏览器被重建且无人回收；`stop()` 抛异常顶替 job 原异常或把正常轮记成 Failed；每轮释放把抓取循环拖到明显变慢或挂死；shutdown 行为回退（挂死、误关 daemon 共享 pg_db）；释放后下一轮抓取失败。

## 备选与取舍

- 方案 B（曾推荐，**主人否决**）：Crawler 常驻复用，靠 `_recycle_crawl4ai` 在挑战时换浏览器。之前尝试过保留 crawl4ai 实例，会被 WAF 拦截（`docs/crawler.md:47`：阿里云 WAF 按浏览器 profile/cookie 拉黑，同浏览器内重试必再被挑战），不成立。
- 方案 A（**主人已定**）：保持每轮新建 `Crawler`（每轮全新浏览器 profile），job 结束时释放这一轮创建的全部资源。对 WAF 的表现和现状一致，同时解决泄漏。

## 总体技术结构

1. **`news/crawler.py`：`stop()` 语义 = 终态清理，所有懒创建认账**
   - `__init__` 增加 `self._stopped = False` 与 `self._stop_lock = threading.Lock()`。
   - `_stopping()`（185-187）改为 `self._stopped or (self._stop_event is not None and self._stop_event.is_set())`：直接调 `stop()` 而未置 stop_event 的场景，在途循环与懒创建也能看到停止态。
   - **stop 后拒绝新建**：`session()`（204）、`_get_executor()`（245）、`_get_image_processor()`（250）在 `self._stopped` 为真时抛 `RuntimeError("Crawler stopped")`（保持旧「对已关池 submit 快速失败」语义，不静默新建永不回收的池）；`_get_pg_db()`、`_get_analyzer()`、`_get_embedding_client()` 不加此限制——stop 后 drain 仍需 analyzer 与注入的共享 pg_db 正常返回，embedding client 仅对象引用，随 Crawler GC 释放。
   - **crawl4ai 不在停止后复活**：
     - `_ensure_crawl4ai()`（569）在 `_crawl4ai_lock` 内，创建前检查 `self._stopping()`，为真则直接返回（`_crawl4ai_crawler` 保持 None）；
     - `_recycle_crawl4ai()`（614）持 `_crawl4ai_arun_lock` + `_crawl4ai_lock` 关闭旧浏览器后，若 `self._stopping()` 为真直接返回，不再 `_ensure_crawl4ai()`；
     - `_download_with_crawl4ai()`（648）调 `_ensure_crawl4ai()` 后若 `self._crawl4ai_crawler is None` 直接 `return None, "stopped"`（覆盖替 ensure 做停止判断与 retry 之间的窗口）；
     - `_close_crawl4ai()`（2064）约定调用方必须持有 `_crawl4ai_lock`：`_recycle_crawl4ai` 已持有；`stop()` 与 `close()` 改为获取 `_crawl4ai_lock` 后再调，消除 stop 与 recycle 并发双重 close/ensure。
   - **`stop()`（2028）重写语义**：
     - 锁只用来「声明清理权」：`with self._stop_lock:` 内检查并置 `_stopped = True` 后立即释放；
     - 清理在锁外逐项执行，每项独立 `try/except Exception` 只打印 `[Crawler] stop error (...)` 不抛出，`stop()` 永不向调用方抛异常；
     - 清理项（每项关完置 None，`_pg_db` 除外）：crawl4ai（持 `_crawl4ai_lock` 调 `_close_crawl4ai()`）、抓取线程池 `shutdown(wait=False)`、`ImageProcessor.stop()`、`self._session.close()`、`self._sqlite.cleanup()`（daemon 路径为空操作，与 `close()` 对称的清理）、`self._embedding_client.close()`；
     - 不碰 `self._pg_db`（daemon 共享 PostgreSQL 池）。
2. **`agent/knowledge/embedding.py` `EmbeddingClient` 增加 `close()`**：调用 `self._client.close()`（OpenAI / httpx 连接池）。
3. **`main.py` `_crawl_job` / `_sync_job`（72-82 行）**：把现有 `crawler.crawl_cycle` / `crawler.sync_cycle` 包成带 `try/finally: crawler.stop()` 的闭包传给 `self._scheduler.run_blocking(crawler, run)`，释放发生在 worker 线程内（避免在 event loop 里同步关浏览器阻塞 uvicorn）。
4. **测试（可执行的回归，不靠源码字符串断言）**：
   - `tests/test_crawler_stop.py`：`stop()` 释放各项且不关注入 `_pg_db`；幂等与并发只清理一次；某项清理抛异常不外抛且其余项继续；stop 后 `session()`/`_get_executor()`/`_get_image_processor()` 抛 `RuntimeError`、`_ensure_crawl4ai()` 不新建；arun 在途时 stop 经 recycle 不复活（`_crawl4ai_crawler` / `_crawl4ai_loop_thread` 最终为 None）；`_stopping()` 包含 `_stopped`。
   - `tests/test_main_daemon.py`：async 用例 monkeypatch `Crawler` 与 `scheduler.run_blocking`，断言 `_crawl_job` / `_sync_job` 正常、异常两路都调用 `stop()` 且异常原样透传。
   - `tests/test_knowledge_engine.py`：`EmbeddingClient.close()` 调到底层 client 的 `close()`（只断言被调用，不依赖 SDK 是否连带关 httpx.Client）。

## 技术上下文

- `main.py:72-82`：两个 job 每轮 `Crawler(self.config, pg_db=self.db, stop_event=self._scheduler.stop_event)`；`main.py:165` web 共享 crawler、`main.py:183` batch 共享 crawler 是常驻实例。
- `daemon.py:163-175`：`run_blocking` 在线程池里跑 `_job_thread(crawler, work)`，除了 `_crawl_job` / `_sync_job`，`news/distill_batch.py:257` 也把共享 `batch_crawler` 传进来——因此释放不能放在 `_job_thread`，必须由创建者 `main.py` 的 job 负责。
- `news/crawler.py:2028-2043` `stop()` 当前只做执行器 shutdown、`ImageProcessor.stop()`、`_close_crawl4ai()`；`news/crawler.py:2045-2062` `close()` 额外关 session/sqlite 并关 `_pg_db`；`news/crawler.py:2064-2091` `_close_crawl4ai()` 有 30s close 超时和 `_force_stop_crawl4ai_driver` 兜底；`news/crawler.py:2093-2112` 强制停 node driver。
- `news/crawler.py:678-724` `_download_with_crawl4ai` 的重试循环：末次之外的异常/失败/WAF 挑战都会调 `_recycle_crawl4ai()`，发生在下一次 attempt 的 `_stopping()` 检查之前。
- `news/images.py:268-287` `ImageProcessor.stop()` / `close()` 已幂等（清理后置 None）。
- `agent/knowledge/embedding.py:20-48`：`EmbeddingClient` 持 `OpenAI` client（loopback 时带 httpx.Client），无 close 方法。
- `news/crawler.py:1294-1317` `_get_embedding_client` 惰性创建；`news/crawler.py:258-266` `_get_analyzer` 惰性创建（默认 `JiebaAnalyzer`；本地 env 可设 `ANALYZER_BACKEND=agent` 用 `AgentAnalyzer`，持 `OpenAIClient`）。
- `news/crawler.py:1930-1940` `_read_sqlite_db` 走临时 `sqlite3.connect`，`_get_sqlite_db` 只在 SQLITE 输出风格用；daemon 抓取走 POSTGRESQL。
- 设计/分析器文档 `docs/crawler.md:41-52` 说明 WAF 站点与按 profile 拉黑机制。

## 边界与错误处理

- 注入的 `_pg_db` 是 daemon 共享 PostgreSQL 池，`stop()` 绝不关闭它。
- shutdown 路径（`scheduler.shutdown()` 在 job 运行中调 `stop()`）与 job 线程 finally 调 `stop()` 可能并发：`_stop_lock` 只圈住「检查 + 置 `_stopped=True`」，先到者执行清理、后到者直接返回；清理项本身不在 `_stop_lock` 内，shutdown 线程不会等清理完成之外的东西。
- `stop()` 每项清理独立 try/except，任何一项失败只打日志，`stop()` 不抛异常；job 抛异常时 finally 内 `stop()` 不会顶替原异常，异常继续向上抛。
- 停止态下 crawl4ai 的创建入口（`_ensure_crawl4ai`、`_recycle_crawl4ai`）与下载入口（`_download_with_crawl4ai` 的 `_crawl4ai_crawler is None` 检查）都不再新建浏览器/loop 线程；在途 arun 失败后的 recycle 直接返回，attempt 循环下一轮 `_stopping()` 返回 `"stopped"`。
- 锁序：`_crawl4ai_arun_lock` → `_crawl4ai_lock`（recycle 路径）；`stop()` 只拿 `_crawl4ai_lock`，不拿 arun lock，无反向获取，无死锁。
- 未使用过的懒资源为 None，stop() 逐项判空。
- `_close_crawl4ai()` 的 30s 超时和 driver 兜底原样保留；正常收尾时在 worker 线程执行，不阻塞 event loop。

## 风险与遗留

- shutdown 提前调用 `stop()` 时会顺手关 session/sqlite，此时可能还有在途请求报错——与现有 shutdown 提前关执行器/图片 session 的行为一致，仅在关闭过程中发生；停止后 getter 抛 `RuntimeError` 也会让在途 worker 快速失败，由 `_try_run_job` 的 `[X] Failed (non-fatal)` 记录。
- `stop()` 在 shutdown 路径上同步执行，最坏耗时与现状同量级（`_close_crawl4ai` 30s close + 10s join + 10s force-stop，另加等待 `_crawl4ai_lock` 时 `_ensure_crawl4ai` 最坏 120s 的启动等待）。
- S3 客户端不在 `stop()` 清理清单（`S3Storage`/`S3Client` 持 boto3 client，无线程；Crawler 一经释放由 GC 回收连接）——记为遗留，如需显式 close 另立任务。
- `JiebaAnalyzer`（词典字典）和 `AgentAnalyzer`（LLM client）没有显式 close；stop 时不关闭、不做拒绝新建（drain 的 `_analyze_items` 与 `_persist_embeddings` 仍可能用到），随 Crawler 对象 GC 释放。
- 当前进程已泄漏的 9.5G + 6.7G 子孙进程只能靠部署后重启回收；重启后需确认旧的 59 个 node driver / 277 个 chrome-headless-shell 没有变成孤儿，有残留需主人确认后手动 kill。
- 验证：新增/相关 pytest 通过；重启后跨 2~3 个抓取周期观察 `ps -M <pid> | wc -l` 线程数恒定、`pgrep -P <pid>` 只剩 2 个 MCP 子进程（抓取中临时出现一套 node/chrome 进程树，结束后消失）、`top` MEM 稳定不涨。
