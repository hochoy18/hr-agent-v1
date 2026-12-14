"""prompt 渲染文本 golden diff 工具(Phase 0 收口判据,AC"高风险链路一次性 diff"的复现工具)。

用法(在 backend/ 目录下):
    python scripts/prompt_render_diff.py capture before.json   # 改动前(或基线 checkout)
    python scripts/prompt_render_diff.py capture after.json    # 改动后
    python scripts/prompt_render_diff.py diff before.json after.json

capture 走"当前代码"渲染同一组调用点(相同样例输入):global.system(LLMService 默认
system)、router.react_decision 的 system/human 往返(routing_agent._react_roundtrip
接缝)、记忆块/邮件草稿/JD 与评分 query/两个 REST 端点的 Dify query、rag 分组四段
(rag_service 的 _kb_routing_prompt/_query_enhance_messages/_kb_answer_messages/
_general_chat_messages 四接缝,T4)、interview 分组三宿主七键
(interview_service 的 speaker_role_messages/qa_judge_messages/analysis_messages 三
接缝,含 analysis 配对失败兜底变体)与 judge.dify_eval 的 system(dify_eval_judge
._messages,T5)。
diff 输出哪些键字节一致、哪些变了。T2 接入加载器后(白名单默认关闭),
`global.system` 键必须保持字节不变;T3 接入 router/chat/fragments 后,含
`router.react_decision.*` 在内的全部键同判据(白名单关闭态字节不变;开启态在真实
registry 上复核,见文末注记);T4 同判据覆盖
`rag.*`(开启态复核见文末注记);T5 同判据覆盖
`interview.*`/`judge.*` 八键(迁移前基线捕获自未重构代码,开启态复核见
文末注记);T8 同判据覆盖 `exam.*`/`resume.*` 十一键
与邮件草稿链键(generate_exam/submit_exam/补题装配/_match_best_jd/默认评分标准
均走公开入口捕获,基线捕获自未重构代码,开启态复核见文末注记);T7 同判据覆盖
`editing.*`/`resources.*`/`jd.*`/`interview.*` 十二键(编辑链四宿主、删除解析、
需求提取、候选解析两变体、面试计划 query 均走公开入口 + 记录型假 LLM 捕获,
jd/criteria 两个生成 query 复用既有 resources._build_* 与 endpoint.* 键,基线捕获自
未重构代码,开启态复核见文末注记);T9 同判据覆盖
`global.context_wrap`/`global.suggestions`/`router.intent_classify`/`kb.document_select`/
`docs.semantic_split`/`endpoint.papers-parse-intent.query`/`exam.special_requirements.*`
等旁路扫尾键(llm_service/intent_service/kb_selection/enhanced_document 与三个端点均走
公开入口 + 记录型假客户端捕获;唯三归一键 `endpoint.parse-requirements.query`、
`endpoint.generate-interview-plan.query`、`exam.special_requirements.context*` 的变化
对应 docs/prompt-inventory.md 的 T9 取舍记录,其余键白名单关闭态须字节不变;开启态复核
见文末注记。#38 起 `endpoint.parse-requirements.query` 与 `jd.parse_requirements.*`
的捕获接缝从 Dify query 改为 requirement_parser 出口(service→LLMClient payload /
legacy 假 LLM)——prompt 仍在宿主 builder 单点渲染,键值字节不变,接线差异见
docs/prompt-inventory.md #38 节)。
文末注记:T3–T10 各链开启态的 live 复核,原由 scripts/ 下 MLflow 时代的
p3–p10 链演练脚本承担,已随 Issue #21 净退场删除(历史见 git);Langfuse 时代的
等价验收面 = scripts/test_langfuse_p2_prompts.py(registry 三态/pin A/B/失联回退)
+ scripts/test_langfuse_live_chains.py(chat/jd 链 live trace)
+ scripts/test_langfuse_p1.py(rag 链)。
Phase 0 结论(2026-12-04,commit 664fbe2):13 键中 7 键字节一致——面试/编辑链的
core._format_memory_for_prompt 及 resources 两个 query builder 在内;6 键变化全部
对应 docs/prompt-inventory.md 的取舍记录,无第三类差异。
"""
from __future__ import annotations

import asyncio
import difflib
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
MSG = "写一封面试邀约邮件"
SKILL_MD = "SKILL.md 工作流正文"
JD_CONTENT = "岗位：后端工程师\n职责：…\n要求：…"
RAG_Q = "新员工入职一年有几天年假?"
# 含一条非 user/assistant 历史:钉住两条组装语义——生成链跳过、改写链经
# MessagesPlaceholder 转 SystemMessage(迁移前后必须同形状)
RAG_HISTORY = [
    {"role": "user", "content": "公司假期政策是什么"},
    {"role": "system", "content": "此条仅改写链可见"},
    {"role": "assistant", "content": "有年假和调休"},
]
RAG_DOCS_TEXT = ["年假：入职满一年享有5天年假", "调休：加班可按1:1折算调休"]

# T8 试卷/阅卷/补题 + JD 匹配样本输入(迁移前后同一脚本逐字复用)
EXAM_SUBJECT = "前端开发"
EXAM_TITLE = "前端笔试卷"
EXAM_DESC = "考察基础与工程实践"
EXAM_TYPES = ["single_choice", "multiple", "short_answer"]
EXAM_COUNTS = {"single_choice": 4, "multiple_choice": 2, "short_answer": 2}
EXAM_TOTAL = 100
EXAM_SPECIAL = "重点考察 Vue 与性能优化"
EXAM_PLAN_SPECIAL = "当前面试方案：追问并发短板；风险点：项目经历存疑"
EXAM_GRADE_TEXT = "请说明 Vue3 响应式原理的主要设计思路，并指出与 Vue2 的关键差异。"

# T7 编辑/资源链样本输入(迁移前后同一脚本逐字复用)
EDIT_JD_MSG = "把上次那个后端工程师 JD 的薪资改成 35-60K，地点改为长沙"
EDIT_CRITERIA_MSG = "评分标准里项目经验占比调到 40%"
REWRITE_INSTRUCTIONS = "把薪资改成 35-60K，并补充 K8s 技能要求"
DELETE_MSG = "删掉刚才生成的后端工程师 JD"
REQUIREMENTS_TEXT = "招一名杭州后端工程师，3年以上经验，本科，30-50K，会Python和Go"
RESOLVE_MSG = "给张三生成面试计划"

# T9 旁路扫尾样本输入(迁移前后同一脚本逐字复用)
CTX = "年假制度：入职满一年 5 天"
SUGG_QUERY = "年假怎么算"
SUGG_CTX = "公司考勤制度文档"
INTENT_Q = "帮我把这份简历打个分"
KB_QUESTION = "年假怎么算"
KB_CANDIDATES = [
    {"document_id": "d1", "filename": "考勤制度.pdf", "knowledge_base_id": "kb1"},
    {"document_id": "d2", "filename": "岗位说明书.docx", "knowledge_base_id": None},
]
SEM_CONTENT = "第一章 入职培训\n正文甲。\n第二章 考勤制度\n正文乙。"
SEM_POINTS = "第一章 入职培训~~第二章 考勤制度"
EXAM_INTENT_TEXT = "生成一份 Java 基础试卷，总分100，时长90分钟，单选题10道"
EXAM_CTX_PLAN = {
    "special_requirements": EXAM_SPECIAL,
    "interview_plan_context": {"title": "后端工程师面试方案", "content": "风险点：并发经验薄弱"},
}
EXAM_CTX_PLAN_NOBASE = {**EXAM_CTX_PLAN, "special_requirements": ""}
EXAM_CTX_PLAN_EMPTY = {
    "special_requirements": EXAM_SPECIAL,
    "interview_plan_context": {"title": "后端工程师面试方案", "content": ""},
}
EXAM_CTX_NONE = {"special_requirements": EXAM_SPECIAL}


def capture() -> dict:
    from app.agent.chains.core import _AgentServiceCoreMixin
    from app.agent.chains.resources import _AgentServiceResourcesMixin

    golden: dict = {}
    core = object.__new__(_AgentServiceCoreMixin)
    res = object.__new__(_AgentServiceResourcesMixin)

    # global.system:所有 generate/stream_response 的默认 system(T2 接 loader 后须字节不变)
    from app.services.llm_service import LLMService

    golden["global.system"] = LLMService().system_prompt

    golden["core._format_memory_for_prompt"] = core._format_memory_for_prompt(MEM)
    golden["core._format_memory_for_prompt(empty)"] = core._format_memory_for_prompt("")
    golden["core._build_memory_augmented_prompt"] = core._build_memory_augmented_prompt(MSG, MEM)
    golden["core._build_memory_augmented_prompt(empty)"] = core._build_memory_augmented_prompt(MSG, "")

    # router.react_decision:观察型 ReAct 路由的 system+human 往返(T3 接 loader 后须字节不变)
    from app.agent import routing_agent as ra

    sample_registry = {
        "jd_generate": SimpleNamespace(
            name="generate_jd", description="按需求生成岗位JD与评分标准", prerequisites=["需求描述"]
        ),
        "resource_delete": SimpleNamespace(
            name="delete_resource", description="删除已生成资源", prerequisites=["目标资源"]
        ),
    }
    svc_stub = SimpleNamespace(tool_registry=sample_registry, _graph_artifacts=[1, 2])
    router_system, router_human = ra._react_roundtrip(
        svc_stub, ["chat", "jd_generate", "resource_delete"], MSG,
        [{"name": "resume.pdf", "extension": "pdf"}],
    )
    golden["router.react_decision.system"] = router_system
    golden["router.react_decision.human"] = router_human

    # rag 分组四段(T4):送模型消息序列整体入键(role+序+内容字节全钉),
    # rag_service 四接缝接 loader 后须字节不变
    from langchain_core.documents import Document as LCDoc

    from app.services.rag_service import RAGService

    rag = object.__new__(RAGService)  # 接缝是纯渲染,不需要 __init__ 的 LLM/存储
    docs = [LCDoc(page_content=t, metadata={"document_id": f"d{i}", "chunk_index": 0})
            for i, t in enumerate(RAG_DOCS_TEXT)]

    def msg_seq(messages) -> str:
        return "\u0001".join(f"{m.type}\u0002{m.content}" for m in messages)

    golden["rag.kb_routing.prompt"] = rag._kb_routing_prompt(RAG_Q)
    golden["rag.query_enhance.messages"] = msg_seq(rag._query_enhance_messages(RAG_Q, RAG_HISTORY))
    golden["rag.answer.messages"] = msg_seq(rag._kb_answer_messages(docs, RAG_HISTORY, RAG_Q))
    golden["rag.general_answer.messages"] = msg_seq(rag._general_chat_messages(RAG_HISTORY, RAG_Q))

    # 面试链三宿主 + 评估裁判(T5):interview_service 的 speaker_role_messages/
    # qa_judge_messages/analysis_messages 接缝、dify_eval_judge._messages 的 system,
    # 接 loader 后白名单关闭态须字节不变(样本输入与迁移前捕获脚本逐字相同,
    # 含 analysis 的配对失败兜底变体)
    from app.services.interview_service import (
        analysis_messages,
        qa_judge_messages,
        speaker_role_messages,
    )
    from app.services.qa_pairing import QAPair

    dify_dir = str(BACKEND / "tests" / "dify_deepeval")
    if dify_dir not in sys.path:  # tests/ 非包,按 conftest 同款路径注入
        sys.path.insert(0, dify_dir)
    from dify_eval_judge import QwenJudgeModel

    t5_pairs = [
        QAPair(index=0, question="请做个自我介绍。", answer="我在上一家公司负责订单系统,处理量日均十万单。",
               question_turns=[0], answer_turns=[1], question_speakers=["面试官A"], answer_speaker="张三"),
        QAPair(index=1, question="并发量多少?", answer="", question_turns=[2], answer_turns=[],
               question_speakers=["面试官A"], answer_speaker=""),
        QAPair(index=2, question="为什么换工作?", answer="想转向更偏架构的岗位。", question_turns=[3, 4],
               answer_turns=[5], question_speakers=["面试官A", "面试官B"], answer_speaker="张三"),
    ]
    t5_qa = [
        {"question": "请做个自我介绍。", "answer": "我在上一家公司负责订单系统。", "verdict": "完全切题",
         "substance": "data", "followup": "deep", "note": "给出了模块与量级。"},
        {"question": "并发量多少?", "answer": "", "verdict": "未作答", "substance": "",
         "followup": "none", "note": "候选人没有回应。"},
        {"question": "为什么换工作?", "answer": "想转向更偏架构的岗位。", "verdict": "部分切题",
         "substance": "claim", "followup": "shallow", "note": "只给动机没给依据。"},
        {"question": "订单系统怎么拆的?", "answer": "按业务域拆了四个服务。", "verdict": "完全切题",
         "substance": "data", "followup": "none", "note": "给出了拆分口径。"},
    ]
    t5_unprompted = [SimpleNamespace(speaker="张三", text="我先介绍一下自己。\n五年后端经验。")]
    t5_interview = SimpleNamespace(candidate_name="张三", candidate_position="后端工程师",
                                   transcript="面试官A: 开始\n张三: 好的")
    t5_dialogue = SimpleNamespace(text="面试官A(00:00:01): 开始\n张三(00:00:05): 好的",
                                  candidate_speaker="张三")
    t5_roster = "- 张三（12 段,3400 字）\n- 面试官A（15 段,5100 字）"
    t5_sample = "张三(00:00:05): 好的\n面试官A(00:00:10): 介绍下你的项目"

    sr_sys, sr_user = speaker_role_messages("张三", "后端工程师", t5_roster, t5_sample)
    golden["interview.speaker_role.system"] = sr_sys
    golden["interview.speaker_role.user"] = sr_user
    qj_sys, qj_user = qa_judge_messages(t5_pairs, "张三")
    golden["interview.qa_judge.system"] = qj_sys
    golden["interview.qa_judge.user"] = qj_user
    an_sys, an_user, _ = analysis_messages(t5_interview, None, t5_dialogue, t5_qa, t5_unprompted)
    golden["interview.analysis.system"] = an_sys
    golden["interview.analysis.user"] = an_user
    _, an_fallback, _ = analysis_messages(t5_interview, None, t5_dialogue, None, None)
    golden["interview.analysis.user(fallback)"] = an_fallback
    golden["judge.dify_eval.system"] = QwenJudgeModel._messages("GEval 模板正文")[0]["content"]

    from app.prompts.skill_email import build_skill_email_draft_prompt

    golden["email_draft_builder"] = build_skill_email_draft_prompt(MSG, MEM, SKILL_MD)
    golden["email_draft_builder(nomem)"] = build_skill_email_draft_prompt(MSG, "", SKILL_MD)

    parsed = {
        "job_title": "后端工程师",
        "department": "研发部",
        "location": "杭州",
        "salary": "30-50K",
        "experience": "3年+",
        "education": "本科",
        "skills": ["Python", "Go"],
    }
    golden["resources._build_jd_query"] = res._build_jd_query("招一名后端工程师", parsed)
    golden["resources._build_scoring_criteria_query"] = res._build_scoring_criteria_query(JD_CONTENT)

    # 编辑链/资源链九宿主(T7):JD 与评分标准的修改请求解析 + 重写、删除请求解析、
    # 需求提取、面试候选解析(记忆开/关两变体)、面试计划 query。捕获走公开入口 +
    # 记录型假 LLM(重构把内联 prompt 换成 loader 渲染后,同入口重跑仍取到送模型的
    # 最终文本);jd/criteria 两个生成 query 已由上面 resources._build_* 与
    # endpoint.generate-* 键覆盖(端点与 agent 链共用 dify_queries builder,同户头)。
    from uuid import UUID as _T7UUID

    from app.services.agent_service import AgentService

    t7_prompts: list = []

    class _T7LLM:
        def __init__(self, reply):
            self.reply = reply

        async def generate_response(self, message=None, **kwargs):
            t7_prompts.append(message)
            return self.reply

    def _t7_agent(reply):
        from app.services.requirement_parser import RequirementParser

        agent = object.__new__(AgentService)
        agent.db = None
        llm = _T7LLM(reply)
        agent.llm_service = llm
        # #38:parse 实现随迁 requirement_parser(生产 strict)。jd.parse_requirements
        # 两键经同一无线程 legacy 通道捕获——prompt 在通道分叉前由宿主 builder 渲染,
        # 字节源同一;strict 出口另有 requirement_parser 单测钉字节。
        agent.requirement_parser = RequirementParser(llm_service=llm, channel="legacy")
        return agent

    jd_edit_agent = _t7_agent('{"keyword":"后端工程师","changes":"薪资改为35-60K","location":"长沙","skills":["Python","Go"]}')
    for key, memory in (
        ("editing.jd_request_parse.prompt", MEM),
        ("editing.jd_request_parse.prompt(nomem)", ""),
    ):
        t7_prompts.clear()
        asyncio.run(jd_edit_agent._parse_jd_edit_request(EDIT_JD_MSG, memory))
        golden[key] = t7_prompts[-1]

    criteria_edit_agent = _t7_agent('{"keyword":"项目经验","changes":"占比调到40%"}')
    for key, memory in (
        ("editing.criteria_request_parse.prompt", MEM),
        ("editing.criteria_request_parse.prompt(nomem)", ""),
    ):
        t7_prompts.clear()
        asyncio.run(criteria_edit_agent._parse_criteria_edit_request(EDIT_CRITERIA_MSG, memory))
        golden[key] = t7_prompts[-1]

    for key, method in (
        ("editing.jd_rewrite.prompt", "_rewrite_jd_content"),
        ("editing.criteria_rewrite.prompt", "_rewrite_criteria_content"),
    ):
        t7_prompts.clear()
        asyncio.run(getattr(_t7_agent("修改后的正文首行\n其余保持原样"), method)(
            JD_CONTENT, REWRITE_INSTRUCTIONS
        ))
        golden[key] = t7_prompts[-1]

    t7_prompts.clear()
    asyncio.run(_t7_agent(
        '{"resource_type":"jd","keyword":"后端工程师","context_reference":true,'
        '"latest":false,"delete_all":false,"confirm_context_low_scores":false}'
    )._parse_delete_request(DELETE_MSG))
    golden["resources.delete_request_parse.prompt"] = t7_prompts[-1]

    req_agent = _t7_agent(
        '{"job_title":"后端工程师","department":null,"location":"杭州","salary":"30-50K",'
        '"experience":"3年+","education":"本科","job_type":null,"skills":["Python","Go"],'
        '"benefits":[],"additional_requirements":null}'
    )
    for key, memory in (
        ("jd.parse_requirements.prompt", MEM),
        ("jd.parse_requirements.prompt(nomem)", ""),
    ):
        t7_prompts.clear()
        asyncio.run(req_agent._parse_requirements(REQUIREMENTS_TEXT, "conv-t7", memory))
        golden[key] = t7_prompts[-1]

    resolve_agent = _t7_agent('{"status":"no_specific","requested_name":null,'
                              '"candidate_id":null,"candidate_name":null,"candidates":[],"reply":null}')

    async def _t7_recent_candidates(user_id):
        return [
            {"id": "11111111-1111-1111-1111-111111111111", "name": "张三",
             "filename": "zhangsan.pdf", "position": "后端工程师", "score": 82},
            {"id": "22222222-2222-2222-2222-222222222222", "name": None,
             "filename": "lisi.pdf", "position": None, "score": None},
        ]

    resolve_agent._recent_resume_candidates = _t7_recent_candidates
    for key, memory in (
        ("interview.candidate_resolve.prompt", MEM),
        ("interview.candidate_resolve.prompt(nomem)", ""),
    ):
        t7_prompts.clear()
        asyncio.run(resolve_agent._resolve_interview_candidate(
            RESOLVE_MSG, _T7UUID("33333333-3333-3333-3333-333333333333"), memory))
        golden[key] = t7_prompts[-1]

    golden["interview.plan_query.query"] = res._build_interview_plan_query()

    # 试卷后台链 + 简历链(T8):generate_exam 两分支/submit_exam 逐题评分/
    # _generate_missing_exam_questions 补题装配/_match_best_jd/默认评分标准。
    # 捕获走公开入口,重构接缝后同入口重跑,同判据:白名单关闭态须字节不变;
    # 邮件草稿链(email_draft_builder/email_workflow 两键)与上述键一起收口。
    from uuid import UUID, uuid4

    from app.services.agent_service import AgentService
    from app.services.exam_service import ExamService
    from app.services.resume_evaluation_service import ResumeEvaluationService

    exam_queries: list = []

    class _T8Dify:
        async def call_workflow_sync(self, workflow_type=None, query=None,
                                     conversation_id=None, additional_inputs=None):
            exam_queries.append(query)
            return {"answer": "10"}

        async def call_workflow_stream(self, workflow_type=None, query=None,
                                       additional_inputs=None):
            exam_queries.append(query)
            yield "x"

    class _T8NoDB:
        async def execute(self, *a, **k):
            raise RuntimeError("offline capture: 不触库")

    # 只隔离文档 I/O(文档内容进 additional_inputs 而非 query,不影响本 golden 键)
    import app.services.exam_service as exs

    class _T8DocService:
        def __init__(self, db):
            pass

        async def get_by_id(self, file_id, user_id):
            raise RuntimeError("offline capture: 不读文档")

    exs.EnhancedDocumentService = _T8DocService

    def _t8_exam_service():
        svc = object.__new__(ExamService)
        svc.db = _T8NoDB()
        svc.dify_service = _T8Dify()
        return svc

    svc = _t8_exam_service()
    for key, kwargs in (
        ("exam.generate_query.query", dict(
            title=EXAM_TITLE, description=EXAM_DESC, question_types=EXAM_TYPES,
            question_counts=EXAM_COUNTS, special_requirements=EXAM_SPECIAL)),
        ("exam.generate_query.query(minimal)", dict(title="", description=None)),
        ("exam.generate_query_with_plan.query", dict(
            title=EXAM_TITLE, description=EXAM_DESC, question_types=EXAM_TYPES,
            question_counts=EXAM_COUNTS, special_requirements=EXAM_PLAN_SPECIAL)),
        ("exam.generate_query_with_plan.query(nocount)", dict(
            title=EXAM_TITLE, special_requirements=EXAM_PLAN_SPECIAL)),
    ):
        exam_queries.clear()
        asyncio.run(svc.generate_exam(
            subject=EXAM_SUBJECT, total_score=EXAM_TOTAL, user_id="u-t8",
            knowledge_files=[{"id": "doc-1"}], stream=False, **kwargs,
        ))
        golden[key] = exam_queries[-1]

    exam_queries.clear()
    async def _drain_stream():
        gen = await svc.generate_exam(
            title=EXAM_TITLE, subject=EXAM_SUBJECT, total_score=EXAM_TOTAL,
            user_id="u-t8", question_counts=EXAM_COUNTS,
            knowledge_files=[{"id": "doc-1"}], stream=True,
        )
        async for _ in gen:
            pass
    asyncio.run(_drain_stream())
    golden["exam.generate_query.query(stream)"] = exam_queries[-1]

    def _t8_submit(question_type, options):
        q = SimpleNamespace(id=uuid4(), order_index=1, question_type=question_type,
                            question_text=EXAM_GRADE_TEXT, options=options,
                            correct_answer="参考要点：Proxy 拦截 + ref 语义",
                            explanation="主要差异在依赖收集机制", score=20)
        exam = SimpleNamespace(id=uuid4(), questions=[q], title=EXAM_TITLE,
                               description=EXAM_DESC, total_score=EXAM_TOTAL, duration=60)

        class _GradeDB:
            def add(self, obj):
                pass

            async def commit(self):
                pass

            async def execute(self, *a, **k):
                return SimpleNamespace(scalar_one_or_none=lambda: exam)

        svc2 = object.__new__(ExamService)
        svc2.db = _GradeDB()
        svc2.dify_service = _T8Dify()
        exam_queries.clear()
        asyncio.run(svc2.submit_exam(
            exam_id=str(exam.id), student_name="张三", department="研发部",
            answers={str(q.id): "用了 Proxy，双向依赖"}, exam_content="{}",
        ))
        return exam_queries[-1]

    golden["exam.grade_answer.query"] = _t8_submit("简答题", None)
    golden["exam.grade_answer.query(options)"] = _t8_submit("简答题", ["A: 甲", "B: 乙"])

    repair_seen: dict = {}

    class _T8RepairSvc:
        def _parse_exam_content(self, content):
            return [{"type": "单选题"}, {"type": "单选题"}]

        async def generate_exam(self, **kwargs):
            repair_seen.clear()
            repair_seen.update(kwargs)
            return {"answer": "补题题干|单选题|选项A；选项B|A|10|解析一"}

    agent = object.__new__(AgentService)
    agent.db = None
    for key, special in (
        ("exam.repair_query.requirements", EXAM_SPECIAL),
        ("exam.repair_query.requirements(nobase)", " 无 "),
    ):
        repair_seen.clear()
        asyncio.run(agent._generate_missing_exam_questions(
            _T8RepairSvc(),
            {"title": EXAM_TITLE, "subject": EXAM_SUBJECT, "total_score": EXAM_TOTAL,
             "description": EXAM_DESC, "knowledge_files": [{"id": "doc-1"}],
             "question_counts": {"single_choice": 3, "multiple_choice": 1, "short_answer": 1},
             "special_requirements": special},
            "已生成题干A|单选题|选项A；选项B|A|10|解析A\n***\n已生成题干B|单选题|选项C；选项D|C|10|解析B",
            uuid4(), None,
        ))
        golden[key] = repair_seen["special_requirements"]

    jd_seen: dict = {}

    class _T8LLM:
        async def generate_response(self, message=None, **kwargs):
            jd_seen["message"] = message
            return "未匹配"

    jd_svc = object.__new__(ResumeEvaluationService)
    jd_svc.db = None
    jd_svc.llm_service = _T8LLM()
    # 固定样本 JD UUID:否则每次 capture 的随机 id 会让本键无法复现比对
    jd_uuid = UUID("11111111-1111-1111-1111-111111111111")

    async def _t8_fetch_jds(user_id):
        return [SimpleNamespace(id=jd_uuid, title="后端工程师",
                                requirements="Python/Go", skills="K8s")]

    jd_svc._fetch_jds = _t8_fetch_jds
    asyncio.run(jd_svc._match_best_jd(
        "应聘 后端工程师 岗位", "五年后端经验，主力 Python。\n" * 500, str(uuid4()),
    ))
    golden["resume.jd_auto_match.llm_input"] = jd_seen["message"]
    golden["resume.evaluate_model.default"] = jd_svc._get_default_evaluation_model()

    spec = importlib.util.spec_from_file_location(
        "email_workflow_capture", BACKEND / "skills" / "hr-agent-email" / "scripts" / "email_workflow.py"
    )
    ew = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ew)

    captured: dict = {}

    class FakeLLM:
        async def generate_response(self, prompt):
            captured["p"] = prompt
            return "主题：T\n正文：B"

    for key, memory in (("email_workflow.run_draft_phase.prompt", MEM),
                        ("email_workflow.run_draft_phase.prompt(nomem)", "")):
        captured.clear()
        asyncio.run(
            ew.run_draft_phase(
                {
                    "llm_service": FakeLLM(),
                    "message": MSG,
                    "memory_context": memory,
                    "skill_markdown": SKILL_MD,
                    "confirmation_action": "send_email",
                }
            )
        )
        golden[key] = captured["p"]

    import app.api.v1.endpoints.hr_workflows as hwe

    queries: list = []

    class FakeDify:
        def __init__(self, *a, **k):
            pass

        async def call_workflow_sync(self, workflow_type=None, query=None, conversation_id=None, additional_inputs=None):
            queries.append(query)
            return {"answer": "x"}

    hwe.DifyService = FakeDify

    from app.schemas.job_description import JDGenerateRequest
    from app.schemas.scoring_criteria import ScoringCriteriaGenerateRequest

    captured.clear()
    queries.clear()
    asyncio.run(
        hwe.generate_job_description(
            JDGenerateRequest(
                requirements="3年经验，会Python和Go",
                position_title="后端工程师",
                department="研发部",
                experience_level="3年",
                stream=False,
            ),
            current_user=None,
            db=None,
        )
    )
    golden["endpoint.generate-jd.query"] = queries[0]

    for key, req in (
        ("endpoint.generate-scoring-criteria.query",
         ScoringCriteriaGenerateRequest(
             jd_content=JD_CONTENT,
             job_title="后端工程师",
             requirements={"experience": "3年", "education": "本科", "skills": ["Python", "Go"]},
             stream=False,
         )),
        ("endpoint.generate-scoring-criteria.query(minimal)",
         ScoringCriteriaGenerateRequest(jd_content=JD_CONTENT, stream=False)),
    ):
        queries.clear()
        asyncio.run(hwe.generate_scoring_criteria(req, current_user=None, db=None))
        golden[key] = queries[0]

    # 旁路扫尾(T9,Issue #10):global.context_wrap 双写点、global.suggestions、
    # router.intent_classify、kb.document_select、docs.semantic_split、端点三处
    # (parse-requirements 归一到 jd.parse_requirements、generate-interview-plan
    # 归一到 interview.plan_query、papers/parse-intent 新宿主 exam.intent_parse)
    # 与 core._build_exam_special_requirements 的 8:2 双句式归一。捕获全走公开入口 +
    # 记录型假客户端;白名单关闭态除上述归一键外须字节不变,开启态复核见文件头注记。
    from app.schemas.intent import ExamIntentParseRequest, RequirementParseRequest

    def _t9_client(sink, reply_content="x"):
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

    llm_seen: list = []
    t9_llm = LLMService()
    t9_llm.client = _t9_client(llm_seen)

    llm_seen.clear()
    asyncio.run(t9_llm.generate_response(INTENT_Q, context=CTX))
    golden["global.context_wrap.generate"] = llm_seen[-1]

    llm_seen.clear()
    async def _t9_drain():
        async for _ in t9_llm.stream_response(INTENT_Q, context=CTX):
            pass
    asyncio.run(_t9_drain())
    golden["global.context_wrap.stream"] = llm_seen[-1]

    llm_seen.clear()
    asyncio.run(t9_llm.generate_suggestions(SUGG_QUERY, SUGG_CTX))
    golden["global.suggestions.messages"] = llm_seen[-1]

    from app.services.intent_service import IntentService

    intent_seen: list = []

    class _T9Gen:
        async def generate_response(self, message=None, **kwargs):
            intent_seen.append(message)
            return "resume_screening"

    intent_svc = IntentService(db=None)
    intent_svc.llm_service = _T9Gen()
    asyncio.run(intent_svc.classify_intent_with_llm(INTENT_Q))
    golden["router.intent_classify.prompt"] = intent_seen[-1]

    from app.services.kb_selection_service import KBSelectionService

    kb_seen: list = []
    kb_svc = object.__new__(KBSelectionService)
    kb_svc.llm_service = SimpleNamespace(
        llm_model="fake",
        client=_t9_client(kb_seen, reply_content='{"document_id": "d1", "confidence": 0.9}'),
    )
    asyncio.run(kb_svc.select_best_document(KB_QUESTION, KB_CANDIDATES))
    golden["kb.document_select.messages"] = kb_seen[-1]

    from app.services.enhanced_document_service import EnhancedDocumentService

    sem_seen: list = []
    sem_svc = object.__new__(EnhancedDocumentService)
    sem_svc.llm_service = SimpleNamespace(llm_model="fake", client=_t9_client(sem_seen, reply_content=SEM_POINTS))
    asyncio.run(sem_svc.get_semantic_split_points(SEM_CONTENT))
    golden["docs.semantic_split.messages"] = sem_seen[-1]

    # #38:parse 端点 Dify 退场——捕获接缝从 FakeDify.query 改为 service→LLMClient payload。
    # prompt 仍由宿主 builder 在通道分叉前渲染(归一化 10 键在 strict 成功路径同实现),
    # 键值与旧 capture 字节一致;取舍记录在 docs/prompt-inventory.md(#38 预期差异)。
    from app.services.requirement_parser import (
        RequirementDraft as _T38Draft,
        RequirementParser as _T38Parser,
    )

    class _T38Egress:
        async def complete_json(self, messages, **kwargs):
            queries.append(messages[0]["content"])
            return _T38Draft(**{
                "job_title": "", "department": "", "location": "", "salary": "",
                "experience": "", "education": "", "job_type": "",
                "skills": [], "benefits": [], "additional_requirements": "",
            })

    _saved_get_parser = hwe.get_default_parser
    hwe.get_default_parser = lambda: _T38Parser(llm_client=_T38Egress())
    queries.clear()
    asyncio.run(hwe.parse_requirements(
        RequirementParseRequest(text=REQUIREMENTS_TEXT), current_user=None, db=None,
    ))
    hwe.get_default_parser = _saved_get_parser
    golden["endpoint.parse-requirements.query"] = queries[0]

    queries.clear()
    asyncio.run(hwe.parse_exam_intent(
        ExamIntentParseRequest(text=EXAM_INTENT_TEXT),
        current_user=SimpleNamespace(id=UUID(int=8)), db=None,
    ))
    golden["endpoint.papers-parse-intent.query"] = queries[0]

    # wf4 端点:只隔离 I/O(评价记录/JD/KB 选择均为固定样本)
    class _T9EvalDB:
        async def execute(self, *a, **k):
            return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(
                resume_content="五年后端经验，主力 Python。",
                job_description_id="11111111-1111-1111-1111-111111111111",
            ))

    class _T9JDService:
        def __init__(self, db):
            pass

        async def get_job_description(self, jd_id, user_id):
            return SimpleNamespace(content=JD_CONTENT)

    class _T9NoKB:
        def __init__(self, db):
            pass

        async def select_kb_for_question(self, question, user_id, max_candidates=100):
            return {}

    hwe.JobDescriptionService = _T9JDService
    hwe.KBSelectionService = _T9NoKB
    queries.clear()
    asyncio.run(hwe.generate_interview_plan_by_resume(
        resume_id="r-1", conversation_id=None, stream=False,
        current_user=SimpleNamespace(id=UUID(int=9)), db=_T9EvalDB(),
    ))
    golden["endpoint.generate-interview-plan.query"] = queries[0]

    for key, exam in (
        ("exam.special_requirements.context", EXAM_CTX_PLAN),
        ("exam.special_requirements.context(nobase)", EXAM_CTX_PLAN_NOBASE),
        ("exam.special_requirements.context(empty)", EXAM_CTX_PLAN_EMPTY),
        ("exam.special_requirements(noctx)", EXAM_CTX_NONE),
    ):
        # _clean_optional_value 在 resources mixin 上,须经组合后的 AgentService 实例
        golden[key] = agent._build_exam_special_requirements(exam)

    return golden


def _diff(before: dict, after: dict) -> int:
    same, changed = [], []
    for key in sorted(set(before) | set(after)):
        if before.get(key) == after.get(key):
            same.append(key)
        else:
            changed.append(key)
    print(f"== BYTE-IDENTICAL ({len(same)}):")
    for key in same:
        print("  ", key)
    print(f"== CHANGED ({len(changed)}) — 对照 docs/prompt-inventory.md 取舍记录:")
    for key in changed:
        print("  ", key)
        for line in difflib.unified_diff(
            (before.get(key) or "").splitlines(), (after.get(key) or "").splitlines(),
            lineterm="", n=0,
        ):
            print("     ", line[:160])
    return 0


def main(argv: list[str]) -> int:
    if argv[0:1] == ["capture"] and len(argv) == 2:
        with open(argv[1], "w", encoding="utf-8") as f:
            json.dump(capture(), f, ensure_ascii=False, indent=2, sort_keys=True)
        print("captured ->", argv[1])
        return 0
    if argv[0:1] == ["diff"] and len(argv) == 3:
        with open(argv[1], encoding="utf-8") as f:
            before = json.load(f)
        with open(argv[2], encoding="utf-8") as f:
            after = json.load(f)
        return _diff(before, after)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
