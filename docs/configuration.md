# 配置

配置分三层，优先级从高到低：**shell 环境变量 > `.env` > `config.yaml`**（12-factor 风格）。`.env` 由 `config.py` 在 import 时 `load_dotenv(override=False)` 自动加载，`main.py`、`python -m cli`、MCP server 等所有入口共用同一份配置，无需手动 `source`。也可用 `CONFIG_PATH` 指定另一个 YAML。详细说明见 `env.example`。

### 主要配置项

| 配置段 | 说明 |
|--------|------|
| `app.timezone` | 时区，默认 `Asia/Shanghai` |
| `crawler` | 抓取间隔、超时、并发数，`newsnow`/`rss` 子段控制新闻源 |
| `notification` | 通知词文件、邮件配置 |
| `storage.cloud` | S3 配置（SQLite DB 传输），env: `CLOUD_S3_*` |
| `storage.resource` | S3/MinIO 配置（图片/文件），env: `RESOURCE_S3_*` |
| `postgresql` | PostgreSQL 连接信息，env: `PG_*` |
| `analyzer` | 分析引擎开关与后端选择（`jieba`） |
| `agent` | AI Agent 模型档位（`default`/`quick`/`deep`，是模型选择 key 而非 agent 类型），env: `MODELS_<NAME>_{MODEL,BASE_URL,API_KEY}` |
| `knowledge` | 知识库开关与 embedding 配置（`enabled`/`embedding_*`/`top_k`），env: `KNOWLEDGE_*`；本机 embedding 走 Ollama |
| `web` | FastAPI 监听地址与端口，env: `WEB_*` |

### 关键环境变量

```bash
# Email
EMAIL_FROM_ADDR    # 发件人地址
EMAIL_TO_ADDR      # 收件人地址
EMAIL_PASSWORD     # SMTP 授权码

# S3（SQLite 传输）
CLOUD_S3_ENDPOINT_URL
CLOUD_S3_BUCKET_NAME
CLOUD_S3_ACCESS_KEY_ID
CLOUD_S3_SECRET_ACCESS_KEY
CLOUD_S3_REGION

# S3（图片/资源）
RESOURCE_S3_ENDPOINT_URL
RESOURCE_S3_BUCKET_NAME
RESOURCE_S3_ACCESS_KEY_ID
RESOURCE_S3_SECRET_ACCESS_KEY

# PostgreSQL
PG_HOST / PG_PORT / PG_DATABASE / PG_USER / PG_PASSWORD

# LLM（agent.models 的 env 覆盖，每档一组）
MODELS_DEFAULT_MODEL / MODELS_DEFAULT_BASE_URL / MODELS_DEFAULT_API_KEY
MODELS_QUICK_MODEL   / MODELS_QUICK_BASE_URL   / MODELS_QUICK_API_KEY
MODELS_DEEP_MODEL    / MODELS_DEEP_BASE_URL    / MODELS_DEEP_API_KEY

# 知识库 embedding（默认指向本地 Ollama）
KNOWLEDGE_ENABLED
KNOWLEDGE_EMBEDDING_BASE_URL   # http://localhost:11434/v1
KNOWLEDGE_EMBEDDING_API_KEY    # Ollama 不需要真实 key，填任意非空值
KNOWLEDGE_EMBEDDING_MODEL      # nomic-embed-text
KNOWLEDGE_EMBEDDING_DIM        # 768，必须与建表时的向量维度一致
KNOWLEDGE_TOP_K
```

## 知识库 embedding

知识库检索需要独立的 embedding 服务（DeepSeek 无 embedding 端点）：默认走本地 Ollama 的 `nomic-embed-text`（768 维），也可把 `KNOWLEDGE_EMBEDDING_BASE_URL` 指向任意 OpenAI 兼容 `/v1/embeddings` 服务。向量维度在建表时固化，换模型需重建 `knowledge_chunks`。

## 基础设施

- Docker（本地 PostgreSQL 16 + MinIO；compose 里的对象存储由 **Silo** 提供 —— MinIO 社区版已归档、官方镜像下架，Silo 是其社区 fork，S3 API / `MINIO_*` 环境变量 / `.minio.sys` 磁盘格式全兼容）
