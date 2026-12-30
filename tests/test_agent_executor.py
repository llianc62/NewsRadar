"""Tests for ReActExecutor._normalize_tool_result — 工具结果归一化。

聚焦 get_hot_topics 分页返回（{items, total, next_offset}）与既有 list/dict
返回类型的兼容性：dict 里嵌套的 list（items）必须逐条展平，不能被 [:200] 硬截断。
"""

from __future__ import annotations

import json

from agent.executor import ReActExecutor


def _hot_topics_raw(n: int = 8) -> str:
    """构造 get_hot_topics 返回的分页 dict（items 足够长以触发截断，但不超 4096）。"""
    items = [
        {
            "id": i,
            "title": f"热点新闻第{i}条标题",
            "summary": f"第{i}条摘要内容",
            "source": f"来源{i}",
            "tier": 1,
            "heat_score": 100 - i,
            "url": f"https://example.com/{i}",
            "published_at": "2026-11-08 08:00:00",
        }
        for i in range(1, n + 1)
    ]
    return json.dumps(
        {"items": items, "total": n, "next_offset": 30},
        ensure_ascii=False,
    )


class TestNormalizeDictWithItems:
    def test_items_list_is_flattened_not_truncated(self):
        """dict 里的 list(items) 应逐条展平，而非 json[:200] 截断。"""
        result = ReActExecutor._normalize_tool_result(_hot_topics_raw(8))
        for i in (1, 2, 5, 8):
            assert f"热点新闻第{i}条标题" in result, f"第 {i} 条标题被截断丢失"
        assert "来源8" in result

    def test_pagination_metadata_preserved(self):
        """total / next_offset 标量应完整保留在归一化结果中。"""
        result = ReActExecutor._normalize_tool_result(_hot_topics_raw(8))
        assert "total: 8" in result
        assert "next_offset: 30" in result


class TestNormalizeLongResult:
    """raw 超过 MAX_LEN 时，应先解析+展平再截断（而非先截断原始 JSON 导致非法解析）。"""

    def _long_raw(self, n: int = 30) -> str:
        # summary 凑体积，确保原始 JSON 远超 4096 触发曾经的"先截断"路径
        long_summary = "很长的摘要内容" * 40
        items = [
            {"title": f"热点{i}", "source": f"来源{i}",
             "summary": long_summary, "heat_score": 95}
            for i in range(1, n + 1)
        ]
        # total/next_offset 前置（与 get_hot_topics 新返回顺序一致）
        return json.dumps(
            {"total": 106, "next_offset": 30, "items": items},
            ensure_ascii=False,
        )

    def test_metadata_survives_when_items_large(self):
        """items 超大时 total/next_offset 仍保留，items 正常展平而非 JSON 截裂。"""
        result = ReActExecutor._normalize_tool_result(self._long_raw(30))
        assert "total: 106" in result
        assert "next_offset: 30" in result
        assert "共 30 条结果" in result
        assert "热点1" in result


class TestNormalizeBackwardCompat:
    def test_search_news_dict_shape_mode_and_items(self):
        """search_news 合并后返回 {mode, items}：mode 标量保留，items 展平。"""
        raw = json.dumps(
            {
                "mode": "keyword-only",
                "items": [
                    {"title": "标题A", "source_name": "来源A", "summary": "摘要A"},
                    {"title": "标题B", "source_name": "来源B", "summary": "摘要B"},
                ],
            },
            ensure_ascii=False,
        )
        result = ReActExecutor._normalize_tool_result(raw)
        assert "mode: keyword-only" in result
        assert "共 2 条结果" in result
        assert "标题A" in result
        assert "标题B" in result

    def test_top_level_list_flattened(self):
        """顶层 list 返回值仍逐条展平（regression guard）。"""
        raw = json.dumps(
            [
                {"title": "标题A", "source": "来源A", "summary": "摘要A"},
                {"title": "标题B", "source": "来源B", "summary": "摘要B"},
            ],
            ensure_ascii=False,
        )
        result = ReActExecutor._normalize_tool_result(raw)
        assert "标题A" in result
        assert "标题B" in result
        assert "共 2 条结果" in result

    def test_scalar_dict_unchanged(self):
        """纯标量 dict（如 analyze_sentiment）仍 key:value 展平。"""
        raw = json.dumps(
            {"score": 80, "label": "正面", "detail": "jieba 词典"},
            ensure_ascii=False,
        )
        result = ReActExecutor._normalize_tool_result(raw)
        assert "score: 80" in result
        assert "label: 正面" in result
        assert "detail: jieba 词典" in result


class TestFlattenItemsFidelity:
    """_flatten_items 保真：key_facts / event_type / summary 500。"""

    def test_key_facts_rendered_and_capped_at_six(self):
        from agent.executor import _flatten_items

        items = [{"title": "标题", "key_facts": [f"事实{i}" for i in range(1, 9)]}]
        out = _flatten_items(items)
        assert "关键事实: 事实1；事实2；事实3；事实4；事实5；事实6" in out
        assert "事实7" not in out and "事实8" not in out

    def test_key_facts_joined_truncated_at_400_chars(self):
        from agent.executor import _flatten_items

        long_facts = ["超长事实" * 100, "第二条" * 100]
        out = _flatten_items([{"title": "t", "key_facts": long_facts}])
        line = next(ln for ln in out.splitlines() if "关键事实" in ln)
        assert len(line) <= len("   关键事实: ") + 400

    def test_event_type_annotated_on_title_line(self):
        from agent.executor import _flatten_items

        out = _flatten_items([{"title": "央行降准", "event_type": "policy"}])
        assert "1. 央行降准（policy）" in out
        assert "event_type" not in out, "标注行内展示，不再走标量 key 循环"

    def test_summary_truncated_at_500(self):
        from agent.executor import _flatten_items

        summary = "长" * 600
        out = _flatten_items([{"title": "t", "summary": summary}])
        assert "长" * 500 in out
        assert "长" * 501 not in out

    def test_item_without_new_fields_unchanged(self):
        """无 key_facts/event_type 的条目输出与旧版一致（回归锚）。"""
        from agent.executor import _flatten_items

        item = {"title": "标题A", "source": "来源A", "summary": "摘要A",
                "heat_score": 88}
        out = _flatten_items([dict(item)])
        assert "1. 标题A (来源A)" in out
        assert "   摘要A" in out
        assert "   heat_score: 88" in out
        assert "关键事实" not in out
        assert "（）" not in out

    def test_max_len_raised_to_24576(self):
        from agent.executor import MAX_LEN

        assert MAX_LEN == 24576

# ── per-tool 结果上限（Task 4） ─────────────────────────────────


import pytest

from agent.data import Context
from agent.executor import (
    MAX_LEN,
    TOOL_RESULT_CAPS,
    ReActExecutor,
    _CONTEXT_CAP_RESULT,
)
from agent.memory import NullMemory
from agent.tools import Registry
from agent.tools.base import FunctionTool


def _tool(name: str, payload: str, calls: list | None = None) -> FunctionTool:
    def fn() -> str:
        if calls is not None:
            calls.append(name)
        return payload

    return FunctionTool(
        name=name, description="stub", fn=fn,
        input_schema={"type": "object", "properties": {}},
    )


def _executor(*tools) -> ReActExecutor:
    reg = Registry()
    for tool in tools:
        reg.add_tool(tool)
    return ReActExecutor(brain=None, memory=NullMemory(), tools=reg)


async def _call_one(executor: ReActExecutor, name: str, ctx: Context) -> str:
    await executor._execute_tool_calls(
        [{"name": name, "args": {}, "id": "call-1"}], ctx)
    return ctx.messages[-1].content


def test_tool_result_caps_mapping():
    assert TOOL_RESULT_CAPS["get_incremental_news"] == 120_000
    assert MAX_LEN == 24576


@pytest.mark.asyncio
async def test_incremental_news_result_exceeds_24k_through_tool_calls():
    """真实 _execute_tool_calls 路径：get_incremental_news 结果不被 24k 截断。"""
    big = "新" * 60_000
    executor = _executor(
        _tool("get_incremental_news", big), _tool("get_hot_topics", big))
    ctx = Context(last_input_tokens=0)

    inc = await _call_one(executor, "get_incremental_news", ctx)
    assert len(inc) > MAX_LEN
    assert len(inc) <= 120_000

    ctx2 = Context(last_input_tokens=0)
    hot = await _call_one(executor, "get_hot_topics", ctx2)
    assert len(hot) <= MAX_LEN
    assert "[截断" in hot


@pytest.mark.asyncio
async def test_incremental_news_still_capped_by_budget():
    """per-tool 上限仍与上下文预算取 min。"""
    executor = _executor(_tool("get_incremental_news", "新" * 60_000))
    ctx = Context(last_input_tokens=1000, max_context_tokens=2000,
                  compress_threshold=0.7)  # budget = 1400 → cap 400

    out = await _call_one(executor, "get_incremental_news", ctx)

    assert len(out) <= 400
    assert "[截断" in out


@pytest.mark.asyncio
async def test_budget_exhausted_still_backfills_cap_result():
    """预算已满：工具不执行，回填停手提示（既有行为回归）。"""
    calls: list = []
    executor = _executor(_tool("get_incremental_news", "x", calls))
    ctx = Context(last_input_tokens=1400, max_context_tokens=2000,
                  compress_threshold=0.7)

    out = await _call_one(executor, "get_incremental_news", ctx)

    assert out == _CONTEXT_CAP_RESULT
    assert calls == []


@pytest.mark.asyncio
async def test_execute_tool_keeps_raw_result_after_normalization():
    """对话记录用 raw_result 保留完整工具输出，LLM 视图仍按上限截断。"""
    raw = "{" + '"items": [' + ",".join(
        '{"title": "标题' + str(i) + '", "summary": "' + "长" * 100 + '"}' for i in range(300)
    ) + "]}"  # > MAX_LEN JSON
    executor = _executor(_tool("search_news", raw))
    ctx = Context(last_input_tokens=0)
    msg = await executor._execute_tool(
        {"name": "search_news", "args": {}, "id": "c1"}, ctx, cap=200)
    assert msg.tool_result.raw_result == raw
    assert len(msg.tool_result.result) <= 200
    assert "[截断" in msg.tool_result.result
    assert msg.content == msg.tool_result.result
