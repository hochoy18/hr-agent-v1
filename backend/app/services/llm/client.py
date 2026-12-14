"""chat 族唯一出口(Issue #37,ADR-0006):LLMClient 最小面 = complete / complete_json。

设计契约(与设计定稿逐条对应):
    - **无隐式默认参数**:`temperature`/`max_tokens` 关键字必传——治 LLMService
      的 0.7/2000 硬编码(llm_service.py:118/165),每次调用显式可审计;
    - **`extra` 直落 extra_body**:provider 私有字段(如 ``{"enable_thinking": False}``)
      透传可见、payload 层可测;
    - **无身份注入**:system 消息由调用方装配——prompt 三级解析留治理层(ADR 0002),
      传输层是哑的;
    - **异常单点分类**:LLMTimeout/LLMRateLimited/LLMUnavailable/LLMRefused/
      LLMShapeError,调用方不见 openai SDK 异常类型;transport 瞬时错误内置重试 ≤1,
      **形状错误不自动重试**(重试策略归调用方语义,票 #38 的 parse 链自己决定);
    - **埋点内置**:每 attempt 一个 `traced_generation` generation 观测
      (全仓唯一埋点规范落点);观测门面未启用时自动 no-op,不炸业务;
    - 流式不在最小面:`stream_response` 留在 LLMService,"动到才迁"(ADR-0006)。

范围:embedding 族、RAG 栈、Dify 不在本文件(issue #37 非目标)。存量 chat 调用点
收缩由 `tests/llm_call_whitelist.json` + 钉测兜底,本类是终态唯一出口。
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, Type, TypeVar

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    OpenAIError,
    RateLimitError,
)
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, ValidationError

from app.core.config import settings
from app.core.observability import (
    set_span_outputs,
    traced_generation,
    usage_from_openai,
)

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

# token-plan 直连缺省端点(与 settings.chat_endpoint 的直连回退同值,ADR-0005)
DEFAULT_DIRECT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"

MAX_TRANSIENT_RETRIES = 1  # transport 瞬时错误:首发之外最多再试 1 次

# provider 以这些 finish_reason 表达内容拒答(OpenAI 协议 refusal / DashScope 内容审查)
REFUSAL_FINISH_REASONS = frozenset({"refusal", "content_filter"})


# ---------------------------------------------------------------------------
# 异常单点分类
# ---------------------------------------------------------------------------


class LLMError(Exception):
    """LLMClient 异常基类:调用方只需接这一族,不见 openai SDK 类型。"""


class LLMTimeout(LLMError):
    """请求超时(瞬时,可被内置重试吸收)。"""


class LLMRateLimited(LLMError):
    """限流 429(瞬时,可被内置重试吸收)。"""


class LLMUnavailable(LLMError):
    """服务不可用:连接错误/5xx(瞬时)或 4xx 配置参数错误(不重试)。"""


class LLMRefused(LLMError):
    """模型拒答:finish_reason 落在 refusal/content_filter。"""


class LLMShapeError(LLMError):
    """结构化输出形状不合:JSON 解析失败或 Pydantic 校验失败,不自动重试。

    `errors` 为字段级错误清单(field/type/message),供调用方把清单回填给模型重试
    (票 #38 的 parse 链语义)或转成 degraded 响应。`raw` 保留原文便于诊断。
    """

    def __init__(
        self,
        message: str,
        *,
        errors: Optional[List[Dict[str, Any]]] = None,
        raw: Optional[str] = None,
    ) -> None:
        self.errors: List[Dict[str, Any]] = list(errors or [])
        self.raw = raw
        if self.errors:
            fields = ", ".join(
                f"{e.get('field') or '<root>'}:{e.get('type')}" for e in self.errors
            )
            message = f"{message} [{fields}]"
        super().__init__(message)


# ---------------------------------------------------------------------------
# 值对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Completion:
    """一次 chat 补全的传输层结果(身份/业务语义由调用方解释)。"""

    text: str
    finish_reason: Optional[str]
    usage: Dict[str, int]


@dataclass(frozen=True)
class LLMSpec:
    """端点/鉴权/模型的单一解析口(ADR-0005:token-plan 直连是公司约束)。

    - mode="chat":走 `settings.chat_endpoint`——网关优先,未配置回退 LLM_* 直连;
    - mode="direct":绕网关恒走 LLM_* 直连(结构化请求固定走此直连出口,票 #38 用)。
    """

    api_key: str
    base_url: str
    model: str

    @classmethod
    def from_settings(cls, mode: str = "chat") -> "LLMSpec":
        if mode == "chat":
            api_key, base_url, model = settings.chat_endpoint
        elif mode == "direct":
            api_key = settings.LLM_API_KEY
            base_url = settings.LLM_BASE_URL or DEFAULT_DIRECT_BASE_URL
            model = settings.LLM_MODEL
        else:
            raise ValueError(f"未知 LLMSpec mode: {mode!r}(应为 'chat' 或 'direct')")
        if not api_key or not base_url or not model:
            raise ValueError(
                f"LLM 端点解析不全(mode={mode}): api_key={'有' if api_key else '无'}, "
                f"base_url={base_url!r}, model={model!r}——请配置 GATEWAY_* 或 LLM_*"
            )
        return cls(api_key=api_key, base_url=base_url, model=model)


# ---------------------------------------------------------------------------
# LLMClient
# ---------------------------------------------------------------------------


class LLMClient:
    """chat 族唯一出口:仅 complete / complete_json 两法,无流式、无身份注入。"""

    def __init__(
        self,
        spec: Optional[LLMSpec] = None,
        *,
        mode: str = "chat",
        client: Optional[Any] = None,
        retry_backoff_seconds: float = 0.5,
    ) -> None:
        """spec 缺省从 settings 解析(mode 选择走网关与否);client 注入点供单测 mock。

        SDK 自带 max_retries 归零:重试纪律单点在本类(瞬时错误 ≤1),不容两层叠加。
        """
        self.spec = spec if spec is not None else LLMSpec.from_settings(mode=mode)
        self._retry_backoff_seconds = retry_backoff_seconds
        if client is None:
            kwargs: Dict[str, Any] = {
                "api_key": self.spec.api_key,
                "base_url": self.spec.base_url,
                "max_retries": 0,
            }
            client = AsyncOpenAI(**kwargs)
        self._client = client

    # -- 公开面 --------------------------------------------------------------

    async def complete(
        self,
        messages: List[ChatCompletionMessageParam],
        *,
        model: Optional[str] = None,
        temperature: float,
        max_tokens: int,
        seed: Optional[int] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Completion:
        """一次补全。temperature/max_tokens 必传显式;extra 直落 extra_body。"""
        kwargs = self._request_kwargs(
            temperature=temperature, max_tokens=max_tokens, seed=seed, extra=extra
        )
        resp = await self._create("llm.complete", model=model, messages=messages, kwargs=kwargs)
        return self._to_completion(resp)

    async def complete_json(
        self,
        messages: List[ChatCompletionMessageParam],
        *,
        schema: Type[T],
        name: str,
        model: Optional[str] = None,
        temperature: float,
        max_tokens: int,
        seed: Optional[int] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> T:
        """json_schema strict + Pydantic 校验的类型化补全。

        形状不合抛 LLMShapeError(带字段级错误清单),**不自动重试**——
        带清单重试与否是调用方的业务语义(票 #38:parse 链重试 1 次→硬失败)。
        """
        kwargs = self._request_kwargs(
            temperature=temperature, max_tokens=max_tokens, seed=seed, extra=extra
        )
        kwargs["response_format"] = self._strict_json_schema(schema, name)
        resp = await self._create("llm.complete_json", model=model, messages=messages, kwargs=kwargs)
        completion = self._to_completion(resp)
        return self._validate_shape(completion.text, schema)

    # -- 内部:传输单点 ------------------------------------------------------

    async def _create(
        self,
        span_name: str,
        *,
        model: Optional[str],
        messages: List[ChatCompletionMessageParam],
        kwargs: Dict[str, Any],
    ) -> Any:
        """全仓唯一的 `chat.completions.create` 调用点(白名单 egress 认这一点)。

        瞬时错误(超时/连接/429/5xx)重试 ≤1,每次 attempt 独立开 generation
        span(失败 attempt 在观测里留 ERROR 痕);终态错误按五类抛出并挂 __cause__。
        """
        resolved_model = model or self.spec.model
        attempt = 0
        while True:
            try:
                with traced_generation(
                    span_name, model=resolved_model, inputs=messages
                ) as span:
                    resp = await self._client.chat.completions.create(
                        model=resolved_model, messages=messages, **kwargs
                    )
                    span.set_usage(usage_from_openai(getattr(resp, "usage", None)))
                    set_span_outputs(span, self._span_outputs(resp))
                    return resp
            except OpenAIError as exc:
                mapped, transient = self._classify_transport_error(exc)
                if transient and attempt < MAX_TRANSIENT_RETRIES:
                    attempt += 1
                    logger.warning(
                        "LLMClient 瞬时错误重试 %d/%d span=%s: %s",
                        attempt, MAX_TRANSIENT_RETRIES, span_name, exc,
                    )
                    if self._retry_backoff_seconds > 0:
                        await asyncio.sleep(self._retry_backoff_seconds)
                    continue
                raise mapped from exc

    @staticmethod
    def _classify_transport_error(exc: OpenAIError) -> Tuple[LLMError, bool]:
        """openai SDK 异常 → (五类之一, 是否瞬时)。

        APITimeoutError 是 APIConnectionError 子类,必须先判;4xx(除 429)
        是配置/参数错误,重试无意义。
        """
        if isinstance(exc, APITimeoutError):
            return LLMTimeout(f"LLM 请求超时: {exc}"), True
        if isinstance(exc, RateLimitError):
            return LLMRateLimited(f"LLM 限流(429): {exc}"), True
        if isinstance(exc, APIConnectionError):
            return LLMUnavailable(f"LLM 连接失败: {exc}"), True
        if isinstance(exc, APIStatusError):
            if exc.status_code >= 500:
                return LLMUnavailable(f"LLM 服务异常({exc.status_code}): {exc}"), True
            return LLMUnavailable(f"LLM 请求被拒({exc.status_code}): {exc}"), False
        return LLMUnavailable(f"LLM 未分类 SDK 错误({type(exc).__name__}): {exc}"), True

    @staticmethod
    def _request_kwargs(
        *,
        temperature: float,
        max_tokens: int,
        seed: Optional[int],
        extra: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {"temperature": temperature, "max_tokens": max_tokens}
        if seed is not None:
            kwargs["seed"] = seed
        if extra:
            kwargs["extra_body"] = dict(extra)
        return kwargs

    @staticmethod
    def _strict_json_schema(schema: Type[BaseModel], name: str) -> Dict[str, Any]:
        """Pydantic 模型 → json_schema strict 载荷。

        additionalProperties 收口为 False(strict 纪律);字段 required 以模型声明
        为准——strict 要求全字段 required,由调用方的 schema 建模保证(票 #38)。
        """
        json_schema = schema.model_json_schema()
        json_schema["additionalProperties"] = False
        return {
            "type": "json_schema",
            "json_schema": {
                "name": name,
                "strict": True,
                "schema": json_schema,
            },
        }

    @staticmethod
    def _to_completion(resp: Any) -> Completion:
        """SDK 响应 → Completion;空 choices 抛 LLMShapeError,拒答抛 LLMRefused。"""
        choices = getattr(resp, "choices", None) or []
        if not choices:
            raise LLMShapeError(
                "LLM 响应缺少 choices",
                errors=[{"field": "choices", "type": "missing", "message": "choices 为空列表"}],
            )
        choice = choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        if finish_reason in REFUSAL_FINISH_REASONS:
            raise LLMRefused(f"模型拒答(finish_reason={finish_reason})")
        message = getattr(choice, "message", None)
        text = getattr(message, "content", None) or ""
        return Completion(
            text=text,
            finish_reason=finish_reason,
            usage=usage_from_openai(getattr(resp, "usage", None)),
        )

    @staticmethod
    def _span_outputs(resp: Any) -> Dict[str, Any]:
        try:
            choice = resp.choices[0]
            return {
                "content": getattr(choice.message, "content", None),
                "finish_reason": getattr(choice, "finish_reason", None),
            }
        except Exception:
            return {"raw": str(resp)[:2000]}

    @staticmethod
    def _validate_shape(text: str, schema: Type[T]) -> T:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMShapeError(
                "结构化输出 JSON 解析失败",
                errors=[{"field": "", "type": "json_invalid", "message": str(exc)}],
                raw=text,
            ) from exc
        try:
            return schema.model_validate(data)
        except ValidationError as exc:
            errors = [
                {
                    "field": ".".join(str(p) for p in e.get("loc", ())),
                    "type": e.get("type", ""),
                    "message": e.get("msg", ""),
                }
                for e in exc.errors()
            ]
            raise LLMShapeError(
                f"结构化输出形状校验失败({len(errors)} 处)",
                errors=errors,
                raw=text,
            ) from exc
