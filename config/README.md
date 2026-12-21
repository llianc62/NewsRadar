# `config/` — project data files

This directory holds **data** configuration files consumed at runtime
(`config.yaml`, `frequency_words.txt`).

⚠️ **Do not add `__init__.py` or any `.py` file here.**

The loader lives in the top-level `config.py` module. Python resolves
`import config` to that module only as long as this directory stays a
plain data folder. If an `__init__.py` appears here, the directory
becomes a package and **shadows** `config.py`, breaking
`from config import load_config` with an `ImportError` at startup.

## 配置键说明（下载器重构）

`config.yaml` 的 `crawler` 段新增：

| 键 | 默认值 | 说明 |
|----|--------|------|
| `source_workers` | 8 | 并行抓源线程池大小（<1 钳 1）；每配置来源一个 Fetcher 实例 |
| `image_max_workers` | 16 | 独立图片更新 pipeline 的 HTTP worker 数（<1 钳 1） |
| `download_images` | true | 图片更新 pipeline 开关；false 时不下载图片、不记图片失败，正文保留远程图片 URL |
| `image_update_circle` | 60 | 图片更新 job 调度间隔（分钟） |
| `proxy_bypass_hosts` | ["csrc.gov.cn"] | HTTP 直连主机列表（含子域，规范化小写/去 www/去端口路径）；命中时使用 `requests.Session(trust_env=False)`，**副作用**：同时忽略所有环境代理（`HTTP(S)_PROXY`/`ALL_PROXY`）、`NO_PROXY`、`REQUESTS_CA_BUNDLE`、`CURL_CA_BUNDLE`、`.netrc` 等证书/认证环境变量 |

`postgresql.max_connections` 默认值 10 → **48**（预算：主链路 `max_workers` 20 + 图片 `image_max_workers` 16 + web/sync/其余余量 12）；低配环境显式改小到并发以下时会抛 PoolError。
