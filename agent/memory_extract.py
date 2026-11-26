"""session 级增量记忆提炼定时任务。

每轮按 session 游标续读新消息（不过滤 agent_id），整段转写带说话人标记，
一次 LLM 调用产出两层 fact（全局用户画像 / 角色记忆），单事务批量写入
并推进游标。空批次、解析失败也推进游标——宁可丢一批 fact，不能让同一批
消息被永久重跑（旧版水位语义的根因缺陷）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime

from .executor import _chunk_text
from .memory import USER_MEMORY_ID
from .model_hub import ModelHub

logger = logging.getLogger("agent.memory_extract")

# 单个 session 单轮提炼的消息上限（超出部分下一轮从游标续跑）
_EXTRACT_BATCH_LIMIT = 200
# 每轮顺手回填 embedding 的行数上限（覆盖存量行 + 提炼时服务宕机的行）
_BACKFILL_LIMIT = 50

_USER_SCOPE = "user"

# 同一 session commit 连续失败达到该次数后降级只推游标（丢批换不卡死）
_COMMIT_MAX_FAILURES = 3
# session_id → 连续 commit 失败次数（进程内状态，重启重置）
_commit_failures: dict[int, int] = {}

_EXTRACT_SYSTEM_PROMPT = """你是记忆提炼助手。阅读这段对话转写，提取值得长期记住的信息，以 JSON 输出。

## 输入格式
每行以说话人开头：`用户:` 是用户本人；`[助手]:` 是默认助手；`[角色名]:` 是对应的角色。

## 提炼规则
1. 只提取稳定、可复用的事实：
   - 用户本人的长期偏好、背景、专业领域、明确观点、明确约束
   - 用户对某个角色提出的持续委托、约定、该角色语境下的偏好
2. 不提取：
   - 一次性状态与寒暄（"今天有点累"、"你好"）
   - 本轮任务的临时进展（"刚才那篇看完了"）
   - 用户没说过的推断——不要替用户脑补
3. 每条 fact 一句完整短句，主语写"用户"；不写序号、不复述原文冗余细节。
4. 归属 scope：
   - 换任何角色聊都成立的用户事实 → "user"
   - 离开该角色就没意义的互动事实 → 角色名（必须与转写中出现过的角色名一致）
5. 已知信息不重复提取；无值得记住的内容时输出空列表。

## 输出格式（严格 JSON，不要 markdown 代码块，不要解释文字）
{"memories": [{"scope": "user" 或 "角色名", "content": "..."}]}
无内容时输出 {"memories": []}

## 示例
输入:
用户: 我长期做价投，不碰短线
[助手]: 好的，明白了
用户: 帮我重点盯白酒板块的龙头
[巴菲特]: 记下了，我会持续关注。

输出:
{"memories": [
  {"scope": "user", "content": "用户长期做价值投资，不碰短线交易"},
  {"scope": "巴菲特", "content": "用户请巴菲特重点跟踪白酒板块龙头企业"}
]}"""


def _make_llm_chat(hub: ModelHub):
    """构造提炼用 chat 闭包（模型 ``default``，temperature=0 保输出稳定）。

    ``BaseClient.chat`` 不透传 kwargs，按调用覆写参数一律走 ``bind``。
    """

    async def chat(messages: list[dict]) -> str:
        ai = await hub.get("default").bind(temperature=0).ainvoke(messages)
        return _chunk_text(ai)

    return chat


def _parse_ts(value):
    """``get_session_messages_since`` 的 created_at 可能是 datetime 或 isoformat 字符串。"""
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def _role_names(db) -> dict[str, str]:
    """角色定义 id → 显示名（失败降级为空表：标记退化为原始 id）。"""
    try:
        defs = db.list_agent_definitions()
    except Exception as e:
        logger.warning("load role definitions failed: %s", e)
        return {}
    return {d.id: d.name for d in defs if d.id and d.name}


def _render_conversation(rows: list[dict], role_names: dict[str, str]) -> str:
    """整段会话转写：用户无括号，助手/角色带 ``[名称]`` 主体标记。"""
    lines = []
    for r in rows:
        content = r.get("content") or ""
        if r.get("role") == "user":
            lines.append(f"用户: {content}")
            continue
        agent_id = str(r.get("agent_id") or "0")
        if agent_id == "0":
            name = "助手"
        else:
            name = role_names.get(agent_id, agent_id)
        lines.append(f"[{name}]: {content}")
    return "\n".join(lines)


def _parse_facts(out: str, role_ids_by_name: dict[str, str]) -> list[tuple[str, str]]:
    """解析 LLM JSON 输出 → ``[(memory_id, content)]``；解析失败返回空表。"""
    text = (out or "").strip()
    if not text:
        return []
    data = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if match:
            try:
                data = json.loads(match.group(0))
            except json.JSONDecodeError:
                data = None
    if not isinstance(data, dict):
        # 丢批必须留痕：否则"解析失败"与"确实没值得记的"无法区分
        logger.warning(
            "memory extract output unparseable, dropping batch: %.200s", text)
        return []

    facts: list[tuple[str, str]] = []
    for item in data.get("memories") or []:
        if not isinstance(item, dict):
            continue
        content = (item.get("content") or "").strip()
        scope = (item.get("scope") or "").strip()
        if not content:
            continue
        if scope == _USER_SCOPE:
            facts.append((USER_MEMORY_ID, content))
        elif scope in role_ids_by_name:
            facts.append((role_ids_by_name[scope], content))
        else:
            logger.info("dropping memory fact with unknown scope %r", scope)
    return facts


async def _backfill_embeddings(db, embedding) -> None:
    """给 NULL embedding 的存量记忆补向量（失败只记日志，不影响提炼）。"""
    if embedding is None:
        return
    try:
        rows = await asyncio.to_thread(
            db.get_memories_without_embedding, _BACKFILL_LIMIT)
        if not rows:
            return
        vectors = await asyncio.to_thread(
            embedding.embed, [r["content"] for r in rows])
        if not vectors or len(vectors) != len(rows):
            return
        await asyncio.to_thread(
            db.update_memory_embeddings,
            [(r["id"], v) for r, v in zip(rows, vectors)],
        )
    except Exception as e:
        logger.warning("memory embedding backfill failed: %s", e)


async def extract_new_memories(
    db, models_config: dict, llm_chat=None, embedding=None, stop_event=None,
) -> int:
    """按 session 游标提炼新消息为 ``agent_memories`` fact。返回写入行数。

    Args:
        db: 持有 ``get_sessions_with_new_messages`` /
            ``get_session_messages_since`` / ``commit_memory_extraction`` 的
            PostgreSQL 实例。
        models_config: ``config["agent"]["models"]``,``llm_chat`` 为 None 时用于构建 ModelHub。
        llm_chat: ``async (messages: list[dict]) -> str`` 测试注入口；
            None 时内部用 ModelHub default。
        embedding: 语义检索用的 embedding 客户端（同步 ``embed`` 接口）；
            None 时 fact 的 embedding 置 NULL，靠回填兜底。
        stop_event: daemon 关闭信号(``threading.Event``);置位后不再开始
            下一个 session。已完成的 session 按游标落库,下次续跑。
    """
    sessions = await asyncio.to_thread(db.get_sessions_with_new_messages)
    if not sessions:
        return 0

    if llm_chat is None:
        llm_chat = _make_llm_chat(ModelHub(models_config))

    role_names = await asyncio.to_thread(_role_names, db)
    role_ids_by_name = {name: rid for rid, name in role_names.items()}

    total = 0
    for entry in sessions:
        if stop_event is not None and stop_event.is_set():
            logger.info("memory extract stopped by shutdown signal")
            break
        session_id = entry["session_id"]
        try:
            rows = await asyncio.to_thread(
                db.get_session_messages_since,
                session_id, entry["last_message_id"], _EXTRACT_BATCH_LIMIT,
            )
            if not rows:
                continue

            messages = [
                {"role": "system", "content": _EXTRACT_SYSTEM_PROMPT},
                {"role": "user",
                 "content": _render_conversation(rows, role_names)},
            ]
            out = (await llm_chat(messages) or "").strip()
            facts = _parse_facts(out, role_ids_by_name)

            # 水位以「批次内最新源消息时间」为准,而非 fact 的 INSERT 时间:
            # 提炼期间到达的新消息 id > 本批最后一跳,下一轮仍会被扫到。
            stamps = [r["created_at"] for r in rows if r.get("created_at")]
            batch_max = max(_parse_ts(s) for s in stamps) if stamps else None

            embeddings = None
            if facts and embedding is not None:
                try:
                    vectors = await asyncio.to_thread(
                        embedding.embed, [content for _, content in facts])
                    if vectors and len(vectors) == len(facts):
                        embeddings = vectors
                except Exception as e:
                    logger.warning(
                        "memory extract embedding failed for session %s: %s",
                        session_id, e)

            records = [
                {
                    "session_id": str(session_id),
                    "memory_id": memory_id,
                    "memory_type": "fact",
                    "content": content,
                    "created_at": batch_max,
                    "embedding": embeddings[i] if embeddings else None,
                }
                for i, (memory_id, content) in enumerate(facts)
            ]
            # fact 与游标同事务:零 fact 也提交（只推游标）。
            try:
                await asyncio.to_thread(
                    db.commit_memory_extraction,
                    session_id, rows[-1]["id"], records,
                )
            except Exception as e:
                failures = _commit_failures.get(session_id, 0) + 1
                _commit_failures[session_id] = failures
                logger.error(
                    "memory commit failed for session %s (attempt %d/%d): %s",
                    session_id, failures, _COMMIT_MAX_FAILURES, e)
                if failures >= _COMMIT_MAX_FAILURES:
                    # 持续失败（如向量维度不匹配）不能每轮重发 LLM：
                    # 降级只推游标，丢这一批 fact 换系统不卡死。
                    logger.error(
                        "session %s commit keeps failing; advancing cursor "
                        "without facts to avoid unbounded LLM retries",
                        session_id)
                    await asyncio.to_thread(
                        db.commit_memory_extraction,
                        session_id, rows[-1]["id"], [])
                    _commit_failures.pop(session_id, None)
                continue
            _commit_failures.pop(session_id, None)
            total += len(records)
        except Exception as e:
            logger.warning(
                "memory extract failed for session %s: %s", session_id, e)
            continue

    await _backfill_embeddings(db, embedding)
    return total
