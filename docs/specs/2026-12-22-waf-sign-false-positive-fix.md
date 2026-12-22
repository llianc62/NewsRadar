# 修复 WAF 判据误判正常页面阿里云验证码 SDK（短设计，item 78）

- 日期：2026-12-22
- 对应 Item：item 78（item 75 上线后发现）
- 类型：小改 / bug fix（短设计）

## 背景与根因

item 75 上线后 `fetch-stats --days 1` 显示新 `waf_challenge` 集中在第一财经（275 条）、澎湃新闻（170）、证券时报（52）：

- 现场抽 3 条 pending 失败 URL，HTTP 均返回 200 正常文章页（标题与正文正常，如第一财经《警惕气候异常对国际大米市场产生冲击》），页面没有真实 WAF 挑战；
- 唯一命中的特征是页面引用了普通阿里云验证码 SDK：`<script src="https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js">`（澎湃还有 `window.AliyunCaptchaConfig` 内联配置）；
- `news/downloader.py:34-44` 的 `_WAF_CHALLENGE_SIGNS` 含通用 SDK 名 `"aliyunCaptcha"`，且 `looks_like_waf_challenge`（:77-94）对 `<title>`/`<meta>`/`<script>` 内命中的标志直接返回 True（含外链 `<script src=...>`），没有要求挑战页结构；
- 结果：HTTP 正常 200 被判 `waf_challenge` 升级 browser；browser lane 复用同一判据，再次判挑战并回收重建 3 次，最终把正常 URL 记为 `waf_challenge` pending。99 条 unresolved 中 55/33/10 条分别是第一财经/澎湃/证券时报，均属此误判；这些任务会持续重试消耗 browser。

## 目标与非目标

**目标（Done means）**
- 正常页面引用阿里云验证码 SDK（外链 `AliyunCaptcha.js` 或内联 `AliyunCaptchaConfig`）不再判为 WAF 挑战；
- 真实 WAF 挑战正例（`aliyun_waf_aa`、`__waf_verification_challenge`、`Access Verification`、`slide to complete`、`正在进行安全检测`、短可见正文的 `滑动验证` 等既有形态）仍识别；
- 补回归测试覆盖第一财经/澎湃/证券时报的页面形态负例与既有正例；
- 部署后 `fetch-stats` 中第一财经/澎湃/证券时报不再新增 `waf_challenge`，既有误判 pending 任务随重试收敛/清理。

**非目标**
- 不改 item 75 的 HTTP→browser 升级架构、HostChannelPolicy、错误分类枚举与统计口径；
- 不改 item 74 解析质量门；
- 不改其他站点/图片路径；不引入新依赖、配置或数据库表。

## 方案与取舍

采纳最小收紧（两处同时做，防回归）：
1. 从 `_WAF_CHALLENGE_SIGNS` 删除通用 SDK 名 `"aliyunCaptcha"`（页面登录组件/脚本路径都在用的普通标识，不能作为挑战证据）；
2. `_TITLE_META_SCRIPT_RE` 只匹配 `<title>`、`<meta>` 和不带 `src` 的内联 `<script>`（排除外链脚本 src 路径作为结构化命中证据）；可见短文路径保持不变。
备选“仅删 `aliyunCaptcha`”：更小，但其他弱标志出现在外链脚本 URL 时仍可能误判，做 2 更稳；备选“要求强 WAF 专属标志才命中”：会漏掉现有 `滑动验证`/`Access Verification` 形态，不做。

## 边界与影响

- 真实 `aliyun_waf_aa` 等强标志在 `<meta>`/`<script>` 内仍命中，测试保留；
- 正常长正文含“滑动验证”词仍返回 False（既有测试）；
- `looks_like_waf_response` 的非 2xx cookie 组合逻辑不变；
- 图片 `kind="image"` 不检查 WAF 行为不变；
- browser lane 与 HTTP 共用同一函数，修复自动同时生效。

## 文件与验证

- Modify：`news/downloader.py`
- Modify：`tests/test_downloader_errors.py`（新增外链 AliyunCaptcha.js + 内联 AliyunCaptchaConfig + 正常页面标题/长正文负例；确保正例仍过）
- 运行：`uv run pytest -q tests/test_downloader_errors.py tests/test_downloader.py tests/test_downloader_waf.py tests/test_crawler_crawl4ai.py`
- 部署后：观察 `fetch-stats --days 1` 第一财经/澎湃/证券时报无新增 `waf_challenge`；既有误判 pending 随重试成功标 completed/自然清理；现场抽样 3 个原 pending URL 走 Downloader `type="http"` 返回 `ok=True`。

## 风险

- 若真实挑战页只有 `aliyunCaptcha` 且无其他标志/短正文，会漏判回退到 `parse_empty` 单 URL 升级路径（item 75 设计已接受），不学 host；上线后看统计校准。
