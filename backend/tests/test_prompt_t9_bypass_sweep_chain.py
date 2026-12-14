"""T9 P2 旁路扫尾接线测试(Issue #10):六宿主 + 端点归一两键 + 8:2 双句式归一。

与 T3/T5/T8 同纪律(spec 测试决策):
- **调用点只断言解析行为与名字绑定**,期望字节由 catalog 事实源 + 数据块组装
  (不复制指令文案字面);白名单关闭态与迁移前逐字节一致的总判据在
  scripts/prompt_render_diff.py 的 T9 键(基线捕获自未重构代码;唯三归一键
  `endpoint.parse-requirements.query`、`endpoint.generate-interview-plan.query`、
  `exam.special_requirements.context*` 为预期差异,取舍记录在
  docs/prompt-inventory.md);真实 registry 开启态复核见
  scripts/test_langfuse_p2_prompts.py(回滚机制钉在本文件,操作面见
  docs/runbook-langfuse.md §四 三板斧;MLflow 时代 p9 演练脚本已随 Issue #21
  净退场删除,历史见 git);
- fake registry 替换 ``loader._fetch_from_registry``,全程不连真实 server;
- **AC1 扫尾钉住**:context_wrap 双写合并为单一定义处、端点旧文案与 core 的
  8:2 规则句退出业务文件(TestStructuralLiterals/TestLegacyTextsGone);
- llm_service/kb/docs 直连 openai 客户端的接缝用记录型假客户端捕获送模型的
  最终消息,不真发网络。
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.core.config import settings
from app.prompts import loader
from app.prompts.catalog import (
    DOCS_SEMANTIC_SPLIT,
    EXAM_INTENT_PARSE,
    GLOBAL_CONTEXT_WRAP,
    GLOBAL_CONTEXT_WRAP_USER,
    GLOBAL_SUGGESTIONS,
    GLOBAL_SUGGESTIONS_USER,
    GLOBAL_SYSTEM,
    GLOBAL_SYSTEM_TEXT,
    INTERVIEW_PLAN_QUERY,
    JD_PARSE_REQUIREMENTS,
    KB_DOCUMENT_SELECT,
    PROMPTS,
    ROUTER_INTENT_CLASSIFY,
    ROUTER_INTENT_CLASSIFY_USER,
)
from app.prompts.exam import EXAM_INTENT_PARSE_USER, build_exam_intent_parse_prompt
from app.prompts.interview import INTERVIEW_PLAN_QUERY_USER
from app.prompts.kb_docs import (
    DOCS_SEMANTIC_SPLIT_SYSTEM,
    DOCS_SEMANTIC_SPLIT_USER,
    KB_DOCUMENT_SELECT_SYSTEM,
    KB_DOCUMENT_SELECT_USER,
)
# 两个 builder(build_kb_document_select_messages/build_docs_semantic_split_messages)
# 不在此直接调用:它们由 select_best_document/get_semantic_split_points 经服务接线调用,
# 走真实调用点断言比直调更强(证明服务接缝正确)。
from app.prompts.loader import (
    SOURCE_FALLBACK,
    _RegistryPrompt,
    clear_prompt_cache,
    load_prompt,
)
from app.prompts.resources import (
    JD_PARSE_REQUIREMENTS_USER,
    build_jd_parse_requirements_prompt,
)

BACKEND = Path(__file__).resolve().parents[1]

# ---- 样本数据(与 scripts/prompt_render_diff.py T9 节同输入) ----

Q = "帮我把这份简历打个分"
CTX = "年假制度：入职满一年 5 天"
SUGG_QUERY = "年假怎么算"
SUGG_CTX = "公司考勤制度文档"
KB_QUESTION = "年假怎么算"
KB_CANDIDATES = [
    {"document_id": "d1", "filename": "考勤制度.pdf", "knowledge_base_id": "kb1"},
    {"document_id": "d2", "filename": "岗位说明书.docx", "knowledge_base_id": None},
]
SEM_CONTENT = "第一章 入职培训\n正文甲。\n第二章 考勤制度\n正文乙。"
SEM_POINTS = "第一章 入职培训~~第二章 考勤制度"
REQUIREMENTS_TEXT = "招一名杭州后端工程师，3年以上经验，本科，30-50K，会Python和Go"
EXAM_INTENT_TEXT = "生成一份 Java 基础试卷，总分100，时长90分钟，单选题10道"
EXAM_SPECIAL = "重点考察 Vue 与性能优化"
PLAN_WRAPPER = (
    "当前面试方案《后端工程师面试方案》（仅作为出题方向和权重参考，不作为题目事实来源）：\n"
    "风险点：并发经验薄弱"
)


def fill(template: str, **kw) -> str:
    for k, v in kw.items():
        template = template.replace("{{%s}}" % k, str(v))
    return template


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """钉死配置与缓存:不继承本机 .env,T9 分组白名单默认关闭,零串扰。"""
    monkeypatch.delenv(loader.PROMPT_PIN_ENV, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_ENABLED", False, raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_GROUPS", "", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_LABEL", "production", raising=False)
    monkeypatch.setattr(settings, "LANGFUSE_PROMPTS_CACHE_TTL_SECONDS", 60, raising=False)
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
        if name not in by_name:  # 未布 fake 的名字按"registry 失联"处理→回退兜底
            raise KeyError(f"fake registry 无此名字: {name}")
        result = by_name[name]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(loader, "_fetch_from_registry", _fetch)
    return calls


# ---- 送模型接缝桩(离线:零网络、零 Dify) ----


def fake_openai_client(sink: list, reply_content: str = "x"):
    """LLMService/kb/docs 直连 openai 客户端的记录桩:整列消息入串进 sink。"""

    async def create(model=None, messages=None, stream=False, **kw):
        sink.append("\u0001".join(f"{m['role']}\u0002{m['content']}" for m in messages))
        if stream:
            async def _gen():
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content="x"))]
                )
                yield SimpleNamespace(choices=[])
            return _gen()
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=reply_content))]
        )

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def make_llm_service(sink: list, reply_content: str = "x"):
    from app.services.llm_service import LLMService

    svc = LLMService()  # __init__ 只建 openai 客户端对象,零网络
    svc.client = fake_openai_client(sink, reply_content)
    return svc


class _RecordingGen:
    def __init__(self, sink: list, reply="resume_screening"):
        self.sink = sink
        self.reply = reply

    async def generate_response(self, message=None, **kwargs):
        self.sink.append(message)
        return self.reply


def make_intent_service(sink: list):
    from app.services.intent_service import IntentService

    svc = IntentService(db=None)
    svc.llm_service = _RecordingGen(sink)
    return svc


def make_kb_service(sink: list):
    from app.services.kb_selection_service import KBSelectionService

    svc = object.__new__(KBSelectionService)
    svc.llm_service = SimpleNamespace(
        llm_model="fake",
        client=fake_openai_client(
            sink, reply_content='{"document_id": "d1", "confidence": 0.9}'
        ),
    )
    return svc


def make_semantic_service(sink: list):
    from app.services.enhanced_document_service import EnhancedDocumentService

    svc = object.__new__(EnhancedDocumentService)
    svc.llm_service = SimpleNamespace(
        llm_model="fake", client=fake_openai_client(sink, reply_content=SEM_POINTS)
    )
    return svc


def make_agent():
    from app.services.agent_service import AgentService

    agent = object.__new__(AgentService)
    agent.db = None
    return agent


class _RecordingDify:
    """端点侧 DifyService 桩:__init__ 兼容无参构造,query 入 sink。"""

    sink: list = []

    def __init__(self, *a, **k):
        pass

    async def call_workflow_sync(self, workflow_type=None, query=None,
                                 conversation_id=None, additional_inputs=None):
        type(self).sink.append(query)
        return {"answer": "x"}


def patch_endpoint_dify(monkeypatch, sink: list):
    import app.api.v1.endpoints.hr_workflows as hwe

    class _D(_RecordingDify):
        pass

    _D.sink = sink  # 类体名字解析不走闭包,属性在类外绑
    monkeypatch.setattr(hwe, "DifyService", _D)
    return hwe


def patch_parser_egress(monkeypatch, sink: list):
    """#38:parse 端点 Dify 退场——假 LLMClient 桩 json_schema 出口,宿主 builder
    渲染出的 user 消息入 sink。断言对象从「Dify query」改为「service→LLMClient payload」
    (票载 T9 钉测改写条款;渲染字节判据不变)。"""
    import app.api.v1.endpoints.hr_workflows as hwe
    from app.services.requirement_parser import RequirementDraft, RequirementParser

    class _Egress:
        async def complete_json(self, messages, **kwargs):
            sink.append(messages[0]["content"])
            return RequirementDraft(**{
                "job_title": "", "department": "", "location": "", "salary": "",
                "experience": "", "education": "", "job_type": "",
                "skills": [], "benefits": [], "additional_requirements": "",
            })

    monkeypatch.setattr(hwe, "get_default_parser", lambda: RequirementParser(llm_client=_Egress()))
    return hwe


def call_parse_requirements_endpoint(monkeypatch, sink, text=REQUIREMENTS_TEXT):
    from app.schemas.intent import RequirementParseRequest

    hwe = patch_parser_egress(monkeypatch, sink)
    asyncio.run(hwe.parse_requirements(
        RequirementParseRequest(text=text), current_user=None, db=None,
    ))
    return sink[-1]


def call_exam_intent_endpoint(monkeypatch, sink, text=EXAM_INTENT_TEXT):
    from app.schemas.intent import ExamIntentParseRequest

    hwe = patch_endpoint_dify(monkeypatch, sink)

    class _NoKB:
        def __init__(self, db):
            pass

        async def select_kb_for_question(self, question, user_id, max_candidates=100):
            return {}

    monkeypatch.setattr(hwe, "KBSelectionService", _NoKB)
    asyncio.run(hwe.parse_exam_intent(
        ExamIntentParseRequest(text=text),
        current_user=SimpleNamespace(id=UUID(int=8)), db=None,
    ))
    return sink[-1]


def call_plan_endpoint(monkeypatch, sink):
    hwe = patch_endpoint_dify(monkeypatch, sink)

    class _EvalDB:
        async def execute(self, *a, **k):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(
                resume_content="五年后端经验，主力 Python。",
                job_description_id="11111111-1111-1111-1111-111111111111",
            ))

    class _JDService:
        def __init__(self, db):
            pass

        async def get_job_description(self, jd_id, user_id):
            return SimpleNamespace(content="岗位：后端工程师\n职责：…")

    monkeypatch.setattr(hwe, "JobDescriptionService", _JDService)
    asyncio.run(hwe.generate_interview_plan_by_resume(
        resume_id="r-1", conversation_id=None, stream=False,
        current_user=SimpleNamespace(id=UUID(int=9)), db=_EvalDB(),
    ))
    return sink[-1]


# ---- 事实源模板:登记形状 + 槽位集 ----


class TestTemplateShapes:
    T9_NAMES = {
        GLOBAL_CONTEXT_WRAP: ("app/prompts/catalog.py", {"context", "message"}, ["user"]),
        GLOBAL_SUGGESTIONS: ("app/prompts/catalog.py", {"query", "context"}, ["user"]),
        ROUTER_INTENT_CLASSIFY: ("app/prompts/catalog.py", {"query"}, ["user"]),
        EXAM_INTENT_PARSE: ("app/prompts/exam.py", {"text"}, ["user"]),
        KB_DOCUMENT_SELECT: ("app/prompts/kb_docs.py",
                             {"question", "documents"}, ["system", "user"]),
        DOCS_SEMANTIC_SPLIT: ("app/prompts/kb_docs.py", {"content"}, ["system", "user"]),
    }

    def test_names_registered_shape_and_slots(self):
        """六宿主:名字两级、分组正确、角色形状与槽位集如上表、关闭态直通兜底。"""
        for name, (source, slots, roles) in self.T9_NAMES.items():
            assert name in PROMPTS
            assert loader.prompt_group(name) == name.split(".")[0]
            spec = PROMPTS[name]
            assert spec.source_path == source
            assert [m["role"] for m in spec.template] == roles
            assert set(loader._declared_slots(spec.template)) == slots
            resolved = load_prompt(name)
            assert resolved.source == SOURCE_FALLBACK

    def test_groups_covered_by_whitelist_are_new_only_when_intended(self):
        """kb/docs 是新分组;global/router/exam 沿用既有分组名。"""
        assert {loader.prompt_group(n) for n in self.T9_NAMES} == {
            "global", "router", "exam", "kb", "docs"
        }

    def test_context_wrap_single_definition(self):
        """双写合并:包装句只此一处,两个写点(llm_service)引用同一宿主。"""
        assert GLOBAL_CONTEXT_WRAP_USER == "相关上下文: {{context}}\n\n用户问题: {{message}}"
        assert fill(GLOBAL_CONTEXT_WRAP_USER, context=CTX, message=Q) == (
            f"相关上下文: {CTX}\n\n用户问题: {Q}"
        )

    def test_exam_intent_parse_json_example_not_slot(self):
        """JSON 示例单花括号原样保留(同 rag.query_enhance 先例),槽只有 {{text}}。"""
        assert "{{text}}" in EXAM_INTENT_PARSE_USER
        assert "JSON字段定义：{" in EXAM_INTENT_PARSE_USER
        assert "question_counts" in EXAM_INTENT_PARSE_USER
        assert loader._declared_slots(
            [{"role": "user", "content": EXAM_INTENT_PARSE_USER}]
        ) == {"text"}

    def test_kb_docs_templates_keep_json_literals(self):
        """kb system 的返回格式示例(单花括号)不被误判为槽;documents 走整段块值。"""
        assert '{"document_id": string' in KB_DOCUMENT_SELECT_SYSTEM
        assert fill(KB_DOCUMENT_SELECT_USER, question="甲", documents="[{}]") == (
            "Question: 甲\n\nDocuments: [{}]"
        )
        assert DOCS_SEMANTIC_SPLIT_USER.endswith("{{content}}")
        assert "# 文档（截断）\n{{content}}" in DOCS_SEMANTIC_SPLIT_USER


# ---- 调用点:白名单关闭态 = 事实源组装,零网络 ----


class TestCallSiteOffWhitelist:
    def test_generate_response_context_wrap_bytes(self, monkeypatch):
        seen: list = []
        svc = make_llm_service(seen)
        calls = install_fakes(monkeypatch, {})
        asyncio.run(svc.generate_response(Q, context=CTX))
        msgs = seen[-1].split("\u0001")
        assert msgs[0] == f"system\u0002{GLOBAL_SYSTEM_TEXT}"  # global.system 默认 system
        assert msgs[1] == "user\u0002" + fill(
            GLOBAL_CONTEXT_WRAP_USER, context=CTX, message=Q
        )
        assert calls == []

    def test_stream_response_context_wrap_same_bytes(self, monkeypatch):
        seen: list = []
        svc = make_llm_service(seen)
        calls = install_fakes(monkeypatch, {})

        async def _go():
            async for _ in svc.stream_response(Q, context=CTX):
                pass

        asyncio.run(_go())
        assert seen[-1] == "\u0001".join([
            f"system\u0002{GLOBAL_SYSTEM_TEXT}",
            "user\u0002" + fill(GLOBAL_CONTEXT_WRAP_USER, context=CTX, message=Q),
        ])
        assert calls == []

    def test_no_context_skips_host_entirely(self, monkeypatch):
        """无上下文短路留在调用方:不渲染包装宿主(与 chat 记忆短路同款语义)。"""
        seen: list = []
        svc = make_llm_service(seen)
        calls = install_fakes(monkeypatch, {})
        enable(monkeypatch, "global")
        asyncio.run(svc.generate_response(Q))
        assert seen[-1].endswith(f"user\u0002{Q}")
        assert calls == [(GLOBAL_SYSTEM, "production")]  # 只有默认 system 走解析

    def test_suggestions_prompt_bytes(self, monkeypatch):
        seen: list = []
        svc = make_llm_service(seen, reply_content="问题A\n问题B")
        calls = install_fakes(monkeypatch, {})
        out = asyncio.run(svc.generate_suggestions(SUGG_QUERY, SUGG_CTX))
        assert seen[-1] == "user\u0002" + fill(
            GLOBAL_SUGGESTIONS_USER, query=SUGG_QUERY, context=SUGG_CTX
        )
        assert out == ["问题A", "问题B"]  # 解析行为不变
        assert calls == []

    def test_intent_classify_prompt_bytes(self, monkeypatch):
        seen: list = []
        svc = make_intent_service(seen)
        calls = install_fakes(monkeypatch, {})
        intent = asyncio.run(svc.classify_intent_with_llm(Q))
        assert seen[-1] == fill(ROUTER_INTENT_CLASSIFY_USER, query=Q)
        assert intent == "resume_screening"
        assert calls == []

    def test_kb_document_select_messages_bytes(self, monkeypatch):
        seen: list = []
        svc = make_kb_service(seen)
        calls = install_fakes(monkeypatch, {})
        compact = [{"document_id": c["document_id"], "filename": c["filename"]}
                   for c in KB_CANDIDATES]
        docs_json = json.dumps(compact, ensure_ascii=False)
        result = asyncio.run(svc.select_best_document(KB_QUESTION, KB_CANDIDATES))
        assert seen[-1] == "\u0001".join([
            f"system\u0002{KB_DOCUMENT_SELECT_SYSTEM}",
            "user\u0002" + fill(KB_DOCUMENT_SELECT_USER, question=KB_QUESTION,
                                documents=docs_json),
        ])
        assert result == {"document_id": "d1", "confidence": 0.9}
        assert calls == []

    def test_semantic_split_messages_bytes(self, monkeypatch):
        seen: list = []
        svc = make_semantic_service(seen)
        calls = install_fakes(monkeypatch, {})
        points = asyncio.run(svc.get_semantic_split_points(SEM_CONTENT))
        assert seen[-1] == "\u0001".join([
            f"system\u0002{DOCS_SEMANTIC_SPLIT_SYSTEM}",
            "user\u0002" + fill(DOCS_SEMANTIC_SPLIT_USER, content=SEM_CONTENT),
        ])
        assert points == ["第一章 入职培训", "第二章 考勤制度"]
        assert calls == []

    def test_semantic_split_truncation_stays_at_call_site(self, monkeypatch):
        """10000 字截断是数据块序列化:模板槽值 = content[:10000]。"""
        seen: list = []
        svc = make_semantic_service(seen)
        install_fakes(monkeypatch, {})
        long_content = "甲" * 5 + SEM_CONTENT + "乙" * 12000
        asyncio.run(svc.get_semantic_split_points(long_content))
        sent = seen[-1].split("user\u0002", 1)[1]
        assert len(sent) - len(DOCS_SEMANTIC_SPLIT_USER.replace("{{content}}", "")) == 10000
        assert "乙" * 10000 not in sent  # 尾部 12000 乙被截到槽值上限内

    def test_exam_intent_parse_builder_bytes(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        assert build_exam_intent_parse_prompt(EXAM_INTENT_TEXT) == fill(
            EXAM_INTENT_PARSE_USER, text=EXAM_INTENT_TEXT
        )
        assert calls == []

    def test_endpoint_parse_requirements_bound_to_jd_host(self, monkeypatch):
        sink: list = []
        calls = install_fakes(monkeypatch, {})
        query = call_parse_requirements_endpoint(monkeypatch, sink)
        assert query == build_jd_parse_requirements_prompt("", REQUIREMENTS_TEXT)
        assert query == fill(
            JD_PARSE_REQUIREMENTS_USER, memory_section="", text=REQUIREMENTS_TEXT
        )
        assert calls == []

    def test_endpoint_plan_bound_to_interview_host(self, monkeypatch):
        sink: list = []
        calls = install_fakes(monkeypatch, {})
        query = call_plan_endpoint(monkeypatch, sink)
        assert query == INTERVIEW_PLAN_QUERY_USER
        assert calls == []

    def test_endpoint_exam_intent_bound_to_new_host(self, monkeypatch):
        sink: list = []
        calls = install_fakes(monkeypatch, {})
        query = call_exam_intent_endpoint(monkeypatch, sink)
        assert query == fill(EXAM_INTENT_PARSE_USER, text=EXAM_INTENT_TEXT)
        assert calls == []

    def test_special_requirements_context_has_no_rule_sentence(self, monkeypatch):
        """8:2 双句式归一:core 装配只留包装行,规则句由 with_plan 宿主唯一承载。"""
        agent = make_agent()
        out = agent._build_exam_special_requirements({
            "special_requirements": EXAM_SPECIAL,
            "interview_plan_context": {
                "title": "后端工程师面试方案", "content": "风险点：并发经验薄弱",
            },
        })
        assert out == f"{EXAM_SPECIAL}\n\n{PLAN_WRAPPER}"
        assert "请按 8:2 配比" not in out
        # 无特殊要求:只剩包装行(nobase)
        out2 = agent._build_exam_special_requirements({
            "special_requirements": "",
            "interview_plan_context": {
                "title": "后端工程师面试方案", "content": "风险点：并发经验薄弱",
            },
        })
        assert out2 == PLAN_WRAPPER
        # 上下文命中但正文为空:不再强行注入规则句 → 走常规出题宿主(预期差异,
        # 见 docs/prompt-inventory.md T9 注记)
        out3 = agent._build_exam_special_requirements({
            "special_requirements": EXAM_SPECIAL,
            "interview_plan_context": {
                "title": "后端工程师面试方案", "content": "",
            },
        })
        assert out3 == EXAM_SPECIAL
        assert "面试方案" not in out3


# ---- 调用点:registry 命中绑对名字、按 registry 版本渲染 ----


class TestCallSiteRegistryHit:
    def _user(self, template: str, marker: str = "【v3】"):
        return [{"role": "user", "content": marker + template}]

    def test_context_wrap_and_suggestions_bind_global(self, monkeypatch):
        seen: list = []
        svc = make_llm_service(seen)
        calls = install_fakes(monkeypatch, {
            GLOBAL_CONTEXT_WRAP: _RegistryPrompt(version=3, prompt=self._user(
                GLOBAL_CONTEXT_WRAP_USER
            )),
            GLOBAL_SUGGESTIONS: _RegistryPrompt(version=2, prompt=self._user(
                GLOBAL_SUGGESTIONS_USER, marker="【v2】"
            )),
        })
        enable(monkeypatch, "global")
        asyncio.run(svc.generate_response(Q, context=CTX))
        assert seen[-1].endswith(
            "user\u0002【v3】" + fill(GLOBAL_CONTEXT_WRAP_USER, context=CTX, message=Q)
        )
        asyncio.run(svc.generate_suggestions(SUGG_QUERY, SUGG_CTX))
        assert seen[-1].startswith("user\u0002【v2】基于以下HR相关查询")
        # 只解析这三个名字(顺序由调用点内部决定,不钉):两宿主 + 一次默认 system;
        # generate_suggestions 不走默认 system,GLOBAL_SYSTEM 仅由 generate_response 贡献
        assert {n for n, _ in calls} == {GLOBAL_CONTEXT_WRAP, GLOBAL_SUGGESTIONS, GLOBAL_SYSTEM}
        assert len(calls) == 3 and all(a == "production" for _, a in calls)
        assert calls.count((GLOBAL_SYSTEM, "production")) == 1

    def test_intent_classify_binds_router_group(self, monkeypatch):
        seen: list = []
        svc = make_intent_service(seen)
        calls = install_fakes(monkeypatch, {
            ROUTER_INTENT_CLASSIFY: _RegistryPrompt(version=5, prompt=self._user(
                ROUTER_INTENT_CLASSIFY_USER, marker="【v5】"
            )),
        })
        enable(monkeypatch, "router")
        asyncio.run(svc.classify_intent_with_llm(Q))
        assert seen[-1].startswith("【v5】你是HR系统的路由分类器")
        assert calls == [(ROUTER_INTENT_CLASSIFY, "production")]

    def test_kb_and_docs_bind_their_own_groups(self, monkeypatch):
        kb_seen: list = []
        docs_seen: list = []
        install_fakes(monkeypatch, {
            KB_DOCUMENT_SELECT: _RegistryPrompt(version=2, prompt=[
                {"role": "system", "content": "【v2】" + KB_DOCUMENT_SELECT_SYSTEM},
                {"role": "user", "content": KB_DOCUMENT_SELECT_USER},
            ]),
            DOCS_SEMANTIC_SPLIT: _RegistryPrompt(version=4, prompt=[
                {"role": "system", "content": DOCS_SEMANTIC_SPLIT_SYSTEM},
                {"role": "user", "content": "【v4】" + DOCS_SEMANTIC_SPLIT_USER},
            ]),
        })
        enable(monkeypatch, "kb,docs")
        result = asyncio.run(make_kb_service(kb_seen).select_best_document(
            KB_QUESTION, KB_CANDIDATES))
        assert kb_seen[-1].startswith("system\u0002【v2】You are an expert selector")
        assert result == {"document_id": "d1", "confidence": 0.9}
        points = asyncio.run(make_semantic_service(docs_seen).get_semantic_split_points(
            SEM_CONTENT))
        assert "user\u0002【v4】# 任务" in docs_seen[-1]
        assert points == ["第一章 入职培训", "第二章 考勤制度"]

    def test_endpoint_exam_intent_binds_exam_group(self, monkeypatch):
        sink: list = []
        calls = install_fakes(monkeypatch, {
            EXAM_INTENT_PARSE: _RegistryPrompt(version=7, prompt=self._user(
                EXAM_INTENT_PARSE_USER, marker="【v7】"
            )),
        })
        enable(monkeypatch, "exam")
        query = call_exam_intent_endpoint(monkeypatch, sink)
        assert query.startswith("【v7】你是考试出题助手")
        assert EXAM_INTENT_TEXT in query
        assert calls == [(EXAM_INTENT_PARSE, "production")]

    def test_endpoint_parse_requirements_renders_registry_jd_host(self, monkeypatch):
        sink: list = []
        marked = JD_PARSE_REQUIREMENTS_USER.replace(
            "你是招聘需求解析器", "【v4】你是招聘需求解析器"
        )
        calls = install_fakes(monkeypatch, {
            JD_PARSE_REQUIREMENTS: _RegistryPrompt(
                version=4, prompt=self._user(marked, marker="")
            ),
        })
        enable(monkeypatch, "jd")
        query = call_parse_requirements_endpoint(monkeypatch, sink)
        assert query.startswith("【v4】你是招聘需求解析器")
        assert REQUIREMENTS_TEXT in query  # 端点无记忆:{{memory_section}} 空串
        assert calls == [(JD_PARSE_REQUIREMENTS, "production")]

    def test_endpoint_plan_renders_registry_interview_host(self, monkeypatch):
        sink: list = []
        calls = install_fakes(monkeypatch, {
            INTERVIEW_PLAN_QUERY: _RegistryPrompt(version=2, prompt=self._user(
                INTERVIEW_PLAN_QUERY_USER, marker="【v2】"
            )),
        })
        enable(monkeypatch, "interview")
        assert call_plan_endpoint(monkeypatch, sink) == "【v2】" + INTERVIEW_PLAN_QUERY_USER
        assert calls == [(INTERVIEW_PLAN_QUERY, "production")]


# ---- 分组回滚隔离:白名单按分组启用/停用 ----


class TestGroupRollbackIsolation:
    def test_kb_only_fetches_kb_and_leaves_docs_global_router_fallback(self, monkeypatch):
        """开 kb 单分组:正方向 kb 命中 registry(1 fetch),反方向 docs/global/router
        不在白名单 → 零 fetch、走兜底常量(渲染仍=事实源字节)。"""
        kb_seen, docs_seen = [], []
        calls = install_fakes(monkeypatch, {
            KB_DOCUMENT_SELECT: _RegistryPrompt(version=3, prompt=[
                {"role": "system", "content": "【v3】" + KB_DOCUMENT_SELECT_SYSTEM},
                {"role": "user", "content": KB_DOCUMENT_SELECT_USER},
            ]),
        })
        enable(monkeypatch, "kb")
        # 正方向:kb 组开 → 取数命中,送模型用 registry 版(带标记)
        asyncio.run(make_kb_service(kb_seen).select_best_document(
            KB_QUESTION, KB_CANDIDATES))
        assert kb_seen[-1].startswith("system\u0002【v3】You are an expert selector")
        # 反方向:其余三宿主所在分组未在场 → 兜底常量渲染(无标记),且零 fetch
        asyncio.run(make_semantic_service(docs_seen).get_semantic_split_points(SEM_CONTENT))
        asyncio.run(make_llm_service([]).generate_response(Q, context=CTX))
        asyncio.run(make_intent_service([]).classify_intent_with_llm(Q))
        assert docs_seen[-1].startswith(f"system\u0002{DOCS_SEMANTIC_SPLIT_SYSTEM}")
        assert calls == [(KB_DOCUMENT_SELECT, "production")]  # 仅 kb 一次取数

    def test_open_group_unreachable_falls_back_with_warning(self, monkeypatch, caplog):
        """kb 开但 registry 失联:WARNING + 兜底,选择行为不中断(ADR 0002)。"""
        kb_seen: list = []
        enable(monkeypatch, "kb")
        install_fakes(monkeypatch, {KB_DOCUMENT_SELECT: ConnectionError("server down")})
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            result = asyncio.run(make_kb_service(kb_seen).select_best_document(
                KB_QUESTION, KB_CANDIDATES))
        assert result == {"document_id": "d1", "confidence": 0.9}
        assert kb_seen[-1].startswith(f"system\u0002{KB_DOCUMENT_SELECT_SYSTEM}")
        assert any("Prompt registry 解析失败" in r.getMessage() for r in caplog.records)


# ---- 形状守卫:registry 版被改坏 → WARNING + 兜底重渲染 ----


class TestShapeGuards:
    def test_kb_dropped_slot_falls_back(self, monkeypatch, caplog):
        """registry 版删了 {{documents}}:双向槽位集守卫回退,候选数据不静默丢。"""
        kb_seen: list = []
        install_fakes(monkeypatch, {
            KB_DOCUMENT_SELECT: _RegistryPrompt(version=9, prompt=[
                {"role": "system", "content": KB_DOCUMENT_SELECT_SYSTEM},
                {"role": "user", "content": "Question: {{question}}\n\nDocuments: "},
            ]),
        })
        enable(monkeypatch, "kb")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            asyncio.run(make_kb_service(kb_seen).select_best_document(
                KB_QUESTION, KB_CANDIDATES))
        docs_json = json.dumps(
            [{"document_id": c["document_id"], "filename": c["filename"]}
             for c in KB_CANDIDATES], ensure_ascii=False,
        )
        assert kb_seen[-1].endswith(fill(
            KB_DOCUMENT_SELECT_USER, question=KB_QUESTION, documents=docs_json
        ))
        assert any("形状不符" in r.getMessage() and KB_DOCUMENT_SELECT in r.getMessage()
                   for r in caplog.records)

    def test_context_wrap_extra_message_shape_falls_back(self, monkeypatch, caplog):
        """registry 版包装宿主多出 system:单条 user 形状守卫回退。"""
        seen: list = []
        svc = make_llm_service(seen)
        install_fakes(monkeypatch, {
            GLOBAL_CONTEXT_WRAP: _RegistryPrompt(version=4, prompt=[
                {"role": "system", "content": "多余的一条"},
                {"role": "user", "content": GLOBAL_CONTEXT_WRAP_USER},
            ]),
        })
        enable(monkeypatch, "global")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            asyncio.run(svc.generate_response(Q, context=CTX))
        assert seen[-1].endswith("user\u0002" + fill(
            GLOBAL_CONTEXT_WRAP_USER, context=CTX, message=Q
        ))
        assert any("形状不符" in r.getMessage() for r in caplog.records)

    def test_docs_role_order_flip_falls_back(self, monkeypatch, caplog):
        """registry 版 docs 宿主角色序被换:roles 契约守卫回退。"""
        docs_seen: list = []
        install_fakes(monkeypatch, {
            DOCS_SEMANTIC_SPLIT: _RegistryPrompt(version=6, prompt=[
                {"role": "user", "content": DOCS_SEMANTIC_SPLIT_USER},
                {"role": "system", "content": DOCS_SEMANTIC_SPLIT_SYSTEM},
            ]),
        })
        enable(monkeypatch, "docs")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            asyncio.run(make_semantic_service(docs_seen).get_semantic_split_points(
                SEM_CONTENT))
        assert docs_seen[-1].startswith(f"system\u0002{DOCS_SEMANTIC_SPLIT_SYSTEM}")
        assert any("形状不符" in r.getMessage() for r in caplog.records)


# ---- AC1 收口:指令句式的唯一定义处与旧文案退出 ----


class TestStructuralLiterals:
    LEADS = [
        ("相关上下文: {{context}}", "app/prompts/catalog.py"),
        ("基于以下HR相关查询，建议5个用户可能想要询问的相关问题", "app/prompts/catalog.py"),
        ("你是HR系统的路由分类器。根据用户输入在以下意图中选择一个", "app/prompts/catalog.py"),
        ("You are an expert selector. Given a user question", "app/prompts/kb_docs.py"),
        ("你是一个文档结构分析助手。只输出用于 split 的分割点字符串", "app/prompts/kb_docs.py"),
        ("你是考试出题助手。请从以下中文需求中提取结构化字段", "app/prompts/exam.py"),
    ]

    def test_instruction_leads_have_single_home(self):
        hits = {}
        for d in ("app", "skills", "scripts"):
            for p in (BACKEND / d).rglob("*.py"):
                rel = p.relative_to(BACKEND).as_posix()
                try:
                    text = p.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                for lead, owner in self.LEADS:
                    if lead in text:
                        hits.setdefault(lead, set()).add(rel)
        for lead, owner in self.LEADS:
            assert hits.get(lead, set()) == {owner}, (
                f"句式 {lead!r} 应在且仅在 {owner},实际 {hits.get(lead)}"
            )

    def test_legacy_bypass_texts_gone(self):
        """T9 扫尾后:旧内联文案(含单花括号 f-string 形)不再出现在任何业务文件。"""
        gone = [
            "相关上下文: {context}",        # llm_service 双写点
            "你是一个招聘助手。请从以下中文需求中提取结构化字段",  # wf1 端点旧文案
            "请根据简历和JD要求生成面试方案",                      # wf4 端点旧文案
            "请按 8:2 配比生成笔试试卷",                            # core 规则句(归一删除)
        ]
        hits = {lead: set() for lead in gone}
        for d in ("app", "skills"):
            for p in (BACKEND / d).rglob("*.py"):
                rel = p.relative_to(BACKEND).as_posix()
                try:
                    text = p.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    continue
                for lead in gone:
                    if lead in text:
                        hits[lead].add(rel)
        for lead, found in hits.items():
            assert not found, f"旧文案 {lead!r} 已归一,不应再出现在 {found}"
