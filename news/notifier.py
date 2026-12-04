# coding=utf-8
"""NewsRadar 通知输出层 — 邮件报告 + 微信定时推送。

邮件：关键词分组 HTML 报告 + SMTP（``run_notifier``，Cloud CI 在用），
特别关注组（``[SPECIAL_GROUPS]``）置顶显示。
微信：定时推送报告轮（``WeixinNewsNotifier``）——代码圈窗口/黑名单/
特别关注词，主会话常驻 agent 三段式成文；executor 吞异常
（``[Executor 错误]`` 前缀）时降级纯标题列表直发。
"""

import asyncio
import os
import smtplib
import sqlite3
from datetime import datetime, time, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import pytz
from jinja2 import Environment, BaseLoader

from storage.s3 import S3Client
from utils import get_configured_time

# ── Jinja2 template setup ────────────────────────────────────────────
_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "web" / "templates" / "notifier"

_env = Environment(
    loader=BaseLoader(),
    autoescape=False,  # Email HTML — we trust the template author
)


def load_template(template_name: str) -> str:
    """Read a template file from ``web/templates/notifier/``."""
    path = _TEMPLATES_DIR / template_name
    if not path.exists():
        raise FileNotFoundError(f"Template not found: {path}")
    return path.read_text(encoding="utf-8")


def render_template(template_name: str, **context: Any) -> str:
    """Load a template and render with Jinja2."""
    raw = load_template(template_name)
    template = _env.from_string(raw)
    return template.render(**context)


def build_html_report(
    grouped_items: Dict[str, List[Dict]],
    date: str,
    time_str: str,
    total_count: int,
) -> str:
    """Render the email report from the ``email_report.html`` Jinja2 template.

    Items not matching any keyword group (``__unmatched__``) are excluded.

    Args:
        grouped_items: {group_name: [item_dict, ...]} from match_and_group()
        date: YYYY-MM-DD
        time_str: HH:MM
        total_count: Total items in report

    Returns:
        Rendered HTML string.
    """
    from news.constants import TIER_LABELS, TIER_COLORS, TIER_BG

    matched = {k: v for k, v in grouped_items.items() if k != "__unmatched__"}
    return render_template(
        "email_report.html",
        date=date,
        time_str=time_str,
        total_count=total_count,
        grouped_items=matched,
        TIER_LABELS=TIER_LABELS,
        TIER_COLORS=TIER_COLORS,
        TIER_BG=TIER_BG,
    )


def save_html_report(html: str, data_dir: str, date: str, time_filename: str) -> Path:
    """Save rendered HTML report to ``{data_dir}/html/{date}/{time_filename}.html``.

    Args:
        html: Rendered HTML content.
        data_dir: Base data directory (e.g. ``"output"``).
        date: YYYY-MM-DD subdirectory.
        time_filename: Time part for filename (e.g. ``"08-30-00"``).

    Returns:
        Path to the saved file.
    """
    out_dir = Path(data_dir) / "html" / date
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{time_filename}.html"
    out_path.write_text(html, encoding="utf-8")
    print(f"[Notifier] Saved {out_path}")
    return out_path


# ── SMTP auto-detection ───────────────────────────────────────────────

SMTP_PRESETS: dict[str, tuple[str, int]] = {
    # 腾讯系
    "qq.com":            ("smtp.qq.com", 587),
    "foxmail.com":       ("smtp.qq.com", 587),
    # 网易系
    "163.com":           ("smtp.163.com", 465),
    "126.com":           ("smtp.126.com", 465),
    "yeah.net":          ("smtp.yeah.net", 465),
    # 国际
    "gmail.com":         ("smtp.gmail.com", 587),
    "outlook.com":       ("smtp-mail.outlook.com", 587),
    "hotmail.com":       ("smtp-mail.outlook.com", 587),
    "live.com":          ("smtp-mail.outlook.com", 587),
    "icloud.com":        ("smtp.mail.me.com", 587),
    "zoho.com":          ("smtp.zoho.com", 587),
    # 新浪 / 搜狐 / 阿里
    "sina.com":          ("smtp.sina.com", 587),
    "sohu.com":          ("smtp.sohu.com", 465),
    "aliyun.com":        ("smtp.aliyun.com", 465),
}

_DEFAULT_SMTP_SERVER = "smtp.qq.com"
_DEFAULT_SMTP_PORT = 587


def resolve_smtp_config(
    from_addr: str,
    smtp_server: str = "",
    smtp_port: int = 0,
) -> tuple[str, int]:
    """Resolve SMTP server and port.

    When *from_addr* is a recognised provider, use the preset values.
    Explicit *smtp_server* / *smtp_port* (from config) always take
    precedence.

    Returns:
        ``(server, port)`` tuple — guaranteed to be non-empty.
    """
    # 1. Explicit config wins
    if smtp_server and smtp_port:
        return smtp_server, smtp_port

    # 2. Auto-detect from from_addr domain
    domain = from_addr.rsplit("@", 1)[-1].strip().lower()
    preset = SMTP_PRESETS.get(domain)
    if preset is not None:
        return preset

    # 3. Partial override OR unknown domain → safe defaults
    return (
        smtp_server or _DEFAULT_SMTP_SERVER,
        smtp_port or _DEFAULT_SMTP_PORT,
    )


def send_email(
    html_content: str,
    smtp_server: str,
    smtp_port: int,
    from_addr: str,
    to_addr: str,
    password: str,
    subject: Optional[str] = None,
) -> bool:
    """Send HTML email via SMTP.

    Returns:
        True on success, False on failure.
    """
    if not subject:
        subject = "\U0001f4f0 新闻速报"

    try:
        msg = MIMEMultipart("alternative")
        msg["From"] = formataddr(("NewsRadar", from_addr))
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)

        # Plain text fallback
        text_part = MIMEText(
            "请使用支持 HTML 的邮件客户端查看。",
            "plain",
            "utf-8",
        )
        msg.attach(text_part)

        # HTML part
        html_part = MIMEText(html_content, "html", "utf-8")
        msg.attach(html_part)

        # Connect and send
        if smtp_port == 465:
            server = smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=30)
        else:
            server = smtplib.SMTP(smtp_server, smtp_port, timeout=30)
            server.starttls()

        server.login(from_addr, password)
        recipients = [addr.strip() for addr in to_addr.split(",") if addr.strip()]
        server.sendmail(from_addr, recipients, msg.as_string())
        server.quit()

        print(f"[Email] Sent to {len(recipients)} recipient(s)")
        return True

    except Exception as e:
        print(f"[Email] Failed: {e}")
        return False


def _iso_to_db_format(iso_str: str | None, target_tz: str = "Asia/Shanghai") -> str | None:
    """Convert ISO 8601 string to ``YYYY-MM-DD HH:MM:SS`` for SQLite comparison.

    The input is treated as UTC (or a timezone-aware string). It is converted
    to *target_tz* before formatting because SQLite ``created_at`` values are
    stored in the configured timezone (default ``Asia/Shanghai``).

    Returns ``None`` if *iso_str* is empty or unparseable -- callers should
    treat ``None`` as "no filter".
    """
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(pytz.timezone(target_tz))
        else:
            # Naive datetime — assume already in target_tz (no conversion needed)
            pass
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        print(f"[Notifier] Failed to parse time: {iso_str!r}, ignoring filter")
        return None


# ── Rules (filters applied sequentially before keyword matching) ─────


def _pin_special_first(
    grouped: Dict[str, List[Dict]],
    word_groups: List[Dict],
) -> Dict[str, List[Dict]]:
    """把 special（特别关注）组重排到 grouped 首位，其余保持原序。

    邮件模板按 dict 顺序遍历，重排即置顶；无 special 组时原样返回。
    """
    special_names = {
        g.get("display_name", g.get("name"))
        for g in word_groups if g.get("special")
    }
    if not special_names:
        return grouped
    special = {k: v for k, v in grouped.items() if k in special_names}
    rest = {k: v for k, v in grouped.items() if k not in special_names}
    return {**special, **rest}


def rules_blacklist(items: list[dict], black_list: list[str]) -> list[dict]:
    """按 source_id 黑名单过滤新闻。

    Args:
        items: 新闻 dict 列表，每条需有 ``source_id`` 字段。
        black_list: 要排除的 source_id 列表。

    Returns:
        过滤后的新闻列表。
    """
    if not black_list:
        return items
    before = len(items)
    items = [it for it in items if it.get("source_id") not in black_list]
    skipped = before - len(items)
    if skipped:
        print(
            f"[Notifier] rules_blacklist: filtered {skipped} items "
            f"({len(items)} remaining)"
        )
    return items


def _merge_s3_shards(s3: S3Client, keys: List[str], db_path: Path) -> None:
    """Download *keys* and merge their rows into the local daily DB.

    CI uploads append-only shards, so a day is spread over several DB
    files. Each shard is ATTACHed and its rows are INSERT OR IGNORE'd
    into the daily DB — the unique indexes in ``storage/sqlite.sql``
    dedup by URL / (source_id, guid).
    """
    schema = (Path(__file__).parent.parent / "storage" / "sqlite.sql").read_text(
        encoding="utf-8"
    )
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    columns = (
        "title, source_id, source_name, source_type, tier, priority, "
        "url, mobile_url, rank, heat_score, guid, published_at, "
        "summary, author, category, tags, created_at"
    )
    try:
        conn.executescript(schema)
        for key in keys:
            tmp = s3.download_to_temp(key)
            if tmp is None:
                print(f"[Notify] Failed to download {key}, skipping")
                continue
            try:
                conn.execute("ATTACH DATABASE ? AS shard", (str(tmp),))
                conn.execute(
                    f"INSERT OR IGNORE INTO news_items ({columns}) "
                    f"SELECT {columns} FROM shard.news_items"
                )
                conn.commit()
            except sqlite3.Error as e:
                conn.rollback()
                print(f"[Notify] Failed to merge {key}: {e}")
            finally:
                try:
                    conn.execute("DETACH DATABASE shard")
                except sqlite3.Error:
                    pass  # ATTACH itself failed
                tmp.unlink(missing_ok=True)
    finally:
        conn.close()


def run_notifier(
    config: dict,
    dry_run: bool = False,
    start_time: str | None = None,
    end_time: str | None = None,
) -> None:
    """Run the full notification pipeline (render, save, optionally send).

    1. Download and merge daily SQLite DB shards from S3 (CI only)
    2. Query all items
    3. Match keywords and group
    4. Build HTML report
    5. Save to ``{data_dir}/html/{date}/{time}.html``
    6. Send email (unless *dry_run*)

    Args:
        config: Full configuration dict.
        dry_run: If True, save the HTML report but skip sending email.
    """
    import os

    from news.keywords import load_frequency_words, match_and_group
    from storage.sqlite import Sqlite
    from utils import format_date_today, format_time_now, get_configured_time, DEFAULT_TIMEZONE

    timezone = config.get("app", {}).get("timezone", DEFAULT_TIMEZONE)
    # 数据日期：默认今天，可通过 --start-time 指定历史日期
    data_date = format_date_today(timezone)
    if start_time:
        # _iso_to_db_format returns None for unparseable input — fall back to today
        if _iso_to_db_format(start_time, timezone) is not None:
            data_date = start_time[:10]  # "2026-07-01T00:00:00" → "2026-07-01"
        else:
            print(f"[Notifier] Invalid --start-time {start_time!r}, using today ({data_date})")
            start_time = None  # treat as unset, so no filter is applied
    # 报告日期始终取系统当前时间
    report_date = format_date_today(timezone)
    report_time = format_time_now(timezone)
    time_filename = get_configured_time(timezone).strftime("%H-%M-%S")

    print(f"=== Notifier === data={data_date} report={report_date} {report_time}")

    storage_config = config.get("storage", {})
    data_dir = storage_config.get("local", {}).get("data_path", "output")

    # ── Download daily DB from S3 ─────────────────────────────────
    # GitHub Actions runs are ephemeral — pull the snapshot first.
    # CI uploads append-only shards db/<date>/<HHMMSS>.db; the legacy
    # daily db/<date>.db may still exist for older dates.
    s3 = S3Client.init_by_config(config["storage"]["cloud"])
    if not s3:
        raise ValueError(
            "notify requires S3 storage. "
            "Configure storage.cloud in config/config.yaml or set CLOUD_S3_* env vars."
        )
    db_path = Path(data_dir) / "db" / f"{data_date}.db"
    shard_keys = sorted(
        k for k in s3.list_objects(prefix=f"db/{data_date}/") if k.endswith(".db")
    )
    legacy_key = f"db/{data_date}.db"
    if s3.object_exists(legacy_key):
        shard_keys.append(legacy_key)
    if shard_keys:
        _merge_s3_shards(s3, shard_keys, db_path)
        print(f"[Notify] Merged {len(shard_keys)} DB shard(s) from S3")
    else:
        print("[Notify] No DB shards on S3 — using local DB if present")

    db = Sqlite(data_dir=data_dir, timezone=timezone)
    db_start = _iso_to_db_format(start_time, timezone)
    db_end = _iso_to_db_format(end_time, timezone)
    rows = db.get_all(data_date, start_time=db_start, end_time=db_end)
    if not rows:
        print("No items to notify")
        db.cleanup()
        return

    # Convert rows to dicts
    items = [dict(row) for row in rows]
    print(f"Total items: {len(items)}")

    # ── Apply rules ───────────────────────────────────────────────
    black_list = config.get("notification", {}).get("black_list", [])
    items = rules_blacklist(items, black_list)

    # Load keywords and match
    freq_path = config.get("notification", {}).get(
        "frequency_words", "config/frequency_words.txt"
    )
    if os.path.exists(freq_path):
        word_groups, filter_words, global_filters = load_frequency_words(freq_path)
        max_per = config.get("notification", {}).get("keyword_limit_news", 0)
        grouped = match_and_group(items, word_groups, global_filters, max_per)
        print(f"Matched groups: {list(grouped.keys())}")
    else:
        word_groups = []
        grouped = {"全部新闻": items}

    # Build HTML report — 特别关注组置顶
    grouped = _pin_special_first(grouped, word_groups)
    html = build_html_report(grouped, report_date, report_time, len(items))

    # Save to output directory
    save_html_report(html, data_dir, report_date, time_filename)

    # Send email (skip in dry-run mode)
    if dry_run:
        print("[Notifier] Dry run — skipping email send")
    else:
        email_config = config.get("notification", {}).get("email", {})
        from_addr = email_config.get("from_addr", "")
        to_addr = email_config.get("to_addr", "")
        password = email_config.get("password") or os.environ.get("EMAIL_PASSWORD", "")
        smtp_server, smtp_port = resolve_smtp_config(from_addr)

        if not all([from_addr, to_addr, password]):
            print("[Email] Missing config — skipping send")
        else:
            send_email(html, smtp_server, smtp_port, from_addr, to_addr, password)

    db.cleanup()
    print("=== Done ===")


# ═════════════════════════════════════════════════════════════════
# 微信定时推送（主会话 agent 报告轮）
# ═════════════════════════════════════════════════════════════════

# 时段标签按窗口终点（触发点）的小时数取；非默认触发点回退通用名
_PERIOD_LABELS = {9: "早报", 12: "午报", 20: "晚报"}

# executor 吞异常时整流只 yield 这段文本（agent/executor.py），
# 报告轮收流后检测前缀走降级。
_EXECUTOR_ERROR_PREFIX = "[Executor 错误]"


def _parse_times(times: List[str]) -> List[time]:
    """解析去重排序后的 HH:MM 列表（乱序/重复输入安全）。"""
    return sorted({time.fromisoformat(t) for t in times})


def notify_window(now: datetime, times: List[str],
                  weekdays_only: bool = True) -> Tuple[datetime, datetime]:
    """增量窗口 = [起点, now)。

    起点 = 日历上早于 *now* 的最近触发点（不关心该点是否真的推送过）。
    当日无更早点时逐日回溯末点；*weekdays_only* 时跳过周六/日——
    周一 9:00 的窗口是 [周五 20:00, 周一 9:00)，周末新闻不丢。
    手动触发或 timer 晚醒只是窗口自然延到 now，语义一致。
    """
    points = _parse_times(times)
    today = now.replace(tzinfo=None, second=0, microsecond=0)
    for point in reversed(points):
        candidate = datetime.combine(today.date(), point)
        if candidate < today:
            return candidate.replace(tzinfo=now.tzinfo), now
    day = today.date() - timedelta(days=1)
    if weekdays_only:
        while day.weekday() >= 5:
            day -= timedelta(days=1)
    start = datetime.combine(day, points[-1])
    return start.replace(tzinfo=now.tzinfo), now


def _report_header(start: datetime, end: datetime, count: int) -> str:
    label = _PERIOD_LABELS.get(end.hour, "新闻速递")
    return (f"{label} · {start:%m-%d %H:%M} – {end:%m-%d %H:%M} · {count} 条")


def _render_item(index: int, item: dict) -> str:
    parts = [f"{index}. {item.get('title') or ''}"
             f"（{item.get('source_name') or ''} · T{item.get('tier') or '?'}"
             f" · 热度{item.get('heat_score') if item.get('heat_score') is not None else '-'}）"]
    if item.get("distill_summary"):
        parts.append(f"摘要：{item['distill_summary']}")
    if item.get("key_facts"):
        parts.append("关键事实：" + "；".join(str(f) for f in item["key_facts"]))
    return "\n".join(parts)


def _fallback_list(items: List[dict], header: str) -> str:
    """LLM 失败时的纯标题列表（标题 · 来源 · 热度），代码渲染。"""
    lines = [header]
    lines.extend(_render_item(i + 1, it) for i, it in enumerate(items))
    return "\n".join(lines)


def _special_word_lines(freq_path: str) -> List[str]:
    """特别关注组 → 报告指令素材行（``组名：词1、词2``）。

    无词表文件 / 无 ``[SPECIAL_GROUPS]`` 区 / 组内无词 → 空列表
    （报告省略特别关注节，与无区行为一致）。
    """
    if not freq_path or not os.path.exists(freq_path):
        return []
    from news.keywords import load_frequency_words

    groups, _, _ = load_frequency_words(freq_path)
    lines: List[str] = []
    for g in groups:
        if not g.get("special"):
            continue
        words = list(g.get("words") or []) + [
            rx.pattern for rx in (g.get("regexes") or [])]
        if not words:
            continue
        label = g.get("display_name") or g.get("name") or "特别关注"
        lines.append(f"{label}：{'、'.join(words)}")
    return lines


def _build_report_prompt(items: List[dict], special_lines: List[str],
                          start: datetime, end: datetime,
                          max_chars: int) -> str:
    """报告指令：REPORT_PREFIX + 报告头 + 三段式要求 + 原料清单。"""
    from agent.agent import REPORT_PREFIX

    header = _report_header(start, end, len(items))
    sections: List[str] = []
    if special_lines:
        sections.append(
            "◆ 特别关注\n（总结原料中命中以下特别关注词组的新闻，无命中则省略本段）")
        sections.extend(special_lines)
    sections.append("◆ 增量总览\n（这段时间都发生了什么：按主题归纳窗口内全部增量新闻）")
    sections.append("◆ 总结看法\n（观点层：趋势、关联、值得盯的点）")
    material = "\n".join(_render_item(i + 1, it) for i, it in enumerate(items))
    return (
        f"{REPORT_PREFIX}{header}\n\n"
        "请基于下面的新闻原料生成这份微信定时推送报告，纯文本、"
        "不要 markdown、不要自拟标题行（报告头由系统生成）。\n\n"
        + "\n\n".join(sections)
        + f"\n\n要求：总长度不超过 {max_chars} 字；原料按热度降序。\n\n"
        f"新闻原料：\n{material}"
    )


class WeixinNewsNotifier:
    """微信定时推送报告轮（scheduler 契约：零参 async，返回 success/summary）。

    入选集合由代码确定性产出（窗口 + 黑名单 + heat 排序 + max_items
    截断，均下推 SQL）；主会话常驻 agent 成文（三段式），可自行调
    MCP 工具补细节；LLM 失败回退纯标题列表，保证按时推送。
    失败不重试、停机不补推、零增量静默跳过、无外层超时
    （靠 LLM/MCP 既有超时）。

    Args:
        config: 完整 daemon config（weixin.notifier / app.timezone /
            notification.{black_list,frequency_words} / weixin.max_message_chars）。
        db: PostgreSQL 实例（daemon 已持有）。
        send: ``async (text: str) -> None``，微信通道 notify_text（分片在内）。
        agent_factory: 经其 default_agent/default_session_id/default_lock
            定位常驻默认助手与主会话（报告轮 = 主会话里的一轮 agent 对话）。
    """

    def __init__(self, config: dict, db,
                 send: Callable[[str], Awaitable[None]], agent_factory):
        self._config = config
        self._db = db
        self._send = send
        self._factory = agent_factory

    async def run(self) -> dict:
        from agent.agent import ensure_default_agent
        from agent.factory import DEFAULT_ASSISTANT_ID
        from agent.weixin import _plain_text

        notifier = self._config["weixin"]["notifier"]
        now = get_configured_time(self._config["app"]["timezone"])

        if notifier["weekdays_only"] and now.weekday() >= 5:
            return {"success": True, "summary": "周末跳过推送"}

        start, end = notify_window(now, notifier["times"],
                                   notifier["weekdays_only"])
        # 黑名单与 max_items 截断都下推 SQL：LIMIT 之后过滤会缺额不回填
        items = await asyncio.to_thread(
            self._db.get_news_in_window,
            start.strftime("%Y-%m-%d %H:%M:%S"),
            end.strftime("%Y-%m-%d %H:%M:%S"),
            notifier["max_items"],
            source_id_blacklist=self._config["notification"].get(
                "black_list", []),
            include_distilled=True,
        )
        if not items:
            return {"success": True, "summary": "窗口内无新增新闻"}

        header = _report_header(start, end, len(items))
        max_chars = int(self._config["weixin"].get("max_message_chars", 3000)
                        * 0.9)  # 预留分片余量
        freq_path = self._config["notification"].get(
            "frequency_words", "config/frequency_words.txt")
        prompt = _build_report_prompt(
            items, _special_word_lines(freq_path), start, end, max_chars)

        factory = self._factory
        async with factory.default_lock:
            await ensure_default_agent(factory, self._db)  # 兜底：发现无主会话即建
            default_agent = factory.default_agent
            await asyncio.to_thread(
                self._db.save_agent_message, factory.default_session_id,
                "user", prompt, agent_id=DEFAULT_ASSISTANT_ID)
            # 报告轮与微信对话同语义：无审批 UI，normal 模式拒绝需审批工具
            default_agent.running_mode = "normal"
            parts: list[str] = []
            async for token in default_agent.chat_stream(
                    prompt, session_id=str(factory.default_session_id),
                    model_name=notifier["model"]):
                parts.append(token)
            merged = "".join(parts).strip()

        extractor = getattr(factory, "memory_extractor", None)
        if extractor is not None:
            extractor.poke("weixin", factory.default_session_id)

        if not merged or merged.startswith(_EXECUTOR_ERROR_PREFIX):
            # executor 吞异常：错误文本不落会话（指令已留），降级列表直发
            print(f"[WeixinNotify] 报告轮失败，降级纯列表: {merged[:200]}")
            try:
                await self._send(_fallback_list(items, header))
            except Exception as exc:  # noqa: BLE001 - 发送失败不重试不冒泡
                print(f"[WeixinNotify] 发送失败（不重试）: {exc}")
                return {"success": False, "summary": f"发送失败: {exc}"[:200]}
            return {"success": True,
                    "summary": f"已降级推送列表 {len(items)} 条"
                               f"（LLM 失败，报告指令已留会话）"}

        text = f"{header}\n{_plain_text(merged)}"
        if len(text) > max_chars:
            text = text[:max_chars]
        try:
            await self._send(text)
        except Exception as exc:  # noqa: BLE001 - 发送失败不重试不冒泡
            print(f"[WeixinNotify] 发送失败（不重试）: {exc}")
            return {"success": False, "summary": f"发送失败: {exc}"[:200]}
        return {"success": True,
                "summary": f"已推送 {len(items)} 条（{header}）"}
