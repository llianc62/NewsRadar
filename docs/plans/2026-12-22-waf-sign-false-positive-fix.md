# WAF 判据误判阿里云验证码 SDK 修复实施计划（item 78）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复 `looks_like_waf_challenge` 把普通页面里的阿里云验证码 SDK 误判为 WAF 挑战的问题，补回归测试并保持真实挑战正例。

**Architecture:** 只改 `news/downloader.py` 的两处常量/正则：移除通用 SDK 标识 `aliyunCaptcha`；结构化证据只匹配 `<title>`、`<meta>` 与开标签不带 `src` 的内联 `<script>`。HTTP 与 browser lane 共用同一函数，自动同时生效。

**Tech Stack:** Python 3.12、re、pytest。

**Spec:** `docs/specs/2026-12-22-waf-sign-false-positive-fix.md`

## Global Constraints

- 只改 `news/downloader.py` 与 `tests/test_downloader_errors.py`；不改 item 75 的升级协议、错误分类、统计口径、配置或其它模块。
- `_WAF_CHALLENGE_SIGNS` 删除 `"aliyunCaptcha"`；其余标志（`aliyun_waf_aa`、`滑动验证`、`Access Verification`、`slide to complete`、`__waf_verification_challenge`、`正在进行安全检测`）保留。
- `_TITLE_META_SCRIPT_RE` 的 script 分支按**开标签**判定：开标签含 `src`（如 `<script src=x ...>`，包括带少量内联内容的混合体）即不算结构化证据；只有 `<title>`、`<meta>`、无 `src` 的内联 `<script>` 算。
- 可见正文 `< 200` 字符且命中标志的兜底路径保持不变；非 2xx cookie 组合路径保持不变；`kind="image"` 不检查 WAF 不变。
- 不手工删除数据库 `failed_tasks` 行；既有误判 pending 由部署重启（学习集合清空）后的重试自愈。
- 不自行合并/推送远端；worker 开 PR，合并等主人批准。
- 测试用 `uv run pytest -q`；不要提交主 checkout 的本地 `config/config.yaml` 改动。

## Review Focus

- 正常页面（长正文，仅含外链 `AliyunCaptcha.js` 或内联 `AliyunCaptchaConfig`）不得判 WAF：Task 1 负例测试。
- 外链 script 自带 `src` 且标签内/URL 命中弱标志时，仍不得作为结构化证据（混合体按开标签排除）：Task 1 负例。
- 真实挑战正例（`aliyun_waf_aa` 内联脚本、短可见文本、`title` 命中）不得回退：Task 1 正例 + 既有测试。
- 既有 `parse_empty`/升级协议与统计不可受影响：全量测试回归。

---

### Task 0: 文档入库

**Files:**
- Create: `docs/specs/2026-12-22-waf-sign-false-positive-fix.md`
- Create: `docs/plans/2026-12-22-waf-sign-false-positive-fix.md`

- [ ] **Step 1: 在当前 worktree 复制文档并提交**

```bash
[ -f docs/specs/2026-12-22-waf-sign-false-positive-fix.md ] || cp /Users/llianc62/ws/NewsRadar/docs/specs/2026-12-22-waf-sign-false-positive-fix.md docs/specs/2026-12-22-waf-sign-false-positive-fix.md
[ -f docs/plans/2026-12-22-waf-sign-false-positive-fix.md ] || cp /Users/llianc62/ws/NewsRadar/docs/plans/2026-12-22-waf-sign-false-positive-fix.md docs/plans/2026-12-22-waf-sign-false-positive-fix.md
git add docs/specs/2026-12-22-waf-sign-false-positive-fix.md docs/plans/2026-12-22-waf-sign-false-positive-fix.md
git commit -m "docs: add item 78 WAF sign false-positive fix spec and plan"
```

### Task 1: 收紧 WAF 判据并补回归测试

**Files:**
- Modify: `news/downloader.py:34-44`（`_WAF_CHALLENGE_SIGNS`、`_TITLE_META_SCRIPT_RE`）
- Test: `tests/test_downloader_errors.py`

**Interfaces:**
- Consumes: 既有 `looks_like_waf_challenge(html) -> bool`、`looks_like_waf_response(status, headers, body) -> bool`（签名字面不变）。
- Produces: 同签名更严格判定；无新公开接口。

- [ ] **Step 1: 写失败测试**

在 `tests/test_downloader_errors.py` 追加：

```python
def test_waf_response_ignores_normal_pages_with_aliyun_captcha_sdk():
    body = "<p>" + "正常文章正文内容，包含标题与段落。" * 30 + "</p>"
    yicai_like = (
        '<html><head><script src="/assets/yc_autologin.js"></script>'
        '<script type="text/javascript" src="https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js"></script>'
        '<title>警惕气候异常对国际大米市场产生冲击</title></head><body>' + body + '</body></html>'
    )
    paper_like = (
        '<html><head><title>正常文章标题_澎湃新闻</title>'
        '<script>window.AliyunCaptchaConfig = { region: "cn", prefix: "1dl38w" };</script>'
        '<script src="https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js" defer=""></script>'
        '</head><body>' + body + '</body></html>'
    )
    stcn_like = (
        '<html><head><title>“双减”之后，又一项中小学生减负举措要来了</title></head><body>'
        + body +
        '<script type="text/javascript" src="https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js"></script>'
        '</body></html>'
    )
    for html in (yicai_like, paper_like, stcn_like):
        assert looks_like_waf_response(200, {}, html) is False


def test_waf_structured_evidence_excludes_external_script_src():
    long_article = "<p>" + "正文" * 100 + "</p>"
    # 外链开标签带 src，即使标签内容/URL 出现弱标志也不作为结构化证据
    html = ('<html><head><script src="https://cdn.example/滑动验证.js">滑动验证</script>'
            '<title>正常标题</title></head><body>' + long_article + '</body></html>')
    assert looks_like_waf_challenge(html) is False


def test_waf_positive_inline_script_still_detected():
    long_article = "<p>" + "正文" * 100 + "</p>"
    html = ('<html><head><script>var x = "aliyun_waf_aa";</script></head><body>'
            + long_article + '</body></html>')
    assert looks_like_waf_challenge(html) is True
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest -q tests/test_downloader_errors.py::test_waf_response_ignores_normal_pages_with_aliyun_captcha_sdk tests/test_downloader_errors.py::test_waf_structured_evidence_excludes_external_script_src`
Expected: FAIL（前两个返回 True；当前会误判）

- [ ] **Step 3: 修改 `news/downloader.py`**

- `_WAF_CHALLENGE_SIGNS` 删除 `"aliyunCaptcha"`（保留其余 6 个标志）。
- `_TITLE_META_SCRIPT_RE` 改为：
  ```python
  _TITLE_META_SCRIPT_RE = re.compile(
      r"<title\b.*?</title>|<meta\b[^>]*>|<script\b(?![^>]*\bsrc\s*=)[^>]*>.*?</script>",
      re.I | re.S,
  )
  ```
  确切要求：script 分支在开标签中若出现 `src`（大小写不敏感、允许 `src =`）则整段不参与结构化证据；无 `src` 的内联 script 仍参与。
- 不改 `looks_like_waf_challenge` 的可见文本 <200 兜底、`looks_like_waf_response` 状态码/cookie 逻辑。

- [ ] **Step 4: 跑目标测试与回归**

Run: `uv run pytest -q tests/test_downloader_errors.py tests/test_downloader.py tests/test_downloader_waf.py tests/test_crawler_crawl4ai.py`
Expected: PASS

- [ ] **Step 5: 全量测试**

Run: `uv run pytest -q`
Expected: PASS（若既有需要 PG/docker 的 integration 不可跑，按现状 deselected 并如实报告）

- [ ] **Step 6: Commit 并开 PR**

```bash
git add news/downloader.py tests/test_downloader_errors.py
git commit -m "fix(downloader): stop treating aliyun captcha SDK as WAF challenge"
```

在当前分支开 PR 到 master（不合并），PR 描述引用 item 78 与上述 spec/plan 路径，报告 commit SHA、PR URL、改动文件、测试命令与结果、未验证项。

---

## 备注（部署后验证由协调者执行，不在 worker 内）

- 合并部署并重启 daemon 后看 `fetch-stats --days 1`：第一财经/澎湃/证券时报不再新增 `waf_challenge`，既有误判 pending 随重试完成；顺带记录本轮 crawl 耗时是否回落（误判期间每 URL 3 次 browser 重建的成本）。
