"""Dialog-history persistence: redaction, blob offload, retry/outbox, TTL, delete."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .data import Context, Message
from .observability import estimate_tokens
from .redaction import Redactor

logger = logging.getLogger(__name__)

_PREVIEW_CHARS = 500


class DialogHistoryError(RuntimeError):
    """Raised when dialog-history persistence cannot even write the outbox."""


class DialogHistory:
    """Persist redacted turns/messages with blob offload and outbox fallback."""

    def __init__(
        self,
        db,
        redactor: Redactor,
        blob_storage,
        *,
        outbox_dir: str = "data/dialog_history_outbox",
        legacy_outbox_dirs: tuple[str, ...] = ("data/agent_cold_outbox",),
        blob_threshold_tokens: int = 8000,
        user_id: str = "owner",
        retention_message_days: int = 365,
        retention_tool_days: int = 90,
        retry_delays: tuple[float, ...] = (0.1, 0.5),
    ) -> None:
        self._db = db
        self._redactor = redactor
        self._blob = blob_storage
        self._outbox_dir = Path(outbox_dir)
        self._legacy_outbox_dirs = tuple(
            Path(p) for p in (legacy_outbox_dirs or ()) if str(p) != str(self._outbox_dir))
        self._blob_threshold_tokens = int(blob_threshold_tokens)
        self._user_id = user_id or "owner"
        self._retention_message_days = int(retention_message_days)
        self._retention_tool_days = int(retention_tool_days)
        self._retry_delays = tuple(retry_delays)

    # ── helpers ─────────────────────────────────────────────────────

    @staticmethod
    def _parse_session_id(session_id) -> int | None:
        try:
            sid = int(session_id)
        except (TypeError, ValueError):
            return None
        return sid if sid >= 1 else None

    def _ctx_ids(self, ctx: Context) -> tuple[str, str]:
        agent_id = str(getattr(ctx, "agent_id", "") or "0")
        user_id = str(getattr(ctx, "user_id", "") or self._user_id)
        return agent_id, user_id

    async def _with_retries(self, fn):
        last: Exception | None = None
        for attempt in range(len(self._retry_delays) + 1):
            try:
                return await asyncio.to_thread(fn)
            except Exception as exc:  # noqa: BLE001 - retried then surfaced
                last = exc
                if attempt < len(self._retry_delays):
                    delay = self._retry_delays[attempt]
                    if delay:
                        await asyncio.sleep(delay)
        assert last is not None
        raise last

    def _build_record(self, msg: Message) -> dict:
        role = msg.role
        if role == "tool" and msg.tool_result is not None:
            tr = msg.tool_result
            raw = getattr(tr, "raw_result", "") or ""
            full = raw or (tr.result or "") or (msg.content or "")
        else:
            full = msg.content or ""
        content, _ = self._redactor.redact(full)
        content = content or ""

        reasoning_raw = getattr(msg, "reasoning_content", None) or ""
        reasoning, _ = self._redactor.redact(reasoning_raw)

        tool_calls = getattr(msg, "tool_calls", None)
        if tool_calls is not None:
            tool_calls, _ = self._redactor.redact_value(tool_calls)

        tool_name = getattr(msg, "name", None)
        tool_call_id = getattr(msg, "tool_call_id", None)
        if msg.tool_result is not None:
            tool_name = tool_name or msg.tool_result.name
            tool_call_id = tool_call_id or msg.tool_result.tool_call_id

        return {
            "role": role,
            "content": content,
            "content_ref": None,
            "tool_calls": tool_calls,
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "reasoning": reasoning or None,
            "reasoning_ref": None,
            "token_count": estimate_tokens(content),
            "redacted": True,
            "model_version": getattr(msg, "model_used", None) or "",
        }

    async def _offload_blobs(self, records: list[dict], user_id: str,
                             session_id: int) -> None:
        for rec in records:
            content = rec.get("content") or ""
            if (content
                    and estimate_tokens(content) > self._blob_threshold_tokens):
                kind = "tool_result" if rec["role"] == "tool" else "content"
                path = (f"agent/{user_id}/{session_id}/"
                        f"{uuid.uuid4().hex}/{kind}.txt")
                ref = await asyncio.to_thread(self._save_blob, content, path)
                rec["content_ref"] = ref
                rec["content"] = content[:_PREVIEW_CHARS]
            reasoning = rec.get("reasoning") or ""
            if (reasoning
                    and estimate_tokens(reasoning) > self._blob_threshold_tokens):
                path = (f"agent/{user_id}/{session_id}/"
                        f"{uuid.uuid4().hex}/reasoning.txt")
                ref = await asyncio.to_thread(self._save_blob, reasoning, path)
                rec["reasoning_ref"] = ref
                rec["reasoning"] = reasoning[:_PREVIEW_CHARS]

    def _save_blob(self, text: str, path: str) -> str:
        saved = self._blob.save(
            text.encode("utf-8"), path,
            content_type="text/plain; charset=utf-8")
        return saved or path

    def _write_outbox_file(self, payload: dict) -> Path:
        self._outbox_dir.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns():020d}_{uuid.uuid4().hex}.json"
        tmp = self._outbox_dir / f".{name}.tmp"
        final = self._outbox_dir / name
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        os.replace(tmp, final)
        return final

    async def _handle_flush_failure(
        self, ctx: Context, session_id: int, agent_id: str, user_id: str,
        records: list[dict], error: Exception,
    ) -> None:
        turn_id = getattr(ctx, "turn_id", None)
        if turn_id is not None and self._db is not None:
            try:
                await asyncio.to_thread(
                    self._db.set_agent_turn_state, turn_id, "dirty")
            except Exception as exc:  # noqa: BLE001 - best effort
                logger.warning(
                    "dialog-history turn dirty mark failed (turn=%s): %s", turn_id, exc)
        payload = {
            "session_id": session_id,
            "turn_id": turn_id,
            "agent_id": agent_id,
            "user_id": user_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "records": records,
        }
        payload, _ = self._redactor.redact_value(payload)
        try:
            await asyncio.to_thread(self._write_outbox_file, payload)
        except Exception as exc:  # noqa: BLE001 - must surface failure
            logger.error(
                "dialog-history outbox write failed (session=%s, messages=%d): %s",
                session_id, len(records), exc)
            raise DialogHistoryError(f"dialog-history outbox write failed: {exc}") from exc
        ctx.turn_id = None
        ctx.turn_user_message_id = None
        observer = getattr(ctx, "observer", None)
        if observer is not None:
            try:
                await observer.record_event(
                    ctx, "dialog_history_write_failed",
                    detail={"turn_id": turn_id,
                            "message_count": len(records)},
                )
            except Exception as exc:  # noqa: BLE001 - best effort
                logger.warning("dialog_history_write_failed event failed: %s", exc)
        logger.warning(
            "dialog-history flush failed, wrote outbox (session=%s, turn=%s, messages=%d): %s",
            session_id, turn_id, len(records), error)

    # ── lifecycle ───────────────────────────────────────────────────

    async def begin_turn(self, ctx: Context, user_message: Message) -> int | None:
        """Create the turn and persist its redacted user row in one transaction.

        Crash before finalize therefore still leaves the user message in
        agent_messages; flush_turn skips that already-persisted user record.
        """
        if not getattr(ctx, "persist", True) or self._db is None:
            return None
        session_id = self._parse_session_id(getattr(ctx, "session_id", ""))
        if session_id is None:
            return None
        ctx.turn_user_message_id = None
        try:
            await self.replay_outbox()
        except Exception as exc:  # noqa: BLE001 - never block the turn
            logger.warning("dialog-history outbox replay failed: %s", exc)
        agent_id, user_id = self._ctx_ids(ctx)
        record = self._build_record(user_message)
        record["role"] = "user"
        try:
            await self._offload_blobs([record], user_id, session_id)
            turn_id, user_message_id = await self._with_retries(
                lambda: self._db.begin_dialog_turn(
                    session_id, agent_id, user_id, record))
        except Exception as exc:  # noqa: BLE001 - flush will create turn
            logger.warning(
                "dialog-history begin_turn failed (session=%s): %s", session_id, exc)
            return None
        ctx.turn_id = turn_id
        ctx.turn_user_message_id = user_message_id
        return turn_id

    async def flush_turn(self, ctx: Context, messages: list[Message]) -> int:
        if (not getattr(ctx, "persist", True) or self._db is None
                or not messages):
            return 0
        session_id = self._parse_session_id(getattr(ctx, "session_id", ""))
        if session_id is None:
            return 0
        agent_id, user_id = self._ctx_ids(ctx)
        records = [self._build_record(m) for m in messages]
        if getattr(ctx, "turn_user_message_id", None) is not None:
            # begin_turn already persisted this turn's user row; do not
            # insert or outbox it again.
            if records and records[0].get("role") == "user":
                records = records[1:]
        try:
            await self._offload_blobs(records, user_id, session_id)
            await self._with_retries(
                lambda: self._db.save_dialog_turn(
                    session_id, ctx.turn_id, agent_id, user_id, records))
        except Exception as exc:  # noqa: BLE001 - fallback to outbox
            await self._handle_flush_failure(
                ctx, session_id, agent_id, user_id, records, exc)
            return len(records)
        ctx.turn_id = None
        ctx.turn_user_message_id = None
        return len(records)

    async def replay_outbox(self) -> int:
        if self._db is None:
            return 0

        def _list_files() -> list[Path]:
            if self._outbox_dir.is_dir():
                files = sorted(self._outbox_dir.glob("*.json"))
                if files:
                    return files
            for legacy in self._legacy_outbox_dirs:
                if legacy.is_dir():
                    files = sorted(legacy.glob("*.json"))
                    if files:
                        return files
            return []

        files = await asyncio.to_thread(_list_files)
        restored = 0
        for path in files:
            try:
                raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
                payload = json.loads(raw)
                session_id = int(payload["session_id"])
                records = payload.get("records") or []
                turn_id = payload.get("turn_id")
                agent_id = payload.get("agent_id") or "0"
                user_id = payload.get("user_id") or self._user_id
                await self._with_retries(
                    lambda: self._db.save_dialog_turn(
                        session_id, turn_id, agent_id, user_id, records))
            except Exception as exc:  # noqa: BLE001 - keep file for next replay
                logger.warning(
                    "dialog-history outbox replay failed (file=%s): %s",
                    path.name, exc)
                continue
            try:
                await asyncio.to_thread(path.unlink)
            except FileNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "dialog-history outbox unlink failed (file=%s): %s",
                    path.name, exc)
                continue
            restored += 1
        return restored

    async def reconcile_interrupted_turns(self) -> int:
        """Reconcile turns left running by a previous crash.

        Single-process / single-daemon assumption: startup marks every
        running turn interrupted, so multiple daemons sharing one DB would
        wrongly interrupt each other's live turns.
        """
        if self._db is None:
            return 0
        fn = getattr(self._db, "reconcile_interrupted_turns", None)
        if fn is None:
            return 0
        return await asyncio.to_thread(fn)

    def _delete_outbox_for_session(self, session_id: int) -> None:
        for directory in (self._outbox_dir, *self._legacy_outbox_dirs):
            if not directory.is_dir():
                continue
            for path in directory.glob("*.json"):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                if str(payload.get("session_id")) == str(session_id):
                    try:
                        path.unlink()
                    except OSError:
                        pass

    async def delete_session(self, session_id: int) -> None:
        if self._db is None:
            return
        try:
            refs = await asyncio.to_thread(
                self._db.get_session_blob_refs, session_id)
        except Exception as exc:  # noqa: BLE001 - still delete rows
            logger.warning(
                "dialog-history session blob refs failed (session=%s): %s",
                session_id, exc)
            refs = []
        for ref in refs:
            try:
                await asyncio.to_thread(self._blob.delete, ref)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "dialog-history blob delete failed (ref=%s): %s", ref, exc)
        await asyncio.to_thread(
            self._delete_outbox_for_session, session_id)
        return await asyncio.to_thread(
            self._db.delete_agent_session, session_id)

    async def cleanup_expired(self, now: datetime | None = None) -> dict:
        if self._db is None:
            return {"deleted_message_ids": [],
                    "cleared_reasoning_message_ids": [],
                    "blob_refs": []}
        now = now or datetime.now(timezone.utc)
        result = await asyncio.to_thread(
            self._db.cleanup_dialog_history,
            now, self._retention_message_days, self._retention_tool_days,
        )
        for ref in (result or {}).get("blob_refs", []):
            try:
                await asyncio.to_thread(self._blob.delete, ref)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "dialog-history blob delete failed (ref=%s): %s", ref, exc)
        return result or {}
