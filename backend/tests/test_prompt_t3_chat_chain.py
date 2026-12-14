"""T3 对话主链接线测试(Issue #4):router + chat 分组 + fragments.memory_header。

两类断言(spec 测试决策):
- **接缝 ①(加载器)**:形状守卫的解析语义——槽位集双向相等、角色序契约、
  registry 坏形状回退、兜底直通不加守卫;fake registry 替换
  ``loader._fetch_from_registry``,全程不连真实 server;
- **调用点名字绑定**:router 往返 / chat 宿主 / 记忆片段在"白名单关闭态"与
  迁移前逐字节一致(期望值由 catalog 常量+数据块组装,不复制文案字面),
  开启态解析到正确的 prompt 名。registry 真环境复核见
  scripts/test_langfuse_p2_prompts.py(MLflow 时代 p3 演练脚本已随 Issue #21
  净退场删除,历史见 git),字节零 diff 判据见 prompt_render_diff。
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.prompts import loader
from app.prompts.catalog import (
    CHAT_ANSWER_WITH_MEMORY,
    CHAT_ANSWER_WITH_MEMORY_TEXT,
    FRAGMENTS_MEMORY_HEADER,
    PROMPTS,
    ROUTER_REACT_DECISION,
    ROUTER_REACT_DECISION_SYSTEM,
    ROUTER_REACT_DECISION_USER,
)
from app.prompts.fragments import MEMORY_HEADER
from app.prompts.loader import (
    SOURCE_CACHE,
    SOURCE_FALLBACK,
    SOURCE_REGISTRY,
    ResolvedPrompt,
    _RegistryPrompt,
    clear_prompt_cache,
    load_prompt,
    message_text_safe,
    render_messages_safe,
    render_text_safe,
)

MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
MSG = "你好，帮我改下简历"
ATTACHMENTS = [{"name": "resume.pdf", "extension": "pdf"}]
INTENTS = ["chat", "jd_generate", "resource_delete"]


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """钉死配置与缓存:不继承本机 .env,测试间零串扰;router 单例不泄漏。"""
    monkeypatch.delenv(loader.PROMPT_PIN_ENV, raising=False)  # T6:裸 env 漏进 shell 不翻转本套件
    import app.agent.routing_agent as ra

    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", "", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_LABEL", "production", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_CACHE_TTL_SECONDS", 60, raising=False)
    monkeypatch.setattr(ra, "_router_agent", None)
    clear_prompt_cache()
    yield
    clear_prompt_cache()


def enable(monkeypatch, groups: str):
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", groups, raising=False)


def install_fakes(monkeypatch, by_name: dict):
    """按名字返回 registry 载荷(或异常实例则抛出);返回 calls 记录。"""
    calls: list = []

    def _fetch(name, alias):
        calls.append((name, alias))
        result = by_name[name]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(loader, "_fetch_from_registry", _fetch)
    return calls


def router_variables():
    """router 调用点的数据块(与 _react_roundtrip 的序列化口径一致)。"""
    from app.agent import routing_agent as ra

    svc = make_svc_stub()
    return {
        "tools": ra._tool_text(svc, INTENTS),
        "intents": ", ".join(INTENTS),
        "message": MSG,
        "attachments": ra._attachment_text(ATTACHMENTS),
        "artifact_count": 2,
    }


def make_svc_stub():
    return SimpleNamespace(
        tool_registry={
            "jd_generate": SimpleNamespace(
                name="generate_jd", description="按需求生成岗位JD与评分标准", prerequisites=["需求描述"]
            ),
            "resource_delete": SimpleNamespace(
                name="delete_resource", description="删除已生成资源", prerequisites=["目标资源"]
            ),
        },
        _graph_artifacts=[1, 2],
    )


def expected_router(system=True):
    """白名单关闭态的期望字节:catalog 兜底常量 + 数据块手工填充(迁移前形状)。"""
    v = router_variables()
    template = ROUTER_REACT_DECISION_SYSTEM if system else ROUTER_REACT_DECISION_USER
    for key, val in v.items():
        template = template.replace("{{%s}}" % key, str(val))
    return template


# ---- 接缝 ①:形状守卫(render_text_safe / render_messages_safe / message_text_safe) ----


class TestShapeGuards:
    def _registry(self, name, template, source=SOURCE_REGISTRY, version=3):
        return ResolvedPrompt(
            name=name, alias="production", version=version, source=source, template=template,
        )

    def test_registry_missing_slot_falls_back_with_warning(self, caplog):
        """UI 直改把 system 里的 {{intents}} 槽删了 → 枚举会静默丢 → 双向相等守卫拦住。"""
        bad = self._registry(
            ROUTER_REACT_DECISION,
            [{"role": "system", "content": ROUTER_REACT_DECISION_SYSTEM.replace("{{intents}}", "")},
             {"role": "user", "content": ROUTER_REACT_DECISION_USER}],
        )
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            msgs = render_messages_safe(bad, router_variables(), roles=("system", "user"))
        assert "回退兜底常量" in caplog.text
        assert msgs[0]["content"] == expected_router(system=True)
        assert msgs[1]["content"] == expected_router(system=False)

    def test_registry_extra_slot_falls_back(self):
        """registry 版多出未知槽 → 渲染会炸 → 回退兜底,请求不中断。"""
        bad = self._registry(
            CHAT_ANSWER_WITH_MEMORY,
            [{"role": "user", "content": CHAT_ANSWER_WITH_MEMORY_TEXT.replace("{{message}}", "{{message}} {{oops}}")}],
        )
        out = message_text_safe(bad, {"memory_section": "S", "message": "M"})
        assert out == CHAT_ANSWER_WITH_MEMORY_TEXT.replace("{{memory_section}}", "S").replace("{{message}}", "M")

    def test_registry_multi_message_host_falls_back_to_single(self):
        """宿主登记为单条 user;registry 版被改成完整往返(多出 system)→ 形状守卫回退。"""
        bad = self._registry(
            CHAT_ANSWER_WITH_MEMORY,
            [{"role": "system", "content": "S"},
             {"role": "user", "content": CHAT_ANSWER_WITH_MEMORY_TEXT}],
        )
        out = message_text_safe(bad, {"memory_section": "M1", "message": "M"})
        assert out == CHAT_ANSWER_WITH_MEMORY_TEXT.replace("{{memory_section}}", "M1").replace("{{message}}", "M")

    def test_role_order_contract_falls_back(self):
        """registry 版被改成 (user, system) 往返 → 按下标取用会错位 → 回退。"""
        bad = self._registry(
            ROUTER_REACT_DECISION,
            [{"role": "user", "content": ROUTER_REACT_DECISION_USER},
             {"role": "system", "content": ROUTER_REACT_DECISION_SYSTEM}],
        )
        msgs = render_messages_safe(bad, router_variables(), roles=("system", "user"))
        assert [m["role"] for m in msgs] == ["system", "user"]
        assert msgs[0]["content"] == expected_router(system=True)

    def test_registry_same_shape_renders_registry_wording(self):
        """形状合规的 registry 版(仅措辞不同)正常生效——守卫不拦合法晋升。"""
        marked = ROUTER_REACT_DECISION_SYSTEM.replace("你是 HR Agent 的 ReAct 路由器", "【registry】你是路由器")
        good = self._registry(
            ROUTER_REACT_DECISION,
            [{"role": "system", "content": marked},
             {"role": "user", "content": ROUTER_REACT_DECISION_USER}],
        )
        msgs = render_messages_safe(good, router_variables(), roles=("system", "user"))
        assert msgs[0]["content"].startswith("【registry】")
        assert "{{" not in msgs[0]["content"]

    def test_cache_hit_path_also_guarded(self):
        bad = self._registry(
            FRAGMENTS_MEMORY_HEADER, "registry 版带个槽 {{oops}}", source=SOURCE_CACHE
        )
        assert render_text_safe(bad) == MEMORY_HEADER

    def test_fallback_path_is_unguarded(self):
        """白名单直通(catalog 兜底)不套 try:槽位集与调用点不符=代码 bug,炸在开发期。"""
        resolved = load_prompt(ROUTER_REACT_DECISION)
        assert resolved.source == SOURCE_FALLBACK
        with pytest.raises(ValueError, match="槽位集"):
            render_messages_safe(resolved, {"tools": "T"}, roles=("system", "user"))


# ---- 调用点:router 往返 ----


class TestRouterCallSite:
    def test_off_whitelist_uses_fallback_byte_shape(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        from app.agent import routing_agent as ra

        system_text, human_text = ra._react_roundtrip(make_svc_stub(), INTENTS, MSG, ATTACHMENTS)
        assert system_text == expected_router(system=True)
        assert human_text == expected_router(system=False)
        assert calls == []  # 直通零网络

    def test_registry_hit_resolves_router_name(self, monkeypatch):
        marked = ROUTER_REACT_DECISION_SYSTEM.replace("你是 HR Agent 的 ReAct 路由器", "【v9】你是路由器")
        calls = install_fakes(monkeypatch, {
            ROUTER_REACT_DECISION: _RegistryPrompt(
                version=9,
                prompt=[{"role": "system", "content": marked},
                          {"role": "user", "content": ROUTER_REACT_DECISION_USER}],
            ),
        })
        enable(monkeypatch, "router")
        from app.agent import routing_agent as ra

        system_text, human_text = ra._react_roundtrip(make_svc_stub(), INTENTS, MSG, ATTACHMENTS)
        assert system_text.startswith("【v9】")
        assert human_text == expected_router(system=False)
        assert calls == [(ROUTER_REACT_DECISION, "production")]

    def test_registry_bad_shape_falls_back_per_request(self, monkeypatch, caplog):
        """router 每请求解析渲染:坏形状 → 守卫回退兜底 + WARNING,请求绝不中断。"""
        calls = install_fakes(monkeypatch, {
            ROUTER_REACT_DECISION: _RegistryPrompt(
                version=9,
                prompt=[{"role": "system", "content": "缺槽了 {{tools}}"},
                          {"role": "user", "content": ROUTER_REACT_DECISION_USER}],
            ),
        })
        enable(monkeypatch, "router")
        from app.agent import routing_agent as ra

        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            system_text, _ = ra._react_roundtrip(make_svc_stub(), INTENTS, MSG, ATTACHMENTS)
        assert system_text == expected_router(system=True)
        assert any(ROUTER_REACT_DECISION in r.getMessage() for r in caplog.records)
        assert calls == [(ROUTER_REACT_DECISION, "production")]  # 每请求解析,取数走一次

    def test_compiled_graph_is_singleton_across_intents(self, monkeypatch):
        """T3 起 system 不烘焙进编译图:intents 变化不再触发重编译。"""
        import langchain.agents as la

        import app.agent.routing_agent as ra

        built: list = []

        def fake_create_agent(**kwargs):
            built.append(kwargs)
            return SimpleNamespace(name=kwargs.get("name"))

        monkeypatch.setattr(la, "create_agent", fake_create_agent)
        monkeypatch.setattr(ra, "get_router_model", lambda: object())
        ra._get_router_agent()
        ra._get_router_agent()
        assert len(built) == 1
        assert "system_prompt" not in built[0]  # 单例图不携带 system

    def test_run_injects_system_then_memory_then_human(self, monkeypatch):
        """送模型的输入序列与迁移前(create_agent 烘焙 system)逐条一致。"""
        from langchain_core.messages import HumanMessage, SystemMessage

        import app.agent.routing_agent as ra

        captured: dict = {}
        decision = ra.RouterDecision(mode="chat", action="chat", intent="chat", thought="问候")

        class FakeAgent:
            async def ainvoke(self, payload, config):
                captured["messages"] = payload["messages"]
                return {"structured_response": decision, "messages": payload["messages"]}

        monkeypatch.setattr(ra, "_get_router_agent", lambda: FakeAgent())
        svc = make_svc_stub()
        got = asyncio.run(
            ra.run_router_agent(
                service=svc, message=MSG, attachments=ATTACHMENTS, memory_context=MEM,
                user_id="u", conversation_id="c", allowed_intents=INTENTS,
            )
        )
        assert got is decision
        msgs = captured["messages"]
        system_text, human_text = expected_router(True), expected_router(False)
        assert [type(m) for m in msgs] == [SystemMessage, SystemMessage, HumanMessage]
        assert msgs[0].content == system_text
        assert msgs[1].content == f"{MEMORY_HEADER}\n{MEM}"
        assert msgs[2].content == human_text

    def test_run_without_memory_skips_memory_message(self, monkeypatch):
        import app.agent.routing_agent as ra

        captured: dict = {}
        decision = ra.RouterDecision(mode="chat", action="chat", intent="chat", thought="问候")

        class FakeAgent:
            async def ainvoke(self, payload, config):
                captured["messages"] = payload["messages"]
                return {"structured_response": decision, "messages": []}

        monkeypatch.setattr(ra, "_get_router_agent", lambda: FakeAgent())
        asyncio.run(
            ra.run_router_agent(
                service=make_svc_stub(), message=MSG, attachments=[], memory_context="",
                user_id="u", conversation_id=None, allowed_intents=INTENTS,
            )
        )
        assert len(captured["messages"]) == 2  # 无记忆时不插空 SystemMessage


# ---- 调用点:chat 宿主 + 片段组合 ----


class TestChatHost:
    def _core(self):
        from app.agent.chains.core import _AgentServiceCoreMixin

        return object.__new__(_AgentServiceCoreMixin)

    def test_off_whitelist_byte_shape_matches_pre_migration(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        expected = (
            CHAT_ANSWER_WITH_MEMORY_TEXT
            .replace("{{memory_section}}", f"{MEMORY_HEADER}\n{MEM}")
            .replace("{{message}}", MSG)
        )
        assert self._core()._build_memory_augmented_prompt(MSG, MEM) == expected
        assert calls == []

    def test_empty_memory_short_circuits(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        enable(monkeypatch, "chat,fragments")
        assert self._core()._build_memory_augmented_prompt(MSG, "") == MSG
        assert calls == []  # 短路留在调用方,零解析

    def test_registry_host_and_fragment_combine(self, monkeypatch):
        """宿主模板与片段各自版本化,渲染成品完整(UI 预览只见槽位)。"""
        host = CHAT_ANSWER_WITH_MEMORY_TEXT.replace("请结合以下历史对话记忆", "【chat v2】请结合历史记忆")
        header = "【片段 v4】历史对话记忆（仅用于理解上下文和指代）"
        calls = install_fakes(monkeypatch, {
            CHAT_ANSWER_WITH_MEMORY: _RegistryPrompt(version=2, prompt=[{"role": "user", "content": host}]),
            FRAGMENTS_MEMORY_HEADER: _RegistryPrompt(version=4, prompt=header),
        })
        enable(monkeypatch, "chat,fragments")
        out = self._core()._build_memory_augmented_prompt(MSG, MEM)
        # 期望由登记内容推导(不复制 catalog 文案字面):registry 宿主 + registry 片段组合
        assert out == host.replace("{{memory_section}}", f"{header}\n{MEM}").replace("{{message}}", MSG)
        assert "{{" not in out  # 渲染成品无残留占位
        assert calls == [(CHAT_ANSWER_WITH_MEMORY, "production"), (FRAGMENTS_MEMORY_HEADER, "production")]

    def test_group_whitelist_is_independent(self, monkeypatch):
        """chat 开、fragments 关:宿主走 registry,片段头仍取兜底常量(分组是启用最小单位)。"""
        host = CHAT_ANSWER_WITH_MEMORY_TEXT.replace("请结合以下历史对话记忆", "【host】")
        calls = install_fakes(monkeypatch, {
            CHAT_ANSWER_WITH_MEMORY: _RegistryPrompt(version=2, prompt=[{"role": "user", "content": host}]),
        })
        enable(monkeypatch, "chat")
        out = self._core()._build_memory_augmented_prompt(MSG, MEM)
        assert out.startswith("【host】")
        assert f"{MEMORY_HEADER}\n{MEM}" in out
        assert calls == [(CHAT_ANSWER_WITH_MEMORY, "production")]

    def test_registry_bad_fragment_header_falls_back(self, monkeypatch, caplog):
        """片段被 UI 改出槽位 → 各宿主组合形状不破:WARNING + 兜底头。"""
        install_fakes(monkeypatch, {
            FRAGMENTS_MEMORY_HEADER: _RegistryPrompt(version=5, prompt="带槽 {{oops}} 的头"),
        })
        enable(monkeypatch, "fragments")
        from app.prompts.fragments import build_memory_section

        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            assert build_memory_section(MEM) == f"{MEMORY_HEADER}\n{MEM}"
        assert any(FRAGMENTS_MEMORY_HEADER in r.getMessage() for r in caplog.records)


# ---- 片段一致性:所有记忆宿主同受 fragments 白名单控制 ----


class TestFragmentHostsConsistency:
    def test_all_hosts_pick_registry_header(self, monkeypatch):
        header = "【片段】统一头句"
        install_fakes(monkeypatch, {
            FRAGMENTS_MEMORY_HEADER: _RegistryPrompt(version=4, prompt=header),
        })
        enable(monkeypatch, "fragments")
        from app.agent.chains.core import _AgentServiceCoreMixin
        from app.prompts.fragments import build_memory_section
        from app.prompts.skill_email import build_skill_email_draft_prompt

        core = object.__new__(_AgentServiceCoreMixin)
        assert build_memory_section(MEM) == f"{header}\n{MEM}"
        assert core._format_memory_for_prompt(MEM) == f"{header}\n{MEM}\n\n"
        assert header in build_skill_email_draft_prompt(MSG, MEM, "SKILL.md 正文")

    def test_catalog_mirrors_fragments_constant(self):
        """registry 兜底形状与 fragments.py 常量同源(勿复制粘贴文案)。"""
        assert PROMPTS[FRAGMENTS_MEMORY_HEADER].template == MEMORY_HEADER
