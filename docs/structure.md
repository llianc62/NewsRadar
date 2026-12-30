# 项目结构与扩展开发

## 项目结构

```
NewsRadar/
├── main.py                  # Daemon 入口（FastAPI + 定时任务）
├── config.py                # 配置加载（.env + YAML + env 合并，env 优先）
├── config/                  # 运行时配置与数据
│   ├── config.yaml          # 默认配置文件
│   └── frequency_words.txt  # 通知关键词词表
├── env.example              # 环境变量模板（cp 成 .env）
├── .python-version          # 钉住 Python 3.13
├── docker-compose.yml       # PostgreSQL(pgvector) + MinIO
├── utils.py                 # 时间格式化、URL 规范化
├── news/
│   ├── crawler.py           # Crawler — fetch→enrich→analyze→persist 编排
│   ├── models.py            # NewsItem / NewsData dataclass
│   ├── constants.py         # Tier / source type / sentiment 常量
│   ├── keywords.py          # frequency_words.txt 解析 + 关键词匹配
│   ├── notifier.py          # HTML 报告 + SMTP 邮件发送
│   ├── images.py            # ImageProcessor — 并发下载 + 路径替换
│   ├── fetcher/
│   │   ├── fetcher.py       # Fetcher ABC
│   │   ├── newsnow.py       # NewsnowFetcher — 热点列表 API
│   │   └── rss.py           # RssFetcher — RSS/Atom/JSON Feed
│   ├── parser/
│   │   ├── parser.py        # HtmlParser 基类 — 三级提取流水线
│   │   ├── registry.py      # Registry — source_id/域名 三级路由
│   │   └── sites/           # 24 个站点定制解析器（29 条注册）
│   └── analyzer/
│       ├── analyzer.py      # Analyzer 抽象基类
│       ├── jieba.py         # JiebaAnalyzer — heat + sentiment + keywords
│       └── agent.py         # AgentAnalyzer 预留桩
├── storage/
│   ├── postgres.py          # PostgreSQL 后端（连接池 + UPSERT + 全文搜索 + Agent 表）
│   ├── postgres.sql         # PG schema DDL
│   ├── sqlite.py            # SQLite 后端（按日分库）
│   ├── sqlite.sql           # SQLite schema DDL
│   ├── s3.py                # S3/MinIO 客户端
│   └── files.py             # FileStorage ABC（Local / S3 实现）
├── agent/                   # AI Agent 子系统
│   ├── Agent.md             # 系统级基座提示词
│   ├── agent.py             # DefaultAgent 编排器
│   ├── executor.py          # ReAct / Direct 推理循环
│   ├── model_hub.py         # ModelHub 多模型池
│   ├── memory.py            # MemoryModule（短期/长期记忆）
│   ├── factory.py           # AgentFactory 统一构造（build / start）
│   ├── data.py              # AgentDefinition / AgentKnowledge
│   ├── llm/                 # LLM 客户端（base / openai / anthropic / deepseek）
│   ├── tools/               # @tool 装饰器 + Registry + 内置工具
│   ├── knowledge/           # pgvector 知识库（chunker / embedding / engine / store）
│   ├── mcp/                 # MCP Server（news_server）+ Client + MCPTool
│   └── agents/              # 9 个角色定义 markdown
├── web/
│   ├── app.py               # FastAPI 应用工厂（lifespan / state / routers）
│   ├── news.py              # 新闻路由（hot-news / detail / trigger / refetch / SSE）
│   ├── agent.py             # Agent 聊天路由 + WebSocket
│   ├── settings.py          # 设置面板路由
│   ├── background.py        # BackgroundTaskRunner 通用后台任务执行器
│   ├── notification.py      # NotificationState — 内存通知 + SSE
│   ├── config.py            # Jinja2 模板渲染配置
│   ├── static/              # 静态资源（CSS / JS）
│   └── templates/           # Jinja2 模板
├── cli/                     # CLI 入口（crawl / notify / grab / db / knowledge / agent）
├── data/                    # 情感词典（正/负/否定/程度，IDF 语料从 DB 统计）
├── scripts/                 # 一次性数据迁移脚本（fonts / tag hash / tier）
├── tests/                   # 46 个测试文件 + parser_sites/（20 个站点 fixture）
├── docs/                    # 模块设计文档（含 docs/agent/ AI 子系统设计）
└── .github/workflows/       # CI 工作流（crawler.yml + notifier.yml）
```

## 扩展开发

### 添加新站点解析器

1. 创建 `news/parser/sites/<site>.py`，继承 `HtmlParser`，覆写 `_extract()` 和/或 `_preprocess()`
2. 在 `news/parser/sites/__init__.py` 中注册：
   ```python
   registry.register("source_id", SiteParser(), domains=["example.com"])
   ```
3. 在 `tests/parser_sites/` 添加真实 HTML fixture 测试

详见 [docs/parser.md](docs/parser.md)。
