# CLI 命令

首次使用前安装依赖：`uv sync`、`uv pip install pytest`、`crawl4ai-setup`（安装 patchright 浏览器，WAF 站点抓取用）。

```bash
# 抓取新闻（SQLite 模式，用于 CI）
python -m cli crawl

# 发送通知邮件
python -m cli notify

# 单 URL 测试正文提取
python -m cli grab-one "https://example.com" --output-style markdown
python -m cli grab-one "https://example.com" --output-style postgresql --images

# 数据库维护
python -m cli db clear --start "2026-07-02" --end "2026-07-04" --force
python -m cli db clear --all --force

# 知识库（pgvector，需 knowledge.enabled: true + embedding key）
python -m cli knowledge ingest path/to/doc.md --namespace buffett   # 导入文档
python -m cli knowledge search "查询语句" --namespace buffett        # 语义检索
python -m cli knowledge list --namespace buffett                    # 查看切片数
python -m cli knowledge clear --namespace buffett --force           # 清空命名空间

# Agent 定义管理
python -m cli agent create --input agent/agents/buffett.md   # 导入角色定义
python -m cli agent list                                     # 列出所有定义
python -m cli agent delete <id> --force                      # 删除定义

# MCP Server（独立模式）
python -m agent.mcp.news_server                            # stdio（默认）
python -m agent.mcp.news_server --transport sse --port 8001  # HTTP SSE
```

## 运行测试

```bash
pytest
pytest --cov=. --cov-report=term-missing
pytest tests/test_parser.py::TestTrimNoise::test_trims_footer_copyright -v
```
