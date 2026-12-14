"""T8 试卷后台链 + 简历链 + 邮件草稿接线测试(Issue #9):七宿主 exam/resume/email。

与 T3/T5 同纪律(spec 测试决策):
- **调用点只断言解析行为与名字绑定**,期望字节由 catalog 事实源 + 数据块组装
  (不复制指令文案字面);白名单关闭态与迁移前逐字节一致的总判据在
  scripts/prompt_render_diff.py 的 `exam.*`/`resume.*`/`email_*` 键
  (基线捕获自未重构代码);真实 registry 开启态复核见
  scripts/test_langfuse_p2_prompts.py(回滚机制钉在本文件,操作面见
  docs/runbook-langfuse.md §四 三板斧;MLflow 时代 p8 演练脚本已随 Issue #21
  净退场删除,历史见 git);
- fake registry 替换 ``loader._fetch_from_registry``,全程不连真实 server;
- **AC2 钉住**:远程 scoring-criteria 存在时整体覆盖默认文案,该路径不触
  loader(零 registry 取数),缺失/异常才回落 `resume.evaluate_model` 宿主;
- **AC3 钉住**:SKILL.md 全文只经 ``{{skill_markdown}}`` 数据块槽注入——
  catalog 任何模板都不含技能文件正文(结构性断言,杜绝整卷进 registry);
- 补题宿主是 query 的**数据块装配**(``exam.repair_query`` 渲染成品再作为
  ``{{requirements}}`` 的一部分进出题宿主),链集成键同测。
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
    EMAIL_SKILL_DRAFT,
    EXAM_GENERATE_QUERY,
    EXAM_GENERATE_QUERY_WITH_PLAN,
    EXAM_GRADE_ANSWER,
    EXAM_REPAIR_QUERY,
    PROMPTS,
    RESUME_EVALUATE_MODEL,
    RESUME_JD_AUTO_MATCH,
)
from app.prompts.exam import (
    EXAM_GENERATE_QUERY_USER,
    EXAM_GENERATE_QUERY_WITH_PLAN_USER,
    EXAM_GRADE_ANSWER_USER,
    EXAM_REPAIR_QUERY_USER,
)
from app.prompts.fragments import MEMORY_HEADER
from app.prompts.loader import (
    SOURCE_FALLBACK,
    _RegistryPrompt,
    clear_prompt_cache,
    load_prompt,
)
from app.prompts.resume import RESUME_EVALUATE_MODEL_USER, RESUME_JD_AUTO_MATCH_USER
from app.prompts.skill_email import EMAIL_SKILL_DRAFT_USER, build_skill_email_draft_prompt

# ---- 样本数据(与 scripts/prompt_render_diff.py T8 节同输入) ----

SUBJECT = "前端开发"
TITLE = "前端笔试卷"
DESC = "考察基础与工程实践"
TYPES = ["single_choice", "multiple", "short_answer"]
COUNTS = {"single_choice": 4, "multiple_choice": 2, "short_answer": 2}
TOTAL = 100
SPECIAL = "重点考察 Vue 与性能优化"
PLAN_SPECIAL = "当前面试方案：追问并发短板；风险点：项目经历存疑"
GRADE_TEXT = "请说明 Vue3 响应式原理的主要设计思路，并指出与 Vue2 的关键差异。"
MSG = "写一封面试邀约邮件"
MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
SKILL_MD = "# hr-agent-email\n第一步：确认收件人与目的\n第二步：拟稿并等待确认"
JD_UUID = UUID("11111111-1111-1111-1111-111111111111")

BACKEND = Path(__file__).resolve().parents[1]
SKILL_MD_FILE = (BACKEND / "skills" / "hr-agent-email" / "SKILL.md").read_text(encoding="utf-8")


def fill(template: str, **kw) -> str:
    for k, v in kw.items():
        template = template.replace("{{%s}}" % k, str(v))
    return template


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """钉死配置与缓存:不继承本机 .env,T8 分组白名单默认关闭,零串扰。"""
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


# ---- 服务调用点桩(离线:不触库、不读文档、不连 Dify) ----


def make_exam_service(monkeypatch, queries: list):
    import app.services.exam_service as exs

    class _DocService:
        def __init__(self, db):
            pass

        async def get_by_id(self, file_id, user_id):
            raise RuntimeError("offline: 不读文档")

    class _NoDB:
        async def execute(self, *a, **k):
            raise RuntimeError("offline: 不触库")

    class _Dify:
        async def call_workflow_sync(self, workflow_type=None, query=None,
                                     conversation_id=None, additional_inputs=None):
            queries.append(query)
            return {"answer": "10"}

        async def call_workflow_stream(self, workflow_type=None, query=None,
                                       additional_inputs=None):
            queries.append(query)
            yield "x"

    monkeypatch.setattr(exs, "EnhancedDocumentService", _DocService)
    svc = object.__new__(exs.ExamService)
    svc.db = _NoDB()
    svc.dify_service = _Dify()
    return svc


def submit_for_grading(monkeypatch, queries: list, question_type, options, student_answer):
    import app.services.exam_service as exs

    q = SimpleNamespace(id=UUID("22222222-2222-2222-2222-222222222222"), order_index=1,
                        question_type=question_type, question_text=GRADE_TEXT,
                        options=options, correct_answer="A",
                        explanation="主要差异在依赖收集机制", score=10)
    exam = SimpleNamespace(id=UUID("33333333-3333-3333-3333-333333333333"), questions=[q],
                           title=TITLE, description=DESC, total_score=TOTAL, duration=60)

    class _GradeDB:
        def add(self, obj):
            pass

        async def commit(self):
            pass

        async def execute(self, *a, **k):
            return SimpleNamespace(scalar_one_or_none=lambda: exam)

    class _Dify:
        async def call_workflow_sync(self, workflow_type=None, query=None,
                                     conversation_id=None, additional_inputs=None):
            queries.append(query)
            return {"answer": "8"}

    svc = object.__new__(exs.ExamService)
    svc.db = _GradeDB()
    svc.dify_service = _Dify()
    return asyncio.run(svc.submit_exam(
        exam_id=str(exam.id), student_name="张三", department="研发部",
        answers={str(q.id): student_answer}, exam_content="{}",
    ))


def make_agent():
    from app.services.agent_service import AgentService

    agent = object.__new__(AgentService)
    agent.db = None
    return agent


class _FakeRepairSvc:
    """补题链里替代真 ExamService:记录 generate_exam 入参,返回一条补题。"""

    def _parse_exam_content(self, content):
        return [{"type": "单选题"}, {"type": "单选题"}]

    async def generate_exam(self, **kwargs):
        self.seen = kwargs
        return {"answer": "补题题干|单选题|选项A；选项B|A|10|解析一"}


REPAIR_EXAM = {
    "title": TITLE, "subject": SUBJECT, "total_score": TOTAL, "description": DESC,
    "knowledge_files": [{"id": "doc-1"}],
    "question_counts": {"single_choice": 3, "multiple_choice": 1, "short_answer": 1},
    "special_requirements": SPECIAL,
}
REPAIR_EXISTING = ("已生成题干A|单选题|选项A；选项B|A|10|解析A\n***\n"
                   "已生成题干B|单选题|选项C；选项D|C|10|解析B")


def make_resume_service(monkeypatch, seen: dict, jd_reply="未匹配"):
    import app.services.resume_evaluation_service as rmod

    class _LLM:
        async def generate_response(self, message=None, **kwargs):
            seen["message"] = message
            return jd_reply

    async def _fetch_jds(user_id):
        return [SimpleNamespace(id=JD_UUID, title="后端工程师",
                                requirements="Python/Go", skills="K8s")]

    svc = object.__new__(rmod.ResumeEvaluationService)
    svc.db = None
    svc.llm_service = _LLM()
    svc._fetch_jds = _fetch_jds
    return svc


RESUME_TEXT = "五年后端经验，主力 Python。\n" * 500  # 越过 8000 字截断线
JD_SUBJECT_LINE = "应聘 后端工程师 岗位"


# ---- 事实源模板:登记形状 + 槽位集 + 数据块不烘焙(AC3 模板侧) ----


class TestTemplateShapes:
    T8_NAMES = {
        EXAM_GENERATE_QUERY: ("app/prompts/exam.py", {"subject", "requirements"}),
        EXAM_GENERATE_QUERY_WITH_PLAN: ("app/prompts/exam.py",
                                        {"subject", "count_lines", "requirements"}),
        EXAM_REPAIR_QUERY: ("app/prompts/exam.py", {"base_requirements", "existing_content"}),
        EXAM_GRADE_ANSWER: ("app/prompts/exam.py", {
            "question_type", "question_content", "options_section",
            "correct_answer", "explanation", "max_score", "student_answer",
        }),
        RESUME_JD_AUTO_MATCH: ("app/prompts/resume.py", {"subject", "resume", "jd_list"}),
        RESUME_EVALUATE_MODEL: ("app/prompts/resume.py", set()),
        EMAIL_SKILL_DRAFT: ("app/prompts/skill_email.py",
                            {"skill_markdown", "memory_section", "message"}),
    }

    def test_names_registered_single_user_shape(self):
        """七宿主:名字两级、分组正确、均为单条 user message、事实源文件就位。"""
        for name, (source, slots) in self.T8_NAMES.items():
            assert name in PROMPTS
            assert loader.prompt_group(name) in {"exam", "resume", "email"}
            spec = PROMPTS[name]
            assert spec.source_path == source
            assert [m["role"] for m in spec.template] == ["user"]
            assert set(loader._declared_slots(spec.template)) == slots
            resolved = load_prompt(name)
            assert resolved.source == SOURCE_FALLBACK  # hermetic 关闭态直通

    def test_generate_hosts_no_branching(self):
        """两分支=两宿主(ADR 0003):常规模板无方案句式,方案模板不烘焙题数行。"""
        assert "面试方案" not in EXAM_GENERATE_QUERY_USER
        assert "本次共" not in EXAM_GENERATE_QUERY_WITH_PLAN_USER
        assert "{{count_lines}}" in EXAM_GENERATE_QUERY_WITH_PLAN_USER
        # 配置行是调用点序列化,模板只留 {{requirements}} 尾槽
        assert "试卷标题" not in EXAM_GENERATE_QUERY_USER
        assert "{{requirements}}" in EXAM_GENERATE_QUERY_USER

    def test_grade_options_section_adjacency(self):
        """选项行整段走块值:模板以 {{options_section}} 顶格接"标准答案"行。"""
        assert "{{options_section}}标准答案：{{correct_answer}}" in EXAM_GRADE_ANSWER_USER
        assert "选项：" not in EXAM_GRADE_ANSWER_USER.replace("{{options_section}}", "")

    def test_skill_md_not_baked_anywhere(self):
        """AC3(模板侧):SKILL.md 全文永远经 {{skill_markdown}} 槽注入——
        技能文件正文不出现在 catalog 任何模板里(整卷/整档不进 registry)。"""
        assert "{{skill_markdown}}" in EMAIL_SKILL_DRAFT_USER
        head = SKILL_MD_FILE[:120]
        assert head  # 技能文件存在才构成守卫
        for name, spec in PROMPTS.items():
            template = spec.template
            joined = ("".join(m["content"] for m in template)
                      if isinstance(template, list) else str(template))
            assert head not in joined, f"SKILL.md 正文被烘焙进了 {name}"

    def test_evaluate_model_static_zero_slot(self):
        """默认评分标准:零槽静态文本,JSON 示例单花括号原样保留。"""
        assert loader._declared_slots(PROMPTS[RESUME_EVALUATE_MODEL].template) == set()
        assert '"evaluation_metrics"' in RESUME_EVALUATE_MODEL_USER
        assert RESUME_EVALUATE_MODEL_USER.startswith("\n")
        assert RESUME_EVALUATE_MODEL_USER.endswith("        ")


# ---- 调用点:白名单关闭态 = 事实源组装,零网络 ----


class TestCallSiteOffWhitelist:
    def test_generate_plain_full_sample(self, monkeypatch):
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        calls = install_fakes(monkeypatch, {})
        asyncio.run(svc.generate_exam(
            title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-t8",
            description=DESC, question_types=TYPES, question_counts=COUNTS,
            knowledge_files=[{"id": "doc-1"}], special_requirements=SPECIAL, stream=False,
        ))
        requirements = "\n" + "\n".join([
            f"试卷标题：{TITLE}",
            f"试卷描述：{DESC}",
            "题目类型：单选题、多选题、简答题",
            "题目数量：单选题：4题, 多选题：2题, 简答题：2题",
            "必须严格生成合计 8 题，且每种题型数量必须与上面的配置完全一致；不得少题、多题或合并题目。",
            f"试卷总分：{TOTAL}",
            "请严格按照以下每题分值设置生成试卷：",
            "单选题每题分值（按题序）：8, 8, 8, 8",
            "多选题每题分值（按题序）：13, 13",
            "简答题每题分值（按题序）：21, 21",
            f"特殊要求：{SPECIAL}",
        ])
        assert queries[-1] == fill(EXAM_GENERATE_QUERY_USER, subject=SUBJECT, requirements=requirements)
        assert calls == []

    def test_generate_minimal_empty_requirements(self, monkeypatch):
        """无配置行:{{requirements}} 空串,整串以格式块收尾、无尾随换行。"""
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        calls = install_fakes(monkeypatch, {})
        asyncio.run(svc.generate_exam(
            title="", subject=SUBJECT, total_score=0, user_id="u-t8", stream=False,
            knowledge_files=[{"id": "doc-1"}],
        ))
        assert queries[-1] == fill(EXAM_GENERATE_QUERY_USER, subject=SUBJECT, requirements="")
        assert queries[-1].endswith("不要输出 Markdown 标题、编号列表或额外说明。")
        assert calls == []

    def test_generate_plan_branch_counts_and_nocount(self, monkeypatch):
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        calls = install_fakes(monkeypatch, {})
        asyncio.run(svc.generate_exam(
            title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-t8",
            question_counts=COUNTS, knowledge_files=[{"id": "doc-1"}],
            special_requirements=PLAN_SPECIAL, stream=False,
        ))
        # 配置行序列化留在调用点:标题、题量+严格合计、总分、分值、特殊要求
        requirements = "\n" + "\n".join([
            f"试卷标题：{TITLE}",
            "题目数量：单选题：4题, 多选题：2题, 简答题：2题",
            "必须严格生成合计 8 题，且每种题型数量必须与上面的配置完全一致；不得少题、多题或合并题目。",
            f"试卷总分：{TOTAL}",
            "请严格按照以下每题分值设置生成试卷：",
            "单选题每题分值（按题序）：8, 8, 8, 8",
            "多选题每题分值（按题序）：13, 13",
            "简答题每题分值（按题序）：21, 21",
            f"特殊要求：{PLAN_SPECIAL}",
        ])
        count_lines = "本次共 8 题，请生成约 6 道参考文档题、2 道面试方案导向题。\n"
        assert queries[-1] == fill(
            EXAM_GENERATE_QUERY_WITH_PLAN_USER,
            subject=SUBJECT, count_lines=count_lines, requirements=requirements,
        )
        assert "禁止把面试流程、面试安排、候选人评价原文直接改写成试题。\n本次共 8 题" in queries[-1]
        # 无题量配置:count_lines 空串,方案句与格式块直接相连
        asyncio.run(svc.generate_exam(
            title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-t8",
            knowledge_files=[{"id": "doc-1"}],
            special_requirements=PLAN_SPECIAL, stream=False,
        ))
        assert queries[-1] == fill(
            EXAM_GENERATE_QUERY_WITH_PLAN_USER,
            subject=SUBJECT, count_lines="",
            requirements="\n".join(["", f"试卷标题：{TITLE}", f"试卷总分：{TOTAL}",
                                    f"特殊要求：{PLAN_SPECIAL}"]),
        )
        assert queries[-1].endswith(f"特殊要求：{PLAN_SPECIAL}")
        assert calls == []

    def test_generate_stream_path_same_query(self, monkeypatch):
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        install_fakes(monkeypatch, {})

        async def _go():
            gen = await svc.generate_exam(
                title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-t8",
                question_counts=COUNTS, knowledge_files=[{"id": "doc-1"}], stream=True,
            )
            async for _ in gen:
                pass

        asyncio.run(_go())
        assert queries[-1] == fill(
            EXAM_GENERATE_QUERY_USER, subject=SUBJECT,
            requirements="\n" + "\n".join([
                f"试卷标题：{TITLE}", "题目数量：单选题：4题, 多选题：2题, 简答题：2题",
                "必须严格生成合计 8 题，且每种题型数量必须与上面的配置完全一致；不得少题、多题或合并题目。",
                f"试卷总分：{TOTAL}", "请严格按照以下每题分值设置生成试卷：",
                "单选题每题分值（按题序）：8, 8, 8, 8",
                "多选题每题分值（按题序）：13, 13",
                "简答题每题分值（按题序）：21, 21",
            ]),
        )

    def test_grade_query_with_and_without_options(self, monkeypatch):
        queries: list = []
        calls = install_fakes(monkeypatch, {})
        submit_for_grading(monkeypatch, queries, "简答题", None, "用了 Proxy，双向依赖")
        assert queries[-1] == fill(
            EXAM_GRADE_ANSWER_USER,
            question_type="简答题", question_content=GRADE_TEXT, options_section="",
            correct_answer="A", explanation="主要差异在依赖收集机制", max_score=10,
            student_answer="用了 Proxy，双向依赖",
        )
        queries.clear()
        submit_for_grading(monkeypatch, queries, "简答题", ["A: 甲", "B: 乙"], "甲")
        assert queries[-1] == fill(
            EXAM_GRADE_ANSWER_USER,
            question_type="简答题", question_content=GRADE_TEXT,
            options_section=f"选项：{['A: 甲', 'B: 乙']}\n",
            correct_answer="A", explanation="主要差异在依赖收集机制", max_score=10,
            student_answer="甲",
        )
        assert calls == []

    def test_choice_question_bypasses_llm_grading(self, monkeypatch):
        """迁移前语义保留:选择题直接比答案,不调 Dify 阅卷。"""
        queries: list = []
        install_fakes(monkeypatch, {})
        result = submit_for_grading(
            monkeypatch, queries, "单选题",
            [{"id": "A", "text": "甲"}, {"id": "B", "text": "乙"}], "A",
        )
        assert queries == []
        assert result["total_actual_score"] == 10

    def test_repair_requirements_bytes_direct(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        agent = make_agent()
        expected = fill(EXAM_REPAIR_QUERY_USER, base_requirements=f"{SPECIAL}\n",
                        existing_content=REPAIR_EXISTING).strip()
        assert agent._build_exam_repair_requirements(SPECIAL, REPAIR_EXISTING) == expected
        # 清洗后为空("无"):无前导换行
        assert agent._build_exam_repair_requirements(
            " 无 ", REPAIR_EXISTING
        ) == fill(EXAM_REPAIR_QUERY_USER, base_requirements="",
                  existing_content=REPAIR_EXISTING).strip()
        # 尾部空白被收尾 strip 收掉(与迁移前 join+strip 一致)
        assert not agent._build_exam_repair_requirements(None, REPAIR_EXISTING + "\n\n").endswith("\n")
        assert calls == []

    def test_repair_chain_flows_into_generate_kwargs(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        agent = make_agent()
        svc = _FakeRepairSvc()
        asyncio.run(agent._generate_missing_exam_questions(
            svc, dict(REPAIR_EXAM), REPAIR_EXISTING, UUID("44444444-4444-4444-4444-444444444444"), None,
        ))
        assert svc.seen["special_requirements"] == fill(
            EXAM_REPAIR_QUERY_USER, base_requirements=f"{SPECIAL}\n",
            existing_content=REPAIR_EXISTING,
        ).strip()
        assert svc.seen["question_counts"] == {"single_choice": 1, "multiple_choice": 1, "short_answer": 1}
        assert svc.seen["title"] == f"{TITLE}补题"
        assert calls == []

    def test_jd_match_llm_input_bytes(self, monkeypatch):
        seen: dict = {}
        calls = install_fakes(monkeypatch, {})
        svc = make_resume_service(monkeypatch, seen)
        jd_list = json.dumps(
            [{"id": str(JD_UUID), "title": "后端工程师"}], ensure_ascii=False
        )[:12000]
        asyncio.run(svc._match_best_jd(JD_SUBJECT_LINE, RESUME_TEXT, str(UUID(int=7))))
        assert seen["message"] == fill(
            RESUME_JD_AUTO_MATCH_USER, subject=JD_SUBJECT_LINE,
            resume=RESUME_TEXT[:8000], jd_list=jd_list,
        ) + "\n\n "  # 尾部遗留空白拼接在调用点,不进模板
        assert calls == []

    def test_default_evaluation_model_bytes(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        svc = make_resume_service(monkeypatch, {})
        assert svc._get_default_evaluation_model() == RESUME_EVALUATE_MODEL_USER
        assert calls == []

    def test_email_builder_bytes(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        assert build_skill_email_draft_prompt(MSG, MEM, SKILL_MD) == fill(
            EMAIL_SKILL_DRAFT_USER, skill_markdown=SKILL_MD,
            memory_section=f"{MEMORY_HEADER}\n{MEM}\n", message=MSG,
        )
        assert build_skill_email_draft_prompt(MSG, "", SKILL_MD) == fill(
            EMAIL_SKILL_DRAFT_USER, skill_markdown=SKILL_MD,
            memory_section="", message=MSG,
        )
        assert calls == []

    def test_email_skill_chain_runs_draft_phase(self, monkeypatch):
        """AC3(链侧):skill 脚本 run_draft_phase 的 prompt = 宿主模板 + SKILL.md 数据块。"""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "email_workflow_t8", BACKEND / "skills" / "hr-agent-email" / "scripts" / "email_workflow.py"
        )
        ew = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ew)
        seen: dict = {}

        class _LLM:
            async def generate_response(self, prompt):
                seen["prompt"] = prompt
                return "主题：T\n正文：B"

        calls = install_fakes(monkeypatch, {})
        asyncio.run(ew.run_draft_phase({
            "llm_service": _LLM(), "message": MSG, "memory_context": MEM,
            "skill_markdown": SKILL_MD, "confirmation_action": "send_email",
        }))
        assert seen["prompt"] == build_skill_email_draft_prompt(MSG, MEM, SKILL_MD)
        assert SKILL_MD in seen["prompt"]  # 数据块注入,不是烘焙
        assert calls == []


# ---- 调用点:registry 命中绑对名字、按 registry 版本渲染 ----


class TestCallSiteRegistryHit:
    def _single_user(self, template: str):
        return [{"role": "user", "content": template}]

    def test_plain_branch_binds_generate_query(self, monkeypatch):
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        marked = EXAM_GENERATE_QUERY_USER.replace("请基于以下文档内容生成一份", "【v3】请基于以下文档内容生成一份")
        calls = install_fakes(monkeypatch, {
            EXAM_GENERATE_QUERY: _RegistryPrompt(version=3, prompt=self._single_user(marked)),
        })
        enable(monkeypatch, "exam")
        asyncio.run(svc.generate_exam(
            title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-t8",
            knowledge_files=[{"id": "doc-1"}], stream=False,
        ))
        assert queries[-1].startswith("【v3】")
        assert calls == [(EXAM_GENERATE_QUERY, "production")]

    def test_plan_branch_binds_plan_query(self, monkeypatch):
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        marked = EXAM_GENERATE_QUERY_WITH_PLAN_USER.replace("请基于下方【参考文档】", "【v8】请基于下方【参考文档】")
        calls = install_fakes(monkeypatch, {
            EXAM_GENERATE_QUERY_WITH_PLAN: _RegistryPrompt(version=8, prompt=self._single_user(marked)),
        })
        enable(monkeypatch, "exam")
        asyncio.run(svc.generate_exam(
            title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-t8",
            knowledge_files=[{"id": "doc-1"}], special_requirements=PLAN_SPECIAL, stream=False,
        ))
        assert queries[-1].startswith("【v8】")
        assert calls == [(EXAM_GENERATE_QUERY_WITH_PLAN, "production")]

    def test_grade_and_repair_bind_their_names(self, monkeypatch):
        queries: list = []
        marked = EXAM_GRADE_ANSWER_USER.replace("请对以下试题进行评分", "【v4】请对以下试题进行评分")
        calls = install_fakes(monkeypatch, {
            EXAM_GRADE_ANSWER: _RegistryPrompt(version=4, prompt=self._single_user(marked)),
            EXAM_REPAIR_QUERY: _RegistryPrompt(version=2, prompt=self._single_user(
                EXAM_REPAIR_QUERY_USER.replace("这是补题请求", "【v2】这是补题请求")
            )),
        })
        enable(monkeypatch, "exam")
        submit_for_grading(monkeypatch, queries, "简答题", None, "答")
        assert queries[-1].startswith("【v4】")
        agent = make_agent()
        out = agent._build_exam_repair_requirements(SPECIAL, REPAIR_EXISTING)
        assert out.startswith("【v2】这是补题请求") or f"{SPECIAL}\n【v2】这是补题请求" in out
        assert calls == [(EXAM_GRADE_ANSWER, "production"), (EXAM_REPAIR_QUERY, "production")]

    def test_email_builder_uses_registry_version(self, monkeypatch):
        marked = EMAIL_SKILL_DRAFT_USER.replace("你是专业 HR", "【v2】你是专业 HR")
        calls = install_fakes(monkeypatch, {
            EMAIL_SKILL_DRAFT: _RegistryPrompt(version=2, prompt=self._single_user(marked)),
        })
        enable(monkeypatch, "email")
        prompt = build_skill_email_draft_prompt(MSG, MEM, SKILL_MD)
        assert "【v2】你是专业 HR" in prompt
        assert SKILL_MD in prompt and MEM in prompt  # 数据块仍由调用方注入
        assert calls == [(EMAIL_SKILL_DRAFT, "production")]

    def test_resume_names_resolve_by_registry(self, monkeypatch):
        seen: dict = {}
        marked = RESUME_JD_AUTO_MATCH_USER.replace("你是一个职位匹配助手。", "【v5】你是一个职位匹配助手。")
        calls = install_fakes(monkeypatch, {
            RESUME_JD_AUTO_MATCH: _RegistryPrompt(version=5, prompt=self._single_user(marked)),
            RESUME_EVALUATE_MODEL: _RegistryPrompt(version=1, prompt=self._single_user(
                RESUME_EVALUATE_MODEL_USER.replace("请提取简历中的以下信息", "【v1】请提取简历中的以下信息")
            )),
        })
        enable(monkeypatch, "resume")
        svc = make_resume_service(monkeypatch, seen)
        asyncio.run(svc._match_best_jd(JD_SUBJECT_LINE, "简历正文", str(UUID(int=7))))
        assert seen["message"].startswith("【v5】")
        assert "【v1】请提取简历中的以下信息" in svc._get_default_evaluation_model()
        assert calls == [(RESUME_JD_AUTO_MATCH, "production"),
                         (RESUME_EVALUATE_MODEL, "production")]


# ---- 分组回滚隔离:白名单按分组启用/停用 ----


class TestGroupRollbackIsolation:
    def test_exam_only_does_not_touch_email_resume(self, monkeypatch):
        calls = install_fakes(monkeypatch, {})
        seen: dict = {}
        svc = make_resume_service(monkeypatch, seen)
        enable(monkeypatch, "exam")
        build_skill_email_draft_prompt(MSG, MEM, SKILL_MD)
        svc._get_default_evaluation_model()
        assert calls == []

    def test_email_only_does_not_touch_exam(self, monkeypatch):
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        calls = install_fakes(monkeypatch, {})
        enable(monkeypatch, "email")
        asyncio.run(svc.generate_exam(
            title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-t8",
            knowledge_files=[{"id": "doc-1"}], stream=False,
        ))
        assert queries[-1] == build_output_of_off_whitelist_generate()
        assert calls == []

    def test_whitelist_full_open_falls_back_on_unreachable(self, monkeypatch, caplog):
        """整组开但 registry 失联:WARNING + 兜底,请求不中断(ADR 0002 纪律)。"""
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        enable(monkeypatch, "exam,resume,email")
        install_fakes(monkeypatch, {
            n: ConnectionError("server down")
            for n in (EXAM_GENERATE_QUERY, EXAM_GENERATE_QUERY_WITH_PLAN,
                      EXAM_REPAIR_QUERY, EXAM_GRADE_ANSWER,
                      RESUME_JD_AUTO_MATCH, RESUME_EVALUATE_MODEL, EMAIL_SKILL_DRAFT)
        })
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            prompt = build_skill_email_draft_prompt(MSG, "", SKILL_MD)
        assert prompt == fill(EMAIL_SKILL_DRAFT_USER, skill_markdown=SKILL_MD,
                              memory_section="", message=MSG)
        assert any("Prompt registry 解析失败" in r.getMessage() for r in caplog.records)


def build_output_of_off_whitelist_generate():
    return fill(
        EXAM_GENERATE_QUERY_USER, subject=SUBJECT,
        requirements="\n" + "\n".join([f"试卷标题：{TITLE}", f"试卷总分：{TOTAL}"]),
    )


# ---- 形状守卫:registry 版被改坏 → WARNING + 兜底重渲染 ----


class TestShapeGuards:
    def _user(self, template: str):
        return [{"role": "user", "content": template}]

    def test_missing_slot_falls_back(self, monkeypatch, caplog):
        """registry 版删了 {{requirements}} 槽:双向槽位集守卫回退,配置数据不静默丢。"""
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        truncated = EXAM_GENERATE_QUERY_USER.replace("{{requirements}}", "")
        install_fakes(monkeypatch, {
            EXAM_GENERATE_QUERY: _RegistryPrompt(version=9, prompt=self._user(truncated)),
        })
        enable(monkeypatch, "exam")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            asyncio.run(svc.generate_exam(
                title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-t8",
                knowledge_files=[{"id": "doc-1"}], stream=False,
            ))
        assert queries[-1] == build_output_of_off_whitelist_generate()
        assert any("形状不符" in r.getMessage() and EXAM_GENERATE_QUERY in r.getMessage()
                   for r in caplog.records)

    def test_extra_message_shape_falls_back(self, monkeypatch, caplog):
        """registry 版邮件宿主多出 system 消息:单条 user 形状守卫回退。"""
        install_fakes(monkeypatch, {
            EMAIL_SKILL_DRAFT: _RegistryPrompt(version=4, prompt=[
                {"role": "system", "content": "多余的一条"},
                {"role": "user", "content": EMAIL_SKILL_DRAFT_USER},
            ]),
        })
        enable(monkeypatch, "email")
        with caplog.at_level(logging.WARNING, logger="app.prompts.loader"):
            prompt = build_skill_email_draft_prompt(MSG, "", SKILL_MD)
        assert prompt == fill(EMAIL_SKILL_DRAFT_USER, skill_markdown=SKILL_MD,
                              memory_section="", message=MSG)
        assert any("形状不符" in r.getMessage() for r in caplog.records)

    def test_registry_data_with_braces_survives(self, monkeypatch):
        """数据块含 {{...}} 字面(试卷解析自用户文档):单遍替换不回扫,原样送出不炸。"""
        queries: list = []
        svc = make_exam_service(monkeypatch, queries)
        calls = install_fakes(monkeypatch, {})
        asyncio.run(svc.generate_exam(
            title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-t8",
            knowledge_files=[{"id": "doc-1"}],
            special_requirements="答案含槽位字面：{{not_a_slot}} 与 {single}",
            stream=False,
        ))
        assert "{{not_a_slot}}" in queries[-1]
        assert calls == []


# ---- AC2:远程评分标准覆盖逻辑原样保留 ----


class TestRemoteCriteriaOverride:
    def _run(self, monkeypatch, handle_result, raise_exc=False, groups=""):
        import app.services.resume_evaluation_service as rmod

        class _Resp:
            status_code = 200

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None, timeout=None):
                if raise_exc:
                    raise rmod.httpx.ConnectError("remote down")
                return _Resp()

        monkeypatch.setattr(rmod.httpx, "AsyncClient", lambda *a, **k: _Client())
        monkeypatch.setattr(rmod.remote_service_client, "base_url", "http://remote.test/api/v1")
        monkeypatch.setattr(rmod.remote_service_client, "_get_headers", lambda: {})
        monkeypatch.setattr(rmod.remote_service_client, "timeout", 5)
        monkeypatch.setattr(rmod.remote_service_client, "_handle_response", lambda resp: handle_result)
        if groups:
            enable(monkeypatch, groups)
        calls = install_fakes(monkeypatch, {})
        svc = object.__new__(rmod.ResumeEvaluationService)
        svc.db = None
        model = asyncio.run(svc._get_evaluation_model(UUID(int=9)))
        return model, calls

    def test_remote_content_wins_without_touching_registry(self, monkeypatch):
        """AC2 核心:远程标准存在 → 原样返回,loader 零调用(覆盖逻辑不经过 registry)。"""
        remote = "远程评分标准正文：学历20分、技能40分……"
        model, calls = self._run(monkeypatch, {"content": remote}, groups="resume")
        assert model == remote
        assert calls == []

    def test_empty_remote_content_falls_to_default_host(self, monkeypatch):
        model, calls = self._run(monkeypatch, {"content": ""}, groups="resume")
        assert model == RESUME_EVALUATE_MODEL_USER
        assert calls == [(RESUME_EVALUATE_MODEL, "production")]

    def test_missing_content_key_falls_to_default(self, monkeypatch):
        model, calls = self._run(monkeypatch, None)
        assert model == RESUME_EVALUATE_MODEL_USER
        assert calls == []  # 白名单关闭态兜底直通

    def test_remote_exception_falls_to_default(self, monkeypatch):
        model, calls = self._run(monkeypatch, None, raise_exc=True)
        assert model == RESUME_EVALUATE_MODEL_USER
        assert calls == []


# ---- 结构性防回潮:指令句式的唯一定义处 ----


class TestStructuralLiterals:
    LEADS = [
        ("请对以下试题进行评分，仅返回该题的得分", "app/prompts/exam.py"),
        ("这是补题请求。只生成缺失题目", "app/prompts/exam.py"),
        ("请基于以下文档内容生成一份", "app/prompts/exam.py"),
        ("请基于下方【参考文档】生成一份", "app/prompts/exam.py"),
        ("你是一个职位匹配助手。", "app/prompts/resume.py"),
        ("请根据以下职位要求对简历进行评价", "app/prompts/resume.py"),
        ("请先遵循下面的 SKILL.md 工作流", "app/prompts/skill_email.py"),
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
