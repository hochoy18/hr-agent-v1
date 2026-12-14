"""LLMClient 单测(Issue #37,ADR-0006):mock openai client,不出网。

钉的面(issue 验收条逐一对应):
    - `complete` payload 显式透传(temperature/max_tokens 无隐式默认;seed 可缺;
      extra 直落 extra_body);
    - `complete_json` payload(response_format=json_schema strict、additionalProperties
      收口、name 落位)+ Pydantic 校验返回类型化模型;
    - 必传参数护栏:缺 temperature/max_tokens 即 TypeError;
    - 五类异常映射全覆盖(LLMTimeout/LLMRateLimited/LLMUnavailable/LLMRefused/
      LLMShapeError),transport 瞬时错误内置重试 ≤1,形状错误**不自动重试**;
    - `traced_generation` 埋点内置(观测点全仓唯一),span name/model/inputs/usage 就位;
    - `LLMSpec` 从 settings 统一解析端点/鉴权(网关优先;direct 绕网关,ADR-0005)。
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import openai
import pytest
from pydantic import BaseModel

import app.services.llm.client as client_mod
from app.services.llm.client import (
    LLMClient,
    LLMError,
    LLMRateLimited,
    LLMRefused,
    LLMShapeError,
    LLMSpec,
    LLMTimeout,
    LLMUnavailable,
)


# ---------------------------------------------------------------------------
# 装配:LLMSpec 与假 openai client
# ---------------------------------------------------------------------------


class Pet(BaseModel):
    name: str
    age: int


SPEC = LLMSpec(api_key="sk-test", base_url="http://llm.test/v1", model="qwen-test")


def _resp(
    content: str = "hello",
    finish: str = "stop",
    *,
    usage: Optional[Dict[str, int]] = None,
    no_choices: bool = False,
) -> Any:
    """伪造 openai ChatCompletion 响应形状(属性访问,与 SDK 一致)。"""
    if no_choices:
        return SimpleNamespace(choices=[], usage=None)
    message = SimpleNamespace(content=content)
    choice = SimpleNamespace(message=message, finish_reason=finish)
    usage_obj = None
    if usage is not None:
        usage_obj = SimpleNamespace(
            prompt_tokens=usage.get("input", 0),
            completion_tokens=usage.get("output", 0),
            total_tokens=usage.get("total", 0),
        )
    return SimpleNamespace(choices=[choice], usage=usage_obj)


def _httpx_request() -> httpx.Request:
    return httpx.Request("POST", "http://llm.test/v1/chat/completions")


def _httpx_response(status: int) -> httpx.Response:
    return httpx.Response(status, request=_httpx_request())


def _timeout_error() -> openai.APITimeoutError:
    return openai.APITimeoutError(request=_httpx_request())


def _conn_error() -> openai.APIConnectionError:
    return openai.APIConnectionError(request=_httpx_request())


def _rate_error() -> openai.RateLimitError:
    return openai.RateLimitError("slow down", response=_httpx_response(429), body=None)


def _server_error(status: int = 500) -> openai.InternalServerError:
    return openai.InternalServerError("boom", response=_httpx_response(status), body=None)


def _bad_request_error() -> openai.BadRequestError:
    return openai.BadRequestError("bad model", response=_httpx_response(400), body=None)


class FakeCompletions:
    def __init__(self, behaviors: List[Any]) -> None:
        self.behaviors = list(behaviors)
        self.calls: List[Dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        out = self.behaviors.pop(0) if self.behaviors else _resp()
        if isinstance(out, Exception):
            raise out
        return out


class FakeOpenAIClient:
    """替 `openai.AsyncOpenAI`:`.chat.completions.create(**kwargs)` 同形。"""

    def __init__(self, *behaviors: Any) -> None:
        self._completions = FakeCompletions(list(behaviors))
        self.chat = SimpleNamespace(completions=self._completions)

    @property
    def calls(self) -> List[Dict[str, Any]]:
        return self._completions.calls

    @property
    def last(self) -> Dict[str, Any]:
        return self.calls[-1]


def make_client(
    *behaviors: Any, spec: LLMSpec = SPEC, retry_backoff: float = 0.0
) -> tuple[LLMClient, FakeOpenAIClient]:
    fake = FakeOpenAIClient(*behaviors)
    client = LLMClient(spec=spec, client=fake, retry_backoff_seconds=retry_backoff)
    return client, fake


MSGS = [{"role": "user", "content": "hi"}]


# ---------------------------------------------------------------------------
# complete:payload 与返回形状
# ---------------------------------------------------------------------------


class TestComplete:
    @pytest.mark.asyncio
    async def test_returns_completion_fields(self) -> None:
        client, fake = make_client(
            _resp("正文", "stop", usage={"input": 11, "output": 7, "total": 18})
        )
        out = await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert out.text == "正文"
        assert out.finish_reason == "stop"
        assert out.usage == {"input": 11, "output": 7, "total": 18}
        assert len(fake.calls) == 1

    @pytest.mark.asyncio
    async def test_payload_explicit_params(self) -> None:
        client, fake = make_client()
        await client.complete(MSGS, temperature=0.3, max_tokens=512)
        call = fake.last
        assert call["model"] == "qwen-test"  # 缺省取 spec.model
        assert call["messages"] == MSGS
        assert call["temperature"] == 0.3
        assert call["max_tokens"] == 512
        assert "seed" not in call  # 未传不落键
        assert "extra_body" not in call

    @pytest.mark.asyncio
    async def test_payload_model_seed_extra(self) -> None:
        client, fake = make_client()
        await client.complete(
            MSGS,
            model="qwen-override",
            temperature=0.0,
            max_tokens=64,
            seed=42,
            extra={"enable_thinking": False},
        )
        call = fake.last
        assert call["model"] == "qwen-override"
        assert call["seed"] == 42
        assert call["extra_body"] == {"enable_thinking": False}
        assert call["temperature"] == 0.0  # 0 不被真值判断吞掉

    @pytest.mark.asyncio
    async def test_required_params_guardrail(self) -> None:
        """无隐式默认:缺 temperature/max_tokens 即 TypeError(治 0.7/2000 硬编码)。"""
        client, _ = make_client()
        with pytest.raises(TypeError):
            await client.complete(MSGS)  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            await client.complete(MSGS, temperature=0.2)  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            await client.complete(MSGS, max_tokens=100)  # type: ignore[call-arg]

    @pytest.mark.asyncio
    async def test_empty_choices_is_shape_error(self) -> None:
        client, _ = make_client(_resp(no_choices=True))
        with pytest.raises(LLMShapeError):
            await client.complete(MSGS, temperature=0.2, max_tokens=100)

    @pytest.mark.asyncio
    async def test_refusal_maps_llm_refused(self) -> None:
        client, fake = make_client(_resp("", "refusal"))
        with pytest.raises(LLMRefused):
            await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert len(fake.calls) == 1  # 拒答非瞬时,不重试


# ---------------------------------------------------------------------------
# complete_json:json_schema strict 与形状校验
# ---------------------------------------------------------------------------


class TestCompleteJson:
    @pytest.mark.asyncio
    async def test_payload_json_schema_strict(self) -> None:
        client, fake = make_client(_resp('{"name": "K", "age": 3}'))
        pet = await client.complete_json(MSGS, schema=Pet, name="pet", temperature=0, max_tokens=200)
        assert pet == Pet(name="K", age=3)
        rf = fake.last["response_format"]
        assert rf["type"] == "json_schema"
        inner = rf["json_schema"]
        assert inner["name"] == "pet"
        assert inner["strict"] is True
        assert inner["schema"]["additionalProperties"] is False
        assert set(inner["schema"]["properties"]) == {"name", "age"}

    @pytest.mark.asyncio
    async def test_extra_body_passthrough(self) -> None:
        client, fake = make_client(_resp('{"name": "K", "age": 3}'))
        await client.complete_json(
            MSGS,
            schema=Pet,
            name="pet",
            temperature=0,
            max_tokens=200,
            extra={"enable_thinking": False},
        )
        assert fake.last["extra_body"] == {"enable_thinking": False}

    @pytest.mark.asyncio
    async def test_invalid_json_raises_shape_with_raw(self) -> None:
        client, fake = make_client(_resp("这不是 JSON {"))
        with pytest.raises(LLMShapeError) as ei:
            await client.complete_json(MSGS, schema=Pet, name="pet", temperature=0, max_tokens=200)
        assert "这不是 JSON {" in (ei.value.raw or "")
        assert ei.value.errors  # 字段级错误清单非空
        assert ei.value.errors[0]["type"] == "json_invalid"
        assert len(fake.calls) == 1  # **形状错误不自动重试**(重试策略归调用方)

    @pytest.mark.asyncio
    async def test_schema_mismatch_lists_field_errors(self) -> None:
        client, fake = make_client(_resp('{"name": 123}'))
        with pytest.raises(LLMShapeError) as ei:
            await client.complete_json(MSGS, schema=Pet, name="pet", temperature=0, max_tokens=200)
        fields = {e["field"] for e in ei.value.errors}
        assert fields == {"name", "age"}
        types = {e["field"]: e["type"] for e in ei.value.errors}
        assert types["name"] == "string_type"
        assert types["age"] == "missing"
        assert "这不是" not in str(ei.value)
        assert len(fake.calls) == 1

    @pytest.mark.asyncio
    async def test_required_params_guardrail(self) -> None:
        client, _ = make_client()
        with pytest.raises(TypeError):
            await client.complete_json(MSGS, schema=Pet, name="pet")  # type: ignore[call-arg]

    @pytest.mark.asyncio
    async def test_refusal_not_shape_error(self) -> None:
        client, _ = make_client(_resp("", "content_filter"))
        with pytest.raises(LLMRefused):
            await client.complete_json(MSGS, schema=Pet, name="pet", temperature=0, max_tokens=200)


# ---------------------------------------------------------------------------
# 异常映射与瞬时重试
# ---------------------------------------------------------------------------


class TestErrorMapping:
    def test_hierarchy(self) -> None:
        for exc in (LLMTimeout, LLMRateLimited, LLMUnavailable, LLMRefused, LLMShapeError):
            assert issubclass(exc, LLMError)

    @pytest.mark.asyncio
    async def test_timeout_retries_once_then_raises(self) -> None:
        client, fake = make_client(_timeout_error(), _timeout_error(), _resp("不该到达"))
        with pytest.raises(LLMTimeout):
            await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert len(fake.calls) == 2  # 重试 ≤1,不会第三次

    @pytest.mark.asyncio
    async def test_timeout_then_success(self) -> None:
        client, fake = make_client(_timeout_error(), _resp(" recovered"))
        out = await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert out.text == " recovered"
        assert len(fake.calls) == 2

    @pytest.mark.asyncio
    async def test_conn_error_maps_unavailable_retried(self) -> None:
        client, fake = make_client(_conn_error(), _conn_error())
        with pytest.raises(LLMUnavailable):
            await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert len(fake.calls) == 2

    @pytest.mark.asyncio
    async def test_rate_limited_retried_then_maps(self) -> None:
        client, fake = make_client(_rate_error(), _rate_error())
        with pytest.raises(LLMRateLimited):
            await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert len(fake.calls) == 2

    @pytest.mark.asyncio
    async def test_rate_limited_recovers(self) -> None:
        client, fake = make_client(_rate_error(), _resp("ok"))
        out = await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert out.text == "ok"
        assert len(fake.calls) == 2

    @pytest.mark.asyncio
    async def test_server_error_maps_unavailable_retried(self) -> None:
        client, fake = make_client(_server_error(503), _server_error(503))
        with pytest.raises(LLMUnavailable):
            await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert len(fake.calls) == 2

    @pytest.mark.asyncio
    async def test_bad_request_no_retry(self) -> None:
        """4xx 参数/配置类错误重试无意义:映射 LLMUnavailable 且不自动重试。"""
        client, fake = make_client(_bad_request_error())
        with pytest.raises(LLMUnavailable):
            await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert len(fake.calls) == 1

    @pytest.mark.asyncio
    async def test_cause_chaining(self) -> None:
        client, _ = make_client(_timeout_error(), _timeout_error())
        with pytest.raises(LLMTimeout) as ei:
            await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert isinstance(ei.value.__cause__, openai.APITimeoutError)


# ---------------------------------------------------------------------------
# 埋点单点:traced_generation 内置
# ---------------------------------------------------------------------------


class _SpySpan:
    def __init__(self) -> None:
        self.usage: Optional[Dict[str, int]] = None
        self.outputs: Any = None

    def set_usage(self, usage: Dict[str, int]) -> None:
        self.usage = usage

    def set_outputs(self, outputs: Any) -> None:
        self.outputs = outputs


def install_span_spy(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[List[Dict[str, Any]], List[_SpySpan]]:
    """把 client_mod.traced_generation 换成可记录替身。

    返回 (每次调用的入参记录, 每次 enter 交出的 span)——重试路径下两者按
    attempt 对齐,可分别断言 span name/model/inputs 与 usage/outputs 落点。
    """
    calls: List[Dict[str, Any]] = []
    spans: List[_SpySpan] = []

    class _CM:
        def __enter__(self) -> _SpySpan:
            span = _SpySpan()
            spans.append(span)
            return span

        def __exit__(self, *exc: Any) -> bool:
            return False

    def spy(name: str, **kwargs: Any) -> _CM:
        calls.append({"name": name, **kwargs})
        return _CM()

    monkeypatch.setattr(client_mod, "traced_generation", spy)
    return calls, spans


class TestTracing:
    @pytest.mark.asyncio
    async def test_complete_opens_generation_span(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls, spans = install_span_spy(monkeypatch)
        client, _ = make_client(_resp("正文", usage={"input": 3, "output": 4, "total": 7}))
        await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert calls[0]["name"] == "llm.complete"
        assert calls[0]["model"] == "qwen-test"
        assert calls[0]["inputs"] == MSGS
        assert spans[0].usage == {"input": 3, "output": 4, "total": 7}
        assert spans[0].outputs["content"] == "正文"

    @pytest.mark.asyncio
    async def test_retry_attempts_each_traced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls, _ = install_span_spy(monkeypatch)
        client, _ = make_client(_timeout_error(), _resp())
        await client.complete(MSGS, temperature=0.2, max_tokens=100)
        assert [c["name"] for c in calls] == ["llm.complete", "llm.complete"]

    @pytest.mark.asyncio
    async def test_complete_json_span_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls, _ = install_span_spy(monkeypatch)
        client, _ = make_client(_resp('{"name": "K", "age": 3}'))
        await client.complete_json(MSGS, schema=Pet, name="pet", temperature=0, max_tokens=200)
        assert [c["name"] for c in calls] == ["llm.complete_json"]


# ---------------------------------------------------------------------------
# LLMSpec:端点/鉴权统一解析
# ---------------------------------------------------------------------------


class TestLLMSpec:
    def test_gateway_priority(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.core.config import settings

        monkeypatch.setattr(settings, "GATEWAY_BASE_URL", "https://gw.test/v1", raising=False)
        monkeypatch.setattr(settings, "GATEWAY_API_KEY", "gw-key", raising=False)
        monkeypatch.setattr(settings, "GATEWAY_MODEL", "gw-endpoint", raising=False)
        spec = LLMSpec.from_settings()
        assert (spec.api_key, spec.base_url, spec.model) == ("gw-key", "https://gw.test/v1", "gw-endpoint")

    def test_gateway_model_falls_back_to_llm_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.core.config import settings

        monkeypatch.setattr(settings, "GATEWAY_BASE_URL", "https://gw.test/v1", raising=False)
        monkeypatch.setattr(settings, "GATEWAY_MODEL", None, raising=False)
        monkeypatch.setattr(settings, "LLM_MODEL", "qwen-max", raising=False)
        assert LLMSpec.from_settings().model == "qwen-max"

    def test_direct_mode_bypasses_gateway(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """token-plan 直连是公司约束(ADR-0005):mode="direct" 恒走 LLM_*。"""
        from app.core.config import settings

        monkeypatch.setattr(settings, "GATEWAY_BASE_URL", "https://gw.test/v1", raising=False)
        monkeypatch.setattr(settings, "LLM_API_KEY", "sk-direct", raising=False)
        monkeypatch.setattr(settings, "LLM_BASE_URL", "https://token-plan.test/v1", raising=False)
        monkeypatch.setattr(settings, "LLM_MODEL", "qwen3.8-flash", raising=False)
        spec = LLMSpec.from_settings(mode="direct")
        assert (spec.api_key, spec.base_url, spec.model) == ("sk-direct", "https://token-plan.test/v1", "qwen3.8-flash")

    def test_direct_default_base_url_is_dashscope(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.core.config import settings

        monkeypatch.setattr(settings, "LLM_API_KEY", "sk-direct", raising=False)
        monkeypatch.setattr(settings, "LLM_BASE_URL", None, raising=False)
        spec = LLMSpec.from_settings(mode="direct")
        assert spec.base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"

    def test_missing_key_raises_value_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.core.config import settings

        monkeypatch.setattr(settings, "GATEWAY_BASE_URL", None, raising=False)
        monkeypatch.setattr(settings, "LLM_API_KEY", None, raising=False)
        with pytest.raises(ValueError):
            LLMSpec.from_settings()

    def test_unknown_mode_rejected(self) -> None:
        with pytest.raises(ValueError):
            LLMSpec.from_settings(mode="sideways")


# ---------------------------------------------------------------------------
# 构造:真实 SDK 客户端的接线纪律
# ---------------------------------------------------------------------------


class TestConstruction:
    def test_sdk_client_disables_builtin_retries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """重试单点在 LLMClient,SDK 自带 max_retries 必须归零,否则重试语义失控。"""
        captured: Dict[str, Any] = {}

        def fake_async_openai(**kwargs: Any) -> FakeOpenAIClient:
            captured.update(kwargs)
            return FakeOpenAIClient()

        monkeypatch.setattr(client_mod, "AsyncOpenAI", fake_async_openai)
        client = LLMClient(spec=SPEC)
        assert captured["api_key"] == "sk-test"
        assert captured["base_url"] == "http://llm.test/v1"
        assert captured["max_retries"] == 0
        out = client  # 已挂上假 client
        assert out.spec is SPEC
