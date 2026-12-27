"""Session handover: explicit ownership transfer between agents."""

from __future__ import annotations

import asyncio


class SessionHandoverService:
    """Move a non-main session's owner_agent_id atomically with audit event."""

    def __init__(self, db, require_owner: bool = True):
        self._db = db
        self._require_owner = bool(require_owner)

    async def can_initiate(self, session_id: int,
                           caller_agent_id: str | None = None,
                           actor: str = "owner") -> bool:
        if not self._require_owner:
            return True
        if not actor or actor == "owner":
            return True
        row = await asyncio.to_thread(
            self._db.get_session_acl_row, session_id)
        if not row:
            return False
        owner = str(row.get("owner_agent_id") or "0")
        if caller_agent_id is not None and str(caller_agent_id) == owner:
            return True
        return str(actor) == owner

    async def handover(self, session_id: int, target_agent_id: str,
                       actor: str, caller_agent_id: str | None = None) -> dict:
        target = str(target_agent_id or "").strip()
        if not target:
            raise ValueError("target_agent_id required")
        row = await asyncio.to_thread(
            self._db.get_session_acl_row, session_id)
        if not row:
            raise ValueError("session not found")
        if row.get("is_main"):
            raise ValueError("main session cannot be handed over")
        if not await self.can_initiate(session_id, caller_agent_id, actor):
            raise PermissionError("not allowed to handover session")
        from_agent_id = str(row.get("owner_agent_id") or "0")
        res = await asyncio.to_thread(
            self._db.handover_session, session_id, target,
            from_agent_id, actor)
        return {
            "session_id": session_id,
            "owner_agent_id": str(res.get("owner_agent_id") or target),
            "from_agent_id": from_agent_id,
        }
