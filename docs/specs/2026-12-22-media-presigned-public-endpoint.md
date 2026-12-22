# 图片 presigned URL 增加浏览器可达 public endpoint（短设计，item 79）

- 日期：2026-12-22
- 对应 Item：item 79
- 类型：小改 / bug fix（短设计）

## 背景与根因

- 现象：`/news/506877` 的 6 张正文图片已抓取入库（DB content 6 个图片 markdown，MinIO 6 个对象都在，页面 HTML 有 6 个 `<img>`），但主人 Chrome 里 6 张全部空白（空图占位）；服务端日志显示 Chrome 请求 `/media/...` 均得到 307 跳转。干净 Chrome 159、curl 走同一链路均 200。
- 链路：`web/news.py:453` `media_proxy` 对 `S3Storage` 调 `storage.get(path)`（`web/news.py:459`）→ `S3Storage.get`（`storage/files.py:132`）→ `S3Client.presigned_get_url`（`storage/s3.py:267`），返回 307 让浏览器直连 presigned URL。
- 根因：presigned URL 用的是 `storage.resource.endpoint_url`（服务端 boto3 client 的内网/本机地址，本机为 `http://localhost:9000`）。该配置是给**服务端**访问 MinIO 用的，现在被直接当成**浏览器**访问地址，并且与页面访问地址 `127.0.0.1:8000` 不是同一 host（`localhost` vs `127.0.0.1`）。这里缺少“浏览器可达的 public endpoint”配置层。
- 附带问题：`/news/445471` 的图片在 MinIO 中 404，文件只在本地 `output/news/2026-12-21/images/9Ap8egDKwm_740x4726.jpg`（item 66 重抓验证走 `cli/grab.py`，该工具设计上用 `LocalStorage` 存本地）。这是独立的数据缺失，不是线上抓取链路问题。

## 方案与取舍（主人已定：方案 A）

**A. 保留浏览器直连 presigned URL，增加浏览器可达的 public endpoint 配置**
- `storage.resource` 新增可选配置 `public_endpoint_url`，对应环境变量 `RESOURCE_S3_PUBLIC_ENDPOINT_URL`，未配置时回退 `endpoint_url`。
- 服务端上传/存在性检查继续用内部 `endpoint_url`；**仅生成 presigned URL** 时使用 `public_endpoint_url` 的 client（签名绑定 host，必须用浏览器实际访问的 host 签）。不改 `/media/` 的 307 逻辑，服务端零新增图片流量。
- 本机部署配置 `http://127.0.0.1:9000`；生产/远程按实际浏览器可达域名或 CDN 地址配置。

**B. 后端同源流式代理（未采用）**：`/media/` 由 FastAPI 从 MinIO 读对象再回给浏览器。链路最短但会让所有静态图片流量过应用服务器，失去 object storage/CDN 直连的好处；主人否决，仅在未来 MinIO 确实无法被浏览器访问或需要鉴权/水印时再考虑。

## 目标与非目标

**目标（Done means）**
- `RESOURCE_S3_PUBLIC_ENDPOINT_URL` / `storage.resource.public_endpoint_url` 生效：presigned URL 的 host 是 public endpoint；未配置或与 `endpoint_url` 相同时行为与现在完全一致（只建一个 client）。
- 服务端所有非 presign 的 S3 操作（upload、exists/head、download、list）仍走内部 `endpoint_url` client。
- 补单元测试覆盖配置读取、public client 选择、回退行为。
- 部署后本机 `http://127.0.0.1:8000/news/506877` 的图片 URL 跳转到 `http://127.0.0.1:9000/...` 并 200；`/news/445471` 补传后图片 200。

**非目标**
- 不改 `/media/{path}` 路由与模板/`_resolve_image_paths`；
- 不改 `cli/grab.py` 的 `LocalStorage` 行为；
- 不做 CDN 缓存头、图片鉴权、缩略图等；
- 不支持 public endpoint 相对路径或反向代理路径前缀（只接受绝对 URL，与现有 `endpoint_url` 一致）。

## 技术上下文与改动点

- `storage/s3.py:43` `S3Client.__init__`：把 boto3 client 构造提成 helper（同一 boto config：path addressing、SigV4/SigV2 自动、`proxies={}` 本地判断、`max_pool_connections`）；`_ensure_bucket` 只对内部 client 执行。
  - 新增参数 `public_endpoint_url: str = ""`；规范化规则与 `endpoint_url` 相同（无 scheme 补 `https://`）。若 public 非空且与内部规范化后不同，则另建 `self._presign_client`；否则 `self._presign_client = self._client`。
  - `presigned_get_url`（`storage/s3.py:267`）改用 `self._presign_client`。
  - `init_by_config`（`storage/s3.py:292`）把 `config.get("public_endpoint_url", "")` 传入；必填校验仍只看原 4 个键，public 可选。
- `config.py:222` `_load_storage_config` 的 `resource` 增加 `public_endpoint_url`：`_get_env_str("RESOURCE_S3_PUBLIC_ENDPOINT_URL") or resource.get("public_endpoint_url", "")`。
- `config/config.yaml:315` `storage.resource` 增加 `public_endpoint_url: ""`；`env.example` 增加 `export RESOURCE_S3_PUBLIC_ENDPOINT_URL=""`。
- `storage/files.py`、`web/news.py`、`web/app.py` 不需改动（`S3Storage.__init__` 已把整个 config 传给 `S3Client.init_by_config`，`presigned_get_url` 自动走 public client）。

## 边界与错误处理

- `public_endpoint_url` 为空 → 仅内部 client，presign 与现在一致（不额外建 client）。
- `public_endpoint_url == endpoint_url`（规范化后）→ 复用内部 client，不重复建 client。
- public client 构造失败（URL 非法等）→ 初始化时抛错（fail fast，与内部 client 一致），不静默回退。
- presign 失败行为不变（`presigned_get_url` 返回 `None`，`S3Storage.get` 回退返回 path）。
- 本机部署时 `.env`（未跟踪）补 `RESOURCE_S3_PUBLIC_ENDPOINT_URL="http://127.0.0.1:9000"`；不改已入库的 `endpoint_url`（crawler 上传/存在性检查继续用 `http://localhost:9000`）。

## 数据操作（部署后）

- 把本地 `output/news/2026-12-21/images/9Ap8egDKwm_740x4726.jpg` 上传到 resource S3 bucket `newsradar`，key `news/2026-12-21/images/9Ap8egDKwm_740x4726.jpg`，ContentType `image/jpeg`；验证 `/media/news/2026-12-21/images/9Ap8egDKwm_740x4726.jpg` 307 → 200 且为 JPEG。

## 测试与验证

- Modify：`storage/s3.py`、`config.py`、`config/config.yaml`、`env.example`
- Test：新增 `tests/test_storage_s3_public_endpoint.py`
  - 配置读取：env 优先 / yaml 次之 / 都空为 `""`；
  - `S3Client` 配 public endpoint：boto3 client 建两次（内部/公网 endpoint 各自 host）；`presigned_get_url` 调 public client；`upload/object_exists` 调内部 client；
  - 未配或与 endpoint 相同：只建一次 client，presign 用内部 client；
  - `S3Storage.get` 返回带 public host 的 URL（mock `S3Client.init_by_config`）。
- 运行：`uv run pytest -q tests/test_storage_s3_public_endpoint.py tests/test_web_routes.py tests/test_delete.py`（相关既有 S3 mock 测试一起过）。
- 部署后：重启 daemon 后 `curl -s -D - -o /dev/null http://127.0.0.1:8000/media/news/2026-12-22/images/9935833c-1f08-435a-84ae-49e1e3339307.png` 的 Location host 为 `127.0.0.1:9000`，`curl -sL` 得 200 PNG；浏览器加载 `/news/506877` 6 张图与 `/news/445471` 1 张图。

## 风险与遗留

- 主人当前 Chrome 实例拦截/失败的确切原因未查明（服务端日志只见 307 后浏览器未拿到图）；若根因是 Chrome 对回环跨源/本地网络访问权限的整体拦截而非 `localhost` 与 `127.0.0.1` 的差异，换 `127.0.0.1:9000` 可能仍不生效，届时需要主人现场确认或转方案 B / 换可达域名。这是本方案已知未验证点。
- 只在本机验证 `http://127.0.0.1:9000`；其他部署需配置各自 public endpoint 才能让浏览器取图。
