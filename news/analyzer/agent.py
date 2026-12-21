# coding=utf-8
"""AgentAnalyzer — LLM 提炼分析（新闻提炼派生层的唯一写入方）。

一次 LLM 调用产出结构化提炼结果（summary / event_type / entities /
key_facts / keywords / sentiment / significance），缓存到
``item['_distilled']``，由 ``analyze_sentiment`` / ``analyze_keywords``
两个消费者回填主表字段——热度分继承基类实现（LLM 看不到源站榜单）。

降级两层：
- 运行级：单条 LLM 失败 → 组合的 :class:`JiebaAnalyzer` 兜底回填
  sentiment/tags（基类 analyze_sentiment 是抽象方法、analyze_keywords
  是 no-op，super() 调不到任何东西，故组合而非继承），并记
  ``failed_tasks``（type='distill'）进重试循环。
- 字段级：LLM 返回但个别字段坏 → 坏字段置 NULL 整行照存，仅整体
  解析失败才重试（重试打满转 failed 永久排除）。
"""

import asyncio
import json

from typing import Any, Dict, List, Optional

from agent.llm.openai_client import OpenAIClient
from news.analyzer.analyzer import Analyzer
from news.analyzer.jieba import JiebaAnalyzer

DISTILL_PROMPT = """你是财经科技新闻分析器。阅读以下新闻，输出严格 JSON（无其他文字）：

{"summary": "3-5句纯事实摘要，去除来源平台宣传语和无关内容",
 "event_type": "market|policy|funding|product|person|tech|macro|other",
 "entities": [{"name": "...", "type": "company|person|product|region|institution"}],
 "key_facts": ["含具体数字或可验证事实的条目，最多5条"],
 "keywords": ["3-8个规范化关键词，禁止平台名词(网易/腾讯网/澎湃等)"],
 "sentiment": 0-100,
 "significance": 0-100}

约定：sentiment 50 为中性，越高对相关主体越利好；
      significance 是对市场的全局重要性（央行降准 >> 明星八卦），与平台热度无关。
实体名输出规范名（"阿里/阿里巴巴" → "阿里巴巴"）。

标题：%(title)s
来源：%(source_name)s | 发布：%(published_at)s
正文（截断）：%(content)s"""

_EVENT_TYPES = frozenset({
    "market", "policy", "funding", "product",
    "person", "tech", "macro", "other",
})


class DistillTransportError(RuntimeError):
    """连接类异常（Ollama 不可达/超时/服务端 5xx 等）——批量层须整批中止,不计单篇失败。"""


def _is_transport_error(exc: BaseException) -> bool:
    """服务级不可用判定：openai 连接/超时/状态码 + 内置网络异常。"""
    try:
        import openai
        if isinstance(exc, (openai.APIConnectionError, openai.APITimeoutError)):
            return True
        if isinstance(exc, openai.APIStatusError) and (
                exc.status_code in (404, 429) or exc.status_code >= 500):
            return True
    except ImportError:
        pass
    return isinstance(exc, (ConnectionError, TimeoutError, OSError))


def _clamp_score(value: Any) -> Optional[int]:
    """0-100 整数分数；非法值返回 None（字段级置 NULL）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, min(100, round(value)))


def _content_text(content: Any) -> str:
    """LLM 返回的 content 兼容 str 与 block 列表两种形态。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text", "") if isinstance(b, dict) else str(b)
            for b in content
        ]
        return "".join(parts)
    return str(content)


class AgentAnalyzer(Analyzer):
    """LLM 分析器：批量提炼 + 主表回填 + jieba 组合兜底。"""

    def __init__(self, config: dict, db=None):
        super().__init__(config, db)
        # jieba 兜底用组合不用 super()——基类 analyze_sentiment 是
        # @abstractmethod、analyze_keywords 是 no-op，super() 调不到任何东西。
        self._jieba = JiebaAnalyzer(config, db)

        distill_model = config.get("agent", {}).get("models", {}).get("distill")
        if not distill_model or not distill_model.get("model") \
                or not distill_model.get("api_key"):
            # fail fast，不静默降级：backend=agent 却没有提炼模型，
            # 派生层永远为空还假装在跑，比报错更糟。
            raise ValueError(
                "analyzer.backend=agent 需要 agent.models.distill 配置"
                "（env: MODELS_DISTILL_MODEL / MODELS_DISTILL_BASE_URL /"
                " MODELS_DISTILL_API_KEY），当前缺失——拒绝启动")

        dcfg = config.get("analyzer", {}).get("distill", {})
        self._max_concurrency = int(dcfg.get("max_concurrency", 8))
        self._truncate_chars = int(dcfg.get("truncate_chars", 3000))
        # JSON 校验失败重试次数（语义层；网络层由客户端 max_retries 管）
        self._json_retries = max(0, int(dcfg.get("retries", 1)))
        # 提炼黑名单：低价值源不走 LLM，直接 jieba（省 token）
        self._skip_sources = frozenset(dcfg.get("skip_sources") or [])

        self._model_name = distill_model["model"]
        client_kwargs = {
            "api_key": distill_model["api_key"],
            "base_url": distill_model.get("base_url", ""),
            "model": distill_model["model"],
            "model_kwargs": {"response_format": {"type": "json_object"}},
            "max_retries": 2,
            "request_timeout": int(dcfg.get("timeout_seconds", 60)),
        }
        reasoning_effort = dcfg.get("reasoning_effort")
        if reasoning_effort:
            # ollama OpenAI 兼容端点关 qwen3 thinking 的唯一有效参数
            client_kwargs["reasoning_effort"] = reasoning_effort
        self._client = OpenAIClient(**client_kwargs)

    # ── Analyzer 接口 ───────────────────────────────────────────────

    def analyze_sentiment(self, items: list) -> None:
        """触发批量提炼（每篇 1 次 LLM），回填 sentiment_score + summary。

        黑名单源（``distill.skip_sources``）不调 LLM，直接 jieba 回填
        sentiment，且**不设置** ``_distilled``（不写 news_distilled /
        news_embeddings）。成功条目带 ``_distilled``（供
        analyze_keywords / 持久化消费）；失败条目走 jieba 兜底，
        主表永远有值。兼容 dict 与 NewsItem。
        """
        skip = [it for it in items
                if self._get_value(it, "source_name") in self._skip_sources]
        rest = [it for it in items
                if self._get_value(it, "source_name") not in self._skip_sources]
        if skip:
            self._jieba.analyze_sentiment(skip)
        if not rest:
            return
        items = rest
        try:
            results = self.distill_batch(items)
        except DistillTransportError as exc:
            print(f"[AgentAnalyzer] 提炼连接异常，整批回退 jieba: {exc}")
            self._jieba.analyze_sentiment(rest)
            return
        for item, result in zip(items, results):
            if result is None:
                self._jieba.analyze_sentiment([item])
                continue
            self._set_value(item, "_distilled", result)
            if result["sentiment"] is None:
                self._jieba.analyze_sentiment([item])
            else:
                self._set_value(item, "sentiment_score", result["sentiment"])
            if result.get("summary"):
                self._set_value(item, "summary", result["summary"])

    def analyze_keywords(self, items: list) -> None:
        """从 ``_distilled`` 回填 tags，无提炼结果的条目 jieba 兜底。"""
        distilled = [it for it in items if self._get_value(it, "_distilled")]
        for it in distilled:
            self._set_value(
                it, "tags", self._get_value(it, "_distilled")["keywords"])
        plain = [it for it in items if not self._get_value(it, "_distilled")]
        if plain:
            self._jieba.analyze_keywords(plain)

    # analyze_heat 继承基类：热度依赖源站排名信号，LLM 看不到榜单。

    # ── 提炼 ─────────────────────────────────────────────────────────

    def distill_batch(self, items: list) -> List[Optional[dict]]:
        """批量提炼。返回与 ``items`` 等长的结果列表，失败位为 None。

        ``_analyze_items`` 是同步管线：``asyncio.run`` +
        :class:`asyncio.Semaphore` 桥接异步 ``chat()``，单条异常隔离。
        """
        items = list(items)
        if not items:
            return []
        return asyncio.run(self._distill_async(items))

    async def _distill_async(self, items: list) -> List[Optional[dict]]:
        if self._max_concurrency == 1:
            results: List[Optional[dict]] = []
            for item in items:
                try:
                    results.append(await self._distill_one(item))
                except Exception as exc:
                    if _is_transport_error(exc):
                        raise DistillTransportError(str(exc)[:300]) from exc
                    self._record_distill_failure(item, str(exc)[:300])
                    results.append(None)
            return results

        sem = asyncio.Semaphore(self._max_concurrency)

        async def run_one(item):
            async with sem:
                try:
                    return item, await self._distill_one(item)
                except Exception as exc:
                    return item, exc

        gathered = await asyncio.gather(
            *(run_one(it) for it in items), return_exceptions=True)
        for entry in gathered:
            if isinstance(entry, BaseException):
                if isinstance(entry, Exception) and _is_transport_error(entry):
                    raise DistillTransportError(str(entry)[:300]) from entry
                raise entry
            _, res = entry
            if isinstance(res, Exception) and _is_transport_error(res):
                raise DistillTransportError(str(res)[:300]) from res
        results: List[Optional[dict]] = []
        for item, res in gathered:
            if isinstance(res, BaseException):
                self._record_distill_failure(item, str(res)[:300])
                results.append(None)
            else:
                results.append(res)
        return results

    async def _distill_one(self, item: dict) -> dict:
        """提炼单篇：一次调用 + JSON 校验失败重试，字段级坏值置 NULL。"""
        prompt = self._build_prompt(item)
        last_err: Exception | None = None
        for _ in range(self._json_retries + 1):
            msg = await self._client.chat(
                [{"role": "user", "content": prompt}])
            text = _content_text(msg.content).strip()
            # 剥掉 ```json 围栏（部分兼容端点忽略 response_format）
            if text.startswith("```"):
                text = text.strip("`").removeprefix("json").strip()
            try:
                result = self._validate_distill(json.loads(text))
                result["model"] = self._model_name  # 质量追踪
                return result
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                last_err = exc
        raise RuntimeError(f"distill JSON 无效: {last_err}")

    def _build_prompt(self, item: Any) -> str:
        content = (self._get_value(item, "content") or "")[:self._truncate_chars]
        return DISTILL_PROMPT % {
            "title": self._get_value(item, "title") or "",
            "source_name": self._get_value(item, "source_name") or "",
            "published_at": self._get_value(item, "published_at") or "",
            "content": content,
        }

    @staticmethod
    def _validate_distill(data: Any) -> dict:
        """字段级校验：个别字段坏置 NULL，整行照存；非对象才抛错。"""
        if not isinstance(data, dict):
            raise ValueError("提炼结果不是 JSON 对象")

        summary = data.get("summary")
        summary = summary.strip() if isinstance(summary, str) else None

        event_type = data.get("event_type")
        if not (isinstance(event_type, str) and event_type in _EVENT_TYPES):
            event_type = None

        raw_entities = data.get("entities")
        entities = []
        if isinstance(raw_entities, list):
            for e in raw_entities:
                if isinstance(e, dict) and isinstance(e.get("name"), str) \
                        and e["name"].strip():
                    entities.append({
                        "name": e["name"].strip(),
                        "type": e.get("type", "") if isinstance(e.get("type"), str) else "",
                    })

        raw_facts = data.get("key_facts")
        key_facts = (
            [str(f).strip() for f in raw_facts if str(f).strip()][:5]
            if isinstance(raw_facts, list) else []
        )

        raw_keywords = data.get("keywords")
        keywords = (
            [k.strip() for k in raw_keywords
             if isinstance(k, str) and k.strip()][:8]
            if isinstance(raw_keywords, list) else []
        )

        return {
            "summary": summary,
            "event_type": event_type,
            "entities": entities,
            "key_facts": key_facts,
            "keywords": keywords,
            "sentiment": _clamp_score(data.get("sentiment")),
            "significance": _clamp_score(data.get("significance")),
        }

    def _record_distill_failure(self, item: Any, error: str) -> None:
        """LLM 失败记 failed_tasks（type='distill'）进重试循环。"""
        if self._db is None:
            return
        url = self._get_value(item, "url", "") or ""
        if not url:
            return
        try:
            self._db.record_failure("distill", {
                "url": url,
                "title": self._get_value(item, "title", "") or "",
                "source_id": self._get_value(item, "source_id", "") or "",
                "source_name": self._get_value(item, "source_name", "") or "",
                "error": error,
            })
        except Exception:
            pass  # 记失败本身失败只降级为日志级别的问题，不阻断管线
