# 2026-12-16 CI analyzer backend 默认 jieba + 本地 .env 覆盖 agent（短设计）

## 背景与痛点

12-01 提交 `4cb542a` 把 `config/config.yaml` 的 `analyzer.backend` 切成 `agent`，`AgentAnalyzer.__init__` 在 `agent.models.distill` 缺 `model` 或 `api_key` 时 fail fast（`news/analyzer/agent.py:85`）。GitHub Actions 的 `.github/workflows/crawler.yml` 没注入任何 `MODELS_DISTILL_*`，仓库 secrets 也没有模型 key，导致自 11-30 23:59 UTC 起所有 `News Crawl` 运行失败，定时抓取与 S3 上传已停两周。CI 只需要抓取和上传原始数据，不需要 LLM 提炼；本地才需要 `agent` 提炼。

## 目标 / 非目标 / anti-goals

- **目标**：`config/config.yaml` 的 `analyzer.backend` 默认改为 `jieba`（CI 无 env 直接可用）；`config.py` 支持 `ANALYZER_BACKEND` 环境变量覆盖 yaml；本地 `.env` 设 `ANALYZER_BACKEND=agent`，本地行为保持 `agent`。
- **非目标**：不改 `.github/workflows/crawler.yml`（默认 `jieba` 已足够）；不改提炼逻辑、analyzer 其它配置、也不向 CI 注入模型 key。
- **anti-goals**：本地 `agent` 行为被改变；CI 不报错却静默降级（fail fast 语义保留）；`.env` 被提交入库。

## 总体技术结构

1. `config/config.yaml:329`：`analyzer.backend` 由 `agent` 改为 `jieba`，注释同步为“默认 jieba（CI）；本地经 env `ANALYZER_BACKEND=agent` 覆盖”。
2. `config.py` 的 `_load_analyzer_config` 用 `_get_env_str("ANALYZER_BACKEND")` 覆盖 yaml 的 `analyzer.backend`（与现有 `MODELS_*` 等 env 覆盖模式一致：环境变量 > `.env` > yaml）。
3. 本地 `/Users/llianc62/ws/NewsRadar/.env`（已被 `.gitignore:37` 忽略，不入库）追加 `ANALYZER_BACKEND=agent`；`.worktreeinclude` 已包含 `.env`，新 worktree 也会带上。
4. `env.example` 增加 `ANALYZER_BACKEND` 注释；`CLAUDE.md` 环境变量表增加一行说明。
5. `tests/test_config.py` 新增用例：yaml 默认 `jieba` 时设 `ANALYZER_BACKEND=agent` 得到 `agent`；env 未设时回落 yaml 值。

## 备选与取舍

- 方案 A：GitHub secrets 注入 `MODELS_DISTILL_*`。CI 每次抓取都会调云端 LLM 产生 token 成本，且 key 进 CI。
- 方案 B：CI 用独立 `CONFIG_PATH` yaml。要维护第二份配置。
- 方案 C（初版，**主人已定后变更**）：workflow 显式设 `ANALYZER_BACKEND: jieba`。
- 方案 C'（**主人最终已定**）：yaml 默认改 `jieba`，本地 `.env` 设 `ANALYZER_BACKEND=agent`。CI 无需改 workflow，仓库默认配置天然适配 CI；本地用 gitignored `.env` 保留 `agent`。

## 技术上下文

- `config.py:201` `_load_analyzer_config`（`backend` 当前只读 yaml，无 env 覆盖）；`config.py:52` `_get_env_str`（strip 后空串视为未设置，沿用现有 env 覆盖模式）；`config.py` import 时加载 `.env`（`load_dotenv(override=False)`）。
- `news/analyzer/__init__.py:24` `create_analyzer` 按 `backend` 分派：`agent` 走 `AgentAnalyzer`，其余走 `JiebaAnalyzer`。
- `config/config.yaml:329` `analyzer.backend` 当前为 `agent`。
- `.gitignore:37` 忽略 `.env`，`.worktreeinclude` 列出 `.env`。
- `tests/test_config.py` 已有 `monkeypatch` 环境变量覆盖测试模式；现有测试不依赖生产 yaml 的 `backend=agent`。

## 边界与错误处理

- `ANALYZER_BACKEND` 未设置或为空串时回落到 yaml 值（即默认 `jieba`）。
- 不新增取值校验，保持与 yaml 读取路径一致：非 `agent` 都走 jieba。
- CI 下 `JiebaAnalyzer` 不依赖 PG/LLM；`_get_pg_db` 失败仍按现状 `db=None`。

## 风险与遗留

- 本地 `.env` 是 gitignored 且不在库中：换机器或新 clone 若没配 `ANALYZER_BACKEND=agent`，本地会静默退回 `jieba`（不会报错），需在 README/CLAUDE.md 的 env 说明里写清。
- CI 产出的 SQLite 不含 LLM 提炼字段（此前已断两周）。本修复只恢复抓取链路；提炼字段仍由本地 `agent` 链路负责（主人已知悉）。
- 验证：`pytest tests/test_config.py` 与相关 analyzer 测试通过；手动触发一次 `News Crawl` 确认成功。
