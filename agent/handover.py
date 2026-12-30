"""Session handover: explicit ownership transfer between agents."""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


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


async def resolve_session_owner_agent(session_id, current_agent, factory, *,
                                      db=None):
    """Resolve the handover owner agent for a non-main session.

    Returns ``(agent, owner_id)``. ``owner_id`` is empty when the session is
    main, owned by the default assistant, missing, or lookup fails; callers
    then fall back to their existing routing. A non-default owner always wins
    over a stale cached agent (handover invalidates old channel caches).
    """
    database = db if db is not None else getattr(factory, "_db", None)
    if factory is None or database is None:
        return current_agent, ""
    getter = getattr(database, "get_session_acl_row", None)
    if not callable(getter):
        return current_agent, ""
    try:
        sid = int(session_id)
    except (TypeError, ValueError):
        return current_agent, ""
    try:
        row = await asyncio.to_thread(getter, sid)
    except Exception as e:  # noqa: BLE001 - degrade to existing routing
        logger.warning("owner_agent lookup failed (session=%s): %s", sid, e)
        return current_agent, ""
    if not isinstance(row, dict) or row.get("is_main"):
        return current_agent, ""
    owner = str(row.get("owner_agent_id") or "0")
    from .factory import DEFAULT_ASSISTANT_ID
    if owner in ("", "0", DEFAULT_ASSISTANT_ID):
        return current_agent, ""
    if (current_agent is not None
            and getattr(current_agent, "_owner_agent_id", None) == owner):
        return current_agent, owner
    defn_getter = getattr(database, "get_agent_definition", None)
    if not callable(defn_getter):
        return current_agent, ""
    try:
        defn = await asyncio.to_thread(defn_getter, owner)
    except Exception as e:  # noqa: BLE001
        logger.warning("owner_agent definition lookup failed (%s): %s",
                       owner, e)
        return current_agent, ""
    if defn is None:
        logger.warning("session %s owner agent %s not found; using fallback",
                       sid, owner)
        return current_agent, ""
    agent = factory.build(defn)
    try:
        setattr(agent, "_owner_agent_id", owner)
    except Exception:  # noqa: BLE001
        pass
    try:
        await agent.activate(str(sid))
    except Exception as e:  # noqa: BLE001
        logger.warning("owner agent activate failed (session=%s): %s", sid, e)
    return agent, owner
