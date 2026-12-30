# coding=utf-8
"""NewsRadar agent routes — APIRouter for Agent chat page, session REST, WebSocket.

All routes resolve dependencies from ``request.app.state`` (or ``ws.app.state``
for the WebSocket endpoint), matching the pattern used by ``web/news.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json as _json
import os
import uuid

from uuid import uuid4
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from agent.agent import (DefaultAgent, archive_default_agent,
                          ensure_default_agent)
from agent.data import AgentDefinition, AgentKnowledge
from agent.factory import DEFAULT_ASSISTANT_ID, default_assistant_definition
from agent.handover import resolve_session_owner_agent
from web.config import render_template

router = APIRouter()

# ── WebSocket connection pool ──
_ws_clients: dict[int, WebSocket] = {}

_sessions: dict[int, ChatSession] = {}

SESSION_COOKIE = "newsradar_session"


@dataclasses.dataclass
class ChatTask:
    """单轮对话任务运行时 -- 与 WebSocket 解耦。

    ``buffer`` 累积本轮 partial(消费 chat_stream 时先累积后广播,轮结束作废;
    完成态权威在 agent ctx / DB)。token/done/error 通过 broadcast 推给当前
    在线的 WS 订阅者;WS 断开只退订,不取消任务。审批也走订阅通道,不绑 WS。
    """
    session_id: int
    task: "asyncio.Task | None" = None
    buffer: str = ""
    error: str = ""
    done: bool = False
    stopped: bool = False
    _subscribers: list = dataclasses.field(default_factory=list)
    pending_approvals: dict = dataclasses.field(default_factory=dict)

    def subscribe(self) -> "asyncio.Queue":
        """注册一个订阅者队列，后续 broadcast 会 put 到该队列。"""
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: "asyncio.Queue") -> None:
        if q in self._subscribers:
            self._subscribers.remove(q)

    def broadcast(self, item: dict) -> None:
        """向所有在线订阅者推送一个事件（token/done/error/approval）。"""
        for q in list(self._subscribers):
            q.put_nowait(item)

    async def request_approval(self, tool_def, args: dict) -> dict:
        """发起工具审批：广播请求 + 等待 WS 响应（120s 超时拒绝）。"""
        req_id = str(uuid4())
        future = asyncio.get_event_loop().create_future()
        self.pending_approvals[req_id] = future
        try:
            if dataclasses.is_dataclass(tool_def) and not isinstance(tool_def, type):
                tool_data = dataclasses.asdict(tool_def)
            else:
                tool_data = tool_def
            self.broadcast({
                "type": "tool_approval_request",
                "request_id": req_id,
                "tool": tool_data,
                "args": args,
            })
            return await asyncio.wait_for(future, timeout=120.0)
        except asyncio.TimeoutError:
            self.pending_approvals.pop(req_id, None)
            return {"approved": False, "reason": "审批超时"}
        except Exception:
            self.pending_approvals.pop(req_id, None)
            return {"approved": False, "reason": "审批连接中断"}

    def respond_approval(self, req_id: str, approved: bool, reason: str = "") -> None:
        """WS 收到 tool_approval_response 时回填 future。"""
        fut = self.pending_approvals.pop(req_id, None)
        if fut and not fut.done():
            fut.set_result({"approved": approved, "reason": reason})


@dataclasses.dataclass
class ChatSession:
    """单会话运行时 -- agent 管理 + 本轮任务 + 历史读取。

    Agent 跟随 session 生命周期：session 不删除则 agent 不清理。
    ``current_agent`` 为当前执行体(切换时换人);``chat_task`` 为本轮任务
    (防重入:同时最多一轮)。``db`` 仅两用:user 落库 + 历史兜底读取。
    ``pending_destroy``:恢复会话在跑轮被驱逐时的待清标记（轮完成回调清）。
    """
    session_id: int
    db: Any = None
    agents: dict[str, Any] = dataclasses.field(default_factory=dict)
    current_agent: Any = None
    current_key: str = ""
    chat_task: ChatTask | None = None
    pending_destroy: bool = False

    def get_agent(self, key: str, build_fn: Callable[[], Any]) -> Any:
        """命中缓存返回，未命中静默构建并缓存。"""
        if key not in self.agents:
            self.agents[key] = build_fn()
        return self.agents[key]

    async def history_messages(self) -> list[dict]:
        """有序对话记录 -- DB 对话记录投影(user/assistant)权威,不读内存窗口。

        P2 memory.load 不再把全量历史载入 ctx.messages;重连/角色切换后
        只有 DB 投影能保证历史不截断。DB 不可用/异常时才退回内存视图。
        """
        if self.db is not None:
            try:
                rows = await asyncio.to_thread(
                    self.db.get_agent_messages, self.session_id, None)
                return [
                    {"role": r["role"], "content": r["content"]}
                    for r in (rows or [])
                    if r.get("role") in ("user", "assistant")
                ]
            except Exception:
                pass  # DB 异常 -> 兜底 current_agent
        if self.current_agent is not None:
            try:
                return self.current_agent.get_conversation()
            except Exception:
                return []
        return []

    def notify_closed(self, app_state) -> None:
        """WS 断开：等本轮落库后触发记忆提炼（fire-and-forget，非关闭会话）。"""
        extractor = _get_extractor(app_state)
        if extractor is None:
            return
        ct = self.chat_task
        wait_for = ct.task if (ct and not ct.done and ct.task) else None
        extractor.poke("close", self.session_id, wait_for=wait_for)

    def destroy(self) -> None:
        """session 删除时清理：取消进行中任务 + 清空 agent 缓存。"""
        if self.chat_task and not self.chat_task.done and self.chat_task.task:
            self.chat_task.task.cancel()
        self.agents.clear()
        self.current_agent = None
        self.chat_task = None


def get_session(session_id: int, db: Any = None) -> ChatSession:
    """命中返回，未命中新建空壳 ChatSession（agent 惰性构建）。"""
    if session_id not in _sessions:
        _sessions[session_id] = ChatSession(session_id=session_id, db=db)
    return _sessions[session_id]


def destroy_session(session_id: int) -> None:
    """session 删除时调用：cancel 任务 + 清 agents + 移出表。"""
    s = _sessions.pop(session_id, None)
    if s:
        s.destroy()


def _parse_int_sid(raw: str) -> int | None:
    """解析 session_id 字符串为正整数，非法返回 None。"""
    try:
        sid = int(raw)
    except (TypeError, ValueError):
        return None
    return sid if sid >= 1 else None


def _get_extractor(app_state):
    """app.state → MemoryExtractor；缺工厂/缺 extractor 时返回 None（测试/降级）。"""
    return getattr(getattr(app_state, "agent_factory", None), "memory_extractor", None)


def _default_agent(app_state):
    """app.state → 常驻默认助手（factory.default_agent）；缺挂载返回 None。"""
    factory = getattr(app_state, "agent_factory", None)
    return getattr(factory, "default_agent", None)


def _default_session_id(app_state) -> int:
    """app.state → 主会话 id（factory.default_session_id）。"""
    factory = getattr(app_state, "agent_factory", None)
    return getattr(factory, "default_session_id", 0)


def _default_lock(app_state):
    """app.state → 主会话跨端锁（factory.default_lock）。"""
    factory = getattr(app_state, "agent_factory", None)
    return getattr(factory, "default_lock", None)


def _finish_pending_destroy(sess: ChatSession, ct: ChatTask) -> None:
    """轮完成钩子：驱逐时在跑的恢复会话在此清运行时（不取消轮）。"""
    if sess.pending_destroy and sess.chat_task is ct:
        sess.pending_destroy = False
        _sessions.pop(sess.session_id, None)
        sess.destroy()


def _evict_other_resumed(app_state, keep_session_id: int) -> None:
    """新消息进归档会话时按 LRU=1 驱逐其它非主恢复会话的运行时。

    空闲立即销毁；在跑轮不取消（同"WS 断开不取消任务"语义），
    标记 pending_destroy 由轮完成钩子清理。主会话常驻不驱逐。
    """
    main_sid = _default_session_id(app_state) if _default_agent(app_state) else 0
    for sid, s in list(_sessions.items()):
        if sid == keep_session_id or sid == main_sid:
            continue
        if s.chat_task and not s.chat_task.done:
            s.pending_destroy = True
        else:
            destroy_session(sid)


async def _drive(
    sess: ChatSession,
    ct: ChatTask,
    agent,
    message: str,
    session_id: int,
    model_name: str,
    *,
    default_lock: asyncio.Lock | None = None,
    running_mode: str = "normal",
) -> None:
    """泵 agent.chat_stream -- buffer 累积 + 广播给订阅者。

    主会话时在任务内取 ``default_lock``（不阻塞 WS 收包）；
    user/assistant/tool 落库由 agent 内部 DialogHistory 路径负责。
    """
    try:
        if default_lock is not None:
            async with default_lock:
                agent.running_mode = running_mode
                await _pump_stream(sess, ct, agent, message, session_id,
                                   model_name)
        else:
            agent.running_mode = running_mode
            await _pump_stream(sess, ct, agent, message, session_id,
                               model_name)
    finally:
        _finish_pending_destroy(sess, ct)


async def _pump_stream(
    sess: ChatSession,
    ct: ChatTask,
    agent,
    message: str,
    session_id: int,
    model_name: str,
) -> None:
    """收流主体 -- 与锁策略无关。"""
    try:
        async for token in agent.chat_stream(
            message, session_id=str(session_id), model_name=model_name
        ):
            ct.buffer += token
            ct.broadcast({"type": "token", "content": token})
    except asyncio.CancelledError:
        ct.stopped = True
        ct.done = True
        ct.broadcast({
            "type": "done", "session_id": session_id,
            "full_reply": ct.buffer, "stopped": True,
        })
        return
    except Exception as e:
        import traceback
        traceback.print_exc()
        ct.error = str(e)[:500]
        ct.done = True
        ct.broadcast({"type": "error", "message": ct.error})
        return
    ct.done = True
    ct.broadcast({
        "type": "done", "session_id": session_id, "full_reply": ct.buffer,
    })


async def _forward(ws: WebSocket, sess: ChatSession, session_id: int,
                   *, snapshot: bool = False) -> None:
    """转发事件到 WebSocket -- snapshot=True 时先发会话快照再续推。

    不变式:running 时先 subscribe 再同步读 buffer(两步间无 await),
    订阅前的 token 全在 buffer 快照,之后全在队列,不重不漏。
    已完成任务不 replay:snapshot(agent/DB)已含最终回复。
    """
    ct = sess.chat_task
    running = bool(ct and not ct.done)
    q = ct.subscribe() if (ct is not None and not ct.done) else None
    partial = ct.buffer if (snapshot and running) else ""  # subscribe 后同步读,原子快照
    try:
        if snapshot:
            messages = await sess.history_messages()
            await ws.send_json({
                "type": "snapshot", "session_id": session_id,
                "messages": messages, "partial": partial,
                "running": running, "agent": sess.current_key,
            })
        if q is not None:
            while True:
                item = await q.get()
                await ws.send_json(item)
                if item.get("type") in ("done", "error"):
                    break
    except Exception:
        pass
    finally:
        if q is not None and ct is not None:
            ct.unsubscribe(q)


def _build_chat_agent(app_state) -> DefaultAgent:
    """聊天室默认 agent -- 走统一 AgentFactory.build 入口。

    ``default_assistant_definition()`` 声明角色级长期记忆 + 全量工具;
    工厂持有 base_prompt / MCP 共享 registry,per-session 隔离构建。
    """
    return app_state.agent_factory.build(default_assistant_definition())


async def _refresh_session_owner(sess: ChatSession, app_state) -> str:
    """Apply handover owner_agent_id routing to the session runtime cache."""
    factory = getattr(app_state, "agent_factory", None)
    db = getattr(app_state, "db", None)
    if factory is None:
        return ""
    agent, owner_id = await resolve_session_owner_agent(
        sess.session_id, sess.current_agent, factory, db=db)
    if not owner_id:
        return ""
    key = f"agent:{owner_id}"
    sess.agents[key] = agent
    sess.current_agent = agent
    sess.current_key = key
    return owner_id


async def _start_chat(
    sess: ChatSession,
    message: str,
    *,
    model_name: str,
    running_mode: str,
    app_state,
) -> ChatTask:
    """启动一次对话任务 -- 防重入 + 复用/惰性构建 current_agent + user 落库。

    主会话（``sess.session_id == default_session_id``）：agent 固定为
    常驻默认助手（旧引用强制对齐），user 落库挪进锁内的 ``_drive`` 任务
    ——推送/归档等持锁写操作期间新消息排队等待，不阻塞 WS 收包。
    非主会话：先驱逐其它恢复会话（LRU=1），行为与现状一致。
    """
    if sess.chat_task and not sess.chat_task.done:
        return sess.chat_task  # 防重入

    default_agent = _default_agent(app_state)
    is_main = (default_agent is not None
               and sess.session_id == _default_session_id(app_state))

    if is_main:
        # 常驻默认助手重建后旧引用失效——只在默认位对齐；"agent:" 角色位
        # 是用户主动切换的合法状态，不得吞（不做 activate，常驻实例 ctx
        # 已是主会话）
        if sess.current_agent is None or (
                sess.current_key in ("", "chat")
                and sess.current_agent is not default_agent):
            sess.agents["chat"] = default_agent
            sess.current_agent = default_agent
            sess.current_key = "chat"
    else:
        if default_agent is not None:
            _evict_other_resumed(app_state, sess.session_id)
        await _refresh_session_owner(sess, app_state)
        if sess.current_agent is None:
            agent = _build_chat_agent(app_state)
            await agent.activate(str(sess.session_id))
            sess.agents["chat"] = agent
            sess.current_agent = agent
            sess.current_key = "chat"

    agent = sess.current_agent

    ct = ChatTask(session_id=sess.session_id)
    agent.executor._approval_callback = ct.request_approval

    ct.task = asyncio.create_task(_drive(
        sess, ct, agent, message, sess.session_id, model_name,
        default_lock=_default_lock(app_state) if is_main else None,
        running_mode=running_mode,
    ))
    sess.chat_task = ct
    return ct


async def _switch_agent(sess: ChatSession, agent_id: str, app_state) -> str:
    """切换执行体(点击触发,只在轮间):freeze 旧 -> build/复用 -> activate 新。

    主会话时在 ``default_lock`` 内切换（与推送轮/归档互斥）；切回默认必须
    ``activate(主会话)`` 同步常驻默认助手（对齐微信通道语义）。
    生成中拒绝。
    """
    if sess.chat_task and not sess.chat_task.done:
        raise RuntimeError("生成中,无法切换智能体")

    default_agent = _default_agent(app_state)
    is_main = (default_agent is not None
               and sess.session_id == _default_session_id(app_state))

    key = f"agent:{agent_id}" if agent_id else "chat"
    async with (_default_lock(app_state) if is_main else _null_lock()):
        if sess.current_agent is not None:
            await sess.current_agent.freeze()

        if key in sess.agents:
            agent = sess.agents[key]
        elif agent_id:
            factory = getattr(app_state, "agent_factory", None)
            db = getattr(app_state, "db", None)
            defn = db.get_agent_definition(agent_id) if db else None
            if not defn or not factory:
                raise ValueError(f"agent {agent_id!r} 不可用")
            agent = factory.build(defn)
            sess.agents[key] = agent
        elif is_main:
            agent = default_agent  # 主会话默认位 = 常驻默认助手
            sess.agents[key] = agent
        else:
            agent = _build_chat_agent(app_state)
            sess.agents[key] = agent

        await agent.activate(str(sess.session_id))
        sess.current_agent = agent
        sess.current_key = key
    extractor = _get_extractor(app_state)
    if extractor is not None:
        extractor.poke("switch", sess.session_id)
    return key


class _null_lock:
    """async with 直通（非主会话路径占位）。"""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


# ── REST: 聊天页面 ──

@router.get("/agent", response_class=HTMLResponse)
async def agent_page():
    return HTMLResponse(render_template(
        "pages/agent_chat.html",
        active_page="agent",
    ))


# ── REST: 会话列表 ──

@router.get("/api/agent/sessions")
async def list_sessions(request: Request, page: int = 1, page_size: int = 20):
    db = request.app.state.db
    offset = (page - 1) * page_size
    sessions = db.get_agent_sessions(limit=page_size, offset=offset)
    main_sid = (_default_session_id(request.app.state)
                if _default_agent(request.app.state) else 0)
    for s in sessions:
        s["is_main"] = bool(s["id"] == main_sid)
    return {"sessions": sessions}


# ── REST: 新建会话 ──

@router.post("/api/agent/sessions")
async def create_session(request: Request, response: Response):
    """新建会话 = 旧主会话归档 + 新会话升主（锁内，防与在跑轮劈叉）。"""
    db = request.app.state.db
    factory = getattr(request.app.state, "agent_factory", None)
    becomes_main = (factory is not None
                    and getattr(factory, "default_agent", None))
    # 升主的新会话固定名"主会话"（与 daemon 启动路径一致；
    # save_agent_message 改名哨兵只匹配"新会话"，不会被首条消息改名）
    session_id = db.create_agent_session("主会话" if becomes_main
                                         else "新会话")
    if becomes_main:
        async with factory.default_lock:
            old_id = factory.default_session_id
            await archive_default_agent(factory, db, session_id)
            if old_id:
                # 旧主会话 web 运行时清掉，防 user 落旧会话/assistant 落新会话
                destroy_session(old_id)
    extractor = _get_extractor(request.app.state)
    if extractor is not None:
        extractor.poke("open", session_id)
    response.set_cookie(
        key=SESSION_COOKIE,
        value=str(session_id),
        path="/",
        httponly=True,
        samesite="lax",
    )
    return {"id": session_id, "title": "新会话"}


# ── REST: 删除会话 ──

@router.delete("/api/agent/sessions/{session_id}")
async def delete_session(request: Request, session_id: int):
    """删除会话；删的是主会话则兜底重建（锁内，防与在跑轮竞态）。"""
    db = request.app.state.db
    factory = getattr(request.app.state, "agent_factory", None)
    dialog_history = getattr(factory, "dialog_history", None) if factory else None
    if dialog_history is not None:
        deleted = await dialog_history.delete_session(session_id)
    else:
        deleted = db.delete_agent_session(session_id)
    if not deleted:
        return JSONResponse({"ok": False, "error": "会话不存在"}, status_code=404)
    if (factory is not None and getattr(factory, "default_agent", None)
            and session_id == factory.default_session_id):
        # 主会话兜底（destroy + ensure/rebuild）持跨端锁：
        # 锁外 rebuild 会 freeze 还在流式输出的默认助手、往已删行写 assistant
        async with factory.default_lock:
            destroy_session(session_id)  # 清理内存 ChatSession + 取消任务
            await ensure_default_agent(factory, db)
        return {"ok": True}
    destroy_session(session_id)
    return {"ok": True}


# ── REST: 消息列表 ──

@router.get("/api/agent/sessions/{session_id}/messages")
async def get_messages(request: Request, session_id: int, limit: int = 50):
    db = request.app.state.db
    messages = db.get_agent_messages(session_id, limit=limit)
    return {"messages": messages}


# ── REST: 手动压缩（P2 layered context） ──────────────────────────

@router.post("/api/agent/sessions/{session_id}/compact")
async def compact_session(request: Request, session_id: int):
    """手动触发会话压缩（同一把 session 锁，不涉及报告 ephemeral 轮）。"""
    db = request.app.state.db
    row = db.get_session_acl_row(session_id)
    if row is None:
        return JSONResponse({"ok": False, "error": "会话不存在"},
                            status_code=404)
    actor = getattr(request.state, "actor", "owner") or "owner"
    cfg = getattr(request.app.state, "agent_config", {}) or {}
    require_owner = bool(
        (cfg.get("session_handover") or {}).get("require_owner", True))
    owner = str(row.get("owner_agent_id") or "0")
    if require_owner and actor not in ("owner", owner):
        return JSONResponse({"ok": False, "error": "not allowed"},
                            status_code=403)
    factory = getattr(request.app.state, "agent_factory", None)
    compactor = getattr(factory, "compactor", None) if factory else None
    if compactor is None:
        return JSONResponse({"ok": False, "error": "compactor unavailable"},
                            status_code=503)
    user_id = str(row.get("user_id") or "owner")
    result = await compactor.manual_compact(session_id, user_id=user_id)
    return {
        "triggered": bool(result.get("triggered", True)),
        "summarized": int(result.get("summarized", 0)),
        "merged": int(result.get("merged", 0)),
        "evicted": int(result.get("evicted", 0)),
        "error": result.get("error"),
    }


# ── REST: 会话移交（owner_agent_id 转移） ──

@router.post("/api/agent/sessions/{session_id}/handover")
async def handover_session(request: Request, session_id: int,
                           body: dict | None = None):
    from agent.handover import SessionHandoverService

    db = request.app.state.db
    row = db.get_session_acl_row(session_id)
    if row is None:
        return JSONResponse({"ok": False, "error": "会话不存在"},
                            status_code=404)
    target = str((body or {}).get("target_agent_id") or "").strip()
    if not target:
        return JSONResponse({"ok": False, "error": "target_agent_id required"},
                            status_code=400)
    actor = getattr(request.state, "actor", "owner") or "owner"
    cfg = getattr(request.app.state, "agent_config", {}) or {}
    require_owner = bool(
        (cfg.get("session_handover") or {}).get("require_owner", True))
    service = SessionHandoverService(db, require_owner=require_owner)
    try:
        res = await service.handover(session_id, target, actor=actor)
    except PermissionError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=403)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return {"session_id": session_id,
            "owner_agent_id": res["owner_agent_id"]}


# ── Helper: AgentDefinition → JSON-safe dict ──────────────────────


def _agent_def_to_dict(defn: AgentDefinition) -> dict:
    """将 :class:`AgentDefinition` 转为 JSON-safe dict。"""
    d = dataclasses.asdict(defn)
    return d


def _knowledge_to_dict(kb: AgentKnowledge) -> dict:
    """将 :class:`AgentKnowledge` 转为 JSON-safe dict（含 chunk_count）。"""
    d = dataclasses.asdict(kb)
    d["chunk_count"] = getattr(kb, "_chunk_count", 0)
    return d


# ── REST: Agent CRUD ──────────────────────────────────────────────


@router.post("/api/agents")
async def create_agent(body: dict, request: Request):
    """创建角色定义。"""
    if "name" not in body or "system_prompt" not in body:
        raise HTTPException(status_code=422, detail="name and system_prompt are required")
    db = request.app.state.db
    defn = AgentDefinition(
        id=str(uuid4()),
        name=body["name"],
        description=body.get("description", ""),
        system_prompt=body["system_prompt"],
        tools=body.get("tools", []),
        knowledge_id=body.get("knowledge_id"),
        metadata=body.get("metadata", {}),
    )
    defn.id = db.create_agent_definition(defn)
    return {"id": defn.id}


@router.get("/api/agents")
async def list_agents(request: Request):
    """列出所有角色定义。"""
    db = request.app.state.db
    defns = db.list_agent_definitions()
    return {"agents": [_agent_def_to_dict(d) for d in defns]}


@router.get("/api/agents/{defn_id}")
async def get_agent(defn_id: str, request: Request):
    """按 ID 查询角色定义。"""
    db = request.app.state.db
    defn = db.get_agent_definition(defn_id)
    if not defn:
        raise HTTPException(404, "角色不存在")
    return _agent_def_to_dict(defn)


@router.put("/api/agents/{defn_id}")
async def update_agent(defn_id: str, body: dict, request: Request):
    """更新角色定义。"""
    db = request.app.state.db
    existing = db.get_agent_definition(defn_id)
    if not existing:
        raise HTTPException(404, "角色不存在")
    for key in ("name", "description", "system_prompt", "tools", "knowledge_id", "metadata"):
        if key in body:
            setattr(existing, key, body[key])
    db.update_agent_definition(existing)
    return {"ok": True}


@router.delete("/api/agents/{defn_id}")
async def delete_agent(defn_id: str, request: Request):
    """删除角色定义。"""
    db = request.app.state.db
    deleted = db.delete_agent_definition(defn_id)
    if not deleted:
        raise HTTPException(404, "角色不存在")
    return {"ok": True}


# ── REST: KB 管理 ─────────────────────────────────────────────────


@router.post("/api/agent/knowledge")
async def create_knowledge(body: dict, request: Request):
    """创建知识库定义。"""
    if "name" not in body:
        raise HTTPException(status_code=422, detail="name is required")
    db = request.app.state.db
    kb = AgentKnowledge(
        id=str(uuid4()),
        name=body["name"],
        description=body.get("description", ""),
    )
    kb.id = db.create_agent_knowledge(kb)
    return {"id": kb.id}


@router.get("/api/agent/knowledge")
async def list_knowledge(request: Request):
    """列出所有知识库。"""
    db = request.app.state.db
    kbs = db.list_agent_knowledge()
    return {"knowledge_bases": [_knowledge_to_dict(k) for k in kbs]}


@router.delete("/api/agent/knowledge/{knowledge_id}")
async def delete_knowledge(knowledge_id: str, request: Request):
    """删除知识库（同时清理切片）。"""
    db = request.app.state.db
    deleted = db.delete_agent_knowledge(knowledge_id)
    if not deleted:
        raise HTTPException(404, "知识库不存在")
    return {"ok": True}


@router.post("/api/agent/knowledge/{knowledge_id}/ingest")
async def ingest_knowledge_doc(knowledge_id: str, request: Request):
    """上传文档到知识库（multipart file）。"""
    db = request.app.state.db
    kb = db.get_agent_knowledge(knowledge_id)
    if not kb:
        raise HTTPException(404, "知识库不存在")
    form = await request.form()
    file = form.get("file")
    if not file:
        raise HTTPException(status_code=400, detail="file required")
    MAX_SIZE = 50 * 1024 * 1024  # 50MB
    content = await file.read()
    if len(content) > MAX_SIZE:
        raise HTTPException(status_code=413, detail="file too large")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="file must be UTF-8 text")
    from agent.knowledge import EmbeddingClient, KnowledgeEngine, PgVectorKnowledgeStore

    engine = KnowledgeEngine(
        store=PgVectorKnowledgeStore(db),
        embedding=EmbeddingClient(
            api_key=os.environ.get("KNOWLEDGE_EMBEDDING_API_KEY", ""),
            base_url=os.environ.get("KNOWLEDGE_EMBEDDING_BASE_URL", ""),
            model=os.environ.get("KNOWLEDGE_EMBEDDING_MODEL", "text-embedding-3-small"),
        ),
        top_k=5,
        # 与 config._load_knowledge_config / storage.postgres 建表维度同一来源
        dim=int(os.environ.get("KNOWLEDGE_EMBEDDING_DIM", "1536")),
    )
    count = await asyncio.to_thread(
        engine.ingest_documents,
        [{"source": file.filename, "content": text}],
        namespace=kb.namespace,
    )
    return {"chunks": count}


# ── REST: 工具发现 ────────────────────────────────────────────────


@router.get("/api/tools")
async def list_tools(request: Request):
    """列出所有可用工具（名/描述/分类）。"""
    registry = getattr(request.app.state, "tool_registry", None)
    if registry is None:
        return {"tools": []}
    return {"tools": registry.list_tool_defs()}


# ── WebSocket: 统一聊天通道（支持 agent_id 参数） ──


@router.websocket("/api/agent/ws")
async def agent_websocket_endpoint(ws: WebSocket):
    """WebSocket 端点 -- 纯传输层，任务由 ChatSession 托管。

    支持查询参数 ``?session_id=``（重连恢复）与 ``?agent_id=``（角色）。
    """
    await ws.accept()
    client_id = id(ws)
    _ws_clients[client_id] = ws

    forward_task: asyncio.Task | None = None
    sess: ChatSession | None = None

    # 连接即发 snapshot(历史 + 运行中任务则续推;已完成不 replay)
    session_param = ws.query_params.get("session_id", "")
    sid = _parse_int_sid(session_param) if session_param else None
    if sid is not None:
        sess = get_session(sid, db=ws.app.state.db)
        if not (sess.chat_task and not sess.chat_task.done):
            try:
                await _refresh_session_owner(sess, ws.app.state)
            except Exception:
                pass
        forward_task = asyncio.create_task(_forward(ws, sess, sid, snapshot=True))

    try:
        while True:
            raw = await ws.receive_text()
            try:
                data = _json.loads(raw)
            except _json.JSONDecodeError:
                await ws.send_json({"type": "error", "message": "无效的 JSON"})
                continue

            msg_type = data.get("type", "")

            if msg_type == "chat":
                message = (data.get("message") or "").strip()
                if not message:
                    continue
                session_id = data.get("session_id", 0)
                if not isinstance(session_id, int) or session_id < 1:
                    await ws.send_json({"type": "error", "message": "session_id 必须为正整数"})
                    continue
                model_name = data.get("model") or "quick"
                running_mode = data.get("running_mode") or "normal"

                config = getattr(ws.app.state, "agent_config", None) or {}
                model_cfg = config.get("agent", {}).get("models", {})
                if not model_cfg:
                    await ws.send_json({"type": "error", "message": "模型未配置"})
                    continue
                if model_name not in model_cfg:
                    model_name = "quick" if "quick" in model_cfg else next(iter(model_cfg))

                sess = get_session(session_id, db=ws.app.state.db)
                try:
                    await _start_chat(
                        sess, message, model_name=model_name,
                        running_mode=running_mode, app_state=ws.app.state,
                    )
                except Exception as e:
                    await ws.send_json({"type": "error", "message": f"启动失败: {e!s}"[:500]})
                    continue

                if forward_task and not forward_task.done():
                    forward_task.cancel()
                forward_task = asyncio.create_task(_forward(ws, sess, session_id))

            elif msg_type == "switch":
                # 点击触发的显式切换(轮间):freeze 旧 -> build/复用 -> activate 新
                session_id = data.get("session_id", 0)
                if not isinstance(session_id, int) or session_id < 1:
                    await ws.send_json({"type": "error", "message": "session_id 必须为正整数"})
                    continue
                agent_id = (data.get("agent_id") or "").strip()
                sess = get_session(session_id, db=ws.app.state.db)
                try:
                    key = await _switch_agent(sess, agent_id, ws.app.state)
                except Exception as e:
                    await ws.send_json({"type": "error", "message": f"切换失败: {e!s}"[:500]})
                    continue
                await ws.send_json({
                    "type": "switch_ack", "agent_id": agent_id, "agent_key": key,
                })

            elif msg_type == "stop":
                if sess and sess.chat_task and not sess.chat_task.done and sess.chat_task.task:
                    sess.chat_task.task.cancel()
                if forward_task and not forward_task.done():
                    forward_task.cancel()
                    try:
                        await forward_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    forward_task = None

            elif msg_type == "tool_approval_response":
                if sess and sess.chat_task:
                    sess.chat_task.respond_approval(
                        data.get("request_id", ""),
                        data.get("approved", False),
                        data.get("reason", ""),
                    )

    except WebSocketDisconnect:
        # 仅停转发，绝不取消 agent 任务 / 不动 ChatSession
        if forward_task and not forward_task.done():
            forward_task.cancel()
    finally:
        _ws_clients.pop(client_id, None)
        if forward_task and not forward_task.done():
            forward_task.cancel()
        if sess is not None:
            sess.notify_closed(ws.app.state)


print("[Agent] Routes ready — WebSocket /api/agent/ws")
