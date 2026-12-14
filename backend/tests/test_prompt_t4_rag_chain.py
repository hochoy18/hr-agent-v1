"""T4 知识库问答链接线测试(Issue #5):rag 分组四模板 + LangChain 载体退役。

与 T3 同纪律(spec 测试决策):
- **调用点只断言解析行为与名字绑定**,期望字节由 catalog 常量+数据块组装
  (不复制文案字面);白名单关闭态与迁移前逐字节一致的总判据在
  scripts/prompt_render_diff.py 的 `rag.*` 四键(20/20);真实 registry 开启态
  复核见 scripts/test_langfuse_p2_prompts.py(回滚机制钉在本文件,操作面见
  docs/runbook-langfuse.md §四 三板斧;MLflow 时代 p4 演练脚本已随 Issue #21
  净退场删除,历史见 git);
- fake registry 替换 ``loader._fetch_from_registry``,全程不连真实 server;
- 改写开关(KB_QUERY_ENHANCE_ENABLED)与分组白名单(LANGFUSE_PROMPTS_GROUPS)
  两条独立语义分别钉住(AC2/AC3)。
"""
from __future__ import annotations

import json
import logging

import pytest
from langchain_core.documents import Document as LangChainDocument
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.core.config import settings
from app.prompts import loader
from app.prompts.catalog import (
    CHAT_ANSWER_WITH_MEMORY,
    CHAT_ANSWER_WITH_MEMORY_TEXT,
    PROMPTS,
    RAG_ANSWER,
    RAG_ANSWER_SYSTEM,
    RAG_GENERAL_ANSWER,
    RAG_GENERAL_ANSWER_SYSTEM,
    RAG_KB_ROUTING,
    RAG_KB_ROUTING_TEXT,
    RAG_QUERY_ENHANCE,
    RAG_QUERY_ENHANCE_SYSTEM,
    RAG_QUERY_ENHANCE_USER,
)
from app.prompts.fragments import MEMORY_HEADER
from app.prompts.loader import (
    SOURCE_FALLBACK,
    _RegistryPrompt,
    clear_prompt_cache,
    load_prompt,
)
from app.services import rag_service as rs
from app.services.rag_service import RAGService

Q = "新员工入职一年有几天年假?"
CTX = "年假：入职满一年享有5天年假\n\n调休：加班可按1:1折算调休"
HISTORY = [
    {"role": "user", "content": "公司假期政策是什么"},
    {"role": "system", "content": "此条仅改写链可见"},
    {"role": "assistant", "content": "有年假和调休"},
]
DOCS = [
    LangChainDocument(page_content="年假：入职满一年享有5天年假", metadata={"document_id": "d0"}),
    LangChainDocument(page_content="调休：加班可按1:1折算调休", metadata={"document_id": "d1"}),
]


def fill(template: str, **kw) -> str:
    for k, v in kw.items():
        template = template.replace("{{%s}}" % k, str(v))
    return template


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """钉死配置与缓存:不继承本机 .env,rag 白名单默认关闭,测试间零串扰。"""
    monkeypatch.delenv(loader.PROMPT_PIN_ENV, raising=False)  # T6:裸 env 漏进 shell 不翻转本套件
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", "", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_LABEL", "production", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_CACHE_TTL_SECONDS", 60, raising=False)
    monkeypatch.setattr(settings, "KB_QUERY_ENHANCE_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "KB_QUERY_EXPANSION_MAX_TERMS", 6, raising=False)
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


@pytest.fixture()
def svc():
    """四接缝是纯渲染,不需要 __init__ 的 LLM/向量存储。"""
    return object.__new__(RAGService)


def install_fake_llm(monkeypatch, reply: str, sink: list):
    """替换模块命名空间的 ChatOpenAI:捕获送模型的完整消息序列,返回固定文本。"""

    class FakeChatModel(BaseChatModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            sink.append(messages)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=reply))])

        def _llm_type(self):
            return "fake-chat"

    monkeypatch.setattr(rs, "ChatOpenAI", lambda **kw: FakeChatModel())


def seq(messages) -> str:
    """与 prompt_render_diff 同口径:role+序+内容整体入串,字节全钉。"""
    return "\u0001".join(f"{m.type}\u0002{m.content}" for m in messages)


# ---- 调用点:白名单关闭态 = 迁移前逐字节 ----


class TestCallSiteOffWhitelist:
    def test_kb_routing_byte_shape_and_zero_network(self, svc, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        assert svc._kb_routing_prompt(Q) == fill(RAG_KB_ROUTING_TEXT, question=Q)
        assert calls == []

    def test_query_enhance_keeps_dict_history_semantics(self, svc, monkeypatch):
        """MessagesPlaceholder 时代的转换语义原样保留:非 user/assistant dict 也会
        进历史(system→SystemMessage),role 非法抛 ValueError 由外层回退。"""
        calls = install_fakes(monkeypatch, {})
        msgs = svc._query_enhance_messages(Q, HISTORY)
        expected = "\u0001".join([
            f"system\u0002{RAG_QUERY_ENHANCE_SYSTEM}",
            "human\u0002公司假期政策是什么",
            "system\u0002此条仅改写链可见",
            "ai\u0002有年假和调休",
            f"human\u0002{fill(RAG_QUERY_ENHANCE_USER, question=Q)}",
        ])
        assert seq(msgs) == expected
        assert calls == []

    def test_query_enhance_rejects_non_list_history(self, svc):
        # MessagesPlaceholder 同语义:list 之外一律拒绝(外层 except 回退原问句)
        with pytest.raises(ValueError, match="should be a list"):
            svc._query_enhance_messages(Q, {"role": "user", "content": "x"})

    def test_answer_context_slot_filled_and_system_history_skipped(self, svc, monkeypatch):
        """生成链历史仅认 user/assistant(system 条目跳过)——与迁移前一致。"""
        calls = install_fakes(monkeypatch, {})
        msgs = svc._kb_answer_messages(DOCS, HISTORY, Q)
        expected = "\u0001".join([
            f"system\u0002{fill(RAG_ANSWER_SYSTEM, context=CTX, question=Q)}",
            "human\u0002公司假期政策是什么",
            "ai\u0002有年假和调休",
            f"human\u0002{Q}",
        ])
        assert seq(msgs) == expected
        assert calls == []

    def test_general_answer_byte_shape(self, svc, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        msgs = svc._general_chat_messages(HISTORY, Q)
        expected = "\u0001".join([
            f"system\u0002{RAG_GENERAL_ANSWER_SYSTEM}",
            "human\u0002公司假期政策是什么",
            "ai\u0002有年假和调休",
            f"human\u0002{Q}",
        ])
        assert seq(msgs) == expected
        assert calls == []


# ---- 调用点:registry 命中绑名字,改文案即刻生效 ----


class TestCallSiteRegistryHit:
    def test_kb_routing_resolves_name_and_registry_wording(self, svc, monkeypatch):
        marked = RAG_KB_ROUTING_TEXT.replace("你是一个分类器。", "【v7】你是一个分类器。")
        calls = install_fakes(monkeypatch, {
            RAG_KB_ROUTING: _RegistryPrompt(version=7, prompt=[{"role": "user", "content": marked}]),
        })
        enable(monkeypatch, "rag")
        out = svc._kb_routing_prompt(Q)
        assert out == fill(marked, question=Q)
        assert calls == [(RAG_KB_ROUTING, "production")]

    def test_answer_resolves_name_and_registry_context(self, svc, monkeypatch):
        marked_sys = RAG_ANSWER_SYSTEM.replace("你是一个智能助手", "【v3】你是一个智能助手")
        calls = install_fakes(monkeypatch, {
            RAG_ANSWER: _RegistryPrompt(version=3, prompt=[
                {"role": "system", "content": marked_sys},
                {"role": "user", "content": "{{question}}"},
            ]),
        })
        enable(monkeypatch, "rag")
        msgs = svc._kb_answer_messages(DOCS, [], Q)
        assert msgs[0].content == fill(marked_sys, context=CTX, question=Q)
        assert calls == [(RAG_ANSWER, "production")]

    def test_enhance_host_and_general_answer_names_independent(self, svc, monkeypatch):
        """同组两个名字各自解析、各自回退:query_enhance 失联不影响 general_answer。"""
        boom = RuntimeError("registry 失联")
        g_marked = RAG_GENERAL_ANSWER_SYSTEM.replace("你是一个智能助手", "【g v2】")
        calls = install_fakes(monkeypatch, {
            RAG_QUERY_ENHANCE: boom,
            RAG_GENERAL_ANSWER: _RegistryPrompt(version=2, prompt=[
                {"role": "system", "content": g_marked},
                {"role": "user", "content": "{{question}}"},
            ]),
        })
        enable(monkeypatch, "rag")
        msgs = svc._query_enhance_messages(Q, [])
        assert not msgs[0].content.startswith("【")  # 失联回退兜底
        gen = svc._general_chat_messages([], Q)
        assert gen[0].content == g_marked  # 同组另一名字正常命中
        assert calls == [(RAG_QUERY_ENHANCE, "production"), (RAG_GENERAL_ANSWER, "production")]


# ---- 形状守卫:registry 改坏不炸业务(接缝 ① 在 rag 调用点的生效面) ----


class TestShapeGuards:
    def test_removed_context_slot_falls_back_with_warning(self, svc, monkeypatch, caplog):
        """UI 直改删掉 {{context}} → 检索数据会静默丢 → 双向相等守卫回退兜底。"""
        bad = RAG_ANSWER_SYSTEM.replace("{{context}}", "(此处应有上下文)")
        install_fakes(monkeypatch, {
            RAG_ANSWER: _RegistryPrompt(version=9, prompt=[
                {"role": "system", "content": bad},
                {"role": "user", "content": "{{question}}"},
            ]),
        })
        enable(monkeypatch, "rag")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            msgs = svc._kb_answer_messages(DOCS, [], Q)
        assert CTX in msgs[0].content  # 兜底形状,数据没丢
        assert any(RAG_ANSWER in r.getMessage() for r in caplog.records)

    def test_role_shape_change_on_single_message_host_falls_back(self, svc, monkeypatch):
        """kb_routing 登记为单条 user;registry 版多出 system → 宿主取文本守卫回退。"""
        install_fakes(monkeypatch, {
            RAG_KB_ROUTING: _RegistryPrompt(version=4, prompt=[
                {"role": "system", "content": "你是分类器"},
                {"role": "user", "content": RAG_KB_ROUTING_TEXT},
            ]),
        })
        enable(monkeypatch, "rag")
        assert svc._kb_routing_prompt(Q) == fill(RAG_KB_ROUTING_TEXT, question=Q)


# ---- 查询改写开关(AC2:enhance enabled/disabled 语义保留) ----


class TestEnhanceGate:
    def test_disabled_short_circuits_before_any_resolution(self, svc, monkeypatch):
        """开关关:不回退到"仍然解析+调模型",而是连 loader 与 LLM 都不触碰。"""
        calls = install_fakes(monkeypatch, {})
        sink: list = []
        install_fake_llm(monkeypatch, "{}", sink)
        enable(monkeypatch, "rag")  # 白名单开着也一样短路
        monkeypatch.setattr(settings, "KB_QUERY_ENHANCE_ENABLED", False, raising=False)
        assert svc._enhance_query_for_kb(Q, HISTORY) == {
            "rewritten_query": Q, "expanded_keywords": [],
        }
        assert calls == [] and sink == []

    def test_enabled_sends_rendered_sequence_and_parses_json(self, svc, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        reply = json.dumps(
            {"rewritten_query": "年假 天数 规定", "expanded_keywords": ["annual leave", "调休"]},
            ensure_ascii=False,
        )
        sink: list = []
        install_fake_llm(monkeypatch, reply, sink)
        out = svc._enhance_query_for_kb(Q, HISTORY)
        assert out == {"rewritten_query": "年假 天数 规定", "expanded_keywords": ["annual leave", "调休"]}
        # 送模型的序列 = 白名单关闭态接缝输出(system + 转换后历史 + human 框架)
        assert seq(sink[0]) == seq(svc._query_enhance_messages(Q, HISTORY))
        assert calls == []  # 本例白名单关闭:兜底直出,零解析请求(开启态在 p2 脚本复核)

    def test_expansion_terms_truncated_to_max(self, svc, monkeypatch):
        reply = json.dumps({"rewritten_query": Q, "expanded_keywords": ["a1", "b2", "c3", "d4"]})
        sink: list = []
        install_fake_llm(monkeypatch, reply, sink)
        monkeypatch.setattr(settings, "KB_QUERY_EXPANSION_MAX_TERMS", 2, raising=False)
        assert svc._enhance_query_for_kb(Q, [])["expanded_keywords"] == ["a1", "b2"]

    def test_invalid_history_role_falls_back_to_original_query(self, svc, monkeypatch):
        """role 非法 → 转换抛 ValueError → 外层捕获回退原问句(迁移前同路径)。"""
        sink: list = []
        install_fake_llm(monkeypatch, "{}", sink)
        out = svc._enhance_query_for_kb(Q, [{"role": "foo", "content": "x"}])
        assert out == {"rewritten_query": Q, "expanded_keywords": []}
        assert sink == []  # 历史坏了不发请求

    def test_registry_failure_never_breaks_ask(self, svc, monkeypatch, caplog):
        """registry 失联(开白名单后 server 挂了):回退兜底,改写照常发生。"""
        install_fakes(monkeypatch, {RAG_QUERY_ENHANCE: ConnectionError("server down")})
        enable(monkeypatch, "rag")
        reply = json.dumps({"rewritten_query": "年假天数", "expanded_keywords": []})
        sink: list = []
        install_fake_llm(monkeypatch, reply, sink)
        out = svc._enhance_query_for_kb(Q, [])
        assert out["rewritten_query"] == "年假天数"
        assert sink[0][0].content == RAG_QUERY_ENHANCE_SYSTEM
        assert any(RAG_QUERY_ENHANCE in r.getMessage() for r in caplog.records)


# ---- 分组是启用/回滚最小单位(AC3 的测试面;p4 脚本已随 #21 删除,活体等价面见 p2 脚本) ----


class TestGroupRollbackIsolation:
    def test_rag_disabled_while_other_groups_enabled(self, svc, monkeypatch):
        """把 rag 移出白名单(=单分组回滚):其他分组照走 registry,rag 零网络回兜底。"""
        r_marked = RAG_KB_ROUTING_TEXT.replace("你是一个分类器。", "【不应被解析】")
        calls = install_fakes(monkeypatch, {
            RAG_KB_ROUTING: _RegistryPrompt(version=1, prompt=[{"role": "user", "content": r_marked}]),
        })
        enable(monkeypatch, "global,fragments,router,chat")
        assert svc._kb_routing_prompt(Q) == fill(RAG_KB_ROUTING_TEXT, question=Q)
        assert svc._query_enhance_messages(Q, [])[0].content == RAG_QUERY_ENHANCE_SYSTEM
        assert svc._kb_answer_messages(DOCS, [], Q)[0].content == fill(
            RAG_ANSWER_SYSTEM, context=CTX, question=Q
        )
        assert svc._general_chat_messages([], Q)[0].content == RAG_GENERAL_ANSWER_SYSTEM
        assert calls == []  # 四接缝零解析,其他分组不受影响

    def test_rag_enabled_alone_does_not_touch_other_groups(self, monkeypatch):
        """反向:只开 rag 时,chat 宿主仍走兜底,解析请求只含 rag 名字。"""
        host = CHAT_ANSWER_WITH_MEMORY_TEXT.replace("请结合以下历史对话记忆", "【不应被解析】")
        calls = install_fakes(monkeypatch, {
            CHAT_ANSWER_WITH_MEMORY: _RegistryPrompt(
                version=1, prompt=[{"role": "user", "content": host}]
            ),
            RAG_KB_ROUTING: _RegistryPrompt(version=1, prompt=[
                {"role": "user", "content": RAG_KB_ROUTING_TEXT.replace("你是一个分类器。", "【rag v1】你是一个分类器。")}
            ]),
        })
        enable(monkeypatch, "rag")
        svc = object.__new__(RAGService)
        assert svc._kb_routing_prompt(Q).startswith("【rag v1】")

        from app.agent.chains.core import _AgentServiceCoreMixin

        core = object.__new__(_AgentServiceCoreMixin)
        mem = "用户: 你好\n助手: 你好呀"
        out = core._build_memory_augmented_prompt("继续", mem)
        assert "【不应被解析】" not in out
        assert f"{MEMORY_HEADER}\n{mem}" in out  # chat/fragments 关闭态兜底
        assert calls == [(RAG_KB_ROUTING, "production")]


# ---- catalog 钉:形状与字面花括号 ----


class TestCatalogPins:
    def test_rag_slot_sets_match_call_sites(self):
        """调用点数据块键 = 模板声明槽位集(registry 侧 sync 后守卫同判据)。"""
        from app.prompts.loader import _declared_slots

        assert _declared_slots(PROMPTS[RAG_ANSWER].template) == {"context", "question"}
        for name in (RAG_GENERAL_ANSWER, RAG_KB_ROUTING, RAG_QUERY_ENHANCE):
            assert _declared_slots(PROMPTS[name].template) == {"question"}

    def test_query_enhance_json_example_is_literal_single_braces(self):
        """渲染成品形状:JSON 示例是单花括号字面,不是槽位(loader 不做转义还原)。"""
        assert '{"rewritten_query"' in RAG_QUERY_ENHANCE_SYSTEM
        assert "{{" not in RAG_QUERY_ENHANCE_SYSTEM

    def test_answer_template_keeps_verbatim_indent_lines(self):
        """原文 24 空格缩进行(含 context 后的空行)逐字节钉住,防后续"顺手清理"。"""
        assert "\n                        {{context}}\n                        \n" in RAG_ANSWER_SYSTEM

    def test_group_segment_all_four_rag(self):
        for name in (RAG_ANSWER, RAG_GENERAL_ANSWER, RAG_KB_ROUTING, RAG_QUERY_ENHANCE):
            assert name.startswith("rag.")
            resolved = load_prompt(name)
            assert resolved.source == SOURCE_FALLBACK  # hermetic 关闭态直通
