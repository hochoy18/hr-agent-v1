"""观测门面 Langfuse 化(Issue #18)单测:脱敏哨兵 / no-op 降级 / 形状 / 类型映射。

全部离线可跑:不触网——真实 SDK 只用于 langfuse.types 补丁类型与
CallbackHandler/propagate_attributes 的 monkeypatch 位点。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

import app.core.observability as obs


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------

class FakeObservation:
    def __init__(self) -> None:
        self.updates: List[Dict[str, Any]] = []

    def update(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)

    def last(self, key: str) -> Optional[Any]:
        for u in reversed(self.updates):
            if key in u:
                return u[key]
        return None


class FakeClient:
    """记录 start_as_current_observation 调用的最小 client 替身。"""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.obs: List[FakeObservation] = []

    def start_as_current_observation(self, **kwargs: Any):
        self.calls.append(kwargs)
        ob = FakeObservation()
        self.obs.append(ob)

        class _CM:
            def __enter__(self_inner):
                return ob

            def __exit__(self_inner, *exc):
                return False

        return _CM()


@pytest.fixture()
def enabled(monkeypatch):
    """把门面置为"已启用 + 假 client",测完还原。"""
    client = FakeClient()
    monkeypatch.setattr(obs, "_enabled", True)
    monkeypatch.setattr(obs, "_client", client)
    return client


# ---------------------------------------------------------------------------
# 1. 脱敏钩子(已知坑 #1:钩子异常=整批丢弃 → 必须 fail-open)
# ---------------------------------------------------------------------------

class _Params:
    def __init__(self, spans):
        self.spans = spans


class _Span:
    def __init__(self, attributes):
        self.attributes = attributes


def _one_span_attrs(**attrs):
    return _Params({"sp1": _Span(attrs)})


def test_mask_hook_never_raises_on_garbage():
    """非法载荷一律不抛、返回 None 或补丁——防整批 trace 静默丢弃。"""
    for bad in (
        None,
        object(),
        SimpleNamespace(spans=None),
        SimpleNamespace(spans={"i": object()}),               # span 无 attributes
        SimpleNamespace(spans={"i": SimpleNamespace(attributes=None)}),
        SimpleNamespace(spans={"i": SimpleNamespace(attributes={"k": 123})}),  # 非字符串值
        SimpleNamespace(spans={"i": SimpleNamespace(attributes={"k": ["x", 1]})}),
    ):
        result = obs._mask_otel_spans(params=bad)
        assert result is None or hasattr(result, "span_patches")


def test_mask_hook_redacts_phone_email_idcard_shapes():
    from langfuse.types import MaskOtelSpansResult

    phone, mail, idcard = "13812345678", "zhang.san@example.com", "11010119900307479X"
    input_attr = json.dumps({"question": f"打给 {phone} 发邮件到 {mail}"}, ensure_ascii=False)
    metadata_attr = json.dumps({"contact": mail, "id": idcard}, ensure_ascii=False)
    plain_attr = f"纯文本里放个 {phone}"
    usage_attr = json.dumps({"input": 11, "total": 33})

    result = obs._mask_otel_spans(
        params=_one_span_attrs(
            **{
                "langfuse.observation.input": input_attr,
                "langfuse.observation.metadata.contact": metadata_attr,
                "gen_ai.prompt.text": plain_attr,
                "langfuse.observation.usage_details": usage_attr,
            }
        )
    )
    assert isinstance(result, MaskOtelSpansResult)
    patch = result.span_patches["sp1"]
    repl = patch.set_attributes

    # JSON 属性:loads/dumps 往返后仍是合法 JSON,值打码
    masked_input = json.loads(repl["langfuse.observation.input"])
    assert phone not in json.dumps(masked_input, ensure_ascii=False)
    assert mail not in json.dumps(masked_input, ensure_ascii=False)
    assert "[已脱敏:手机号]" in masked_input["question"]

    masked_meta = json.loads(repl["langfuse.observation.metadata.contact"])
    assert masked_meta["contact"] == "[已脱敏:邮箱]"
    assert masked_meta["id"] == "[已脱敏:身份证]"

    # 纯文本属性直接打码
    assert phone not in repl["gen_ai.prompt.text"]
    # usage 数字不动
    assert repl.get("langfuse.observation.usage_details") is None


def test_mask_hook_idcard_not_broken_by_phone_rule():
    """身份证规则先跑,18 位号内嵌出生年段不得先被手机号规则切碎。"""
    idcard = "11010119900307479X"
    attr = json.dumps({"no": idcard}, ensure_ascii=False)
    result = obs._mask_otel_spans(params=_one_span_attrs(**{"k": attr}))
    masked = json.loads(result.span_patches["sp1"].set_attributes["k"])
    assert masked["no"] == "[已脱敏:身份证]"


def test_mask_hook_clean_payload_returns_none():
    """无敏感信息 → 返回 None(整批原样,零补丁)。"""
    attr = json.dumps({"hello": "world", "n": 138}, ensure_ascii=False)
    assert obs._mask_otel_spans(params=_one_span_attrs(**{"k": attr})) is None


# ---------------------------------------------------------------------------
# 2. no-op 降级(开关关闭 / 平台失联不阻断业务)
# ---------------------------------------------------------------------------

def test_disabled_facade_is_noop(monkeypatch):
    monkeypatch.setattr(obs, "_enabled", False)
    monkeypatch.setattr(obs, "_client", None)

    assert obs.tracing_config(session_id="s", user="u") == {}
    assert obs.is_enabled() is False
    obs.set_trace_context(session_id="s")          # 不抛
    obs.record_prompt_source(name="n", version=1, source="s")  # 不抛

    with obs.traced_span("x", "CHAIN", inputs={"a": 1}) as span:
        span.set_inputs({"b": 2})
        span.set_outputs({"c": 3})
        span.set_attribute("k", "v")
        span.set_attributes({"m": None, "n": 1})
        span.set_description("d")
        span.set_usage({"input": 1})
    obs.set_span_outputs(span, {"z": 1})
    obs.set_span_attributes(span, {"y": 2})


def test_init_degrades_on_client_failure(monkeypatch):
    monkeypatch.setattr(obs, "_initialized", False)
    monkeypatch.setattr(obs, "_enabled", False)
    monkeypatch.setattr(obs, "_client", None)
    monkeypatch.setattr(obs.settings, "LANGFUSE_ENABLED", True)
    monkeypatch.setattr(obs.settings, "MLFLOW_ENABLED", False)

    def boom(**kwargs):
        raise RuntimeError("platform unreachable")

    monkeypatch.setattr("langfuse.Langfuse", boom)
    assert obs.init_observability() is False
    assert obs.is_enabled() is False


def test_init_degrades_on_auth_check_false(monkeypatch):
    monkeypatch.setattr(obs, "_initialized", False)
    monkeypatch.setattr(obs, "_enabled", False)
    monkeypatch.setattr(obs, "_client", None)
    monkeypatch.setattr(obs.settings, "LANGFUSE_ENABLED", True)
    monkeypatch.setattr(obs.settings, "MLFLOW_ENABLED", False)

    fake = SimpleNamespace(auth_check=lambda: False)
    monkeypatch.setattr("langfuse.Langfuse", lambda **kwargs: fake)
    assert obs.init_observability() is False
    assert obs.is_enabled() is False


def test_init_passes_explicit_args_from_settings(monkeypatch):
    """pydantic-settings 不落 os.environ,门面必须显式传三键 + environment + mask 钩子。"""
    monkeypatch.setattr(obs, "_initialized", False)
    monkeypatch.setattr(obs, "_enabled", False)
    monkeypatch.setattr(obs, "_client", None)
    monkeypatch.setattr(obs.settings, "LANGFUSE_ENABLED", True)
    monkeypatch.setattr(obs.settings, "MLFLOW_ENABLED", False)
    monkeypatch.setattr(obs.settings, "LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setattr(obs.settings, "LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setattr(obs.settings, "LANGFUSE_BASE_URL", "https://lf.example.com")
    monkeypatch.setattr(obs.settings, "LANGFUSE_ENVIRONMENT", "staging")

    seen: Dict[str, Any] = {}

    def ctor(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(auth_check=lambda: True)

    monkeypatch.setattr("langfuse.Langfuse", ctor)
    assert obs.init_observability() is True
    assert seen["public_key"] == "pk-test"
    assert seen["secret_key"] == "sk-test"
    assert seen["base_url"] == "https://lf.example.com"
    assert seen["environment"] == "staging"
    assert seen["mask_otel_spans"] is obs._mask_otel_spans


# ---------------------------------------------------------------------------
# 3. tracing_config 形状(门禁级:统一产出 callbacks + metadata)
# ---------------------------------------------------------------------------

class FakeHandler:
    last_trace_id = "t-fake"

    def __init__(self, **kwargs):
        self.kwargs = kwargs


def test_tracing_config_shape(monkeypatch, enabled):
    monkeypatch.setattr("langfuse.langchain.CallbackHandler", FakeHandler)
    cfg = obs.tracing_config(
        session_id="conv-1",
        user="u-9",
        tags={"route.intent": "chat", "route.source": None},
        trace_name="agent.stream",
    )
    assert isinstance(cfg["callbacks"], list) and len(cfg["callbacks"]) == 1
    md = cfg["metadata"]
    assert md["langfuse_session_id"] == "conv-1"
    assert md["langfuse_user_id"] == "u-9"
    assert md["langfuse_tags"] == ["route.intent=chat"]
    assert md["langfuse_trace_name"] == "agent.stream"


def test_tracing_config_empty_still_has_callbacks(monkeypatch, enabled):
    monkeypatch.setattr("langfuse.langchain.CallbackHandler", FakeHandler)
    cfg = obs.tracing_config()
    assert len(cfg["callbacks"]) == 1
    assert cfg["metadata"] == {}


def test_tracing_config_swallows_handler_failure(monkeypatch, enabled):
    def boom(**kwargs):
        raise RuntimeError("no client")

    monkeypatch.setattr("langfuse.langchain.CallbackHandler", boom)
    assert obs.tracing_config(session_id="s") == {}


def test_tags_to_list():
    assert obs._tags_to_list({"a": 1, "b": None}) == ["a=1"]
    assert obs._tags_to_list(["x", "y"]) == ["x", "y"]
    assert obs._tags_to_list(None) == []
    assert obs._tags_to_list({}) == []


def test_set_trace_context_enters_propagate(monkeypatch, enabled):
    """中途补绑走 propagate_attributes(写当前 span + 后续子 span 继承),不 detach。"""
    import langfuse

    captured: Dict[str, Any] = {}

    class _PC:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            raise AssertionError("set_trace_context 不应 detach(绑到 context 末尾)")

    monkeypatch.setattr(langfuse, "propagate_attributes",
                        lambda **kw: captured.update(kw) or _PC())
    obs.set_trace_context(session_id="s1", user="u1",
                          tags={"route.intent": "chat"},
                          metadata={"m": 1, "skip": None})
    assert captured["session_id"] == "s1"
    assert captured["user_id"] == "u1"
    assert captured["tags"] == ["route.intent=chat"]
    assert captured["metadata"] == {"m": 1}


def test_set_trace_context_skips_empty_call(monkeypatch, enabled):
    import langfuse

    calls: list = []
    monkeypatch.setattr(langfuse, "propagate_attributes",
                        lambda **kw: calls.append(kw) or (_ for _ in ()).throw(AssertionError))
    obs.set_trace_context()
    obs.set_trace_context(metadata={"x": None})
    assert calls == []


def test_set_trace_context_swallows_propagate_failure(monkeypatch, enabled):
    import langfuse

    def boom(**kw):
        raise RuntimeError("平台炸了")

    monkeypatch.setattr(langfuse, "propagate_attributes", boom)
    obs.set_trace_context(session_id="s")  # 不抛即过


# ---- 根 span 直写通道(异步图里唯一实测可达的 trace 级标签路径) ----

class _FakeOtelSpan:
    def __init__(self, recording: bool = True, attrs: Optional[Dict[str, Any]] = None):
        self._recording = recording
        self._attributes: Dict[str, Any] = dict(attrs or {})
        self.set_calls: list = []

    def is_recording(self) -> bool:
        return self._recording

    def set_attribute(self, key, value) -> None:
        self.set_calls.append((key, value))
        self._attributes[key] = value


def _fake_handler(span: _FakeOtelSpan):
    obs_obj = type("_Obs", (), {"_otel_span": span, "id": "oid-1"})()

    class _H:
        _runs = {"r1": obs_obj}

    return _H()


def _bind_root(monkeypatch, span: _FakeOtelSpan):
    """隔离 contextvar + 屏蔽 propagate 副通道,只测直写。"""
    import contextlib

    import langfuse

    monkeypatch.setattr(langfuse, "propagate_attributes",
                        lambda **kw: contextlib.nullcontext())
    return obs._root_handler_var.set((_fake_handler(span), "s1"))


def test_set_trace_context_stamps_root_span_tags(monkeypatch, enabled):
    span = _FakeOtelSpan(attrs={"langfuse.trace.tags": ["keep=1"]})
    token = _bind_root(monkeypatch, span)
    try:
        obs.set_trace_context(tags={"route.intent": "chat", "route.source": "agent"})
    finally:
        obs._root_handler_var.reset(token)
    tags_call = [v for k, v in span.set_calls if k == "langfuse.trace.tags"]
    assert tags_call == [["keep=1", "route.intent=chat", "route.source=agent"]]


def test_set_trace_context_stamps_session_and_user(monkeypatch, enabled):
    span = _FakeOtelSpan()
    token = _bind_root(monkeypatch, span)
    try:
        obs.set_trace_context(session_id="conv-9", user="u-9")
    finally:
        obs._root_handler_var.reset(token)
    calls = dict(span.set_calls)
    assert calls["session.id"] == "conv-9"
    assert calls["user.id"] == "u-9"


def test_set_trace_context_skips_ended_root_span(monkeypatch, enabled):
    span = _FakeOtelSpan(recording=False)
    token = _bind_root(monkeypatch, span)
    try:
        obs.set_trace_context(tags={"route.intent": "chat"})
    finally:
        obs._root_handler_var.reset(token)
    assert span.set_calls == []  # 链已结束的 handler 不动,静默跳过


def test_set_trace_context_swallows_root_handler_explosion(monkeypatch, enabled):
    import contextlib

    import langfuse

    monkeypatch.setattr(langfuse, "propagate_attributes",
                        lambda **kw: contextlib.nullcontext())

    class _Boom:
        @property
        def _runs(self):
            raise RuntimeError("handler 内部炸")

    token = obs._root_handler_var.set((_Boom(), "s1"))
    try:
        obs.set_trace_context(tags={"route.intent": "chat"}, user="u")  # 不抛即过
    finally:
        obs._root_handler_var.reset(token)


# ---- 标记 span 主通道(公开 API 优先,私有直写降为兜底) ----


def test_set_trace_context_marker_span_primary(monkeypatch, enabled):
    """有 last_trace_id 时走标记 span:propagate(tags/session/user)+
    start_as_current_observation(trace_context),不再私有直写链根。"""
    import contextlib
    from unittest.mock import MagicMock

    import langfuse

    span = _FakeOtelSpan()
    h = _fake_handler(span)
    h.last_trace_id = "tid-9"  # 公开属性:CallbackHandler 自带
    token = obs._root_handler_var.set((h, "s1", "u1"))

    prop_calls: list = []

    def fake_propagate(**kw):
        prop_calls.append(kw)
        return contextlib.nullcontext()

    monkeypatch.setattr(langfuse, "propagate_attributes", fake_propagate)

    created: list = []

    class FakeClient:
        def start_as_current_observation(self, **kw):
            created.append(kw)
            return contextlib.nullcontext(MagicMock())

    monkeypatch.setattr(obs, "_client", FakeClient())
    try:
        obs.set_trace_context(
            tags={"route.intent": "chat"}, session_id="conv-1", user="u1"
        )
    finally:
        obs._root_handler_var.reset(token)

    assert len(created) == 1
    assert created[0]["name"] == "trace.context"
    # parent_span_id 必须显式给链根 id:SDK 缺省合成随机父 → 悬挂 parentObservationId
    assert created[0]["trace_context"] == {"trace_id": "tid-9", "parent_span_id": "oid-1"}
    assert "route.intent=chat" in (prop_calls[0].get("tags") or [])
    assert prop_calls[0]["session_id"] == "conv-1"
    assert prop_calls[0]["user_id"] == "u1"
    # 主通道成功 → 私有直写不应发生
    assert not [
        c for c in span.set_calls
        if c[0].startswith("langfuse.trace.") or c[0] in ("session.id", "user.id")
    ]


def test_set_trace_context_marker_backfills_session_from_registry(monkeypatch, enabled):
    """tags-only 补绑(live 路由中段调用):marker 的 session/user 兜底取登记
    entry,否则 marker 行 session 为空,session 维度读回(metrics/get_many)
    会漏掉它——回归自 Issue #18 live 复验(第二个 marker 平台在、门禁读不到)。
    """
    import contextlib
    from unittest.mock import MagicMock

    import langfuse

    h = _fake_handler(_FakeOtelSpan())
    h.last_trace_id = "tid-9"
    token = obs._root_handler_var.set((h, "s1", "u1"))

    prop_calls: list = []
    monkeypatch.setattr(
        langfuse, "propagate_attributes",
        lambda **kw: (prop_calls.append(kw), contextlib.nullcontext())[1],
    )
    created: list = []

    class FakeClient:
        def start_as_current_observation(self, **kw):
            created.append(kw)
            return contextlib.nullcontext(MagicMock())

    monkeypatch.setattr(obs, "_client", FakeClient())
    try:
        obs.set_trace_context(tags={"route.intent": "chat"})
    finally:
        obs._root_handler_var.reset(token)

    assert len(created) == 1
    assert prop_calls[0]["session_id"] == "s1"  # 未显式传参 → entry 兜底
    assert prop_calls[0]["user_id"] == "u1"
    assert prop_calls[0]["tags"] == ["route.intent=chat"]


def test_set_trace_context_falls_back_when_marker_fails(monkeypatch, enabled):
    """标记 span 抛异常 → 回退根 span 直写(兜底通道仍可用)。"""
    import contextlib

    import langfuse

    monkeypatch.setattr(langfuse, "propagate_attributes",
                        lambda **kw: contextlib.nullcontext())
    span = _FakeOtelSpan()
    h = _fake_handler(span)
    h.last_trace_id = "tid-9"
    token = obs._root_handler_var.set((h, "s1", "u1"))

    class BoomClient:
        def start_as_current_observation(self, **kw):
            raise RuntimeError("sdk boom")

    monkeypatch.setattr(obs, "_client", BoomClient())
    try:
        obs.set_trace_context(tags={"route.intent": "chat"})
    finally:
        obs._root_handler_var.reset(token)
    assert [v for k, v in span.set_calls if k == "langfuse.trace.tags"] == [
        ["route.intent=chat"]
    ]


def test_set_trace_context_merges_json_string_tags(monkeypatch, enabled):
    """兜底直写的既有标签若是 baggage 路 JSON 字符串,须 loads 后合并,
    不得 list(str) 拆成单字符(SDK propagation.py 双通路)。"""
    import contextlib

    import langfuse

    monkeypatch.setattr(langfuse, "propagate_attributes",
                        lambda **kw: contextlib.nullcontext())
    span = _FakeOtelSpan(attrs={"langfuse.trace.tags": '["keep=1"]'})
    token = _bind_root(monkeypatch, span)  # 无 last_trace_id → 走兜底直写
    try:
        obs.set_trace_context(tags={"route.intent": "chat"})
    finally:
        obs._root_handler_var.reset(token)
    assert [v for k, v in span.set_calls if k == "langfuse.trace.tags"] == [
        ["keep=1", "route.intent=chat"]
    ]


def test_traced_span_session_user_via_public_propagate(monkeypatch, enabled):
    """行属性主通道:observation 创建必须发生在 binding propagate 上下文**内**
    (enter → create → exit)。SDK start_as_current_observation 返回惰性 CM,
    span 在 __enter__ 才建(client.py:1463 yield),外层 propagate 罩得住。"""
    import langfuse

    seq: list = []

    class _CM:
        def __enter__(self):
            seq.append("enter")
            return self

        def __exit__(self, *a):
            seq.append("exit")
            return False

    class _ObsCM:
        def __enter__(self):
            seq.append("create")

            class _O:
                pass

            return _O()  # 无 _otel_span → 直写兜底自动跳过

        def __exit__(self, *a):
            return False

    def fake_propagate(**kw):
        seq.append(("prop", kw))
        return _CM()

    monkeypatch.setattr(langfuse, "propagate_attributes", fake_propagate)

    class FakeClient:
        def start_as_current_observation(self, **kw):
            seq.append(("start", kw))
            return _ObsCM()

    monkeypatch.setattr(obs, "_client", FakeClient())
    span = _FakeOtelSpan()
    h = _fake_handler(span)
    h.last_trace_id = "tid-9"
    token = obs._root_handler_var.set((h, "conv-7", "u7"))
    try:
        with obs.traced_span("x", "CHAIN"):
            pass
    finally:
        obs._root_handler_var.reset(token)

    assert [x for x in seq if x in ("enter", "create", "exit")] == [
        "enter", "create", "exit"
    ]
    props = [x[1] for x in seq if isinstance(x, tuple) and x[0] == "prop"]
    assert props[0]["session_id"] == "conv-7"
    assert props[0]["user_id"] == "u7"
    starts = [x[1] for x in seq if isinstance(x, tuple) and x[0] == "start"]
    assert starts[0]["trace_context"] == {
        "trace_id": "tid-9", "parent_span_id": "oid-1"
    }


def test_ambient_trace_binding_falls_back_to_root_handler(monkeypatch, enabled):
    from unittest.mock import MagicMock

    from opentelemetry.trace import SpanContext

    token = obs._root_handler_var.set(None)
    try:
        assert obs._ambient_trace_binding() is None  # 未登记
        h = MagicMock()
        h.last_trace_id = "tid-9"
        obs._root_handler_var.set((h, "s1", "u1"))
        assert obs._ambient_trace_binding() == {
            "trace_id": "tid-9", "parent_observation_id": None,
            "session_id": "s1", "user": "u1",
        }
        span = _FakeOtelSpan()
        h2 = _fake_handler(span)  # 链根 observation id = "oid-1"
        h2.last_trace_id = "tid-9"
        obs._root_handler_var.set((h2, "s1", "u1"))
        assert obs._ambient_trace_binding()["parent_observation_id"] == "oid-1"
        class _NoTid:
            pass
        obs._root_handler_var.set((_NoTid(), "s1", None))
        assert obs._ambient_trace_binding() is None
        # ambient 有效 span 时正常嵌套,不干预
        fake_span = MagicMock()
        fake_span.get_span_context.return_value = MagicMock(
            spec=SpanContext, is_valid=True
        )
        monkeypatch.setattr(
            "opentelemetry.trace.get_current_span", lambda *a, **k: fake_span
        )
        obs._root_handler_var.set((h, "s1", "u1"))
        assert obs._ambient_trace_binding() is None
    finally:
        obs._root_handler_var.reset(token)


def test_traced_span_joins_root_trace_context(monkeypatch, enabled):
    from unittest.mock import MagicMock

    calls: list = []

    class FakeClient:
        def start_as_current_observation(self, **kw):
            m = MagicMock()
            calls.append((kw, m))
            return m

    monkeypatch.setattr(obs, "_client", FakeClient())
    h = MagicMock()
    h.last_trace_id = "tid-9"
    token = obs._root_handler_var.set((h, "s1", "u1"))
    try:
        with obs.traced_span("x", "CHAIN"):
            pass
        with obs.traced_generation("g"):
            pass
    finally:
        obs._root_handler_var.reset(token)
    assert len(calls) == 2
    assert all(kw["trace_context"] == {"trace_id": "tid-9"} for kw, _ in calls)
    # session/user 必须写进行属性(v4 按行聚合,仅 trace_id 不进 session 视图)
    from langfuse._client.attributes import LangfuseOtelSpanAttributes as A

    for kw, cm_mock in calls:
        obs_mock = cm_mock.__enter__.return_value  # with cm as obs → 真实 obs 对象
        set_attrs = {
            c.args[0]: c.args[1] for c in obs_mock._otel_span.set_attribute.call_args_list
        }
        assert set_attrs[A.TRACE_SESSION_ID] == "s1"
        assert set_attrs[A.TRACE_USER_ID] == "u1"


def test_tracing_config_registers_root_handler(monkeypatch, enabled):
    import langfuse.langchain as lc

    created: list = []

    class FakeCB:
        def __init__(self):
            created.append(self)

    monkeypatch.setattr(lc, "CallbackHandler", FakeCB)
    token = obs._root_handler_var.set(None)
    try:
        cfg1 = obs.tracing_config(session_id="conv-a")
        assert cfg1["callbacks"] == [created[0]]
        assert obs._root_handler_var.get() == (created[0], "conv-a", None)
        cfg2 = obs.tracing_config(session_id="conv-a")  # 同会话嵌套 → 复用实例
        assert cfg2["callbacks"] == [created[0]]
        cfg3 = obs.tracing_config()  # 无会话裸调用 → 同样复用
        assert cfg3["callbacks"] == [created[0]]
        cfg4 = obs.tracing_config(session_id="conv-b")  # 换会话 → 新建并覆盖登记
        assert cfg4["callbacks"] == [created[1]]
        assert obs._root_handler_var.get() == (created[1], "conv-b", None)
    finally:
        obs._root_handler_var.reset(token)


# ---------------------------------------------------------------------------
# 4. span 类型映射 + 适配器语义
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "span_type,expected",
    [
        ("RETRIEVER", "retriever"),
        ("RERANKER", "retriever"),
        ("EMBEDDING", "embedding"),
        ("LLM", "generation"),
        ("WORKFLOW", "span"),
        ("CHAIN", "span"),
        ("whatever", "span"),
    ],
)
def test_traced_span_type_mapping(enabled, span_type, expected):
    with obs.traced_span("n", span_type, inputs={"q": "x" * 5000}):
        pass
    call = enabled.calls[-1]
    assert call["as_type"] == expected
    # _MAX_TEXT=2000 截断纪律保留
    assert len(call["input"]["q"]) < 5100 and "truncated" in call["input"]["q"]
    if span_type == "RERANKER":
        assert call["metadata"] == {"observation.kind": "reranker"}
    else:
        assert not call.get("metadata")


def test_traced_span_rerank_marker_english_key(enabled):
    """UI 过滤键固定英文,不随中文文案漂移。"""
    with obs.traced_span("rag.rerank", "RERANKER"):
        pass
    assert enabled.calls[-1]["metadata"]["observation.kind"] == "reranker"


def test_span_adapter_semantics(enabled):
    with obs.traced_span("n", "CHAIN") as span:
        span.set_attribute("a", 1)
        span.set_attribute("b", 2)
        span.set_attributes({"c": 3, "d": None})
        span.set_outputs({"answer": "ok"})
        span.set_description("boom")
        span.set_usage({"input": 5, "output": 6, "total": 11})
    updates = enabled.obs[-1].updates
    # metadata 累积合并后整体重发(update(metadata=) 是整字典替换语义)
    metas = [u["metadata"] for u in updates if "metadata" in u]
    assert metas[-1] == {"a": 1, "b": 2, "c": 3}
    assert updates[-2]["status_message"] == "boom"
    assert updates[-1]["usage_details"] == {"input": 5, "output": 6, "total": 11}
    assert next(u for u in updates if "output" in u)["output"] == {"answer": "ok"}


def test_traced_span_records_error_but_disconnect_does_not(enabled):
    with pytest.raises(ValueError):
        with obs.traced_span("n", "CHAIN"):
            raise ValueError("business boom")
    err = enabled.obs[-1].updates[-1]
    assert err.get("level") == "ERROR"
    assert "ValueError" in err.get("status_message", "")

    with obs.traced_generation("g") as span:
        span.set_attribute("k", "v")  # 正常退出,不应有 ERROR
    assert all(u.get("level") != "ERROR" for u in enabled.obs[-1].updates)


def test_is_disconnect_filter():
    assert obs._is_disconnect(GeneratorExit())
    assert obs._is_disconnect(
        type("CancelledError", (BaseException,), {})()
    )
    assert not obs._is_disconnect(RuntimeError("x"))


# ---------------------------------------------------------------------------
# 5. usage / 截断 / prompt 归因
# ---------------------------------------------------------------------------

def test_usage_from_openai():
    obj = SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30)
    assert obs._usage_from_openai(obj) == {"input": 10, "output": 20, "total": 30}
    assert obs._usage_from_openai({"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}) == {
        "input": 3, "output": 4, "total": 7
    }
    assert obs._usage_from_openai(None) == {}
    assert obs._usage_from_openai(SimpleNamespace()) == {}


def test_clip_discipline():
    assert obs._MAX_TEXT == 2000
    long = "字" * 3000
    out = obs._clip({"text": long, "nested": [long]})
    assert out["text"].startswith("字" * 2000)
    assert "truncated 1000 chars" in out["text"]
    assert "truncated" in out["nested"][0]
    assert obs._clip(42) == 42


def test_record_prompt_source_no_span_is_silent():
    """无活跃 OTel span 且未登记根 handler(脚本预热期)→ 静默,不抛。"""
    obs._enabled = True
    try:
        obs.record_prompt_source(name="chat.system", version=None, source="fallback")
    finally:
        obs._enabled = False


_PROMPT_KEYS = {
    "langfuse.observation.metadata.prompt.name",
    "langfuse.observation.metadata.prompt.version",
    "langfuse.observation.metadata.prompt.source",
}


def test_record_prompt_source_falls_back_to_root_span(monkeypatch, enabled):
    """async 节点里 prompt 在 generation 打开前解析:ambient 无 span →
    回退写链根 observation metadata(trace metadata 记 prompt 三件套)。"""
    span = _FakeOtelSpan()
    token = _bind_root(monkeypatch, span)
    try:
        obs.record_prompt_source(name="chat.system", version=3, source="registry")
    finally:
        obs._root_handler_var.reset(token)
    written = {k: v for k, v in span.set_calls if k in _PROMPT_KEYS}
    assert written == {
        "langfuse.observation.metadata.prompt.name": '"chat.system"',
        "langfuse.observation.metadata.prompt.version": "3",
        "langfuse.observation.metadata.prompt.source": '"registry"',
    }


def test_record_prompt_source_skips_ended_root_span(monkeypatch, enabled):
    span = _FakeOtelSpan(recording=False)
    token = _bind_root(monkeypatch, span)
    try:
        obs.record_prompt_source(name="n", version=1, source="fallback")
    finally:
        obs._root_handler_var.reset(token)
    assert not [c for c in span.set_calls if c[0] in _PROMPT_KEYS]


def test_record_prompt_source_prefers_active_span(monkeypatch, enabled):
    """有活跃 recording span(traced_span/generation 内部)→ 写它,不动链根。"""
    from opentelemetry.trace import SpanContext

    root_span = _FakeOtelSpan()
    token = _bind_root(monkeypatch, root_span)

    active = _FakeOtelSpan()
    active.get_span_context = lambda: SpanContext(
        trace_id=0x1, span_id=0x2, is_remote=False
    )
    monkeypatch.setattr(
        "opentelemetry.trace.get_current_span", lambda *a, **k: active
    )
    try:
        obs.record_prompt_source(name="jd.parse", version=2, source="registry")
    finally:
        obs._root_handler_var.reset(token)
    assert {k for k, _ in active.set_calls if k in _PROMPT_KEYS} == _PROMPT_KEYS
    assert not [c for c in root_span.set_calls if c[0] in _PROMPT_KEYS]


def _null_cm():
    class _CM:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    return _CM()


class TestLinkPromptToTrace:
    """原生链接(Issue #19)双轨:即时轨 propagate 即开即关 + 接力轨给下一 generation。

    业务链常态是"load_prompt 在 traced_generation 之外先解析"——SDK 后端只给
    generation 类 observation 建链接,故接力轨(consume-once)才是生产成链路径。
    """

    @pytest.fixture(autouse=True)
    def _reset_relay(self):
        yield
        obs._PENDING_PROMPT_LINK.set(None)  # 接力位不跨测试残留

    def test_disabled_is_noop(self, monkeypatch):
        import langfuse

        monkeypatch.setattr(obs, "_enabled", False)

        def _boom(**kw):  # pragma: no cover
            raise AssertionError("未启用不得触碰 SDK")

        monkeypatch.setattr(langfuse, "propagate_attributes", _boom)
        obs.link_prompt_to_trace("global.system", 7)  # 不抛
        assert obs._PENDING_PROMPT_LINK.get() is None  # 未启用也不装填接力位

    def test_calls_sdk_with_prompt_mapping(self, monkeypatch, enabled):
        import langfuse

        seen: list = []

        class _CM:
            def __enter__(self):
                seen.append("enter")
                return self

            def __exit__(self, *exc):
                seen.append("exit")
                return False

        def fake_cm(**kw):
            seen.append(kw)
            return _CM()

        monkeypatch.setattr(langfuse, "propagate_attributes", fake_cm)
        obs.link_prompt_to_trace("jd.parse", 2)
        assert seen == [{"prompt": {"name": "jd.parse", "version": 2}}, "enter", "exit"]
        assert obs._PENDING_PROMPT_LINK.get() == {"name": "jd.parse", "version": 2}

    def test_sdk_failure_swallowed(self, monkeypatch, enabled):
        """链接是附加信息:SDK 任何异常静默,绝不影响解析结果(与 hack 版同纪律)。

        即时轨炸了也不影响接力轨——SDK import 期异常不外溢,relay 仍可用。
        """
        import langfuse

        def _boom(**kw):
            raise RuntimeError("sdk internals exploded")

        monkeypatch.setattr(langfuse, "propagate_attributes", _boom)
        obs.link_prompt_to_trace("jd.parse", 2)  # 不抛
        assert obs._PENDING_PROMPT_LINK.get() == {"name": "jd.parse", "version": 2}

    def test_relay_consumed_by_next_traced_generation(self, monkeypatch, enabled):
        """生产形状:先解析(link)后开 traced_generation → prompt= 落进创建参数。

        SDK 5.3.0 的 start_as_current_observation 有一等公民 prompt 参数;
        后端据此在 generation observation 上建原生链接(版本分组 UI)。
        """
        import langfuse

        monkeypatch.setattr(langfuse, "propagate_attributes", lambda **kw: _null_cm())
        obs.link_prompt_to_trace("global.system", 7)
        with obs.traced_generation("llm.generate_response"):
            pass
        link = enabled.calls[-1]["prompt"]
        # 创建轨载荷必须是被转换过的对象而非裸 dict(live 门 4:SDK 纯 getattr 读
        # .is_fallback,dict 直接 AttributeError)——形状全检见 TestPromptCreatePayloadSdkCompat
        assert not isinstance(link, dict)
        assert (link.name, link.version, link.is_fallback) == ("global.system", 7, False)
        assert obs._PENDING_PROMPT_LINK.get() is None

    def test_relay_consume_once(self, monkeypatch, enabled):
        """一次解析只链一个 generation:第二个不得再带旧 prompt(consume-once)。"""
        import langfuse

        monkeypatch.setattr(langfuse, "propagate_attributes", lambda **kw: _null_cm())
        obs.link_prompt_to_trace("global.system", 7)
        with obs.traced_generation("llm.a"):
            pass
        with obs.traced_generation("llm.b"):
            pass
        assert enabled.calls[-1]["prompt"] is None

    def test_explicit_prompt_beats_relay(self, monkeypatch, enabled):
        """显式 prompt= 最优先(SDK docstring:explicit takes precedence);接力位照常被清。"""
        import langfuse

        monkeypatch.setattr(langfuse, "propagate_attributes", lambda **kw: _null_cm())
        obs.link_prompt_to_trace("global.system", 7)
        with obs.traced_generation("llm.a", prompt={"name": "chat.answer", "version": 1}):
            pass
        link = enabled.calls[-1]["prompt"]
        assert (link.name, link.version) == ("chat.answer", 1)
        assert obs._PENDING_PROMPT_LINK.get() is None


class TestPromptCreatePayloadSdkCompat:
    """创建轨载荷 × **真实 SDK** 兼容哨兵(live 门 4 AttributeError 固化,2026-12-11)。

    FakeClient 只记 kwargs、不校验 prompt= 类型——载荷形状写错离线一路绿,真 SDK
    `attributes.create_generation_attributes` 里 `prompt.is_fallback` 才炸。本类把
    traced_generation **实际递给 SDK 的那个对象**喂给同一纯函数(不联网、不建连),
    钉死崩溃点本身;并用 propagation 官方归一函数做对照,固化"即时轨吃 Mapping、
    创建轨只吃对象"这一 SDK 事实——两轨判据不同,正是 live 门 2/3 绿、门 4 红的根因。
    """

    @pytest.fixture(autouse=True)
    def _reset_relay(self):
        yield
        obs._PENDING_PROMPT_LINK.set(None)

    def _payload_passed_to_sdk(self, monkeypatch, enabled, load):
        """开一段接力(或直接装填 contextvar),返回 traced_generation 实发的 prompt= 值。"""
        import langfuse

        monkeypatch.setattr(langfuse, "propagate_attributes", lambda **kw: _null_cm())
        load()
        with obs.traced_generation("llm.x"):
            pass
        return enabled.calls[-1]["prompt"]

    def test_relay_payload_survives_real_attribute_builder(self, monkeypatch, enabled):
        from langfuse._client.attributes import create_generation_attributes

        payload = self._payload_passed_to_sdk(
            monkeypatch, enabled, lambda: obs.link_prompt_to_trace("global.system", 7)
        )
        attrs = create_generation_attributes(name="llm.x", prompt=payload)
        assert attrs["langfuse.observation.prompt.name"] == "global.system"
        assert attrs["langfuse.observation.prompt.version"] == 7

    def test_bare_dict_not_sdk_compatible_tombstone(self):
        """反例墓碑:裸 dict 在真实 SDK 上就是 AttributeError(live 报错同型)。
        若哪天 SDK 放宽到吃 Mapping,这里红——提醒复核 _prompt_for_create 可否简化。"""
        from langfuse._client.attributes import create_generation_attributes

        with pytest.raises(AttributeError):
            create_generation_attributes(name="llm.x", prompt={"name": "n", "version": 1})

    def test_immediate_track_mapping_officially_accepted(self):
        """即时轨对照钉:官方归一函数确实吃 dict(门 2/3 绿的 SDK 依据)。"""
        from langfuse._client.propagation import _extract_propagated_prompt

        assert _extract_propagated_prompt({"name": "jd.parse", "version": 2}) == ("jd.parse", 2)

    def test_invalid_payload_dropped_not_forwarded(self, monkeypatch, enabled):
        """非数字 version / 空名 → 边界丢弃为 None:宁可少链,不炸 generation 创建。"""
        payload = self._payload_passed_to_sdk(
            monkeypatch, enabled,
            lambda: obs._PENDING_PROMPT_LINK.set({"name": "x", "version": "v1"}),
        )
        assert payload is None

    def test_digit_string_version_coerced(self, monkeypatch, enabled):
        """数字串 version 与 SDK 同款归一为 int,过真函数出链。"""
        from langfuse._client.attributes import create_generation_attributes

        payload = self._payload_passed_to_sdk(
            monkeypatch, enabled,
            lambda: obs._PENDING_PROMPT_LINK.set({"name": "x", "version": "7"}),
        )
        attrs = create_generation_attributes(name="llm.x", prompt=payload)
        assert attrs["langfuse.observation.prompt.version"] == 7


class TestObservabilityOpenDegrade:
    """观测自身开/关失败不得炸业务(live 门 4 教训,2026-12-11)。

    SDK 的 start_as_current_observation 是惰性生成器 CM:调用永不抛,全部落地
    工作在 __enter__——旧的"创建期 try/except"对 SDK 内部失效,而
    traced_generation/traced_span 是全链节点包装层,一个载荷错/内部炸就穿到
    业务。现在开/关进 ExitStack 降级域:enter 失败 → yield _NOOP_SPAN 业务照走;
    exit 异常吞掉(ExitStack 语义:某层 __exit__ 抛,其余层仍逆序 detach);
    业务异常照旧传播并留 ERROR 行——降级只降观测,不降账。
    """

    class _BoomEnter:
        def start_as_current_observation(self, **kw):
            class _CM:
                def __enter__(self):
                    raise RuntimeError("SDK exploded at enter")

                def __exit__(self, *exc):
                    return False

            return _CM()

    class _BoomExit:
        def start_as_current_observation(self, **kw):
            class _CM:
                def __enter__(self):
                    return FakeObservation()

                def __exit__(self, *exc):
                    raise RuntimeError("SDK exploded at exit")

            return _CM()

    def _install(self, monkeypatch, client):
        monkeypatch.setattr(obs, "_enabled", True)
        monkeypatch.setattr(obs, "_client", client)

    def test_generation_enter_failure_degrades_to_noop(self, monkeypatch):
        self._install(monkeypatch, self._BoomEnter())
        with obs.traced_generation("llm.x") as span:
            assert span is obs._NOOP_SPAN

    def test_span_enter_failure_degrades_to_noop(self, monkeypatch):
        self._install(monkeypatch, self._BoomEnter())
        with obs.traced_span("node.x", "CHAIN") as span:
            assert span is obs._NOOP_SPAN

    def test_generation_exit_failure_swallowed(self, monkeypatch):
        self._install(monkeypatch, self._BoomExit())
        with obs.traced_generation("llm.x"):
            pass  # CM.__exit__ 抛出不得透出 with

    def test_business_exception_still_propagates_and_marked(self, monkeypatch, enabled):
        with pytest.raises(ValueError):
            with obs.traced_generation("llm.x"):
                raise ValueError("business boom")
        assert any(u.get("level") == "ERROR" for u in enabled.obs[-1].updates)


# ---------------------------------------------------------------------------
# 6. Dify 装饰器(签名与旁路解析语义不变)
# ---------------------------------------------------------------------------

def test_trace_dify_sync_disabled_passthrough(monkeypatch):
    monkeypatch.setattr(obs, "_enabled", False)

    @obs.trace_dify_sync
    async def fake(self, workflow_type, query, conversation_id=None, additional_inputs=None, **kw):
        return {"answer": "ok"}

    out = asyncio.run(fake(None, 1, "q"))
    assert out == {"answer": "ok"}


def test_trace_dify_sync_enabled_records_io_usage(enabled, monkeypatch):
    monkeypatch.setattr(obs, "set_trace_context", lambda **kw: captured.setdefault("ctx", kw))
    captured: Dict[str, Any] = {}

    @obs.trace_dify_sync
    async def fake(self, workflow_type, query, conversation_id=None, additional_inputs=None, **kw):
        return {
            "answer": "收到",
            "conversation_id": "conv-42",
            "message_id": "m-1",
            "metadata": {"usage": {"prompt_tokens": 7, "completion_tokens": 8, "total_tokens": 15}},
        }

    resp = asyncio.run(fake(None, 1, "问题", additional_inputs={"task": "t"}))
    assert resp["answer"] == "收到"
    call = enabled.calls[0]
    assert call["name"] == "dify.workflow.1" and call["as_type"] == "span"
    assert call["input"]["query"] == "问题"
    updates = enabled.obs[0].updates
    out = updates[0]["output"]
    assert out["answer"] == "收到" and out["message_id"] == "m-1"
    usage = updates[1]["usage_details"] if len(updates) > 1 else updates[0].get("usage_details")
    assert any(u.get("usage_details") == {"input": 7, "output": 8, "total": 15} for u in updates)
    # 入参无会话 → 按响应 conversation_id 回填
    assert captured.get("ctx") == {"session_id": "conv-42"}


def test_trace_dify_stream_enabled_aggregates_sse(enabled):
    @obs.trace_dify_stream
    async def fake(self, workflow_type, query, conversation_id=None, additional_inputs=None, **kw):
        yield json.dumps({"event": "message", "answer": "你"})
        yield "not-json"
        yield json.dumps({"event": "message", "answer": "好"})
        yield json.dumps({
            "event": "message_end",
            "conversation_id": "conv-7",
            "message_id": "m-9",
            "metadata": {"usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}},
        })

    async def consume():
        return [c async for c in fake(None, 1, "q", conversation_id="conv-7")]

    chunks = asyncio.run(consume())
    assert len(chunks) == 4
    call = enabled.calls[0]
    assert call["name"] == "dify.workflow.1"
    out = enabled.obs[0].updates[0]["output"]
    assert out["answer"] == "你好"
    assert out["sse_events"] == 4
    assert out["message_id"] == "m-9"
    assert out["conversation_id"] == "conv-7"
    assert any(u.get("usage_details") == {"input": 2, "output": 3, "total": 5}
               for u in enabled.obs[0].updates)


def test_trace_embedding_enabled_wraps_output(enabled):
    @obs.trace_embedding
    async def gen(self, text):
        return [0.1] * 100

    vec = asyncio.run(gen(SimpleNamespace(embedding_model="te-v1"), "你好"))
    assert len(vec) == 100
    call = enabled.calls[0]
    assert call["name"] == "generate_embedding" and call["as_type"] == "embedding"
    out = enabled.obs[0].updates[0]["output"]
    assert out["dimensions"] == 100 and len(out["preview"]) == 8


# ---------------------------------------------------------------------------
# 7. 调用点门禁:每个 LLM 出口都必须显式接线(Issue #18 验收)
# ---------------------------------------------------------------------------

BACKEND = __file__.rsplit("/tests/", 1)[0]

_LANGCHAIN_INVOKE_RE = None


def _scan_invoke_sites():
    import re
    from pathlib import Path

    pat = re.compile(r"\.(?:a(?:invoke|stream)|invoke|stream)\(")
    sites: Dict[str, int] = {}
    for path in Path(BACKEND, "app").rglob("*.py"):
        rel = str(path.relative_to(BACKEND))
        if rel == "app/core/observability.py":  # 门面自身(文档字符串示例+内部实现)
            continue
        n = len(pat.findall(path.read_text(encoding="utf-8")))
        if n:
            sites[rel] = n
    return sites


def _scan_openai_sites():
    import re
    from pathlib import Path

    pat = re.compile(r"chat\.completions\.create\(")
    sites: Dict[str, int] = {}
    for path in Path(BACKEND, "app").rglob("*.py"):
        rel = str(path.relative_to(BACKEND))
        if rel == "app/core/observability.py":
            continue
        n = len(pat.findall(path.read_text(encoding="utf-8")))
        if n:
            sites[rel] = n
    return sites


def _scan_embedding_sites():
    import re
    from pathlib import Path

    pat = re.compile(r"embeddings\.create\(")
    sites: Dict[str, int] = {}
    for path in Path(BACKEND, "app").rglob("*.py"):
        rel = str(path.relative_to(BACKEND))
        if rel == "app/core/observability.py":
            continue
        n = len(pat.findall(path.read_text(encoding="utf-8")))
        if n:
            sites[rel] = n
    return sites


# 注册表:文件 → LLM/图调用点数。新增调用点必须在此登记并接 handler,否则本测试红。
LANGCHAIN_SITES = {
    "app/agent/bridge.py": 3,          # ainvoke / ainvoke(resume) / astream
    "app/agent/routing_agent.py": 1,   # router agent.ainvoke
    "app/agent/nodes/chat_agent.py": 2,  # 子图 ainvoke/astream(经 _inner_config)
    "app/services/rag_service.py": 5,  # enhancer/classifier/astream×3
}
# httpx SSE 出口:Dify 由 trace_dify_* 装饰器包 span(不算 LangChain 调用点)
HTTP_STREAM_ALLOWLIST = {"app/services/dify_service.py": 1}
OPENAI_SITES = {
    "app/services/llm_service.py": 4,   # 四个方法各一处,全部 traced_generation
    "app/services/kb_selection_service.py": 1,
    "app/services/enhanced_document_service.py": 1,
}
# embeddings 出口:MLflow 时代靠 openai autolog 出 EMBEDDING,Langfuse 下手工包
EMBEDDING_SITES = {
    "app/services/compatible_embeddings.py": 2,  # embed_documents / embed_query
}


def test_every_langchain_invoke_point_has_handler():
    from pathlib import Path

    sites = _scan_invoke_sites()
    allow = {**HTTP_STREAM_ALLOWLIST}
    unexpected = {f: n for f, n in sites.items() if f not in LANGCHAIN_SITES and f not in allow}
    assert not unexpected, f"新增未接线的 LLM/图调用点(接 tracing_config 后登记): {unexpected}"
    for f, expected in LANGCHAIN_SITES.items():
        assert sites.get(f) == expected, f"{f} 调用点数漂移:{sites.get(f)} != {expected}"
        src = Path(BACKEND, f).read_text(encoding="utf-8")
        assert "tracing_config(" in src, f"{f} 有调用点但没接 tracing_config"
    for f in HTTP_STREAM_ALLOWLIST:
        src = Path(BACKEND, f).read_text(encoding="utf-8")
        assert "trace_dify_" in src, f"{f} 裸 httpx 流必须由 trace_dify_* 装饰"


def test_every_raw_openai_site_is_wrapped():
    from pathlib import Path

    sites = _scan_openai_sites()
    assert sites == OPENAI_SITES, (
        f"裸 openai 出口漂移(需 traced_generation 包裹并登记): {sites}"
    )
    for f in OPENAI_SITES:
        src = Path(BACKEND, f).read_text(encoding="utf-8")
        assert "traced_generation(" in src, f"{f} 直连 LLM 未包 generation"


def test_every_embedding_site_is_wrapped():
    from pathlib import Path

    sites = _scan_embedding_sites()
    assert sites == EMBEDDING_SITES, (
        f"裸 embeddings 出口漂移(需 traced_span EMBEDDING 包裹并登记): {sites}"
    )
    for f in EMBEDDING_SITES:
        src = Path(BACKEND, f).read_text(encoding="utf-8")
        assert 'traced_span(' in src and '"EMBEDDING"' in src, \
            f"{f} embeddings.create 未包 EMBEDDING span"
