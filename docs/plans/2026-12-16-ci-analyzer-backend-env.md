# CI analyzer backend 默认 jieba + 本地 env 覆盖 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让仓库默认配置适配 GitHub Actions（`analyzer.backend: jieba`），并通过 `ANALYZER_BACKEND` 环境变量让本地 `.env` 继续启用 `agent` LLM 提炼。

**Architecture:** `config/config.yaml` 默认值翻为 `jieba`；`config.py` 的 `_load_analyzer_config` 在读 yaml 前用 `_get_env_str("ANALYZER_BACKEND")` 做环境变量覆盖；本地 `.env`（gitignored，已由主人/AI 追加 `ANALYZER_BACKEND=agent`）生效；文档同步说明。不改 workflow、不改提炼逻辑。

**Tech Stack:** Python 3.12、PyYAML、pytest、uv

**Spec:** `docs/specs/2026-12-16-ci-analyzer-backend-env.md`

## Global Constraints

- `.github/workflows/crawler.yml` 不做任何修改（默认 `jieba` 已足够）。
- `ANALYZER_BACKEND` 未设置或为空串/纯空白时回落到 yaml 的值。
- 不新增取值校验（与 yaml 读取路径行为一致：非 `agent` 一律走 jieba）。
- `.env` 严禁提交入库（`.gitignore:37` 已忽略）。
- 不改 `analyzer` 其它字段、不改 `news/analyzer/` 代码。
- 本地 `.env` 的 `ANALYZER_BACKEND=agent` 已追加，不要修改或提交 `.env`。

## Review Focus

- 开发机 `.env` 自带 `ANALYZER_BACKEND=agent` 时，测试必须用 `monkeypatch.delenv(..., raising=False)` 隔离，不能依赖本机 `.env`，否则结果随机器变化。
- `ANALYZER_BACKEND` 为空串或纯空白：应回落 yaml 值，而不是返回空串。
- 调用方显式设 `ANALYZER_BACKEND=jieba` 覆盖 yaml 的 `agent`：应生效，体现优先级方向。
- 生产 yaml 的默认值：无 env 时 `load_config("config/config.yaml")["analyzer"]["backend"] == "jieba"`，钉住 CI 无 env 恢复抓取。
- yaml 缺 `analyzer` 段或缺 `backend` 键：仍默认 `jieba`。

---

### Task 0: 文档入库（spec 与 plan 随分支提交）

**Files:**
- Create: `docs/specs/2026-12-16-ci-analyzer-backend-env.md`
- Create: `docs/plans/2026-12-16-ci-analyzer-backend-env.md`

**Interfaces:**
- Consumes: 无（从主 checkout 复制两份文档）
- Produces: 无

- [ ] **Step 1: 复制两份文档到当前分支**

```bash
cp /Users/llianc62/ws/NewsRadar/docs/specs/2026-12-16-ci-analyzer-backend-env.md docs/specs/
cp /Users/llianc62/ws/NewsRadar/docs/plans/2026-12-16-ci-analyzer-backend-env.md docs/plans/
```

- [ ] **Step 2: Commit**

```bash
git add docs/specs/2026-12-16-ci-analyzer-backend-env.md docs/plans/2026-12-16-ci-analyzer-backend-env.md
git commit -m "docs: CI analyzer backend 默认 jieba 设计与实施文档"
```

---

### Task 1: `config.py` 环境变量覆盖 + `config.yaml` 默认改 jieba + 测试

**Files:**
- Modify: `config.py:214`
- Modify: `config/config.yaml:329`
- Test: `tests/test_config.py`（文件末尾追加）

**Interfaces:**
- Consumes: `config.py:52` `_get_env_str(key: str, default: str = "") -> str`（已存在，strip 后空串当未设置）
- Produces: `load_config(path)["analyzer"]["backend"]` 返回 `str`，取值优先级为 env `ANALYZER_BACKEND` > yaml `analyzer.backend` > 默认 `"jieba"`

- [ ] **Step 1: 写失败测试**

在 `tests/test_config.py` 末尾追加：

```python
# ── analyzer.backend env 覆盖 ────────────────────────────────────

def _write_backend_yaml(tmp_path, backend_line: str, name: str = "b.yaml") -> str:
    path = tmp_path / name
    path.write_text(
        "agent:\n"
        "  models:\n"
        "    distill:\n"
        "      protocol: openai\n"
        "      model: deepseek-v4-flash\n"
        "      api_key: \"k\"\n"
        "analyzer:\n"
        f"{backend_line}",
        encoding="utf-8",
    )
    return str(path)


def test_analyzer_backend_env_overrides_yaml_to_agent(tmp_path, monkeypatch):
    path = _write_backend_yaml(tmp_path, "  backend: jieba\n")
    monkeypatch.setenv("ANALYZER_BACKEND", "agent")
    assert load_config(path)["analyzer"]["backend"] == "agent"


def test_analyzer_backend_env_can_override_yaml_to_jieba(tmp_path, monkeypatch):
    path = _write_backend_yaml(tmp_path, "  backend: agent\n")
    monkeypatch.setenv("ANALYZER_BACKEND", "jieba")
    assert load_config(path)["analyzer"]["backend"] == "jieba"


def test_analyzer_backend_unset_or_blank_falls_back_to_yaml(tmp_path, monkeypatch):
    path = _write_backend_yaml(tmp_path, "  backend: agent\n")
    monkeypatch.delenv("ANALYZER_BACKEND", raising=False)
    assert load_config(path)["analyzer"]["backend"] == "agent"
    monkeypatch.setenv("ANALYZER_BACKEND", "   ")
    assert load_config(path)["analyzer"]["backend"] == "agent"


def test_analyzer_backend_missing_in_yaml_defaults_to_jieba(tmp_path, monkeypatch):
    path = tmp_path / "min.yaml"
    path.write_text("app:\n  timezone: Asia/Shanghai\n", encoding="utf-8")
    monkeypatch.delenv("ANALYZER_BACKEND", raising=False)
    assert load_config(str(path))["analyzer"]["backend"] == "jieba"


def test_production_yaml_analyzer_backend_defaults_to_jieba(monkeypatch):
    monkeypatch.delenv("ANALYZER_BACKEND", raising=False)
    assert load_config("config/config.yaml")["analyzer"]["backend"] == "jieba"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/test_config.py -k analyzer_backend -v`
Expected: `test_analyzer_backend_env_overrides_yaml_to_agent` 与 `test_analyzer_backend_env_can_override_yaml_to_jieba` FAIL（env 未覆盖，读到 yaml 值）；`test_production_yaml_analyzer_backend_defaults_to_jieba` FAIL（改动前生产 yaml 是 `agent`，断言 `'agent' == 'jieba'` 失败）；其余两条通过。

- [ ] **Step 3: 实现 env 覆盖与改默认值**

`config.py:214` 改为：

```python
        "backend": _get_env_str("ANALYZER_BACKEND") or analyzer.get("backend", "jieba"),
```

`config/config.yaml:329` 改为：

```yaml
  backend: jieba  # 默认 jieba（GitHub Actions 无 .env）；本地经 env ANALYZER_BACKEND=agent 启用 LLM 提炼
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/test_config.py -k analyzer_backend -v`
Expected: 5 passed

Run: `uv run pytest tests/test_config.py tests/test_analyzer.py tests/test_analyzer_agent.py tests/test_crawler_distill.py -q`
Expected: 全部 passed

- [ ] **Step 5: Commit**

```bash
git add config.py config/config.yaml tests/test_config.py
git commit -m "fix(config): analyzer.backend 默认 jieba，支持 ANALYZER_BACKEND 环境变量覆盖"
```

---

### Task 2: 文档同步（`env.example` + `CLAUDE.md`）

**Files:**
- Modify: `env.example:15` 附近
- Modify: `CLAUDE.md:203`、`CLAUDE.md:528` 附近环境变量表

**Interfaces:**
- Consumes: 无
- Produces: 无（纯文档）

- [ ] **Step 1: 更新 `env.example`**

在 `## 提炼 LLM` 区块之前插入：

```text
## analyzer 后端覆盖（对应 config.yaml analyzer.backend，默认 jieba；本地启用 LLM 提炼设 agent）
# export ANALYZER_BACKEND="agent"
```

- [ ] **Step 2: 更新 `CLAUDE.md`**

`CLAUDE.md:203` 的 `analyzer.backend: jieba | agent` 说明补充“yaml 默认 `jieba`（CI 无 env）；本地 `.env` 设 `ANALYZER_BACKEND=agent` 启用 LLM 提炼”。

`CLAUDE.md:528` 环境变量表 `MODELS_DISTILL_*` 行之前增加一行：

```markdown
| `ANALYZER_BACKEND` | 覆盖 `analyzer.backend`（`jieba` \| `agent`）；yaml 默认 `jieba`，本地 `.env` 设 `agent` 启用 LLM 提炼；不配则静默走 jieba |
```

- [ ] **Step 3: 验证文档改动**

Run: `grep -n "ANALYZER_BACKEND" env.example CLAUDE.md config/config.yaml config.py tests/test_config.py`
Expected: 上述文件均出现 `ANALYZER_BACKEND`

- [ ] **Step 4: Commit**

```bash
git add env.example CLAUDE.md
git commit -m "docs(config): 补充 ANALYZER_BACKEND 环境变量说明"
```

---

### Task 3: 分支上触发 CI 验证 News Crawl 恢复

**Files:**
- 无代码改动（只推送分支并触发一次 workflow_dispatch）

**Interfaces:**
- Consumes: Task 1 的 `config/config.yaml` 默认 `jieba` 与 Task 2 的文档提交
- Produces: 一次成功的 `News Crawl` 运行链接（写入最终报告）

- [ ] **Step 1: 推送当前分支到 origin**

```bash
git push -u origin HEAD
```

- [ ] **Step 2: 在该分支上手动触发 News Crawl**

```bash
gh workflow run crawler.yml --ref "$(git rev-parse --abbrev-ref HEAD)"
```

- [ ] **Step 3: 等待并确认运行成功**

用该分支和当前 HEAD sha 定位刚触发的 run（`gh run list --workflow=crawler.yml --branch <branch> -L 5 --json databaseId,headSha,createdAt,status` 取 `headSha` 等于 `git rev-parse HEAD` 的最新一条），然后 `gh run watch <run-id> --exit-status`；Expected: 退出码 0、conclusion 为 `success`，记录 run URL 写入报告。若失败，报告失败日志尾部并停止，不要继续合并。
