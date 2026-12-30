"""Personal WeChat channel using Tencent's iLink / ClawBot HTTP API.

The first version intentionally supports only allowlisted one-to-one text chats.
It reuses NewsRadar's AgentFactory and PostgreSQL-backed agent sessions; it does
not depend on an OpenClaw runtime or the OpenClaw channel-plugin contract.
Text command ``/agent <名字或ID>`` switches roles per sender (same PG session);
``weixin.agent_id`` configures the channel's default role (empty = 默认助手).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin
from uuid import uuid4

import httpx

from agent.factory import DEFAULT_ASSISTANT_ID, default_assistant_definition
from agent.handover import resolve_session_owner_agent

logger = logging.getLogger("agent.weixin")

# /agent 命令的精确前缀与"回默认助手"别名
_AGENT_CMD = "/agent"
_DEFAULT_ALIASES = ("默认", "default", "默认助手")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
# Tencent's current iLink protocol doc requires compatible clients to identify
# the openclaw-weixin protocol generation first, followed by their own version.
ILINK_PROTOCOL_VERSION = "3.0.0-beta-1"
NEWSRADAR_VERSION = "2.0.0"
BOT_AGENT = f"NewsRadar/{NEWSRADAR_VERSION}"
MAX_SEEN_MESSAGE_IDS = 1000
DEFAULT_LONG_POLL_TIMEOUT_MS = 35_000
DEFAULT_API_TIMEOUT_MS = 15_000
SESSION_EXPIRED_ERRCODE = -14


class IlinkError(RuntimeError):
    """An HTTP or application-level iLink error."""


def _protocol_version_tuple(
    version: str = ILINK_PROTOCOL_VERSION,
) -> tuple[int, int, int]:
    match = re.match(r"^\D*(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        return 0, 0, 0
    return tuple(int(part) for part in match.groups())


def _client_version_header() -> str:
    major, minor, patch = _protocol_version_tuple()
    return str(((major & 0xFF) << 16) | ((minor & 0xFF) << 8) | (patch & 0xFF))


def _base_info() -> dict[str, str]:
    return {
        "channel_version": f"{ILINK_PROTOCOL_VERSION}/newsradar-{NEWSRADAR_VERSION}",
        "bot_agent": BOT_AGENT,
    }


def _uin_header() -> str:
    return base64.b64encode(str(secrets.randbits(32)).encode("ascii")).decode("ascii")


def account_path(raw_path: str) -> Path:
    """Resolve the configured account file path."""
    return Path(raw_path).expanduser()


def load_account(path: str | Path) -> dict[str, Any] | None:
    """Read the locally stored iLink credentials and channel state."""
    account_file = Path(path).expanduser()
    if not account_file.is_file():
        return None
    try:
        data = json.loads(account_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise IlinkError(f"微信账号文件不可读取或格式错误：{account_file}") from exc
    if (
        not isinstance(data, dict)
        or not data.get("token")
        or not data.get("account_id")
    ):
        raise IlinkError(f"微信账号文件缺少必要凭证：{account_file}")
    return data


def save_account(path: str | Path, account: dict[str, Any]) -> None:
    """Atomically save credentials/state with owner-only permissions."""
    account_file = Path(path).expanduser()
    account_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        account_file.parent.chmod(0o700)
    except OSError:
        pass

    fd, temp_name = tempfile.mkstemp(
        prefix=f".{account_file.name}.", suffix=".tmp", dir=account_file.parent
    )
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(account, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, account_file)
        try:
            account_file.chmod(0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


class IlinkClient:
    """Small async HTTP client for the text-only part of Tencent iLink."""

    def __init__(
        self,
        *,
        base_url: str = ILINK_BASE_URL,
        token: str = "",
        timeout_ms: int = DEFAULT_API_TIMEOUT_MS,
        http_client: httpx.AsyncClient | None = None,
    ):
        self.base_url = base_url.rstrip("/") + "/"
        self.token = token
        self.timeout_ms = timeout_ms
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_ms / 1000),
            follow_redirects=False,
        )

    async def close(self) -> None:
        if self._owns_client and not self._http.is_closed:
            await self._http.aclose()

    @staticmethod
    def _common_headers() -> dict[str, str]:
        return {
            "iLink-App-Id": "bot",
            "iLink-App-ClientVersion": _client_version_header(),
        }

    def _post_headers(self, *, authenticated: bool) -> dict[str, str]:
        headers = {
            **self._common_headers(),
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": _uin_header(),
        }
        if authenticated and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def _get_json(
        self,
        endpoint: str,
        *,
        timeout_ms: int = DEFAULT_API_TIMEOUT_MS,
    ) -> dict[str, Any]:
        url = urljoin(self.base_url, endpoint)
        response = await self._http.get(
            url,
            headers=self._common_headers(),
            timeout=timeout_ms / 1000,
        )
        if not response.is_success:
            raise IlinkError(f"iLink GET {endpoint} 返回 HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise IlinkError(f"iLink GET {endpoint} 返回了无效 JSON") from exc
        if not isinstance(body, dict):
            raise IlinkError(f"iLink GET {endpoint} 返回格式不正确")
        return body

    async def _post_json(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        authenticated: bool = True,
        include_base_info: bool = True,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        body = dict(payload)
        if include_base_info:
            body["base_info"] = _base_info()
        url = urljoin(self.base_url, endpoint)
        response = await self._http.post(
            url,
            headers=self._post_headers(authenticated=authenticated),
            json=body,
            timeout=(timeout_ms or self.timeout_ms) / 1000,
        )
        if not response.is_success:
            raise IlinkError(f"iLink POST {endpoint} 返回 HTTP {response.status_code}")
        if not response.content:
            return {}
        try:
            result = response.json()
        except ValueError as exc:
            raise IlinkError(f"iLink POST {endpoint} 返回了无效 JSON") from exc
        if not isinstance(result, dict):
            raise IlinkError(f"iLink POST {endpoint} 返回格式不正确")
        return result

    async def request_qr(self, *, verify_pin: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"local_token_list": []}
        if verify_pin:
            pin_json = json.dumps({"verify_pin": 1}, separators=(",", ":"))
            payload["bot_spam_business_data"] = base64.b64encode(
                pin_json.encode("utf-8")
            ).decode("ascii")
        return await self._post_json(
            "ilink/bot/get_bot_qrcode?bot_type=3",
            payload,
            authenticated=False,
            include_base_info=False,
        )

    async def qr_status(
        self, qrcode_value: str, verify_code: str = ""
    ) -> dict[str, Any]:
        endpoint = f"ilink/bot/get_qrcode_status?qrcode={quote(qrcode_value, safe='')}"
        if verify_code:
            endpoint += f"&verify_code={quote(verify_code, safe='')}"
        return await self._get_json(endpoint, timeout_ms=40_000)

    async def get_updates(
        self,
        sync_buf: str,
        *,
        timeout_ms: int = DEFAULT_LONG_POLL_TIMEOUT_MS,
    ) -> dict[str, Any]:
        return await self._post_json(
            "ilink/bot/getupdates",
            {"get_updates_buf": sync_buf},
            timeout_ms=timeout_ms + 5_000,
        )

    async def send_text(
        self,
        *,
        recipient: str,
        text: str,
        context_token: str = "",
    ) -> None:
        result = await self._post_json(
            "ilink/bot/sendmessage",
            {
                "msg": {
                    "from_user_id": "",
                    "to_user_id": recipient,
                    "client_id": str(uuid4()),
                    "message_type": 2,
                    "message_state": 2,
                    "context_token": context_token or None,
                    "item_list": [{"type": 1, "text_item": {"text": text}}],
                }
            },
        )
        code = result.get("ret", 0)
        if code not in (None, 0, "0"):
            raise IlinkError(f"sendmessage 返回错误码 {code}")


async def push_text_to_owner(weixin_cfg: dict, text: str) -> int:
    """主动推送文本给主人微信（owner_user_id），返回发送分片数。

    MCP ``weixin_notify`` 工具与 daemon/web 程序调用共用。账号每次现读
    （与 daemon 轮询共用账号，重新 login 后下一次推送生效）；通道停用、
    未登录或发送失败抛 :class:`IlinkError`，由调用方决定如何呈现。
    """
    if not weixin_cfg.get("enabled"):
        raise IlinkError("微信通道已停用")
    account = load_account(account_path(weixin_cfg["account_file"]))
    if not account or not account.get("owner_user_id"):
        raise IlinkError("微信通道未就绪（未登录或账号缺失）")
    client = IlinkClient(
        base_url=account.get("base_url") or ILINK_BASE_URL,
        token=account["token"],
    )
    max_chars = max(200, int(weixin_cfg.get("max_message_chars", 3000)))
    chunks = _split_message(_plain_text(text), max_chars)
    try:
        for chunk in chunks:
            await client.send_text(
                recipient=str(account["owner_user_id"]), text=chunk)
    finally:
        await client.close()
    return len(chunks)


def _print_qr(qr_url: str) -> None:
    """Render the QR URL in a terminal, with a link fallback."""
    if not qr_url:
        print("微信没有返回二维码链接，请重新执行登录。")
        return
    try:
        import qrcode

        qr = qrcode.QRCode(border=1)
        qr.add_data(qr_url)
        qr.make(fit=True)
        qr.print_ascii(out=sys.stdout, tty=False, invert=True)
    except (ImportError, OSError, ValueError, RuntimeError):
        print("二维码无法在当前终端渲染，请用手机打开/扫描此链接：")
    print(qr_url)


async def login_weixin(
    account_file: str | Path,
    *,
    verify_pin: bool = False,
    read_line=None,
    display_qr=None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Bind the owner's WeChat account using the self-bind QR flow."""
    client = IlinkClient(base_url=ILINK_BASE_URL, http_client=http_client)
    read_line = read_line or (lambda prompt: asyncio.to_thread(input, prompt))
    display_qr = display_qr or _print_qr
    try:
        qr_resp = await client.request_qr(verify_pin=verify_pin)
        qrcode_value = qr_resp.get("qrcode")
        qr_url = qr_resp.get("qrcode_img_content")
        if not qrcode_value or not qr_url:
            raise IlinkError("微信未返回有效的绑定二维码。")
        print("请使用你自己的微信账号扫描下方二维码并确认绑定：")
        display_qr(str(qr_url))

        current_base_url = ILINK_BASE_URL
        pending_pin = ""
        refresh_count = 0
        while True:
            client.base_url = current_base_url.rstrip("/") + "/"
            try:
                result = await client.qr_status(str(qrcode_value), pending_pin)
            except httpx.TransportError:
                logger.warning("微信二维码状态轮询遇到网络错误，将重试")
                await asyncio.sleep(1)
                continue
            status = str(result.get("status", "wait"))
            if "need_verifycode" in status:
                pending_pin = await read_line("输入手机微信显示的 PIN 码后回车：")
                continue
            if status == "scaned":
                pending_pin = ""
                await asyncio.sleep(1)
                continue
            if status == "scaned_but_redirect":
                redirect_host = result.get("redirect_host")
                if redirect_host:
                    current_base_url = f"https://{redirect_host}"
                continue
            if status == "expired":
                refresh_count += 1
                if refresh_count > 3:
                    raise IlinkError("二维码多次过期，请重新执行登录。")
                client.base_url = ILINK_BASE_URL + "/"
                qr_resp = await client.request_qr(verify_pin=verify_pin)
                qrcode_value = qr_resp.get("qrcode")
                qr_url = qr_resp.get("qrcode_img_content")
                if not qrcode_value or not qr_url:
                    raise IlinkError("刷新二维码失败，请重新执行登录。")
                print("二维码已刷新，请重新扫描：")
                display_qr(str(qr_url))
                current_base_url = ILINK_BASE_URL
                continue
            if status == "verify_code_blocked":
                raise IlinkError("PIN 输入次数过多，请稍后重新登录。")
            if status == "binded_redirect":
                raise IlinkError(
                    "该微信 Bot 已绑定到其他运行实例。请先在旧实例解绑或停止旧轮询，再重新登录。"
                )
            if status == "confirmed":
                token = result.get("bot_token")
                account_id = result.get("ilink_bot_id")
                owner_user_id = result.get("ilink_user_id")
                if not token or not account_id or not owner_user_id:
                    raise IlinkError("登录确认响应缺少 Bot 凭证或扫码用户 ID。")
                account = {
                    "token": token,
                    "account_id": account_id,
                    "base_url": result.get("baseurl") or ILINK_BASE_URL,
                    "owner_user_id": owner_user_id,
                    "get_updates_buf": "",
                    "seen_message_ids": [],
                    "agent_sessions": {},
                }
                save_account(account_file, account)
                print(
                    f"微信绑定成功，凭证已安全保存到 {Path(account_file).expanduser()}"
                )
                return account
            await asyncio.sleep(1)
    finally:
        await client.close()


def _message_text(message: dict[str, Any]) -> str:
    """Extract supported text items from an inbound iLink message."""
    parts: list[str] = []
    for item in message.get("item_list") or []:
        if not isinstance(item, dict) or str(item.get("type")) != "1":
            continue
        text_item = item.get("text_item") or {}
        if isinstance(text_item, dict) and text_item.get("text"):
            part = str(text_item["text"]).strip()
            if part:
                parts.append(part)
    return "\n".join(parts).strip()


def _parse_agent_command(text: str) -> str | None:
    """识别 ``/agent [名字或ID]`` 命令;返回命令参数,非命令返回 None。"""
    stripped = text.strip()
    if not stripped.lower().startswith(_AGENT_CMD):
        return None
    rest = stripped[len(_AGENT_CMD):]
    if rest and not rest[0].isspace():
        return None  # /agents 之类的前缀碰撞不算命令
    return rest.strip()


_SESSION_TITLE_CHARS = 20


def _session_title(text: str) -> str:
    """会话标题:首条消息截断(同聊天软件惯例);命令/空文本回退固定名。

    openid 对用户毫无可读性,不用作标题。
    """
    content = (text or "").strip().replace("\n", " ")
    if not content or content.startswith("/agent"):
        return "微信私聊"
    return f"微信 · {content[:_SESSION_TITLE_CHARS]}"


def _plain_text(text: str) -> str:
    """Remove common Markdown markers before sending a WeChat text bubble."""
    result = re.sub(r"```[^\n]*\n?([\s\S]*?)```", lambda m: m.group(1).strip(), text)
    result = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", result)
    result = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", result)
    result = re.sub(r"^\s{0,3}#{1,6}\s+", "", result, flags=re.MULTILINE)
    result = re.sub(
        r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), result
    )
    result = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"\1", result)
    return result.strip()


def _split_message(text: str, max_chars: int) -> list[str]:
    """Split a long response into bounded text messages, preferring line breaks."""
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > max_chars:
        boundary = text.rfind("\n", 0, max_chars)
        if boundary < max_chars // 2:
            boundary = max_chars
        chunks.append(text[:boundary].strip())
        text = text[boundary:].strip()
    if text:
        chunks.append(text)
    return chunks


class WeixinChannel:
    """Poll iLink and dispatch allowlisted text messages to NewsRadar's Agent."""

    def __init__(self, config: dict, db, agent_factory, agent_config: dict):
        self.config = config
        self.db = db
        self.agent_factory = agent_factory
        self.agent_config = agent_config
        self.account_file = account_path(config["account_file"])
        self.account: dict[str, Any] | None = None
        self.client: IlinkClient | None = None
        # agent 缓存按 (sender, defn_id) 隔离;_current 记录各 sender 当前角色
        self._agents: dict[str, Any] = {}
        self._current: dict[str, str] = {}
        self._default_defn_id = str(config.get("agent_id") or "")

    async def run(self) -> None:
        try:
            self.account = load_account(self.account_file)
            if not self.account:
                logger.error(
                    "微信通道已启用但没有账号凭证；先运行 `python -m cli weixin login`"
                )
                return

            owner_id = str(self.account.get("owner_user_id") or "")
            configured_allowlist = {
                str(x) for x in self.config.get("allow_from", []) if x
            }
            self.allow_from = configured_allowlist or (
                {owner_id} if owner_id else set()
            )
            if not self.allow_from:
                logger.error("微信通道没有安全白名单，拒绝启动")
                return

            self.client = IlinkClient(
                base_url=self.account.get("base_url") or ILINK_BASE_URL,
                token=self.account["token"],
            )
            if self._default_defn_id:
                defn = await asyncio.to_thread(
                    self.db.get_agent_definition, self._default_defn_id
                )
                if defn is None:
                    logger.warning(
                        "weixin.agent_id=%s 在 agent_definitions 中不存在,"
                        "微信通道回退默认助手",
                        self._default_defn_id,
                    )
                    self._default_defn_id = ""
            await self._restore_interrupted_message()
            logger.info(
                "微信 iLink 通道已启动（只处理 allowlist 私聊；不记录 Bot token）"
            )
            await self._poll_loop()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("微信 iLink 通道启动/运行失败")
        finally:
            if self.client is not None:
                await self.client.close()

    async def notify_text(self, text: str) -> None:
        """主动推送文本给主人（owner_user_id），供定时推送 job 使用。

        通道未就绪（未登录/未轮询）抛 :class:`IlinkError`，由调用方
        捕获转错误文本；分片沿用私聊回复的 ``_split_message`` 语义。
        MCP 推送走模块级 :func:`push_text_to_owner`（不依赖轮询实例）。
        """
        owner = ""
        if self.account is not None:
            owner = str(self.account.get("owner_user_id") or "")
        if self.client is None or not owner:
            raise IlinkError("微信通道未就绪（未登录或账号缺失）")
        max_chars = max(200, int(self.config.get("max_message_chars", 3000)))
        for chunk in _split_message(text, max_chars):
            await self.client.send_text(recipient=owner, text=chunk)

    async def _restore_interrupted_message(self) -> None:
        """Avoid automatically replaying an agent turn interrupted by a crash."""
        assert self.account is not None
        message_id = self.account.pop("in_progress_message_id", None)
        if not message_id:
            return
        seen = [str(value) for value in self.account.get("seen_message_ids", [])]
        if str(message_id) not in seen:
            seen.append(str(message_id))
        self.account["seen_message_ids"] = seen[-MAX_SEEN_MESSAGE_IDS:]
        save_account(self.account_file, self.account)
        logger.warning(
            "微信上一条消息在 Agent 执行中被进程中断；为避免重复工具操作未自动重跑，请从微信重新发送"
        )

    async def _poll_loop(self) -> None:
        assert self.account is not None and self.client is not None
        failures = 0
        while True:
            try:
                cursor = str(self.account.get("get_updates_buf") or "")
                response = await self.client.get_updates(cursor)
                raw_code = response.get("errcode", response.get("ret", 0))
                try:
                    code = int(raw_code) if raw_code is not None else 0
                except (TypeError, ValueError):
                    code = -1
                if code != 0:
                    if code == SESSION_EXPIRED_ERRCODE:
                        logger.error(
                            "微信 iLink 登录凭证已过期或通道被其他轮询器占用；停止通道，请重新运行 login"
                        )
                        return
                    raise IlinkError(f"getupdates 返回错误码 {code}")

                failures = 0
                messages = response.get("msgs") or []
                for message in messages:
                    if not isinstance(message, dict):
                        continue
                    message_id = str(
                        message.get("message_id") or message.get("client_id") or ""
                    )
                    seen_list = [
                        str(value) for value in self.account.get("seen_message_ids", [])
                    ]
                    seen = set(seen_list)
                    if message_id and message_id in seen:
                        continue
                    if message_id:
                        self.account["in_progress_message_id"] = message_id
                        save_account(self.account_file, self.account)
                    try:
                        await self._handle_message(message)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("处理微信消息失败")
                        await self._send_error_notice(message)
                    finally:
                        if message_id:
                            seen_list.append(message_id)
                            self.account["seen_message_ids"] = seen_list[
                                -MAX_SEEN_MESSAGE_IDS:
                            ]
                            self.account.pop("in_progress_message_id", None)
                            save_account(self.account_file, self.account)

                new_cursor = response.get("get_updates_buf")
                if new_cursor:
                    self.account["get_updates_buf"] = str(new_cursor)
                    save_account(self.account_file, self.account)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the poller must survive transient API/agent failures
                failures += 1
                delay = 30 if failures >= 3 else 2
                if failures >= 3:
                    failures = 0
                logger.warning("微信 iLink 轮询失败，将在 %s 秒后重试：%s", delay, exc)
                await asyncio.sleep(delay)

    async def _session_id(self, sender_id: str, title_hint: str = "") -> int:
        """每个微信发送者对应一个 PG 会话;首次私聊时创建并持久映射。

        标题取自首条消息(创建时文本在手边),openid 只留在映射里不进标题。
        """
        assert self.account is not None
        session_map = self.account.setdefault("agent_sessions", {})
        session_id = session_map.get(sender_id)
        try:
            session_id = int(session_id) if session_id else 0
        except (TypeError, ValueError):
            session_id = 0
        if session_id < 1:
            session_id = await asyncio.to_thread(
                self.db.create_agent_session, _session_title(title_hint)
            )
            session_map[sender_id] = session_id
            save_account(self.account_file, self.account)
        return session_id

    async def _build_agent(self, sender_id: str, defn_id: str, title_hint: str = ""):
        """(sender, defn_id) → (agent, session_id, actual_defn_id)。

        缓存命中直接复用(不 activate,ctx 复用同 web 默认路径);
        新建时默认助手走内置定义,角色走 DB;角色已删除则回退默认助手
        并落 _current,避免每轮重复查库重复告警。title_hint 仅在首建
        会话时用作标题。
        """
        session_id = await self._session_id(sender_id, title_hint)
        key = f"{sender_id}|{defn_id}"
        agent = self._agents.get(key)
        if agent is not None:
            return agent, session_id, defn_id

        defn = None
        if defn_id:
            defn = await asyncio.to_thread(self.db.get_agent_definition, defn_id)
            if defn is None:
                logger.warning("微信角色 %s 已不存在，回退默认助手", defn_id)
                defn_id = ""
                key = f"{sender_id}|"
                self._current[sender_id] = ""
                agent = self._agents.get(key)
        else:
            defn = default_assistant_definition()
        if agent is None:
            if defn is None:
                defn = default_assistant_definition()
            agent = self.agent_factory.build(defn)
            await agent.activate(str(session_id))
            self._agents[key] = agent
        return agent, session_id, defn_id

    def _lookup_definition(self, name_or_id: str):
        """按 ID(需 uuid 形)或名字查角色定义;同步方法,经 to_thread 调用。"""
        if _UUID_RE.match(name_or_id):
            defn = self.db.get_agent_definition(name_or_id)
            if defn is not None:
                return defn
        for defn in self.db.list_agent_definitions():
            if defn.name == name_or_id or defn.id == name_or_id:
                return defn
        return None

    async def _apply_switch(self, sender_id: str, defn_id: str) -> None:
        """切换 sender 当前角色:freeze 旧 → build/复用 → activate 重载历史。

        切回缓存 agent 时 ctx 缺其他角色期间的轮次,必须 activate
        (同 web _switch_agent 语义);同 session 不换会话。
        主会话模式:切回默认 = activate 常驻主 agent。
        """
        default_agent = getattr(self.agent_factory, "default_agent", None)
        if default_agent is not None:
            # 锁内切换（对齐 web _switch_agent）：activate 会重置记忆水位，
            # 若默认/推送轮正在常驻助手跑，锁外执行会造成 assistant 重复落库
            async with self.agent_factory.default_lock:
                old_id = self._current.get(sender_id, self._default_defn_id)
                if old_id:
                    old_agent = self._agents.get(f"{sender_id}|{old_id}")
                else:
                    old_agent = default_agent
                if old_agent is not None:
                    await old_agent.freeze()
                if defn_id:
                    cached = self._agents.get(f"{sender_id}|{defn_id}")
                    agent, defn_id = await self._build_role_agent(
                        sender_id, defn_id)
                    if cached is agent:
                        await agent.activate(
                            str(self.agent_factory.default_session_id))
                else:
                    # 切回默认必须 activate 同步常驻助手（对齐 web 语义）
                    await default_agent.activate(
                        str(self.agent_factory.default_session_id))
                self._current[sender_id] = defn_id
            return

        old_id = self._current.get(sender_id, self._default_defn_id)
        old_agent = self._agents.get(f"{sender_id}|{old_id}")
        if old_agent is not None:
            await old_agent.freeze()
        cached = self._agents.get(f"{sender_id}|{defn_id}")
        agent, session_id, _ = await self._build_agent(sender_id, defn_id)
        if cached is agent:
            await agent.activate(str(session_id))
        self._current[sender_id] = defn_id

    async def _build_role_agent(self, sender_id: str, defn_id: str):
        """主会话模式:per-(sender, defn) 角色缓存 → ``(agent, defn_id)``。

        角色已删时回退常驻默认助手且 defn_id 归空——回退判定只在这里做，
        调用方按返回值落 ``_current``，避免把失效 defn_id 写回路由表
        （否则后续每轮重复查库、重复告警）。
        """
        key = f"{sender_id}|{defn_id}"
        agent = self._agents.get(key)
        if agent is not None:
            return agent, defn_id
        defn = await asyncio.to_thread(self.db.get_agent_definition, defn_id)
        if defn is None:
            logger.warning("微信角色 %s 已不存在，回退默认助手", defn_id)
            return self.agent_factory.default_agent, ""
        agent = self.agent_factory.build(defn)
        await agent.activate(str(self.agent_factory.default_session_id))
        self._agents[key] = agent
        return agent, defn_id

    def _resolve_model_name(self) -> str:
        model_name = str(self.config.get("model") or "quick")
        configured_models = self.agent_config.get("models", {})
        if model_name not in configured_models:
            model_name = (
                "quick"
                if "quick" in configured_models
                else next(iter(configured_models))
            )
        return model_name

    async def _main_turn(self, sender_id: str, defn_id: str,
                          text: str, context_token: str) -> None:
        """主会话模式对话轮:锁内落库+收流,锁外分片发送(网络不占锁)。"""
        session_id = self.agent_factory.default_session_id
        if defn_id:
            agent, defn_id = await self._build_role_agent(sender_id, defn_id)
            if not defn_id:
                self._current[sender_id] = ""  # 角色已删，路由回默认
        else:
            agent = self.agent_factory.default_agent
        owner_agent, owner_id = await resolve_session_owner_agent(
            session_id, agent, self.agent_factory, db=self.db)
        if owner_id:
            agent = owner_agent
            self._current[sender_id] = owner_id
        async with self.agent_factory.default_lock:
            # Tool calls requiring human approval are rejected by the existing
            # normal-mode policy because no approval UI exists in this channel.
            agent.running_mode = "normal"
            parts: list[str] = []
            async for token in agent.chat_stream(
                text,
                session_id=str(session_id),
                model_name=self._resolve_model_name(),
            ):
                parts.append(token)
        # 发送在锁外（每片网络 15s 超时,锁内会阻塞 web/推送轮;同推送轮做法）
        reply = _plain_text("".join(parts)) or "我暂时没有生成可发送的回复。"
        max_chars = max(200, int(self.config.get("max_message_chars", 3000)))
        for chunk in _split_message(reply, max_chars):
            await self.client.send_text(
                recipient=sender_id, text=chunk, context_token=context_token,
            )
        extractor = getattr(self.agent_factory, "memory_extractor", None)
        if extractor is not None:
            extractor.poke("weixin", session_id)

    async def _handle_agent_command(self, sender_id: str, arg: str) -> str:
        """``/agent`` 命令路由(代码判定,不进 LLM)。"""
        if arg == "":
            defs = await asyncio.to_thread(self.db.list_agent_definitions)
            names = [d.name for d in defs if d.id != DEFAULT_ASSISTANT_ID]
            listing = "、".join(names) if names else "（暂无自定义角色）"
            return (
                f"可用角色：{listing}\n"
                "发送 /agent 名字 或 /agent ID 切换；/agent 默认 回默认助手。"
            )
        if arg in _DEFAULT_ALIASES:
            await self._apply_switch(sender_id, "")
            return "已切换到默认助手。"
        defn = await asyncio.to_thread(self._lookup_definition, arg)
        if defn is None:
            return f"没有找到角色「{arg}」。发送 /agent 查看可用角色。"
        await self._apply_switch(sender_id, defn.id)
        return f"已切换到 {defn.name}。"

    async def _handle_message(self, message: dict[str, Any]) -> None:
        assert self.account is not None and self.client is not None
        try:
            message_type = int(message.get("message_type") or 1)
        except (TypeError, ValueError):
            message_type = 1
        if message_type != 1:
            return
        sender_id = str(message.get("from_user_id") or "")
        if sender_id not in self.allow_from:
            logger.warning("忽略非白名单微信用户的消息")
            return

        text = _message_text(message)
        if not text:
            await self.client.send_text(
                recipient=sender_id,
                text="NewsRadar 微信入口首版只支持文字消息。",
                context_token=str(message.get("context_token") or ""),
            )
            return
        context_token = str(message.get("context_token") or "")

        # /agent 命令走代码路由(同输入必同结果),不进 LLM
        cmd_arg = _parse_agent_command(text)
        if cmd_arg is not None:
            reply = await self._handle_agent_command(sender_id, cmd_arg)
            await self.client.send_text(
                recipient=sender_id, text=reply, context_token=context_token
            )
            return

        defn_id = self._current.get(sender_id, self._default_defn_id)
        if getattr(self.agent_factory, "default_agent", None) is not None:
            # 主会话模式:默认/角色轮都写主会话,持跨端锁
            await self._main_turn(sender_id, defn_id, text, context_token)
            return

        session_id = await self._session_id(sender_id, title_hint=text)
        cached = self._agents.get(f"{sender_id}|{defn_id}")
        owner_agent, owner_id = await resolve_session_owner_agent(
            session_id, cached, self.agent_factory, db=self.db)
        if owner_id:
            agent = owner_agent
            self._agents[f"{sender_id}|{owner_id}"] = agent
            self._current[sender_id] = owner_id
            defn_id = owner_id
        else:
            agent, session_id, defn_id = await self._build_agent(
                sender_id, defn_id, title_hint=text
            )
        model_name = str(self.config.get("model") or "quick")
        configured_models = self.agent_config.get("models", {})
        if model_name not in configured_models:
            model_name = (
                "quick"
                if "quick" in configured_models
                else next(iter(configured_models))
            )

        # Tool calls requiring human approval are rejected by the existing
        # normal-mode policy because no approval UI exists in this channel.
        agent.running_mode = "normal"
        parts: list[str] = []
        async for token in agent.chat_stream(
            text,
            session_id=str(session_id),
            model_name=model_name,
        ):
            parts.append(token)
        reply = _plain_text("".join(parts)) or "我暂时没有生成可发送的回复。"
        max_chars = max(200, int(self.config.get("max_message_chars", 3000)))
        chunks = _split_message(reply, max_chars)
        for chunk in chunks:
            await self.client.send_text(
                recipient=sender_id,
                text=chunk,
                context_token=context_token,
            )

        # 微信会话无人 close/switch 生命周期,每轮回复后 fire-and-forget
        # 提炼,否则微信对话永远不进 agent_memories
        extractor = getattr(self.agent_factory, "memory_extractor", None)
        if extractor is not None:
            extractor.poke("weixin", session_id)

    async def _send_error_notice(self, message: dict[str, Any]) -> None:
        assert self.client is not None
        sender_id = str(message.get("from_user_id") or "")
        if sender_id not in self.allow_from:
            return
        try:
            await self.client.send_text(
                recipient=sender_id,
                text="NewsRadar 处理这条消息时出错了，请稍后重试。",
                context_token=str(message.get("context_token") or ""),
            )
        except Exception:
            logger.exception("无法向微信发送处理失败提示")
