"""接缝 ① 首批单测:prompt 加载器解析语义(Issue #3,ADR 0002)。

断言解析行为与名字绑定(命中/缓存/直通/回退),不逐字断言业务文案——
文案由 sync 与评估把关(spec 测试决策)。fake registry 替换
``loader._fetch_from_registry`` 边界,全程不连真实 MLflow server。
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.prompts import loader
from app.prompts.catalog import (
    FRAGMENTS_MEMORY_HEADER,
    GLOBAL_SYSTEM,
    GLOBAL_SYSTEM_TEXT,
    PROMPTS,
    prompt_group,
)
from app.prompts.loader import (
    SOURCE_CACHE,
    SOURCE_FALLBACK,
    SOURCE_REGISTRY,
    ResolvedPrompt,
    _RegistryPrompt,
    clear_prompt_cache,
    load_prompt,
    render_messages,
    render_text,
    system_prompt_text,
)


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """钉死配置与缓存:不继承本机 .env,测试间零串扰。"""
    monkeypatch.setattr(settings, "MLFLOW_PROMPTS_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "MLFLOW_PROMPTS_GROUPS", "", raising=False)
    monkeypatch.setattr(settings, "MLFLOW_PROMPTS_ALIAS", "production", raising=False)
    monkeypatch.setattr(settings, "MLFLOW_PROMPTS_CACHE_TTL_SECONDS", 60, raising=False)
    clear_prompt_cache()
    yield
    clear_prompt_cache()


def enable_global(monkeypatch, groups: str = "global"):
    monkeypatch.setattr(settings, "MLFLOW_PROMPTS_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "MLFLOW_PROMPTS_GROUPS", groups, raising=False)


def install_fake(monkeypatch, result):
    """result 为 _RegistryPrompt 则返回它;为异常实例则抛出。返回 calls 记录。"""
    calls: list = []

    def _fetch(name, alias):
        calls.append((name, alias))
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(loader, "_fetch_from_registry", _fetch)
    return calls


REGISTRY_TEXT = "registry 版系统提示"
REGISTRY_V7 = _RegistryPrompt(
    version=7, template=[{"role": "system", "content": REGISTRY_TEXT}]
)


class TestPassthrough:
    """直通:白名单未命中 → 兜底常量,零网络。"""

    def test_enabled_false_returns_fallback_constant(self):
        resolved = load_prompt(GLOBAL_SYSTEM)
        assert resolved.source == SOURCE_FALLBACK
        assert resolved.version is None
        assert resolved.template == PROMPTS[GLOBAL_SYSTEM].template
        assert system_prompt_text(GLOBAL_SYSTEM) == GLOBAL_SYSTEM_TEXT

    def test_group_not_whitelisted_still_fallback(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch, groups="router,rag")
        resolved = load_prompt(GLOBAL_SYSTEM)
        assert resolved.source == SOURCE_FALLBACK
        assert calls == []

    def test_whitelist_granularity_is_per_group(self, monkeypatch):
        """分组是启用最小单位:global 开、fragments 不开。"""
        calls = install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch, groups="global")
        assert load_prompt(FRAGMENTS_MEMORY_HEADER).source == SOURCE_FALLBACK
        assert load_prompt(GLOBAL_SYSTEM).source == SOURCE_REGISTRY
        assert calls == [(GLOBAL_SYSTEM, "production")]


class TestRegistryHitAndCache:
    def test_hit_returns_registry_version_and_text(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        resolved = load_prompt(GLOBAL_SYSTEM)
        assert (resolved.source, resolved.version) == (SOURCE_REGISTRY, 7)
        assert system_prompt_text(GLOBAL_SYSTEM) == REGISTRY_TEXT
        assert calls == [(GLOBAL_SYSTEM, "production")]

    def test_cache_hit_within_ttl_no_second_network_call(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        first = load_prompt(GLOBAL_SYSTEM)
        second = load_prompt(GLOBAL_SYSTEM)
        assert first.source == SOURCE_REGISTRY
        assert second.source == SOURCE_CACHE
        assert second.version == first.version
        assert len(calls) == 1

    def test_cache_expiry_refetches_and_picks_new_version(self, monkeypatch):
        clock = {"t": 1000.0}
        monkeypatch.setattr(loader, "_now", lambda: clock["t"])
        v8 = _RegistryPrompt(version=8, template=[{"role": "system", "content": "v8 文案"}])
        results = [REGISTRY_V7, v8]
        calls: list = []

        def _fetch(name, alias):
            calls.append((name, alias))
            return results[min(len(calls) - 1, len(results) - 1)]

        monkeypatch.setattr(loader, "_fetch_from_registry", _fetch)
        enable_global(monkeypatch)
        assert load_prompt(GLOBAL_SYSTEM).version == 7
        clock["t"] += 61.0
        resolved = load_prompt(GLOBAL_SYSTEM)
        assert (resolved.source, resolved.version) == (SOURCE_REGISTRY, 8)
        assert len(calls) == 2

    def test_ttl_zero_bypasses_cache(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        load_prompt(GLOBAL_SYSTEM, cache_ttl_seconds=0)
        load_prompt(GLOBAL_SYSTEM, cache_ttl_seconds=0)
        assert len(calls) == 2

    def test_alias_override_and_per_alias_cache(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        load_prompt(GLOBAL_SYSTEM, alias="staging")
        load_prompt(GLOBAL_SYSTEM, alias="staging")
        load_prompt(GLOBAL_SYSTEM)  # 默认 @production,另一个缓存键
        assert calls == [
            (GLOBAL_SYSTEM, "staging"),
            (GLOBAL_SYSTEM, "production"),
        ]

    def test_cache_hit_relinks_active_trace(self, monkeypatch):
        """registry 命中由 mlflow 写链接;缓存命中路径必须补记同一属性。"""
        install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        linked: list = []
        monkeypatch.setattr(
            loader, "_link_prompt_to_active_trace",
            lambda name, version: linked.append((name, version)),
        )
        load_prompt(GLOBAL_SYSTEM)      # registry:不补记(mlflow 自己写)
        load_prompt(GLOBAL_SYSTEM)      # cache:补记
        assert linked == [(GLOBAL_SYSTEM, 7)]

    def test_clear_prompt_cache_forces_refetch(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        load_prompt(GLOBAL_SYSTEM)
        clear_prompt_cache()
        load_prompt(GLOBAL_SYSTEM)
        assert len(calls) == 2

    def test_ensure_tracking_uri_pins_experiment(self, monkeypatch):
        """回归:首次数数必须同时钉住实验,否则 link 记到 Default 实验(评审发现的坑)。"""
        import mlflow

        seen: list = []
        monkeypatch.setattr(mlflow, "set_tracking_uri", lambda uri: seen.append(("uri", uri)))
        monkeypatch.setattr(
            mlflow, "set_experiment",
            lambda name: seen.append(("exp", name)) or SimpleNamespace(experiment_id="1"),
        )
        monkeypatch.setattr(loader, "_tracking_uri_set", False)
        loader._ensure_tracking_uri()
        loader._ensure_tracking_uri()  # 只跑一次
        assert seen == [
            ("uri", settings.MLFLOW_TRACKING_URI),
            ("exp", settings.MLFLOW_EXPERIMENT_NAME),
        ]


class TestFallbackOnFailure:
    """失联/缺失:WARNING + 兜底常量,请求不中断(AC3)。"""

    def test_connection_error_falls_back_with_warning(self, monkeypatch, caplog):
        install_fake(monkeypatch, ConnectionError("refused"))
        enable_global(monkeypatch)
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            resolved = load_prompt(GLOBAL_SYSTEM)
            text = system_prompt_text(GLOBAL_SYSTEM)
        assert resolved.source == SOURCE_FALLBACK
        assert resolved.version is None
        assert text == GLOBAL_SYSTEM_TEXT  # 与迁移前字节一致
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any(GLOBAL_SYSTEM in r.getMessage() for r in warnings)

    def test_missing_alias_falls_back_same_way(self, monkeypatch, caplog):
        install_fake(monkeypatch, RuntimeError("prompts:/global.system@production not found"))
        enable_global(monkeypatch)
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            assert system_prompt_text(GLOBAL_SYSTEM) == GLOBAL_SYSTEM_TEXT
        assert any("回退" in r.getMessage() for r in caplog.records)

    def test_registry_bad_shape_falls_back(self, monkeypatch, caplog):
        """有人在 UI 把内容改成完整往返形状 → 取单 system 文本失败 → 回退兜底,绝不抛。"""
        two_msgs = _RegistryPrompt(
            version=9,
            template=[
                {"role": "system", "content": "s"},
                {"role": "user", "content": "u {{data_block}}"},
            ],
        )
        install_fake(monkeypatch, two_msgs)
        enable_global(monkeypatch)
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            assert system_prompt_text(GLOBAL_SYSTEM) == GLOBAL_SYSTEM_TEXT
        assert any("形状不符" in r.getMessage() for r in caplog.records)


class TestNameContract:
    def test_unregistered_name_rejected(self):
        with pytest.raises(KeyError, match="catalog"):
            load_prompt("no.such_prompt")

    def test_bare_group_name_rejected(self):
        with pytest.raises(KeyError, match="catalog"):
            load_prompt("global")

    def test_prompt_group_two_level(self):
        assert prompt_group("global.system") == "global"
        assert prompt_group("fragments.memory_header") == "fragments"
        with pytest.raises(ValueError):
            prompt_group("nosuchlevel")

    def test_fragment_template_is_the_memory_header_text(self):
        """fragments 资产登记的是 fragments.py 常量的镜像(勿复制粘贴文案)。"""
        from app.prompts.fragments import MEMORY_HEADER

        assert PROMPTS[FRAGMENTS_MEMORY_HEADER].template == MEMORY_HEADER


class TestRendering:
    def _resolved(self, template):
        return ResolvedPrompt(
            name="global.system", alias="production", version=1,
            source=SOURCE_REGISTRY, template=template,
        )

    def test_render_messages_fills_double_brace_slots(self):
        resolved = self._resolved([
            {"role": "system", "content": "固定指令"},
            {"role": "user", "content": "数据:{{data_block}} / 用户:{{message}}"},
        ])
        messages = render_messages(resolved, {"data_block": "D", "message": "M"})
        assert messages[1]["content"] == "数据:D / 用户:M"

    def test_render_messages_missing_slot_raises(self):
        resolved = self._resolved([{"role": "user", "content": "{{data_block}}"}])
        with pytest.raises(KeyError, match="data_block"):
            render_messages(resolved, {})

    def test_render_text_for_fragment_template(self):
        resolved = self._resolved("纯文本片段")
        assert render_text(resolved) == "纯文本片段"

    def test_render_kind_mismatch_raises(self):
        text_resolved = self._resolved("纯文本")
        with pytest.raises(TypeError):
            render_messages(text_resolved, {})
        msg_resolved = self._resolved([{"role": "system", "content": "s"}])
        with pytest.raises(TypeError):
            render_text(msg_resolved, {})


class TestLlmServiceIntegration:
    """global.system 端到端(LLMService 主路径):白名单开→registry 文本;关→原常量。"""

    class FakeCompletions:
        def __init__(self, out):
            self.out = out

        async def create(self, **kwargs):
            self.out.append(kwargs)
            if kwargs.get("stream"):
                class _Delta:
                    content = "x"

                class _SChoice:
                    delta = _Delta()

                class _SChunk:
                    choices = [_SChoice()]

                items = iter([_SChunk()])

                class _AsyncIter:
                    def __aiter__(self):
                        return self

                    async def __anext__(self):
                        try:
                            return next(items)
                        except StopIteration:
                            raise StopAsyncIteration

                return _AsyncIter()

            class _Msg:
                content = "ok"

            class _Choice:
                message = _Msg()

            class _Resp:
                choices = [_Choice()]

            return _Resp()

    def _service(self, monkeypatch):
        monkeypatch.setattr(settings, "LLM_API_KEY", "test-key", raising=False)
        from app.services.llm_service import LLMService

        svc = LLMService()
        captured: list = []
        svc.client.chat.completions = self.FakeCompletions(captured)
        return svc, captured

    def test_generate_response_uses_registry_when_whitelisted(self, monkeypatch):
        install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        svc, captured = self._service(monkeypatch)
        import asyncio

        asyncio.run(svc.generate_response("你好"))
        assert captured[0]["messages"][0] == {"role": "system", "content": REGISTRY_TEXT}

    def test_generate_response_byte_identical_when_disabled(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        svc, captured = self._service(monkeypatch)
        import asyncio

        asyncio.run(svc.generate_response("你好"))
        assert captured[0]["messages"][0]["content"] == GLOBAL_SYSTEM_TEXT
        assert svc.system_prompt == GLOBAL_SYSTEM_TEXT  # 兜底常量镜像
        assert calls == []

    def test_stream_response_resolves_per_request(self, monkeypatch):
        install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        calls = loader_calls_probe(monkeypatch)
        svc, _ = self._service(monkeypatch)
        import asyncio

        async def _drain():
            async for _ in svc.stream_response("你好"):
                pass

        asyncio.run(_drain())
        assert GLOBAL_SYSTEM in calls


def loader_calls_probe(monkeypatch):
    """记录(而非替换)fetch 边界调用,透传原结果。"""
    seen: list = []
    original = loader._fetch_from_registry

    def _spy(name, alias):
        seen.append(name)
        return original(name, alias)

    monkeypatch.setattr(loader, "_fetch_from_registry", _spy)
    return seen


class TestChatAgentBuild:
    """chat agent 子图的 global.system 同样经加载器(构建时刻解析,runbook 记烘焙局限)。"""

    def test_build_agent_takes_loader_resolved_text(self, monkeypatch):
        from types import SimpleNamespace

        from app.agent.nodes import chat_agent as ca

        install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)

        built: dict = {}

        def fake_create_agent(**kwargs):
            built.update(kwargs)
            return SimpleNamespace(name=kwargs.get("name"))

        import langchain.agents as la

        import app.agent.llm as agent_llm

        monkeypatch.setattr(la, "create_agent", fake_create_agent)
        monkeypatch.setattr(agent_llm, "get_chat_model", lambda: object())
        monkeypatch.setattr(ca, "_built", False)
        monkeypatch.setattr(ca, "_agent", None)  # teardown 还原,防烘焙假图泄漏
        ca._build_agent()
        assert built["system_prompt"] == REGISTRY_TEXT
