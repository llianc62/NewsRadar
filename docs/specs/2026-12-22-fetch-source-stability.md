# NewsRadar 抓取源稳定性治理设计文档（item 75）

- 日期：2026-12-22
- 对应 Item：[NewsRadar 抓取源稳定性治理（WAF 挑战 / SSL EOF / 代理超时）](item:75)
- 状态：设计稿，待 CTO 评审与主人批准
- 关联文档：`docs/specs/2026-12-21-downloader-refactor.md`（item 73，下载器统一抽象与抓取管线重构）

## 1. 背景与痛点

2026-12-21 排查 `http://127.0.0.1:8000/news/445471` 丢图时，梳理出抓取源层面的稳定性问题。item 73 完成了下载器统一抽象（`Downloader`/`Fetcher`/Parser/Storage/Crawler 五角色、WorkerPool、WAF lane），但源站失败仍缺分类、缺观测、缺针对性处置：

1. **WAF 域名靠手工维护**：`_WAF_DOMAINS = {"xueqiu.com", "huxiu.com", "juejin.cn", "36kr.com"}` 同时出现在 `news/downloader.py:31` 与 `news/crawler.py:106`；新遇到 WAF 站只能改代码加域名。`resolve_channel(url, kind="html")` 静态按域名选 browser lane，不会从 HTTP 响应学习。
2. **失败判定不清**：WAF 常以 200 返回挑战页、验证页或固定垃圾文本；现有 `_looks_like_waf_challenge` 只在 browser lane 内检查（`news/downloader.py:318-321`），HTTP 路径拿到 200 就放心交给 parser。parser 失败则只记为泛化 `No content extracted`。
3. **错误只有原始字符串**：`failed_tasks.context.error` 存 `str(exception)`；无稳定 `error_kind`，无法直接按错误类型聚合。不同代码路径错误措辞不一（requests 包装字符串、页面 WAF 文本、解析失败）。
4. ~~源级（feed）失败不可见~~（主人判定不在本轮范围，见非目标）：RSS/NewsNow 源接口获取失败的日志与返回行为保持不变，不进入统计。
5. **SSL EOF 无针对性重试**：`news/downloader.py:599-632` 对任何 `requests.RequestException` 原样复用同一 `Session`（keep-alive 连接池）重试 3 次；近 7 天 `content_fetch` 有 167 条 SSL EOF（www.cls.cn 127，image.cls.cn、界面等其余），`www.cls.cn` 间歇性失败。
6. **代理超时**：近 7 天 proxy 类失败 259 条（证监会 173、少数派 23、环球时报 18 等）。实测 `http://www.csrc.gov.cn/csrc/c100028/c7673660/content.shtml` 直连 301 跟到 200 仅 0.17s，经 `127.0.0.1:7890` 代理 12s 超时；根因是全局代理环境变量被 requests 继承。
7. **backfill 掩盖首次失败**：`_backfill_missing_content_failures`（`news/crawler.py:1589-1646`）给无任务记录的缺正文文章补建 `content_fetch` pending 任务，context 固定写 `"backfill: content missing"`。PR #19 修复 F2 前 `_persist_settled` 假阳性导致同一批 ~90 个财联社 URL 连续 4 天每小时被 backfill 一次（7 天 6622 条），掩盖了真实失败；修复后空转已停止，但需要把“缺正文补录”作为独立类别显式记录，并在统计中可区分。
8. **虎嗅 WAF 成本高且缺量化**：日志中 `crawl4ai WAF challenge` 累计 10624 行，全部来自 www.huxiu.com；近 7 天 WAF 类 `content_fetch` 失败 2181 条（虎嗅 2076、36氪 105）。当前每个 URL 立即重试最多 3 次且每次回收重建 browser（`news/downloader.py:269-316`），lane 最小间隔 3s + 0–1s 抖动；24 小时虎嗅 413 篇中 411 篇最终有正文，说明多数是重试兜住，但 browser 回收和请求噪音很大，且没有稳定的失败分类统计来判断是否需要降频。

## 2. 目标 / 非目标 / anti-goals

### 目标

1. **HTTP → browser 按需升级（主人已定 A 方案）**：HTML 请求默认走 HTTP；当 HTTP 响应可确定是 WAF 挑战，或下载成功但 parser 无法产出合格正文时，自动升级到 browser lane 重新下载并解析。只有 WAF 硬信号会把整个 host 记为 browser-first；`parse_empty` 只升级当前 URL，不改变 host 路由（主人已定）。
2. **WAF 域名列表保留但不强制维护（主人已定）**：保留现有 WAF 域名集合作为“初始 browser-first 提示”，已知 WAF 站仍直接走 browser、不付 HTTP 探测成本；未列入集合的 WAF 站由失败学习自动进入 browser-first，不需要手工维护。
3. **先内置最小质量判据（主人已定）**：本轮以“解析返回 `None` 或正文为空”加 WAF 挑战硬信号作为失败判据；更完整的文章质量门留给 item 74 替换接入。
4. **错误分类与可观测统计**：内容下载与图片下载失败都有稳定 `error_kind` 写入 `failed_tasks.context`；提供 CLI 聚合查询各失败源错误类型与占比；不新建独立统计表（我的建议，见 §4）。统计范围限定内容 `content_fetch` 与图片 `image_download` 任务行；RSS/NewsNow 源接口失败不在本轮（主人已定）。
5. **SSL EOF 与代理超时处置**：SSL 错误换新连接重试；可配置 `proxy_bypass_hosts` 直连列表（默认含 `csrc.gov.cn`）。
6. **虎嗅等 WAF 站降频策略（主人已定本轮不改限速）**：保持每域名并发 1、最小间隔 3s + 0–1s 抖动、`max_retry=3` 与小时级退避不变；本轮只补 WAF 失败统计与观测，不调间隔、不做自适应降频；用统计结果决定后续是否调整。
7. **backfill 不再掩盖首次失败**：首次失败必须带分类入 `failed_tasks`；backfill 只补真正无任务记录的孤儿，写独立 `error_kind="backfill_missing"`，重试失败时更新为真实错误类型。

### 非目标

- 不做 item 74 的完整解析质量门、站点 parser 覆盖、丢图与脏 URL 修复（本设计只预留最小判据与替换点）。
- 不做 WAF 反检测技术升级（浏览器指纹、验证码破解、代理池）。
- 不改 item 73 已定的五角色命名、数据结构（继续用 `NewsItem`）、Storage 唯一键、图片 lazy pipeline。
- 不新建按天聚合统计表、不建 Dashboard/Web 页面。
- 不改 RSS 抓取主流程架构，不改 `SourceRunner` 并行模型与配置顺序合并语义；不记录 RSS/NewsNow 源接口（feed）失败，不改 `fetch_items`/`fetch_feed`/`fetch_data` 返回与 Fetcher/SourceRunner 行为（主人已定，源接口失败换 browser 不合理，且超出本次文章抓取稳定性范围）。

### Anti-goals（即使技术上跑通也算失败）

- 任何 WAF/垃圾页面被当作正常正文写入 `news_articles.content`。
- 大量普通 HTTP 站点被误判升级到 browser，导致抓取耗时、CPU、内存明显回退。
- 虎嗅已能成功的正文抓取量因本轮路由或升级改动明显下降（比如 24 小时成功篇数显著低于当前水平）。
- 404、代理认证失败、明确 TLS 配置错误等确定性失败被送进 browser 掩盖。
- 统计口径仍需人工对原始 error 字符串写正则才能得到错误类型与占比。
- 新增 `proxy_bypass_hosts` 后非目标站点意外脱离代理导致连通性回退。

## 3. 总体技术结构

### 3.1 角色与职责（保持 item 73 五角色）

| 角色 | 本设计中的职责 |
|------|----------------|
| Fetcher（RSS/NewsNow） | 本设计不改：仍按原接口返回条目与日志行为，不记录 feed 级失败（主人已定）。 |
| Downloader | 纯下载：`DownloadRequest.type`（`auto`/`http`/`browser`）决定路径；HTTP 路径负责 WAF 硬信号检测、异常分类、SSL 新连接重试、proxy bypass；browser lane 保留按域名独立队列与现有 3s 限速。 |
| Parser（经 Crawler 调用） | 输出解析结果；Crawler 对其做最小质量判据（result 非 None 且 markdown 非空）。 |
| Storage（PostgreSQL） | `failed_tasks.context` 增加 `error_kind`；CLI 聚合查询走只读 SQL（不建新表、不改 Fetcher 表结构）。 |
| Crawler（编排） | 持有共享 `HostChannelPolicy`；统一实现 HTTP→browser 升级的解析判定；三条 HTML 下载路径（主批次、`enrich_content`、`_fetch_parse_item`）共用同一升级语义；记录失败分类。 |

### 3.2 一条文章 URL 的处理流程

```mermaid
flowchart TD
  A["文章 URL"] --> B{"HostChannelPolicy browser first?"}
  B -- yes --> C["browser lane 下载"]
  B -- no --> D["HTTP 下载"]
  D --> E{"响应成功且无 WAF 硬信号?"}
  E -- no --> F{"可升级?"}
  F -- yes --> G["升级 browser"]
  G --> C
  F -- no --> H["记录 error_kind 失败"]
  E -- yes --> I["parser 解析与最小质量判据"]
  I --> J{"质量通过?"}
  J -- yes --> K["analyze 后即时 persist"]
  J -- no --> G
  C --> L{"browser 响应成功?"}
  L -- yes --> M["parser 解析与最小质量判据"]
  L -- no --> H
  M --> N{"质量通过?"}
  N -- yes --> K
  N -- no --> H
```

要点：

- `HostChannelPolicy` 的静态种子集合 = 保留的 WAF 域名（默认仍是 `{"xueqiu.com", "huxiu.com", "juejin.cn", "36kr.com"}`）；匹配规则保持现状：URL 去 `www.` 后的 hostname **精确匹配**种子，不扩子域（`m.example.com` 不因 `example.com` 在种子而命中；如需扩子域另议并同时 canonical lane key）。种子 host 永远 browser-first，不因失败或超时降级。
- 自动学习条目：任何路径（HTTP 或 browser、主批次/重试/enrich/单 URL grab）出现 **WAF 硬信号**（`error_kind="waf_challenge"`，见 §5.2）时都调用 `mark_browser_first(host)` 记录并保持该 host 为 browser-first。学习是**进程内粘性**（不设 TTL、不落库）：daemon 重启后重新学习一次；避免 TTL 到期时整批同 host 并发 HTTP 探测再次撞 WAF。`parse_empty` 只在当前 URL 上升级一次 browser，**不写 host 学习条目**，避免短讯/公告页把整域名误标。
- 若自动学习的 host 触发 `browser_start_failed`（browser lane 启动失败），调用 `clear_browser_first(host)` 清除该 host 的学习条目，下一次请求回到 HTTP 探测；静态种子域名不清除（下次仍按 browser-first，启动失败照实记录）。
- 初始走 HTTP 的路径在以下任一情况升级 browser：
  1. HTTP 响应被判定为 WAF 硬信号（`error_kind="waf_challenge"`，含非 2xx 状态/响应头/Cookie/body 特征）；
  2. HTTP 响应为 2xx 且 Downloader 返回 `ok=True`，但 parser 返回 `None`/正文为空（最小质量判据失败，`error_kind="parse_empty"`，仅升级当前 URL）。
- browser 路径收到 `waf_challenge` 时同样调用 `mark_browser_first(host)`（静态种子不变，学习/已学 host 保持 browser-first），不再升级。学习条目键与 lane key 一致：URL hostname 转小写、去掉一个前导 `www.`。
- 以下失败**不升级** browser：`ssl_eof`/`ssl_error`、`proxy_error`、`timeout`、`connection_error`、非 WAF 的 `http_4xx`/`http_5xx`、`invalid_url`、`stopped`、`browser_start_failed`。
- 初始就是 browser-first（静态种子或已学习）的请求失败后不回退 HTTP。
- browser 路径下载后的内容同样过最小质量判据；失败直接记失败（不再二次升级）。
- 图片 `kind="image"` 永远走 HTTP，不参与 policy 与升级。

### 3.3 失败记录与观测数据流

```mermaid
flowchart LR
  A["Downloader / Crawler 结果"] --> B["error_kind 分类"]
  B --> C1["内容失败 failed_tasks content_fetch"]
  B --> C3["图片失败 failed_tasks image_download"]
  C1 --> D["CLI fetch-stats 聚合"]
  C3 --> D
  D --> E["各源错误类型计数与占比"]
```

## 4. 备选与取舍

### 4.1 HTTP 与 browser 联动

| 方案 | 做法 | 代价 | 结论 |
|------|------|------|------|
| A Crawler 层两段式（主人已定） | Downloader 按 type 纯下载；Crawler 解析后用 parser 质量结果作为升级判据；Downloader 提供 WAF 硬信号分类 | 三条 HTML 路径都要接同一 helper；WAF 站首次多一次 HTTP 探测 | **选定**：判据与产品口径一致，能覆盖 200 固定垃圾页，不需要手工域名表 |
| B Downloader 内部启发式升级 | HTTP 200 后在 Downloader 内看状态码/特征/长度自动换 lane | 看不到 parser 结果，长垃圾页/固定页漏判；要把 parser 回调塞进 Downloader，耦合 | 否决 |
| C 仅保留静态域名表 + 统计 | 不改路由，只加分类统计与降频 | 新 WAF 站永远需人工加域名，不满足主人诉求 | 否决 |

关于“保留 WAF 域名”：主人明确可以保留。保留为 `HostChannelPolicy` 的静态种子（browser-first 初始提示），不再作为自动升级的唯一依据；未列入名单的新 WAF 站由 §5.3 自动学习。

### 4.2 失败统计载体

| 方案 | 做法 | 代价 | 建议 |
|------|------|------|------|
| 复用 `failed_tasks` + `error_kind` + CLI（我的建议） | 失败任务行都写 `failed_tasks`（仅 `content_fetch`/`image_download`），聚合查询直接 SQL group by | 只保留 `failure_retention_days`（7 天）；没有成功次数口径，只有失败计数/占比 | **建议采用**，响应主人“统计失败记录有什么用”的质疑；不建新表 |
| 新建按天聚合统计表 `fetch_metrics` | 周期末 upsert 成功/失败计数，按天/源/host/error_kind | 需要线程安全计数、flush、清理、迁移；当前 Done means 只要求错误类型与占比 | 不采用；若以后要长期趋势再加 |

### 4.3 关键取舍汇总

- 最小质量判据（主人已定先内置）：parser 返回 `None` 或 `(result.get("markdown") or "").strip()==""` 判失败；不设额外长度阈值（`HtmlParser._markdown_has_content` 已有“文本 >50 字符或含图片”规则，item 74 之后替换为完整质量门）。`parse_empty` 只升级当前 URL，不写 host 学习条目（主人已定）。
- WAF 挑战硬信号在 Downloader 统一识别（HTTP 与 browser 共用）；语义质量在 Crawler 判定。只有硬信号写入 host 学习状态。
- WAF 限速本轮保持 3s + 0–1s 抖动、`max_retry=3` 与现有回收/退避逻辑不变（主人已定先只做统计观察，不改 3 秒，不做自适应间隔）。
- 自动学习的 host 遇到 `browser_start_failed` 时清除学习条目，下一次回 HTTP 探测；静态种子域名不清除（主人已定）。
- WAF 种子域名匹配保持现状的“去 `www.` 后精确匹配”，不扩子域；学习条目与 browser lane 均按同一个去 `www.` 的 hostname 键，保证同 host 共用一个 lane 与一份限速。

## 5. 详细设计

### 5.1 统一错误分类 `error_kind`

稳定取值（字符串常量，建议集中在 `news/downloader.py` 或 `utils.py` 一处定义，供 downloader/crawler 共用）：

| error_kind | 触发 |
|------------|------|
| `waf_challenge` | HTTP 或 browser 响应被判定为 WAF 挑战（状态码/响应头/Cookie/body 特征，或 browser lane 现有 `_looks_like_waf_challenge`）；HTTP 2xx 挑战页也返回 `ok=False`、`error_kind="waf_challenge"` |
| `ssl_eof` | `requests.exceptions.SSLError` 且异常文本含 `EOF`/`UNEXPECTED_EOF`/`SSLEOFError` |
| `ssl_error` | 其他 `requests.exceptions.SSLError`（含证书校验失败） |
| `proxy_error` | `requests.exceptions.ProxyError` 或代理连接失败（`Unable to connect to proxy` 等） |
| `timeout` | `requests.exceptions.Timeout`（ConnectTimeout/ReadTimeout） |
| `connection_error` | `requests.exceptions.ConnectionError`（非 SSL/非 proxy） |
| `http_4xx` / `http_5xx` | HTTP 状态码错误（非 WAF）；error 文本保留状态码 |
| `parse_empty` | 下载成功但 parser 返回 `None` 或 markdown 为空（正文最小质量判据） |
| `browser_error` | browser lane 导航失败/超时/`arun` 异常等非挑战失败 |
| `browser_start_failed` | browser lane 启动失败 |
| `persist_failed` | persist 未写入正文或抛异常 |
| `image_save_failed` | 图片下载成功但保存失败（`_save_image_response` 三试皆败） |
| `invalid_url` | URL 非法 |
| `backfill_missing` | backfill 为无任务记录缺正文文章补建任务时的标记 |
| `stopped` | stop 中断 |
| `unknown` | 无法归类 |

分类顺序（异常必须按类型判断，不靠字符串推断）：`ProxyError` 先于 `SSLError`/`ConnectionError`；`Timeout` 先于 `ConnectionError`；SSL EOF 文本仅用于区分 `ssl_eof` 与 `ssl_error`。

接口变化：

- `DownloadResponse` 增加 `error_kind: str = ""`。`DownloadResponse.ok=False`、`error="stopped"` 的既有精确文案必须保留（`news/crawler.py:711,910` 按 `resp.error == "stopped"` 判定停止），`error_kind` 仅作补充。
- `DownloadRequest` 增加 `type: str = "auto"`，取值 `"auto" | "http" | "browser"`。
- `Downloader._download_http` 捕获异常时同时产出 `error_kind`；WAF 检测在 `resp.raise_for_status()` 之前/替代它执行：非 2xx 且 body/headers/Cookie 命中 WAF 特征时返回 `ok=False, error_kind="waf_challenge"`；2xx 且 `kind=="html"` 且 body/headers/Cookie 命中 WAF 特征时同样返回 `ok=False, error_kind="waf_challenge"`（不把挑战页当成功 HTML 交给 parser）；否则按状态码返回 `http_4xx`/`http_5xx`。WAF 特征响应不进入 2s/4s 间隔的原地重试（直接交由 Crawler 升级 browser），避免继续撞 WAF。`kind=="image"` 不做 WAF 状态/头/body 检查，保持现有图片响应处理（测试 fake response 无 `.status_code`/`.cookies`）。
- `failed_tasks.context` 增加 `error_kind` 字段：
  - `_record_content_fetch_failure(item, error, error_kind)`；
  - `_handle_main_failure(batch, art, error, error_kind, is_retry)`；
  - `PostgreSQL.mark_failure_retried(task_id, error="", error_kind="")` 在同一 JSONB merge 中写入 `error` 与 `error_kind`；当 `error_kind==""`（例如 distill 重试的既有调用）时只更新 `error`，不覆盖已有 `error_kind`；
  - backfill 补建时写入 `error_kind="backfill_missing"`；
  - `persist` 失败统计口径：普通批次（task_id=None）`persist` 抛异常或 `_persist_settled` 回读为未写入时，调用 `_record_content_fetch_failure(item, error, "persist_failed")`；重试批次仅在 `_persist_settled` 回读为未写入时按既有路径 `mark_failure_retried(..., error, "persist_failed")` 处理；重试批次 `persist` 抛异常保持既有“任务 pending、不消耗重试次数”语义（与 `test_retry_persist_failure_keeps_task_pending` 对齐），不写失败记录。
- 单 URL 抓取入口 `_fetch_parse_item`（`fetch`/`fetch_with_local_images`/`cli grab-one`）失败仍抛普通 `Exception`（现有文案“无法提取页面正文内容”等）给调用方，不写 `failed_tasks`；可附带 error 文本/kind，但不改变异常类型与 CLI 退出语义。

### 5.2 WAF 硬信号识别（Downloader 统一）

在 `news/downloader.py` 内收敛现有 `_WAF_CHALLENGE_SIGNS` 与新增判断，统一函数 `looks_like_waf_response(status, headers, body) -> bool`。判据收紧为**强组合条件**，避免正常文章正文提到“滑动验证”等词或普通 CDN Cookie 被误判：

- 认识现有挑战标记（`aliyun_waf_aa`、`aliyunCaptcha`、`滑动验证`、`Access Verification`、`slide to complete`、`__waf_verification_challenge`、`正在进行安全检测`），但**不单独以正文出现这些词判定**：2xx 响应须同时满足“页体看起来是挑战页”——去掉 `<script>`/`<style>`/标签后的可见文本极短（如 < 200 字符）或只剩验证提示，或 `<title>`/`<meta>`/挑战脚本本身命中强标记。普通文章带正文且提到这些词不判 WAF。
- 非 2xx 响应：仅当状态属于常见 WAF 状态（403/412/429/503 等）**且**同时有挑战 body 特征或 anti-bot Cookie/响应头组合时才判 `waf_challenge`；无这些组合的 403/404/429 归 `http_4xx`/`http_5xx`，不升级 browser。`acw_tc` 是阿里 CDN 常见 Cookie，**只作辅助，不得单独作为 WAF 信号**；`acw_sc__v2` 等类似 Cookie 也需与挑战 body/头组合，不做单信号。
- 2xx 响应判为 WAF 时 `Downloader` 返回 `ok=False, error="WAF challenge detected", error_kind="waf_challenge"`，不把挑战页交给 parser；`kind=="image"` 跳过全部 WAF 检查。
- 必须保留负例：正文出现“滑动验证”的普通文章 → 正常 HTTP；仅带 `acw_tc` Cookie 的 429 → `http_4xx` 不升级；短但含文章正文/图片的稿件（item 66 短图稿）→ 正常。
- `_WafLane._download_browser` 的成功 HTML 判定沿用同一 WAF 信号函数；browser 收到挑战页返回 `ok=False, error="WAF challenge detected", error_kind="waf_challenge"`；空 html 仍保持现有 `"WAF challenge detected"` 错误文本；`result.success=False` 或 `arun` 异常归 `browser_error`，启动失败仍 `browser_start_failed` 与 `"browser lane start failed: <err>"` 文案。
- HTTP 收集 WAF 响应特征时只读取一次 `resp.text`，非 WAF 时原样作为 `html` 返回。

### 5.3 HostChannelPolicy 与升级编排

新增 `HostChannelPolicy`（建议放 `news/downloader.py`，与路由逻辑同文件）：

- 构造参数：`seed_domains`（默认 `_WAF_DOMAINS`）。无 TTL/时钟参数：学习是进程内粘性的（见 §3.2/§10）。
- host 规范化：`host = hostname.lower()` 去掉一个前导 `www.`；所有方法（种子匹配、学习集合、lane key）都用同一个规范化结果。种子匹配为**精确相等**，不做子域后缀匹配；学习集合也用完整规范化 hostname（如 `m.example.com` 与 `example.com` 是两个 host），保证同一 host 只建一条 lane、一份限速。
- 方法：
  - `is_browser_first(url_or_host: str) -> bool`：规范化 host 在种子集合或学习集合中为 True。
  - `mark_browser_first(url_or_host: str) -> None`：把规范化 host 加入学习集合（静态种子也在集合外仍为 browser-first）；幂等。
  - `clear_browser_first(url_or_host: str) -> None`：从学习集合移除；静态种子不受影响（仍为 browser-first）。
  - `lane_key(url_or_host: str) -> str`：返回规范化 host；Downloader 的 browser lane 字典必须以 `lane_key` 为键（沿用现有 `_waf_domain_name` 去 `www.` 语义）。
- 共享方式：daemon 进程内共享一个实例（由 `main.py` 的 `NewsRadarDaemon` 创建并传给每轮新建的 `Crawler`：`_crawl_job`、`_sync_job`、`_image_update_job`，以及长驻 Web 的 `crawler` 和 `batch_crawler`），学习结果跨小时周期与跨 `Crawl`/`Sync`/Web 生效；`Crawler(..., host_policy=None)` 未注入时自行创建（测试/CLI 单进程行为一致）。`Downloader` 优先持有传入的 `host_policy`；同时传 `waf_domains` 与 `host_policy` 时以 `host_policy` 为准（`waf_domains` 忽略）；仅传 `waf_domains` 时用它作为种子创建内部 policy（兼容既有测试）。`cli grab` 每次进程新建 policy，按种子+本进程学习工作。
- 路由契约：
  - `Downloader.resolve_channel(url, kind="html", requested="auto") -> "browser" | "http"`：
    - `kind != "html"` 永远 `"http"`；
    - `requested == "http"` → `"http"`；
    - `requested == "browser"` → `"browser"`；
    - `requested == "auto"` → 按 `host_policy.is_browser_first(url)` 返回。
  - Crawler 不依赖 `Downloader.resolve_channel`（测试 fake downloader 可能只有 `submit()`）：Crawler 直接用注入的共享 `host_policy.is_browser_first(url)`（或模块 helper）解析初始显式 type；`Downloader.resolve_channel` 保留给 `type="auto"` 与兼容调用。
- 升级协议（Crawler 统一实现，三处入口共用语义；**写死顺序，避免死锁与假失败行**）：
  - **type 归属**：`_MainArticle.__slots__` 增加 `type`；Crawler 提交前解析出显式 `"http"` 或 `"browser"` 并记录（主批次 `art.type`，enrich 用回调闭包/局部状态），以该显式值构造 `DownloadRequest`；之后只看记录的 `type=="http"` 判断是否可升级，不依赖 `DownloadResponse` 回传。只有 `type=="http"` 才可能升级；`type=="browser"` 永不二次升级。
  - **判定先于一切失败副作用**：`_on_main_download_done` 拿到 resp 后，先检查 `waf_challenge`；若 `resp.ok` 则先解析并做最小质量判据，若 `parse_empty` 再判升级。命中升级条件时立即进入重提交协议，**不得**调用 `_handle_main_failure`、不得 persist 空正文元数据、不得调用 `mark_failure_retried`。只有不可升级的最终失败才走现有失败记录路径（并带 `error_kind`）。否则升级后的成功文章仍会先留下 pending 失败行；若旧任务已达 max_retry 被 `mark_failure_retried` 标 `failed`，后续 `mark_failure_completed` 的 `WHERE status='pending'` 不会生效，任务永久卡住。
  - **重提交五步（主批次与 enrich 都按此顺序）**：
    1. 在 `batch.cond`（或 enrich 的 `cond`）内检查 `cancelled`/`_stopping()`：若已取消/停止，把状态置 `stopped`（或不处理），不提交新请求，直接走 finally 递减当前回调的 pending。
    2. 仍在 cond 内：若 `error_kind=="waf_challenge"` 调用 `host_policy.mark_browser_first(url)`；设置 `art.type="browser"`、`art.state="wait"`、`batch.pending += 1`。
    3. 释放 cond（及所有 batch 锁）后再调用 `downloader.submit(DownloadRequest(..., type="browser"))`；若 submit 抛异常，构造一个已 set_result 的失败 `Future`（带 error/error_kind）继续走回调。
    4. 给该 future `add_done_callback` 同一个回调函数（browser 结果由 `art.type=="browser"` 识别为终态）。
    5. 当前回调的 `finally` 仍执行一次 `batch.pending -= 1`；嵌套时 pending 走 `1 → 2 → 1 → 0`。因为 `Future.add_done_callback` 对已完成 future 会同步内联执行回调（stopped/非法 URL/lane 启动失败/测试 fake），绝不能持锁 submit——`batch.lock` 是不可重入 `threading.Lock`，持锁会直接死锁；释放锁后即使回调同步执行也安全。
  - **browser 初始路径失败**：`waf_challenge` 仍调用 `mark_browser_first` 保持学习；`browser_start_failed` 时若该 host 在学习集合中调用 `clear_browser_first`；然后走失败记录路径。
  - `enrich_content`：除同一协议外，回调入口与重新提交前都要检查 `state["cancelled"]` 与 `_stopping()`（现仅入口检查），成功后照常回写 dict/NewsItem。
  - `_fetch_parse_item`（`fetch`/`fetch_with_local_images`/`cli grab-one`）：同步循环实现同一判定（初始 type → 下载 → 解析/最小质量 → 按条件升级 browser → 最终失败抛普通 `Exception`）；`parse_empty` 升级失败后抛出异常属于行为变化（以前空 markdown 可能返回空正文 item），列入 §6 变更表。
  - 三处共用局部 helper 表达“初始 type / 是否需要升级 / 最小质量判据”，函数签名实施时定。
  - 测试要求：主批次必须有“已完成 future 同步内联回调”的 fake 用例，断言升级后无死锁、pending 计数 1→2→1→0、且升级路径不产生失败记录/失败 persist。
- 学习边界（显式已知限制）：同一未知 host 的首批并发请求可能都先走 HTTP（主批次一次性 submit 全部文章），首轮会多付一批 HTTP 请求，之后该 host 进入 browser-first 粘性学习；保留的静态 WAF 域名集合已覆盖当前已知的虎嗅/雪球/掘金/36氪，不受影响。本轮不做 host 级 single-flight 探针门（粘性学习已消除 TTL 到期后的每小时批量重探）。
- 对不知名且只返回“可被最小判据解析”的静默 WAF host，不在本设计自动学习范围（见 §10）。

### 5.4 最小质量判据（item 74 的替换点）

- 统一在 Crawler 下载路径中对 parser 结果判：
  - `result is None` → 失败，`error_kind="parse_empty"`；
  - `(result.get("markdown") or "").strip() == ""` → 失败，`error_kind="parse_empty"`；
  - 其余通过并沿用现有 `_apply_parse_result`。
- 不新增长度阈值；保留 `HtmlParser._markdown_has_content` 现有“文本 >50 字符或含图片”规则（item 66 修复的短图稿不得回退）。站点 parser 均不覆写 `parse`，由 `HtmlParser.parse` 统一执行现有检查；`markdown` 为空分支是防御性兜底。`_fetch_parse_item` 中 `parse` 结果 markdown 为空从“可能返回空正文 item”变为“升级 browser 失败后抛异常”，列入 §6 行为变化。
- `parse_empty` 导致的 browser 升级只作用于当前 URL，不写 host 学习条目（见 §3.2、§5.3）。因此金十/法布财经等天生短文的页面即便某次解析为空，也只会让该 URL 多一次 browser 尝试，不会把整个域名切到 browser。
- 与 item 74 的接缝：实施时把最小判据写成 Crawler 内单一入口，例如 `validate_parsed_result(result) -> bool`（或 `assess_content_quality(...)`），item 74 完成后替换实现即可，不改升级流程。

### 5.5 虎嗅等 WAF 站策略（本轮只观测不改限速，主人已定）

- 浏览器 lane 保留每域名独立队列/worker/事件循环/`AsyncWebCrawler`，同域名并发 1，不同域名并行；`kind="image"` 永不走 browser。
- 最小请求间隔保持现状：`waf_request_interval` 默认 3 秒 + 0–1 秒随机抖动（现有 `_throttle`）；`max_retry` 默认 3、每次挑战后回收重建 browser 的现有行为不变；失败进入现有 `failed_tasks` 小时级退避重试（`retry_backoff_base_minutes=60`，`60×2^retry_times` 分钟）。本轮不调整默认值、不做自适应间隔。
- 静态 WAF 域名集合保留为 browser-first 种子；自动学习的 host 同样走上述 lane 与限速；挑战失败 `mark_failure_retried` 写入 `error_kind="waf_challenge"`。
- 观测指标（本轮新增）：CLI 可按 source/host/error_kind 看 WAF 失败数与占比；成功面用既有文章数据核对（如 24 小时虎嗅有正文篇数不下降）。上线后先收集一段时间的 WAF 占比数据，再由主人决定是否调整 `waf_request_interval` 或引入自适应降频。

### 5.6 SSL EOF 与代理超时处置

- **SSL EOF**：`Downloader._download_http` 识别 `error_kind=="ssl_eof"`（`SSLError` 且文本含 EOF/UNEXPECTED_EOF/SSLEOFError）后，下一次尝试不使用可能已损坏的 keep-alive 池连接，而是新建一次性 `requests.Session`（复用与本次请求相同的 headers/encoding hook/proxy/direct 配置）发请求，用后关闭；保留总共 3 次尝试与现有 2s/4s 退避，仅 SSL 新连接重试额外加 0–1s 随机抖动（经 `_wait` 可被 stop 打断）。`error_kind="ssl_eof"` 记录到失败上下文。不升级 browser。
- 其他 `ssl_error`（含证书校验失败）不换新 session 重试，按现有异常分类与重试路径处理（证书错误换连接无意义）；`proxy_error`/`timeout` 不升级 browser。
- **proxy bypass**：
  - 新增配置 `crawler.proxy_bypass_hosts`（列表，默认 `["csrc.gov.cn"]`；`config.py` 白名单、`config/config.yaml`、`config/README.md` 同步）。加载时规范化：strip、小写、去掉 scheme/path/端口和前导 `www.`；空项/非法项忽略。`trust_env=False` 的完整副作用是同时忽略所有环境代理（`HTTP(S)_PROXY`、`ALL_PROXY`）、`NO_PROXY`、`REQUESTS_CA_BUNDLE`、`CURL_CA_BUNDLE`、`.netrc` 与证书环境变量；默认名单仅限确需直连的国内站，README 写明副作用。
  - 匹配规则：URL 规范化 hostname 等于列表项或其子域名（`host == d or host.endswith("." + d)`）；列表项已在加载时去 `www.`。
  - `Downloader` 维护普通 `requests.Session`（继承环境代理）与直连 `requests.Session(trust_env=False)` 两个池；命中 bypass 的 URL 用直连 session（同样 headers/hook/传图片内容逻辑）；`close()` 关闭两者。本次 bypass 只作用于 Downloader 的 HTTP 路径（文章与图片下载）；RSS/NewsNow 源接口不改。
  - 分类：走代理时的连接/超时错误仍归 `proxy_error`/`timeout`，便于统计验证直连是否消除了 csrc 的代理超时。

### 5.7 失败统计与 CLI 查询（仅内容/图片任务行）

- RSS/NewsNow 源接口（feed）失败保持原日志与返回行为，不写 `failed_tasks`、不改 Fetcher/SourceRunner、不纳入统计（主人已定，见非目标）。
- 统计对象仅为 `failed_tasks` 里的 `content_fetch` 与 `image_download` 任务行（按 URL 任务计数，非周期事件）。
- 图片失败：`_on_image_download_done` 的 result 增加 `error_kind`（下载失败透传 `resp.error_kind`，保存失败记 `image_save_failed`）；批次末到期任务 `mark_failure_retried(task_id, error=..., error_kind=...)`，新任务 `record_failure` 的 context 补写 `error` 与 `error_kind`。图片 context 无 source 字段，CLI 展示为 host（来自图片 URL 或 `article_url`）并标注无 source 归属。
- 内容下载/backfill 失败继续走现有 `failed_tasks` 机制，补 `error_kind`；backfill 标记见 §5.8。
- 新增只读 CLI 命令 `python -m cli fetch-stats [--days N] [--task-type ...]`：
  - 默认统计最近 `min(N, failure_retention_days)` 天 `failed_tasks`，按 `task_type, source, host, error_kind` 输出失败条数与占比（源内占比与总体占比）。
  - `content_fetch`/`image_download` 各自汇总；区分未解决（pending/failed）与已完成重试（completed）计数，分母分别为同一 `task_type` 的任务行。
  - 数据来源单一：读取 `failed_tasks.context` 的 `source_name`/`source_id`/`url`/`error_kind`/`error`；host 缺失时从 `url` 或 `article_url` 推导 hostname；旧记录缺 `error_kind` 按 `legacy`（或无法归属时 `unknown`）展示，不用正则重新猜类型。
  - 不新增数据表、不写入任何业务表。

### 5.8 backfill 与失败生命周期

- 首次失败（主批次/重试/同步 enrich）都带真实 `error_kind` 入 `failed_tasks`；`mark_failure_retried` 同步更新 `error`/`error_kind`（`error_kind` 仅非空合并）；`mark_failure_completed` 不改 context。
- persist 失败覆盖完整：普通批次（task_id=None）`persist` 抛异常或 `_persist_settled` 回读为未写入时，调用 `_record_content_fetch_failure(item, error, "persist_failed")` 入统计；重试批次仅在 `_persist_settled` 回读为未写入时按既有路径 `mark_failure_retried(..., error, "persist_failed")`，`persist` 抛异常保持既有“任务 pending、不消耗重试次数”语义（与 `test_retry_persist_failure_keeps_task_pending` 对齐）。
- `_backfill_missing_content_failures` 只对“文章缺正文且不存在 pending/failed 任务”的孤儿建任务，写入 `error_kind="backfill_missing"`；重试真正失败后用真实 `error_kind` 覆盖；成功则 completed 并保留补录标记（统计中可单独看出补录量）。
- 依赖 PR #19 F2 的 `_persist_settled` 回读校验，避免再次出现“任务 completed 但内容没写”的死循环；本设计补回归测试确保补录任务只有真实写入正文才 completed。
- 管线输出与日志摘要（`crawl_cycle`、retry summary）补充失败分类计数，便于主周期直接看到失败原因分布，而不只看总数。

## 6. 与既有设计承诺的对照（item 73 → item 75）

| 既有承诺（2026-12-21 downloader-refactor 设计） | item 75 变更 | 说明 |
|--------------------------------------------------|--------------|------|
| `_WAF_DOMAINS` 4 域名 + `resolve_channel(url, kind)` 静态路由 | 保留 4 域名为 `HostChannelPolicy` 静态种子；`resolve_channel` 增加 `requested` 参数，`auto` 查 policy | 静态名单不再唯一路由依据；主人已同意保留 |
| `DownloadRequest(url, kind, referer, priority)` | 增加 `type` 字段，取值 `"auto" | "http" | "browser"`，默认 `"auto"` | 兼容旧调用；图片忽略 |
| `DownloadResponse(ok, error, html, content, content_type)` | 增加 `error_kind` | 兼容旧字段 |
| `waf_request_interval=3s` + 抖动 | 保持 3s 默认与现有候选策略不变；本轮只做统计观测 | 主人已定先不改速 |
| WAF 挑战仅在 browser lane 检测 | 挑战识别统一到 HTTP 与 browser 路径（`looks_like_waf_response`） | HTTP 200 挑战页返回 `ok=False/error_kind=waf_challenge` 并触发升级 |
| 失败记录 context 只有 `error` | 增加 `error_kind`；统计仅覆盖 `content_fetch`/`image_download` | 源接口 feed 失败不改不入统计 |
| 原有 3 次 HTTP 尝试（任意 `RequestException` 同样重试） | SSL 错误换新 session 重试；WAF 特征不原地重试直接升级；其余保持 | 不改变普通 HTTP 站点行为 |
| 无 proxy 特判（全部继承环境代理） | 新增 `crawler.proxy_bypass_hosts` 直连列表 | 默认仅 `csrc.gov.cn` |
| 静态 WAF 域名只走 browser；其他 HTTP 失败只记失败 | HTTP 失败/解析空可升级一次 browser（仅 `waf_challenge` 学 host；`parse_empty` 仅当前 URL）；`browser_start_failed` 清学习条目 | 主人已定 A 方案与最小判据 |
| 单 URL `_fetch_parse_item` 空 markdown 可能返回空正文 item | 空 markdown 视为 `parse_empty`，browser 升级后仍失败则抛普通 `Exception` | 行为变化，CLI/调用方按异常退出 |
| 普通批次 persist 失败不入 `failed_tasks` | 普通批次 persist 异常/未写入也记录 `error_kind="persist_failed"` | 补齐统计口径；不改变成功判定 |
| `failed_tasks` 只有内容/图片/ distill 任务 | 保持这些任务行，不新增 `feed_fetch` 等事件行 | 源接口 feed 失败不入统计（主人已定） |
| `resolve_channel(url, kind)` 在 Downloader；lane key 为完整 hostname | Crawler 用共享 `HostChannelPolicy` 解析显式 `type`；种子精确匹配（去 www），lane key=规范化 host；`resolve_channel` 返回 `"browser"`/`"http"` | 路由契约变更，兼容旧测试经 `waf_domains` 种子 |

未变更承诺：五角色命名、`NewsItem` 复用、无 producer-consumer channel、配置顺序合并、即时持久化、图片 lazy pipeline、WAF lane 每域名独立、Storage 唯一键。

## 6.1 行为变化清单（给主人/评审核对）

- `fetch`/`cli grab-one` 等单 URL 抓取：HTTP 解析为空时先尝试 browser，仍失败则抛异常（此前可能产出空正文 item）。
- 普通批次 persist 异常/未写入会新增 `content_fetch` 失败记录（`persist_failed`）；后续行为不变（文章 state=failed）。
- WAF 域名仍为现有 4 个，去 `www.` 精确匹配，不扩子域；未列域名凭 WAF 硬信号自动学成 browser-first（进程内粘性，重启重新学习）。
- `parse_empty` 不触发 host 学习，只单 URL 升级；短页面源可能多一次 browser 尝试。
- `proxy_bypass_hosts` 默认直连 `csrc.gov.cn` 及其子域；`trust_env=False` 同时忽略证书环境变量/`.netrc` 等。

## 7. 文件与接口影响（预估）

- `news/downloader.py`：`HostChannelPolicy`、`DownloadResponse.error_kind`、`DownloadRequest.type`、`resolve_channel(..., requested)`、`looks_like_waf_response`、异常分类、SSL 新 session 重试、`proxy_bypass_hosts` 双 session；统一 `_WAF_DOMAINS` 导出供 crawler/main 复用。
- `news/crawler.py`：移除重复 `_WAF_DOMAINS`；`Crawler(..., host_policy=None)`；三条 HTML 路径升级编排与最小质量判据；失败记录带 `error_kind`（含 `persist_failed`）；`_backfill_missing_content_failures` 标记；retry 写入 error_kind；摘要输出分类计数。
- `news/fetcher/*`、`SourceRunner`：不改（feed 失败不入统计）。
- `storage/postgres.py`：`mark_failure_retried(..., error_kind="")`；`idx_failed_tasks_dedup` 无需变更；不建新表；无 `record_source_failure`。
- `config.py`、`config/config.yaml`、`config/README.md`：新增 `proxy_bypass_hosts`（加载规范化）；`waf_request_interval` 默认保持 3。
- `main.py`：daemon 创建并传递共享 `HostChannelPolicy` 给 `_crawl_job`、`_sync_job`、`_image_update_job`、长驻 Web 的 `crawler`（`main.py:205-206`）和 `batch_crawler`；`cli/grab.py` 通过 `Crawler` 默认新建 policy（进程内）。`Downloader` 同时收到 `waf_domains` 与 `host_policy` 时 `host_policy` 优先。
- `cli/`：新增 `fetch-stats` 命令与注册；`cli/grab.py` 单 URL 抓取走同一 `Crawler` 升级 helper（行为变化见 §6.1）。
- 文档同步：`docs/crawler.md`（路由/升级/`error_kind`/SSL/代理/限速观测说明）、`docs/storage.md`（`failed_tasks.context.error_kind`、统计查询）、`CLAUDE.md` 对应段落；`config/README.md` 写 `trust_env=False` 副作用；设计/实施文档入库。
- 测试：`tests/test_downloader_waf.py`、`tests/test_crawler_crawl4ai.py`、`tests/test_failure_retry.py`、`tests/test_rewrite_flow.py`/`test_image_update.py`、`tests/test_crawler_content_pipeline.py`、`tests/test_crawler_stop.py` 等涉及 `resolve_channel`/失败记录/抓取/`mark_failure_retried` 断言/FakePg 的用例按新契约更新；新增 policy/升级/分类/SSL/代理/统计测试。RSS/NewsNow/SourceRunner 相关测试不动。

## 8. 边界与错误处理清单

- HTTP 2xx 但 body 为空、parser 返回 None/空白 → `parse_empty`，若当前是 HTTP 路径则升级一次 browser（不写 host 学习条目）；browser 也失败则失败记录（不重试升级）。
- HTTP 200 的 WAF 固定垃圾文本若 parser 仍产出非空正文（超过最小判据能力）→ 归 item 74 完整质量门；本设计记录已知风险，不提前做复杂启发式。未知 host 的静默垃圾页若不触发 WAF 硬信号，每次仍先 HTTP 再升级，不会被自动学成 browser-first。
- WAF 硬信号负例：正文提到“滑动验证”等词的正常 200 文章、仅带 `acw_tc` 的普通 429、纯 403/404、含图片的短图稿均不得判 `waf_challenge` 或升级。
- `stopped` / stop 信号：所有升级提交检查 `_stopping()`，不再发新 browser 请求；现有 stop 逻辑退出等待循环并把未完成状态置 `stopped`（不要求 `pending` 归零）；已发出的 downloader 请求由现有 stop 语义处理。
- 重试批次（`is_retry=True`）升级成功后：`_finish_parsed_article` 写库成功 → `mark_failure_completed`；升级后仍失败 → `mark_failure_retried(error=..., error_kind=...)`，不重复 `record_failure` 创建新 pending 行；升级判定必须早于 `_handle_main_failure`/`mark_failure_retried`/空正文 persist。
- browser lane 启动失败：返回 `browser_start_failed`，不再尝试 HTTP 回退；若该 host 是学习条目则清除学习记录（下次回 HTTP），静态种子保留；记录失败供观测。
- 代理 bypass 主机直连失败：仍按 HTTP 重试与分类记录，不自动改走代理（避免隐式切换掩盖原因）；后续可按统计再调整列表。
- 学习条目并发读写：`HostChannelPolicy` 用锁保护集合；粘性学习无过期/时钟；`clear_browser_first` 只删学习集合不动种子。
- 升级重提交的同步回调安全：五步协议（cond 内状态/pending+1 → 释放全部锁 → submit → add_done_callback → 当前 finally pending−1）；用同步完成的 fake 测试钉住主批次无死锁与 pending 计数 `1→2→1→0`。
- 统计查询参数校验天数上限/下限（不超过 `failure_retention_days`），默认 7 天；旧 `context` 无字段时不崩。
- `mark_failure_retried(error_kind="")`（如 distill 既有调用）不得把已有 `error_kind` 清空。
- 假响应/旧 fixture 兼容：HTML 响应检查用 `getattr(resp, "headers", {})`/`getattr(resp, "cookies", {})`/`getattr(resp, "status_code", None)` 兜底，或同步更新测试 fake。

## 9. 验证方案

### 单元测试（实现阶段必补）

1. `HostChannelPolicy`：静态种子永久 browser-first；去 `www.` 精确匹配（`m.36kr.com` 不因种子命中，`m.example.com` 与 `example.com` 是不同学习条目）；学习粘性（不随“时间”或访问衰减）；`browser_start_failed` 清除学习条目但不影响静态种子；并发读写安全。
2. `resolve_channel`/policy helper：`kind=image` 永远 http；`requested` 显式值优先；`auto` 按 policy；lane key 用规范化 host（`www.a.com` 与 `a.com` 共用）；
3. HTTP 升级：HTTP 返回 WAF 挑战特征（非 2xx 与 2xx challenge 两种）→ `waf_challenge`、标记 host 并以 `type="browser"` 重新提交且最终成功；HTTP 2xx 解析 None → `parse_empty`，升级 browser 但 **不**标记 host；升级后 browser 再失败 → 记失败不循环；404/SSL/proxy/timeout 不升级；browser 初始路径不再升级；browser 路径 `waf_challenge` 也刷新学习集合；升级路径不产生 pending 失败记录/空正文 persist/mark_failure_retried。
4. 最小质量判据：parser None 与空/None markdown 判失败；短图稿（含 image markdown）仍通过（item 66 回归）；`_fetch_parse_item` 空 markdown 失败升级后抛普通 `Exception`。
5. WAF 识别：现有强特征组合；**负例**：正文出现“滑动验证”的正常 200 文章不判 WAF；仅带 `acw_tc` Cookie 的普通 429 归 `http_4xx` 不升级；短图稿不误判；`kind=image` 不检查 WAF。
6. SSL：fake session 首次抛 `SSLError(SSLEOFError)`，断言下一次使用新建 session 并成功、分类 `ssl_eof`；证书类 `ssl_error` 不换新 session。
7. Proxy bypass：命中规范化后的 `csrc.gov.cn` 及其子域使用 `trust_env=False` session；未命中/未规范化项处理正确；`close()` 关闭两者。
8. 限速保持：断言 `waf_request_interval` 默认 3s、`_throttle` 间隔与抖动行为未被改动；连续挑战不自动改间隔（本轮只观测）。
9. 统计 CLI：插入多源多 error_kind 的 `content_fetch`/`image_download` 记录（含 completed/pending/failed、旧记录缺 error_kind、图片无 source 行），断言输出计数与占比正确、分母按 task_type 独立、`--days` 上限被 clamp。
10. backfill：补建任务 `error_kind=backfill_missing`；重试失败覆盖真实 kind；成功仅当回读正文存在时 completed（PR #19 F2 回归）；`mark_failure_retried(error_kind="")` 不清空已有 kind。
11. 主批次/`enrich_content`/`_fetch_parse_item` 三条路径均走升级语义；**主批次**同步完成的 fake future 下升级无死锁、pending 计数 1→2→1→0、序为升级判定先行；`enrich_content` 在 cancelled 后不再重新提交；stop/cancel 不残留等待。
12. 图片失败：`_on_image_download_done` result 带 `error_kind`（下载失败透传、保存失败 `image_save_failed`），到期任务 `mark_failure_retried` 与新任务 context 均写入 `error`/`error_kind`；`persist_failed` 覆盖普通批次与重试批次 `persist-not-settled` 分支（重试 persist 异常保持 pending 不写记录）。
13. RSS/NewsNow/SourceRunner 现有测试保持通过（不改其接口/返回）；`fetch_all` 不新增 `feed_fetch` 写入。

### 上线后验证（部署到主 checkout 并重启 daemon 后）

- `python -m cli fetch-stats --days 1`（或对应命令）能看到分 source/host/error_kind 的内容/图片失败计数与占比。
- 证监会：触发/等待一次重试任务，确认 `csrc.gov.cn` 文章经直连成功，`proxy_error` 不再新增；直连单请求验证 200。
- 财联社：统计中 `ssl_eof` 计数与占比下降；对失败留存的 `www.cls.cn` URL 做一次手动验证成功。
- 虎嗅：24 小时内有正文篇数不明显下降；WAF 失败占比记录可用（本轮限速不变，不要求挑战量下降）；观察 WAF 占比作为后续是否降频的依据。
- backfill：部署后周期不再出现旧式每小时大量 `backfill: content missing`；补录量单独可见。
- 回归：普通 HTTP 站点无 browser 线程/进程启动；图片 pipeline 仍只走 HTTP；Web 正常。

## 10. 风险与遗留

1. **最小质量判据能力有限**：较长 WAF 固定文本可能仍被判成正文；未知 host 的静默垃圾页不会触发学习（仅按 URL 升级一次），每次多一次 HTTP+browser；item 74 完整质量门落地后替换判据（预留入口）。上线后若发现脏正文，先核对 item 74。
2. **首次发现未知 WAF host 的并发探测**：第一批并发请求都可能走 HTTP 后才学习，首轮多付一批请求；保留静态种子缓解已知站；后续可做 host 级 single-flight。
3. **静态 WAF 域名表仍需时可手工更新**：保留它作为 browser-first 种子是性能捷径；自动学习覆盖未列出的 host 但仍非必需维护；是否把列表移入配置（`crawler.waf_domains`）本轮不做，保持代码常量并在 `HostChannelPolicy` 可注入。
4. **学习状态进程内且粘性**：不设 TTL，daemon 重启后重新学习一次；不落库，避免新增表；跨进程（命令行 grab）各自独立。代价是 WAF 解除后该 host 在进程存活期间仍走 browser，重启或后续 host 级探针才能恢复 HTTP；换取不做 TTL 到期整批并发重撞 WAF。
5. **统计数据只有失败无成功**：占比是失败内部占比，不是站点成功率；成功率仍从文章表或既有任务数据核对。记录保留 7 天后被清理；RSS/NewsNow 源接口失败不在统计范围（仍只打印日志）。
6. **代理 bypass 仅按配置白名单**：默认只 `csrc.gov.cn`；新增站点需要改配置（明确、可审计，避免误直连海外站）；`trust_env=False` 同时忽略 `NO_PROXY`、`REQUESTS_CA_BUNDLE`/`CURL_CA_BUNDLE`/`.netrc` 等，已写入 config README。
7. **WAF 限速本轮不变**：虎嗅 3s/并发 1/max_retry 3 的现有成本与浏览器回收噪音持续；本轮用新统计收集数据，后续由主人决定是否增加间隔或自适应降频。若连续挑战严重，crawl cycle 仍可能变长，失败任务由 backoff 下轮继续。
8. **`resolve_channel`/`DownloadRequest`/`mark_failure_retried` 契约变化属破坏性内部变更**：现有测试（failure_retry、image_update FakePg、crawler download fake）与文档需同步；Fetcher/RSS/NewsNow/SourceRunner 接口与测试不动；对外 CLI/Web 行为不变（单 URL 空 markdown 异常化除外，见 §6.1）。
9. **代理超时与 SSL 失败的最终效果需上线后用实际统计验证**，尤其是通过代理的其他站点（少数派/环球时报）是否同样受益于 bypass，暂未列入默认列表。
10. **短页面源上的 `parse_empty` 单 URL 升级成本**：不学习 host 避免了整域误伤，但若某个正常短讯源大量返回空解析，每个 URL 都会多一次 browser 尝试；需上线后看统计，必要时再讨论阈值或质量门（item 74）。
11. **WAF 2xx 严格组合判据的漏判风险**：弱特征但无可见文本/脚本组合的挑战页可能不被判 WAF，交由 parser 最小判据按 `parse_empty` 处理（单 URL 升级）；不会学 host。上线后看 `parse_empty` 与 browser 升级比例校准特征集合。
12. **子域未扩展**：种子保持精确匹配，`m.36kr.com` 等子域初始走 HTTP，若遇 WAF 才会被学习成独立 host（独立 lane）；如需种子级子域 canonical lane，另行评审。
13. **主批次 persist 失败新增失败记录/`persist_failed`**：普通批次 persist 异常会新增 `failed_tasks` 行，失败统计会多出该类别，不影响文章状态。

## 11. 留给实施时定的细节

- 升级 helper 的函数名与拆分方式（主批次回调、`enrich_content`、`_fetch_parse_item` 共用判定的内部接口），保持三路语义一致并被测试钉住；五步重提交顺序为硬要求。
- WAF 响应头/Cookie/body 强组合特征集合的具体常量清单与极短可见文本阈值（以确定性强的常见值为限，初值可写 200 字符左右）。
- 错误分类函数的放置位置（`news/downloader.py` 或 `utils.py`）与跨模块导出方式（供 Downloader 与 Crawler 使用，Fetcher 不改）。
- 升级重提交在同步 completed future 下的锁/状态顺序实现细节与对应单测。
- 详细实施步骤、文件行号与每个任务的测试命令由实施文档给出。
