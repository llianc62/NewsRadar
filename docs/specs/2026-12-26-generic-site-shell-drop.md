# 通用「抓不到正文即丢弃」：parser 站点壳识别 + 下载拒绝分类 + drop 语义 + 存量清理

- 日期：2026-12-26
- 状态：待 CTO 评审 → 待主人批准
- 关联 Item：#99
- 规模：项目（跨 quality / downloader / crawler 的失败语义调整；走全设计文档）
- 方向（主人已定）：否决按站点/URL 白名单过滤；要求通用做法——在 HTML parser 里能识别出来，或在下载时识别到被墙/拒绝就直接 pass（丢弃不入库）。主人批准方案 A，并把存量 757 条 VIP 空正文行一并清理。
- 标注：凡标「主人已定」为对话中已确认；标「我的建议」为本稿设计建议，随送审。

## 1. 背景与痛点

主人反馈 `/news/646182` 正文全是噪音。实测（worker 只读调查，2026-12-25/26）：

- 646182 是 `wallstreetcn.com/member/articles/3788818`（会员/付费 URL）。HTTP 只返回无 `__SSR__` 的 SPA 壳（4.3KB）；`WallstreetcnParser._extract` 无 `__SSR__` 回退整页（`news/parser/sites/wallstreetcn.py:24-36`）；HTTP 路径质量门不过升级 browser；browser 渲染后仍只有导航/页脚（2168 字），`assess_parse_quality`（`news/parser/quality.py:201-247`）判 `hard_fail=False`，被当成功入库；title 被页面 metadata 覆盖为「华尔街见闻」，后续进 distilled / embeddings。
- 同类不是孤例。全库 161,731 条非空正文上，通用指标可识别 277 条「站点壳」（观察者网 APP 壳 237、华尔街见闻导航/门控/404 共 39、掘金登录页 1）；另有现有 `template_noise` 硬失败 95 条（华尔街见闻 raw HTML 模板）；再加 757 条 VIP URL 空正文元数据行（热榜有卡片、详情空白、backfill 反复捞取）。12 月起每天仍在新增。
- 当前失败语义不是丢弃：`Crawler._handle_main_failure`（`news/crawler.py:882-917`）对任何失败 `record_failure` + `persist` 元数据行 + 重试；`_retry_content_fetch_failures`（`:1412`）与 `_backfill_missing_content_failures`（`:1884`）按窗口反复重试。下载阶段 `classify_http_status`（`news/downloader.py:70-74`）只分 `http_4xx`/`http_5xx`，404 每次重试 3 次、历史上同一 URL 被重试 2~31 次（failed_tasks 604 条 http_4xx，其中 404 相关 645 任务）。被拒绝/不存在从来没有「直接 pass」的路径。
- 为什么现在：主人明确要求通用做法，不能按站点写规则；壳文章污染热榜、摘要/推送；404/拒绝类失败反复落空行。

## 2. 目标 / 非目标 / anti-goals

### 目标

- `quality.py` 增加**不依赖站点名/URL** 的通用「未抓到正文」判据：`site_shell`（导航/页脚/链接/通用 chrome 为主、无正文句子）、`gate_shell`（APP/登录/付费门控页）、`error_page`（短错误页）；`assess_parse_quality` 新增 `drop` 布尔值。全库存量验证 0 误杀。
- `downloader.py` 明确 HTTP 分类：404/410 → `http_not_found`，401/403/451 → `http_blocked`，429 → `rate_limited`；这两类「确定性不可抓」不再 3 次重试。browser 通道同样识别拒绝/不存在状态。
- `crawler.py` 新增 drop 语义：`site_shell` / `http_blocked` / `http_not_found` → 不入库、不记 `failed_tasks`、不重试、不蒸馏/embedding。HTTP 抓到壳或被拒先升级 browser 一次（保护正常 SPA / 拦 UA 的站点），browser 仍壳/仍拒绝才 drop。
- 存量清理（合并重启后一次性执行）：删除通用判据命中 + 现有 `template_noise` 的 372 条可判定噪音行，以及 757 条 VIP 空正文行，连同派生行（distilled / embeddings / failed_tasks / image_origins）。

### 非目标

- 不往爬虫代码里写任何站点名或 URL 路径规则，不维护华尔街见闻会员 URL 白名单（主人已定）。
- 不改 `hard_fail` 现有三类（`media_only_invalid` / `template_noise` / `footer_only_noise`）语义；不改 `parse_empty` / `parse_low_quality` / WAF 挑战 / 网络错误 / 5xx 的现有「重试 + 落元数据行」契约。
- 不改 CI `fetch_all(with_content=False)` 不下载 HTML 的行为；不改前端、推送、蒸馏/embedding 逻辑；不改 DB schema，不新增表/列；不新增永久 CLI。
- 不修已知漏判：长 404 页（如 zaobao 242595）、有图且无 chrome 的空页（虎嗅 194649）、其它尚未发现的壳形态。
- 不动 item 100（华尔街见闻图表页视频）范围。

### anti-goals（出现即算失败）

- 任何正常文章被 drop 或正文变短：短讯/快讯（东方财富等）、图表页（财联社「一图看懂」）、视频页、图片为主文章、人民网 563038 这类短行文章。
- 新增爬虫规则里出现站点名或 URL 路径白名单。
- WAF 挑战、临时网络/SSL/代理错误、5xx、429、`parse_empty`、`parse_low_quality` 被当成 drop 丢弃。
- 存量清理误删范围外文章，或派生行残留导致摘要/搜索仍出现壳内容。
- CI/云同步把 drop 的壳写回 PG。

## 3. 总体技术结构

四块改动，无新表、无新 CLI：

1. **`news/parser/quality.py` 通用壳判据**
   - 纯 markdown 指标，不读 URL、不写站点名（词表为通用站点 chrome 词，不含任何站点名）。新增内部指标：`vis`（可见字符数）、`free_len`（去 markdown 链接/图片/HTML/bare URL 与通用 chrome 词后的剩余可见字符）、`prose_lines`（正文句子行数）、`link_ratio`（非 `[视频]` 链接文字字符 / `vis`）、`link_only_ratio`（去图片后仅剩链接、残余 ≤2 字符的行占比）、`chrome_ratio`（`1 - free_len / 去链接可见字符`）、`chrome_terms`（命中的去重 chrome 词数）、`has_video`、`has_image`、`gate`、`error`。
   - 正文句子：每行去 chrome 短语、邮箱、电话后取中英文数字 `core`；`core < 6` 不算；含 `。！？!?；;` 算一句；否则 `core ≥ 12` 且含 `，,` 算一句。
   - 判据顺序（命中即 `drop=True`，flags 加对应名；`site_shell` 记 `site_shell`，`gate_shell` 记 `gate_shell`，`error_page` 记 `error_page`）：
     1. `error_page`：错误短语正则命中且起始位置 < 120 字符且 `vis < 500`。
     2. `gate_shell`：含通用 APP/登录/付费门控短语（`打开APP阅读`、`登录后查看`、`付费阅读`、`订阅后阅读`、`会员专享`、`解锁全文`、`立即登录`、`免费注册` 等）且 `prose_lines == 0` 且 `vis < 250`。
     3. `vis <= 0` → 不是壳；`prose_lines > 0` → 不是壳。
     4. 豁免：`has_video`（含 `[视频]` 或 `<video|iframe|source`）；`has_image` 且 `chrome_ratio < 0.4` 且非 gate（图片/图表页）；`free_len >= 120`（短句分行、导航多的正常文章）。
     5. `site_shell`：`link_ratio ≥ 0.5` 或 `link_only_ratio ≥ 0.4` 或 `chrome_ratio ≥ 0.5`；补充分支：强 chrome 短语命中且 `vis < 120`，或 `chrome_terms ≥ 3` 且 `chrome_ratio ≥ 0.3` 且 `free_len < 60`。
   - `assess_parse_quality` 返回增加 `drop: bool`；`hard_fail` / `kind` 不变（壳不是 `hard_fail`，否则会落回现有重试路径）。
   - 上述阈值/词表/函数原型是已全库校准的 v4 规则（161,731 条 0 误杀、19 fixture 通过）。判据只对 markdown 文本计算，不依赖 `media_mode`（线上与离线扫库用同一函数）。精确词表与原型函数全文由实施文档内嵌（来源 `/tmp/shell_rule_v4.md` 已校验），实施时只照抄、不新调参；若该文件丢失则按下文与实施文档内嵌内容重建，并以 277/372/0 误杀为验收目标。
2. **`news/downloader.py` HTTP 分类与只试一次**
   - `classify_http_status`：404/410 → `http_not_found`；401/403/451 → `http_blocked`；429 → `rate_limited`；其余 4xx → `http_4xx`；5xx → `http_5xx`。
   - `_download_http`：`http_not_found` / `http_blocked` 不进入 3 次重试（一次即返回）；`rate_limited` / `http_4xx` / `http_5xx` / 网络类保持现状重试。WAF 检测（`:78-126`）仍在状态分类之前，403 带 WAF 标记仍是 `waf_challenge`。
   - `_download_browser`：顺序固定——先看返回 html 是否 WAF 挑战页（现有 `looks_like_waf_challenge`）：是 → 仍 `waf_challenge`（回收 browser 重试，现状不变，不 drop）；否才看 crawl4ai 结果的 `status_code` / `redirected_status_code`：404/410 → `http_not_found`，401/403/451 → `http_blocked`（不再重试）；其余保持现状。**状态码判断必须插在 `return DownloadResponse(ok=True, html=html)`（`downloader.py:478-480`）之前**——crawl4ai 对非 2xx 不置 `success=False`，非 2xx 页面只要 html 非空就会当场返回成功、走不到状态判断；两个状态字段都要看（302→403 场景，对照 `.venv` crawl4ai models.py:342,351 字段存在）。不新增 `DownloadResponse.status_code` 字段（无用，我的建议）。
3. **`news/crawler.py` drop 语义**
   - `_parse_with_quality`：`quality.drop` 为真 → 返回 `(None, "site_shell", "Site shell (flags: <flags 逗号分隔>)")`（`gate_shell`/`error_page` 也归一到 `site_shell` error_kind，子类留在 flags/错误文本）；先于 `hard_fail` 判断。
   - `_should_escalate`：`("http", "site_shell")` 与 `("http", "http_blocked")` 为真；`http_not_found` / `rate_limited` 不升级。
   - `_handle_main_drop`（新）：设 `art.state = "dropped"`、`error` / `error_kind`；不 `_record_content_fetch_failure`、不 analyze、不 persist。
     - 新抓取（无 `task_id`）：不产生任何行。
     - 重试/backfill（有 `task_id`）：`mark_failure_completed(task_id)`；非 refetch 且该 URL 只有空正文行时，删该空正文行及其派生行（否则 `_backfill_missing_content_failures` 下轮还会捞）。
     - refetch（`refetch_article_id` 有值）：保持「失败保留原正文」，不删文章、不记 failure。
   - 入口：`_on_main_download_done`（新抓取与重试批次）、`enrich_content`（云同步与 refetch）、`_fetch_parse_item`（手动 fetch：已有异常路径，不写库，drop 时给出明确错误信息）。
   - `enrich_content`：判定 drop 时给 dict 行加 `_drop=True`，不记 failure、不写回；`sync_from_cloud`（`:2545-2575`）在 `_rows_to_newsdata` 前过滤 `_drop` 行。
   - 计数：`fetch_all` 返回字段不新增（避免破坏精确断言测试）；日志打印 dropped 数量/原因。
4. **存量清理（一次性，不写进爬虫代码）**
   - 合并并重启 `com.newsradar.daemon` 后：`pg_dump -Fc` 备份 → 用新 quality 判据扫全库非空正文取 `drop` 命中，加现有 `template_noise` 命中（实测 372 条）→ 再加空正文 VIP URL 行（实测 757 条；这一步是主人批准的一次性范围清理，不是爬虫规则）。
   - 757 空行的精确判据：`url` host 为 `wallstreetcn.com`（去 `www.`）且 path 匹配 `^/(member|premium)/articles/\d+`，且 `content` 为 NULL 或空串（`TRIM(content) = ''`）。组成：`/member/articles/` 714 + `/premium/articles/` 43（含 `wallstreetcn-hot` 的 10 条）。华尔街见闻其它 36 条普通 URL 空正文行、以及其它站点约 1.6 万条空正文行不在清理范围。
   - 删除顺序是硬性验收项：`delete_news`（`storage/postgres.py:3034-3041`）不级联派生表（`news_distilled`/`news_embeddings` 以 url 为键，`failed_tasks`/`image_origins` 无外键）。必须按 URL 显式删四张派生表（顺序：`news_distilled` → `news_embeddings` → `failed_tasks` 的 `context->>'url'` → `image_origins`）再删 `news_articles`，不得只调 `delete_news`（否则留 148+148 孤儿）；`image_origins` 有 storage_key 的 6 行删库后可顺手删本地/S3 文件（不删不影响页面）。→ 核对计数与页面。

数据流：

```
下载(HTTP) --429/5xx/网络--> 重试(现状)
   |--404/410--> http_not_found --不升级--> drop（重试任务：完成并删空行）
   |--401/403/451（非WAF）--> http_blocked --升级 browser 一次--> 仍拒绝 --> drop
   |--200--> parser --> quality：
             drop=True(site_shell) --http 升级 browser 一次--> 仍 drop --> drop
             hard_fail(三类) / empty --> 现状 parse_low_quality / parse_empty 重试+元数据行
             正常 --> 入库
```

## 4. 备选与取舍

| 方案 | 说明 | 结论 |
|---|---|---|
| **A（选定）parser 通用壳判据 + downloader 拒绝/不存在分类 + crawler drop 语义** | 通用、无站点规则；解决 200 SPA 壳、404/403 空行与重试；全库 161,731 条实证 0 误杀 | **主人已定方向**；细节为我的建议 |
| B 只加 parser 壳判据，不动 downloader | 覆盖 277/372 与未来壳；404/403 仍落元数据行+反复重试，下载阶段被拒不会 pass | 备选，不满足主人要求 |
| C 只靠下载阶段状态码 | 识别不了 200 的 SPA/站点壳（观察者网壳 227KB 比正常页还大；华尔街见闻正常 71KB vs 壳 4.3KB），且不能靠字节数/状态码区分 | 否 |
| D 把现有 `hard_fail` 全改成 drop（含 template_noise / footer_only） | 改动最小但破坏 `parse_low_quality` 重试自愈契约和既有测试；解析器临时问题会被永久丢掉 | 否 |
| 按站点/URL 白名单过滤（首轮方案，`/member|/premium/articles/`） | 针对特定站点写规则，换个站点就漏；且拦不住观察者网/掘金同类壳 | **主人已定否决** |
| 下载阶段做登录/付费重定向路径匹配 | 一般 URL 登录路径正则易误伤；壳内容判据已能兜住门控页 | 否（我的建议） |
| 存量清理用通用判据扫库，757 空行单独一次性 URL 清理 | 与原规则一致；空行无内容可判，只能一次性清 | **主人已定**（连 757 一起清） |

## 5. 技术上下文

- `news/parser/quality.py:201-247` `assess_parse_quality`（纯函数）；现有 `FOOTER_ONLY_TEXT=100`、`FOOTER_LINE_RATIO=0.6`、`_is_boilerplate_line` 等助手复用了「general boilerplate」思路但不走站点名。
- `news/parser/parser.py:120-157` readability 回退整页；`news/parser/sites/wallstreetcn.py:24-36` 无 `__SSR__` 回退整页；`news/crawler.py:387-410` `_parse_with_quality` / `_should_escalate`。
- `news/downloader.py:39` `_WAF_STATUS_CODES`；`:70-74` `classify_http_status`；`:78-126` WAF 检测；`:811-894` `_download_http`；`:435-491` `_download_browser`。
- `news/crawler.py:545-603` `fetch_all`（含 `with_content=False` 分支）；`:790-917` `_on_main_download_done` / `_resubmit_main_browser` / `_handle_main_failure`；`:934` `_finish_parsed_article`；`:1077-1200` `enrich_content`；`:1380-1412` `_record_content_fetch_failure`；`:1412-1470` `_retry_content_fetch_failures`；`:1884-1935` `_backfill_missing_content_failures`；`:2240-2265` 懒重试批次；`:2475-2620` `sync_from_cloud` / `_rows_to_newsdata`。
- `web/news.py:218-247` `_run_refetch`（抓不到正文保留原正文）；`:200-215` `_run_fetch_url`。
- `storage/postgres.py` `record_failure` / `mark_failure_completed` / `mark_failure_retried` / `delete_news` / `get_missing_content_articles`。
- 测试：`tests/test_parser_quality.py`、`tests/test_downloader_errors.py:113-133`（现有 `http_404 → http_4xx` 断言）、`tests/test_downloader_waf.py`、`tests/test_crawler_content_pipeline.py:214-256`、`tests/test_crawler_escalation.py:176-186` 与 `:255-280`、`tests/test_failure_retry.py`、`tests/test_cloud_sync.py`、`tests/parser_sites/test_framework.py`（19 个站点 fixture）。
- DB：`docker exec -i newsradar-pg psql -U newsradar -d newsradar`；daemon：`com.newsradar.daemon`。行号基于 master `3fdbbff`（已含 markdownify `3089721`）。

## 6. 边界与错误处理

| 场景 | 预期行为 |
|---|---|
| HTTP 200 但解析出站点壳（`site_shell`/`gate_shell`/`error_page`） | 升级 browser 一次；browser 仍壳 → drop，不入库、不记 failed_tasks、不蒸馏 |
| browser 直接返回壳或拒绝状态 | 先判 WAF 挑战页：是 → 现状 `waf_challenge` 重试；否且状态 401/403/451/404/410 → drop；browser 返回 html 为壳 → 解析后 drop |
| HTTP 401/403/451（非 WAF 标记） | `http_blocked`，不 3 次重试；升级 browser 一次；browser 仍拒绝 → drop |
| HTTP 404/410 | `http_not_found`，一次即返回；不升级 browser；drop |
| HTTP 429 | `rate_limited`；保持现有 3 次重试与失败落元数据行（可能恢复） |
| 403 带 WAF 挑战标记 / 412 / 503 | 现有 `waf_challenge`，升级 browser，失败保持现状；不 drop |
| 5xx / 超时 / 连接 / SSL / 代理错误 | 现状重试 + 失败元数据行；不 drop |
| `parse_empty` / `parse_low_quality`（现有三类 hard_fail） | 现状重试 + 元数据行；不 drop |
| 正常短讯（有句子）/图表页（图片豁免）/视频页（视频豁免）/`free_len ≥ 120` | 不 drop，正文照常入库 |
| 重试/backfill 遇到 drop | 任务 `mark_failure_completed`；非 refetch 且该 URL 仅空正文行 → 删空行及派生行 |
| refetch 遇到 drop | 保留库中原正文，`_run_refetch` 报「正文抓取失败,已保留原正文」（现有契约） |
| 手动 `fetch()` 遇到 drop | 抛错给 API 通知，不写库 |
| 云同步 `enrich_content` 判 drop | 行标 `_drop=True`，`sync_from_cloud` 过滤，不写 PG |
| CI `with_content=False` | 不下载 HTML，元数据行仍入库（边界）；云同步 enrich 或 backfill 时会判 drop 并清掉空行 |
| 热榜再次出现 drop 过的 URL | 无持久 drop 标记，会重新抓一次（不新增表/列的取舍）；代价是一次请求+升级 browser |
| 同一页既命中 drop 又 hard_fail | 先判 drop（实测 277 命中中 6 条同时是现有 `hard_fail`；必须用混合样例测试钉住顺序，不假设互斥） |

## 7. 风险与遗留

- 残余误杀风险：未见过的页面形态可能「无标点短句 + chrome 占比高」被误判。缓解：全库实证 0 误杀 + 19 fixture 通过；日志可观察 dropped；出问题回滚本次改动即可。
- 实施文档必须内嵌 v4 精确词表（`CHROME_RE`、`GATE_RE`、`ERROR_PAGE_RE`、`STRONG_RE`）与 `detect_site_shell` 原型；`/tmp/shell_rule_v4.md` 是临时文件，不能作为 worker 唯一来源。
- 404/403 可能短暂出现（如刚发布/反爬抖动）：403 先试 browser 一次；404 直接 drop，若站长误删又恢复，热榜再出现会重新抓取。
- 已知漏判：长 404 页、有图无 chrome 空页；本次不扩展，留待后续（有样本再加规则）。
- CI 源头不抓正文，无法在 CI 入库前丢弃；只能云同步/backfill 时清理。
- `news_articles` 无 noise/drop 列，drop 结果只体现在日志与任务状态。
- 存量数量会随抓取继续变化（调查时为 111+757 → 写稿时 113+747/860+10）；执行清理时以当场扫描结果为准，不写死 ID 列表。
- 实施时定：新增质量指标的内部助手名/拆分；`_handle_main_drop` 删除空正文行及派生行的具体存储函数（复用现有 `delete_news` + 按 URL 清派生，或新增一个最小 helper）；测试文件内的 fixture 组织。
- 规则原型文件在 `/tmp/shell_rule_v4.md`（临时文件，配额清理可能丢失）；实施文档必须内嵌完整词表与判据，不依赖该路径。

## 8. 验证与验收要点

1. 单测（新增/更新）：
   - `quality`：`site_shell`/`gate_shell`/`error_page` 正例与豁免负例（短讯、图表页、视频页、`free_len≥120`、有句子的导航多页）；`drop` 布尔值与 `hard_fail` 互不干扰。
   - `downloader`：404/410 → `http_not_found` 只请求 1 次；401/403/451 → `http_blocked` 只 1 次；429 → `rate_limited` 仍 3 次；WAF 403 仍 `waf_challenge`；browser 通道状态码映射。
   - `crawler`：新抓取 drop 不 persist / 不 record_failure / 不写 derived；HTTP 壳升级 browser 一次后 drop；browser 壳直接 drop；重试任务 drop → 任务 completed 且空行删除；refetch 保留原正文；`enrich_content` drop 标 `_drop` 且云同步过滤；现有重试/失败/`parse_empty`/`parse_low_quality` 契约测试不变。
   - 更新 `tests/test_downloader_errors.py:113-133` 对 404 的预期（新分类 + 1 次）。
2. 全量测试：`uv run pytest -q` 全绿。
3. 全库扫描（清理前）：以合并日当场扫描结果为准——新判据 + 现有 `template_noise` 的命中集合（设计时 277+95=372 条，独立复扫 270/161,760 已因重抓漂移；来源分布 guancha / wallstreetcn / juejin 一致）；19 fixture 零误杀；正常对照样本（人民网 563038、观察者网正常文章、华尔街见闻正常文章 `3788884`、东方财富短快讯、财联社纯图片、澎湃视频）不命中。
4. 合并并重启 `com.newsradar.daemon` 后清理：
   - 备份就绪；按 §3.4 删除顺序删可判定噪音行（合并日当场扫描所得，约 372 条）+ VIP 空正文行（合并日按 §3.4 精确判据重扫，设计时 757 条）及四张派生表；
   - 查库：两集合零残留、派生行无孤儿；`/news/646182` 返回 404；hot-news 计数相应减少；
   - 手动 `POST /api/news/{id}/refetch` 或 `fetch()` 一个会员 URL：返回失败且不新增行；
   - 下一轮抓取日志出现 `[Crawler] Dropped`，无新增壳行/空行；其它文章未受影响。
5. PR 评审 bot 通过，经主人批准后合并。
6. 清理后重建对照：对同一份正常对照样本（§8.3）与 19 fixture 复跑 `detect_site_shell` 全为 False；对目前热榜新抓一轮，日志无 `[Crawler] Dropped` 误报正常文章。
