"""接缝 ① 首批单测:prompt 加载器解析语义(Issue #3,ADR 0002)。

断言解析行为与名字绑定(命中/缓存/直通/回退),不逐字断言业务文案——
文案由 sync 与评估把关(spec 测试决策)。fake registry 替换
``loader._fetch_from_registry`` 边界,全程不连真实 Langfuse 平台。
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
    JUDGE_DIFY_EVAL,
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
    """钉死配置与缓存:不继承本机 .env,测试间零串扰。

    PROMPT(评估注入,T6)也从环境消毒:裸 env 变量漏进 shell 不该翻转全量单测。"""
    monkeypatch.delenv(loader.PROMPT_PIN_ENV, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", "", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_LABEL", "production", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_CACHE_TTL_SECONDS", 60, raising=False)
    clear_prompt_cache()
    yield
    clear_prompt_cache()


def enable_global(monkeypatch, groups: str = "global"):
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", groups, raising=False)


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
    version=7, prompt=[{"role": "system", "content": REGISTRY_TEXT}]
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
        v8 = _RegistryPrompt(version=8, prompt=[{"role": "system", "content": "v8 文案"}])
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

    def test_registry_and_cache_hits_link_prompt_trace(self, monkeypatch):
        """换轨(Issue #19):registry/cache 两条命中路径都必须走原生链接。

        MLflow 时代 registry 命中由 load_prompt(link_to_model) 自动写、缓存命中
        补记;Langfuse 两路统一由 loader 出口调 link_prompt_to_trace。"""
        install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        linked: list = []
        monkeypatch.setattr(
            loader, "link_prompt_to_trace",
            lambda name, version: linked.append((name, version)),
        )
        load_prompt(GLOBAL_SYSTEM)      # registry 命中
        load_prompt(GLOBAL_SYSTEM)      # cache 命中
        assert linked == [(GLOBAL_SYSTEM, 7), (GLOBAL_SYSTEM, 7)]

    def test_clear_prompt_cache_forces_refetch(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        load_prompt(GLOBAL_SYSTEM)
        clear_prompt_cache()
        load_prompt(GLOBAL_SYSTEM)
        assert len(calls) == 2


class TestRegistryBoundaryLangfuse:
    """``_fetch_from_registry`` 的真实形态(只 fake client,不 fake 边界):

    AC1 的钉法——``cache_ttl_seconds=0`` 必须抵达 SDK get_prompt(旁路其内建 60s
    SWR,自建 TTL 是唯一权威);AC3 的 dispatch——纯数字 ref → version,否则 label。
    """

    class FakeClient:
        def __init__(self, prompt_payload, version=7):
            self.calls: list = []
            self._payload = prompt_payload
            self._version = version

        def get_prompt(self, name, **kwargs):
            self.calls.append((name, kwargs))
            return SimpleNamespace(version=self._version, prompt=self._payload)

    def _install(self, monkeypatch, payload, version=7):
        fake = self.FakeClient(payload, version)
        monkeypatch.setattr(loader.registry, "get_client", lambda: fake)
        return fake

    def test_label_ref_dispatch_with_cache_bypass(self, monkeypatch):
        fake = self._install(
            monkeypatch, [{"type": "message", "role": "system", "content": "s"}]
        )
        fetched = loader._fetch_from_registry(GLOBAL_SYSTEM, "production")
        assert fake.calls == [(
            GLOBAL_SYSTEM,
            {"version": None, "label": "production", "cache_ttl_seconds": 0},
        )]
        assert fetched.version == 7
        # 读回归一:多余的 "type":"message" 键不进缓存/渲染(防 hash 假漂移)
        assert fetched.prompt == [{"role": "system", "content": "s"}]

    def test_digit_ref_dispatches_to_version(self, monkeypatch):
        fake = self._install(monkeypatch, "文本片段")
        fetched = loader._fetch_from_registry(GLOBAL_SYSTEM, "42")
        assert fake.calls == [(GLOBAL_SYSTEM, {"version": 42, "label": None, "cache_ttl_seconds": 0})]
        assert fetched.prompt == "文本片段"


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
        install_fake(monkeypatch, RuntimeError("Prompt 'global.system' with label 'production' not found"))
        enable_global(monkeypatch)
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            assert system_prompt_text(GLOBAL_SYSTEM) == GLOBAL_SYSTEM_TEXT
        assert any("回退" in r.getMessage() for r in caplog.records)

    def test_registry_bad_shape_falls_back(self, monkeypatch, caplog):
        """有人在 UI 把内容改成完整往返形状 → 取单 system 文本失败 → 回退兜底,绝不抛。"""
        two_msgs = _RegistryPrompt(
            version=9,
            prompt=[
                {"role": "system", "content": "s"},
                {"role": "user", "content": "u {{data_block}}"},
            ],
        )
        install_fake(monkeypatch, two_msgs)
        enable_global(monkeypatch)
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            assert system_prompt_text(GLOBAL_SYSTEM) == GLOBAL_SYSTEM_TEXT
        assert any("形状不符" in r.getMessage() for r in caplog.records)


class TestPromptPinParsing:
    """PROMPT=name@version|别名[,…] 的纯解析(接缝 ①,T6 评估注入)。"""

    def test_empty_env_means_no_pins(self):
        assert loader.parse_prompt_pins("") == {}
        assert loader.parse_prompt_pins("  ,,; ") == {}

    def test_version_and_alias_refs(self):
        assert loader.parse_prompt_pins("judge.dify_eval@3") == {JUDGE_DIFY_EVAL: "3"}
        assert loader.parse_prompt_pins("judge.dify_eval@candidate") == {JUDGE_DIFY_EVAL: "candidate"}

    def test_multiple_entries_with_separators_and_spaces(self):
        pins = loader.parse_prompt_pins(
            " judge.dify_eval@3 , global.system@production;fragments.memory_header@2 "
        )
        assert pins == {
            JUDGE_DIFY_EVAL: "3",
            GLOBAL_SYSTEM: "production",
            FRAGMENTS_MEMORY_HEADER: "2",
        }

    def test_malformed_entries_raise_with_detail(self):
        """报错点名畸形条目(missing-at-sign/@9/裸组名),而不是吞掉静默不生效。"""
        with pytest.raises(ValueError, match=r"missing-at-sign.*@9.*bare@2"):
            loader.parse_prompt_pins("judge.dify_eval@3, missing-at-sign, @9, bare@2")

    def test_duplicate_name_raises_not_last_wins(self):
        """同名钉两个版本是手误:A/B 证据要求每名字唯一,显性拒绝而非静默 last-wins。"""
        with pytest.raises(ValueError, match="重复注入"):
            loader.parse_prompt_pins(f"{JUDGE_DIFY_EVAL}@1,{JUDGE_DIFY_EVAL}@2")

    def test_illegal_ref_raises(self):
        with pytest.raises(ValueError):
            loader.parse_prompt_pins("global.system@v3:bad chars!")


class TestPromptPinInjection:
    """注入语义:PROMPT 钉版本覆盖默认别名并旁路白名单;失联不炸业务但打标。"""

    def test_pin_beats_whitelist(self, monkeypatch):
        """总开关/白名单全关(离线纪律),钉了名字也要走 registry——注入=显式指令。"""
        calls = install_fake(monkeypatch, REGISTRY_V7)
        monkeypatch.setenv(loader.PROMPT_PIN_ENV, f"{JUDGE_DIFY_EVAL}@7")
        resolved = load_prompt(JUDGE_DIFY_EVAL)
        assert (resolved.source, resolved.version, resolved.pinned) == (SOURCE_REGISTRY, 7, True)
        assert calls == [(JUDGE_DIFY_EVAL, "7")]

    def test_pin_overrides_default_and_explicit_alias(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        monkeypatch.setenv(loader.PROMPT_PIN_ENV, f"{GLOBAL_SYSTEM}@3")
        enable_global(monkeypatch)
        load_prompt(GLOBAL_SYSTEM)  # 默认 @production 被钉版本覆盖
        load_prompt(GLOBAL_SYSTEM, alias="staging")  # 显式别名也被覆盖(注入=操作者意志)
        assert calls == [(GLOBAL_SYSTEM, "3")]  # 第二次走同一缓存键

    def test_pin_cache_is_per_ref(self, monkeypatch):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        enable_global(monkeypatch)
        monkeypatch.setenv(loader.PROMPT_PIN_ENV, f"{GLOBAL_SYSTEM}@7")
        first = load_prompt(GLOBAL_SYSTEM)
        second = load_prompt(GLOBAL_SYSTEM)
        assert (first.source, second.source) == (SOURCE_REGISTRY, SOURCE_CACHE)
        assert second.pinned is True
        monkeypatch.delenv(loader.PROMPT_PIN_ENV)
        unpin = load_prompt(GLOBAL_SYSTEM)  # 无钉→默认别名,另一个缓存键
        assert unpin.source == SOURCE_REGISTRY and unpin.pinned is False
        assert calls == [(GLOBAL_SYSTEM, "7"), (GLOBAL_SYSTEM, "production")]

    def test_pin_miss_falls_back_flagged_not_raising(self, monkeypatch, caplog):
        """钉的版本取不到=评估配置错,但 loader 纪律不破:WARNING+兜底,pinned 留痕。"""
        install_fake(monkeypatch, RuntimeError("Prompt 'judge.dify_eval' with version 99 not found"))
        monkeypatch.setenv(loader.PROMPT_PIN_ENV, f"{JUDGE_DIFY_EVAL}@99")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            resolved = load_prompt(JUDGE_DIFY_EVAL)
        assert resolved.source == SOURCE_FALLBACK and resolved.pinned is True
        assert resolved.template == PROMPTS[JUDGE_DIFY_EVAL].template
        assert any("PROMPT" in r.getMessage() or JUDGE_DIFY_EVAL in r.getMessage() for r in caplog.records)

    def test_malformed_env_warns_once_and_is_ignored(self, monkeypatch, caplog):
        calls = install_fake(monkeypatch, REGISTRY_V7)
        monkeypatch.setenv(loader.PROMPT_PIN_ENV, "no-at-sign-here")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            resolved = load_prompt(GLOBAL_SYSTEM)
            load_prompt(GLOBAL_SYSTEM)  # 第二次解析失败不再刷 WARNING(同一原文只报一次)
        assert resolved.source == SOURCE_FALLBACK and resolved.pinned is False
        assert calls == []  # 白名单仍关:畸形注入绝不触网
        assert sum("PROMPT" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING) == 1

    def test_pin_for_other_name_does_not_leak(self, monkeypatch):
        """只钉 judge.dify_eval,别的名字保持白名单直通(单点注入不全局翻闸)。"""
        calls = install_fake(monkeypatch, REGISTRY_V7)
        monkeypatch.setenv(loader.PROMPT_PIN_ENV, f"{JUDGE_DIFY_EVAL}@7")
        assert load_prompt(GLOBAL_SYSTEM).source == SOURCE_FALLBACK
        assert calls == []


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
