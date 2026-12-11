#!/usr/bin/env python3
# ⚠️ 已失活(Issue #19 / PR-2,2026-12-11):settings.MLFLOW_PROMPTS_* 与
# linkedPrompts 内部 API 已删,本脚本现跑必炸;断言的 registry 面证据已换轨
# 至 scripts/test_langfuse_p2_prompts.py。全量改写 test_langfuse_p0–p10 归
# PR-3(docs/plan-langfuse-migration.md §3),届时删除本文件。
"""T8 试卷/简历/邮件链真实环境自测 + 单分组回滚演练(Issue #9)。

    .venv/bin/python scripts/test_mlflow_p8_exam_resume_email_chain.py

前置:本地 MLflow server 已启动(见 docs/runbook-mlflow.md;本脚本自己会跑
sync + 晋升,无需预跑 sync_prompts.py)。

验证项(对齐 Issue #9 验收标准;执行顺序与编号一致):
  0. sync(幂等)→ exam/resume/email 七个新名字(连同既有分组)@production 晋升;
  1. AC1 白名单含 exam,resume,email 时,七宿主在**开启态**经真实调用点渲染与
     事实源逐字节一致(registry 内容=事实源,双保险;白名单关闭态对迁移前的
     字节判据在 prompt_render_diff 的 `exam.*`/`resume.*`/邮件链键,
     基线=迁移前代码捕获);
  2. AC3 资产纪律在真实 registry 上复核:exam./resume./email. 前缀户头恰好
     七个(exam.intent_parse 属 T9 不在此);email.skill_draft 模板含
     {{skill_markdown}} 槽而不含 SKILL.md 正文;
  3. trace 根 span 的 linkedPrompts 可见七个名字的版本号;
  4. 别名移动演练(两级回滚之一)@ exam.grade_answer:注册临时标记版本(槽位
     保留)→晋升→TTL 自然到期解析到新文案(数据块仍随调用点),同组他名与
     interview/rag 不受影响;@production 指回旧版秒级回到事实源字节;演练版本
     删除,终态与 Git 事实源一致;
  5. AC2 真实环境复核远程评分标准覆盖:远程有 content → 原样返回且
     resume.evaluate_model 零 registry 取数;远程缺失 → 走宿主默认文案;
  6. 白名单移出 exam,resume,email(两级回滚的另一级,最轻):七宿主零网络回兜底
     (渲染=事实源字节、source=fallback),其余分组照走 registry。
顺序纪律(p2/p3/p5 同款):读回 trace(第 3 步)在演练改 registry(第 4 步)
**之前**;flush_trace_async_logging(terminate=True) 只在最后用一次。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

FAILURES: list[str] = []

NEW_NAMES = [
    "exam.generate_query", "exam.generate_query_with_plan", "exam.repair_query",
    "exam.grade_answer", "resume.jd_auto_match", "resume.evaluate_model",
    "email.skill_draft",
]


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def fetch_trace(mlflow, request_id: str, timeout: float = 30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            trace = mlflow.get_trace(request_id)
            if trace and trace.data and trace.data.spans:
                return trace
        except Exception:
            pass
        time.sleep(1)
    return None


def fill(template: str, **kw) -> str:
    for k, v in kw.items():
        template = template.replace("{{%s}}" % k, str(v))
    return template


def main() -> int:
    from app.core.config import settings
    from app.prompts import loader
    from app.prompts.catalog import (
        EMAIL_SKILL_DRAFT,
        FRAGMENTS_MEMORY_HEADER,
        EXAM_GENERATE_QUERY,
        EXAM_GENERATE_QUERY_WITH_PLAN,
        EXAM_GRADE_ANSWER,
        EXAM_REPAIR_QUERY,
        PROMPTS,
        RAG_ANSWER,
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
    from app.prompts.loader import SOURCE_FALLBACK, load_prompt
    from app.prompts.resume import RESUME_EVALUATE_MODEL_USER, RESUME_JD_AUTO_MATCH_USER
    from app.prompts.skill_email import EMAIL_SKILL_DRAFT_USER, build_skill_email_draft_prompt
    from types import SimpleNamespace
    from uuid import UUID

    # 白名单:九个分组全开(exam/resume/email 本批新入,其余为对照面)
    settings.MLFLOW_PROMPTS_ENABLED = True
    settings.MLFLOW_PROMPTS_GROUPS = (
        "global,fragments,router,chat,rag,interview,judge,exam,resume,email"
    )
    settings.MLFLOW_PROMPTS_ALIAS = "production"
    loader.clear_prompt_cache()

    import asyncio
    import json

    import mlflow
    import mlflow.genai
    from mlflow.tracking import MlflowClient

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(f"{settings.MLFLOW_EXPERIMENT_NAME}-p8-exam-resume-email")
    loader._tracking_uri_set = True  # 脚本已设 URI+实验,防 loader 首取数切走活跃实验
    client = MlflowClient()

    # ---- 样本输入(与 prompt_render_diff / test_prompt_t8 同构) ----
    SUBJECT, TITLE, DESC = "前端开发", "前端笔试卷", "考察基础与工程实践"
    TYPES = ["single_choice", "multiple", "short_answer"]
    COUNTS = {"single_choice": 4, "multiple_choice": 2, "short_answer": 2}
    TOTAL = 100
    SPECIAL = "重点考察 Vue 与性能优化"
    PLAN_SPECIAL = "当前面试方案：追问并发短板；风险点：项目经历存疑"
    GRADE_TEXT = "请说明 Vue3 响应式原理的主要设计思路，并指出与 Vue2 的关键差异。"
    MSG = "写一封面试邀约邮件"
    MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
    SKILL_MD = (BACKEND_ROOT / "skills" / "hr-agent-email" / "SKILL.md").read_text(encoding="utf-8")
    JD_UUID = UUID("11111111-1111-1111-1111-111111111111")
    RESUME_TEXT = "五年后端经验，主力 Python。\n" * 500
    JD_SUBJECT = "应聘 后端工程师 岗位"
    REPAIR_EXISTING = ("已生成题干A|单选题|选项A；选项B|A|10|解析A\n***\n"
                       "已生成题干B|单选题|选项C；选项D|C|10|解析B")

    req_full = "\n" + "\n".join([
        f"试卷标题：{TITLE}", f"试卷描述：{DESC}", "题目类型：单选题、多选题、简答题",
        "题目数量：单选题：4题, 多选题：2题, 简答题：2题",
        "必须严格生成合计 8 题，且每种题型数量必须与上面的配置完全一致；不得少题、多题或合并题目。",
        f"试卷总分：{TOTAL}", "请严格按照以下每题分值设置生成试卷：",
        "单选题每题分值（按题序）：8, 8, 8, 8", "多选题每题分值（按题序）：13, 13",
        "简答题每题分值（按题序）：21, 21", f"特殊要求：{SPECIAL}",
    ])
    req_plan = "\n" + "\n".join([
        f"试卷标题：{TITLE}",
        "题目数量：单选题：4题, 多选题：2题, 简答题：2题",
        "必须严格生成合计 8 题，且每种题型数量必须与上面的配置完全一致；不得少题、多题或合并题目。",
        f"试卷总分：{TOTAL}", "请严格按照以下每题分值设置生成试卷：",
        "单选题每题分值（按题序）：8, 8, 8, 8", "多选题每题分值（按题序）：13, 13",
        "简答题每题分值（按题序）：21, 21", f"特殊要求：{PLAN_SPECIAL}",
    ])
    jd_list_compact = json.dumps(
        [{"id": str(JD_UUID), "title": "后端工程师"}], ensure_ascii=False
    )[:12000]
    expected = {
        EXAM_GENERATE_QUERY: fill(EXAM_GENERATE_QUERY_USER, subject=SUBJECT, requirements=req_full),
        EXAM_GENERATE_QUERY_WITH_PLAN: fill(
            EXAM_GENERATE_QUERY_WITH_PLAN_USER, subject=SUBJECT,
            count_lines="本次共 8 题，请生成约 6 道参考文档题、2 道面试方案导向题。\n",
            requirements=req_plan,
        ),
        EXAM_GRADE_ANSWER: fill(
            EXAM_GRADE_ANSWER_USER, question_type="简答题", question_content=GRADE_TEXT,
            options_section="", correct_answer="A", explanation="主要差异在依赖收集机制",
            max_score=10, student_answer="用了 Proxy，双向依赖",
        ),
        EXAM_REPAIR_QUERY: fill(EXAM_REPAIR_QUERY_USER, base_requirements=f"{SPECIAL}\n",
                                existing_content=REPAIR_EXISTING).strip(),
        RESUME_JD_AUTO_MATCH: fill(RESUME_JD_AUTO_MATCH_USER, subject=JD_SUBJECT,
                                   resume=RESUME_TEXT[:8000], jd_list=jd_list_compact) + "\n\n ",
        RESUME_EVALUATE_MODEL: RESUME_EVALUATE_MODEL_USER,
        EMAIL_SKILL_DRAFT: fill(
            EMAIL_SKILL_DRAFT_USER, skill_markdown=SKILL_MD,
            memory_section=f"{MEMORY_HEADER}\n{MEM}\n", message=MSG,
        ),
    }

    # ---- 离线桩(与 test_prompt_t8 同款:不触库、不读文档、不连 Dify) ----
    import app.services.exam_service as exs
    import app.services.resume_evaluation_service as rmod
    from app.services.agent_service import AgentService

    class _DocService:
        def __init__(self, db):
            pass

        async def get_by_id(self, file_id, user_id):
            raise RuntimeError("offline: 不读文档")

    exs.EnhancedDocumentService = _DocService

    class _FakeDify:
        def __init__(self, sink):
            self.sink = sink

        async def call_workflow_sync(self, workflow_type=None, query=None,
                                     conversation_id=None, additional_inputs=None):
            self.sink.append(query)
            return {"answer": "8"}

        async def call_workflow_stream(self, workflow_type=None, query=None,
                                       additional_inputs=None):
            self.sink.append(query)
            yield "x"

    class _NoDB:
        async def execute(self, *a, **k):
            raise RuntimeError("offline")

    def make_exam_service(sink):
        svc = object.__new__(exs.ExamService)
        svc.db = _NoDB()
        svc.dify_service = _FakeDify(sink)
        return svc

    def make_grade_service(sink):
        q = SimpleNamespace(id=UUID("22222222-2222-2222-2222-222222222222"), order_index=1,
                            question_type="简答题", question_text=GRADE_TEXT, options=None,
                            correct_answer="A", explanation="主要差异在依赖收集机制", score=10)
        exam = SimpleNamespace(id=UUID("33333333-3333-3333-3333-333333333333"), questions=[q],
                               title=TITLE, description=DESC, total_score=TOTAL, duration=60)

        class _GradeDB:
            def add(self, obj):
                pass

            async def commit(self):
                pass

            async def execute(self, *a, **k):
                return SimpleNamespace(scalar_one_or_none=lambda: exam)

        svc = object.__new__(exs.ExamService)
        svc.db = _GradeDB()
        svc.dify_service = _FakeDify(sink)
        return svc, str(exam.id), str(q.id)

    class _RepairSvc:
        def _parse_exam_content(self, content):
            return [{"type": "单选题"}, {"type": "单选题"}]

        async def generate_exam(self, **kwargs):
            self.seen = kwargs
            return {"answer": "补题题干|单选题|选项A；选项B|A|10|解析一"}

    def render_exam_hosts(sink):
        svc = make_exam_service(sink)
        asyncio.run(svc.generate_exam(
            title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-p8",
            description=DESC, question_types=TYPES, question_counts=COUNTS,
            knowledge_files=[{"id": "doc-1"}], special_requirements=SPECIAL, stream=False,
        ))
        asyncio.run(svc.generate_exam(
            title=TITLE, subject=SUBJECT, total_score=TOTAL, user_id="u-p8",
            question_counts=COUNTS, knowledge_files=[{"id": "doc-1"}],
            special_requirements=PLAN_SPECIAL, stream=False,
        ))
        grade_svc, exam_id, qid = make_grade_service(sink)
        asyncio.run(grade_svc.submit_exam(
            exam_id=exam_id, student_name="张三", department="研发部",
            answers={qid: "用了 Proxy，双向依赖"}, exam_content="{}",
        ))
        return sink

    def render_repair_host():
        agent = object.__new__(AgentService)
        agent.db = None
        return agent._build_exam_repair_requirements(SPECIAL, REPAIR_EXISTING)

    def render_resume_hosts(seen):
        class _LLM:
            async def generate_response(self, message=None, **kw):
                seen["message"] = message
                return "未匹配"

        async def _fetch_jds(user_id):
            return [SimpleNamespace(id=JD_UUID, title="后端工程师",
                                    requirements="Python/Go", skills="K8s")]

        svc = object.__new__(rmod.ResumeEvaluationService)
        svc.db = None
        svc.llm_service = _LLM()
        svc._fetch_jds = _fetch_jds
        asyncio.run(svc._match_best_jd(JD_SUBJECT, RESUME_TEXT, str(UUID(int=7))))
        return svc

    def render_email_host():
        return build_skill_email_draft_prompt(MSG, MEM, SKILL_MD)

    # ---- 0. sync + 晋升(人工动作的脚本化,判据:幂等 + 名字齐) ----
    from app.prompts.sync import run_sync

    all_names = list(PROMPTS)
    actions = run_sync(names=all_names)
    registered = [a.name for a in actions if a.action == "register"]
    for a in actions:
        if a.action != "skip":
            print(f"  sync: [{a.action}] {a.name} v{a.version} {a.reason}")
    rerun = run_sync(names=all_names, dry_run=True)
    check("0a. sync 幂等(同步后 dry-run 重跑 = 全 skip,零新版本)",
          all(a.action == "skip" for a in rerun),
          f"首跑新注册: {registered or '无'};重跑计划: " + ", ".join(f"{a.name}:{a.action}" for a in rerun))
    promoted = {}
    for n in all_names:
        pv = mlflow.genai.load_prompt(n)
        mlflow.genai.set_prompt_alias(n, "production", int(pv.version))
        promoted[n] = int(pv.version)
    check("0b. 七个新名字已注册且 @production 齐(可重复跑:重跑时无新注册也算过)",
          all(n in PROMPTS and promoted[n] >= 1 for n in NEW_NAMES),
          f"@production: { {n: promoted[n] for n in NEW_NAMES} };本轮新注册: {registered or '无(此前已同步)'}")

    # ---- 1. AC1 开启态:真实调用点渲染 = 事实源字节,解析自 registry ----
    loader.clear_prompt_cache()
    with mlflow.start_span(name="p8-exam-resume-email-chain"):
        sink: list = []
        render_exam_hosts(sink)
        repair_out = render_repair_host()
        seen: dict = {}
        render_resume_hosts(seen)
        email_prompt = render_email_host()
        resolved = {n: load_prompt(n) for n in NEW_NAMES}
    rid = mlflow.get_last_active_trace_id() or ""

    check("1a. AC1 exam.generate_query 开启态渲染=事实源字节且非兜底",
          sink[0] == expected[EXAM_GENERATE_QUERY]
          and resolved[EXAM_GENERATE_QUERY].source != SOURCE_FALLBACK
          and resolved[EXAM_GENERATE_QUERY].version == promoted[EXAM_GENERATE_QUERY],
          f"v{resolved[EXAM_GENERATE_QUERY].version}")
    check("1b. AC1 exam.generate_query_with_plan 方案分支渲染一致",
          sink[1] == expected[EXAM_GENERATE_QUERY_WITH_PLAN]
          and resolved[EXAM_GENERATE_QUERY_WITH_PLAN].source != SOURCE_FALLBACK,
          f"v{resolved[EXAM_GENERATE_QUERY_WITH_PLAN].version}")
    check("1c. AC1 exam.grade_answer 逐题阅卷渲染一致",
          sink[2] == expected[EXAM_GRADE_ANSWER]
          and resolved[EXAM_GRADE_ANSWER].source != SOURCE_FALLBACK,
          f"v{resolved[EXAM_GRADE_ANSWER].version}")
    check("1d. AC1 exam.repair_query 补题装配渲染一致",
          repair_out == expected[EXAM_REPAIR_QUERY]
          and resolved[EXAM_REPAIR_QUERY].source != SOURCE_FALLBACK,
          f"v{resolved[EXAM_REPAIR_QUERY].version}")
    check("1e. AC1 resume.jd_auto_match LLM 输入渲染一致(含尾部空白拼接)",
          seen["message"] == expected[RESUME_JD_AUTO_MATCH]
          and resolved[RESUME_JD_AUTO_MATCH].source != SOURCE_FALLBACK,
          f"v{resolved[RESUME_JD_AUTO_MATCH].version}")
    check("1f. AC1 resume.evaluate_model 默认文案逐字节一致",
          render_resume_hosts(seen)._get_default_evaluation_model() == RESUME_EVALUATE_MODEL_USER
          and resolved[RESUME_EVALUATE_MODEL].source != SOURCE_FALLBACK,
          f"v{resolved[RESUME_EVALUATE_MODEL].version}")
    check("1g. AC3 邮件草稿链:渲染一致且 SKILL.md 全文经数据块槽注入",
          email_prompt == expected[EMAIL_SKILL_DRAFT] and SKILL_MD in email_prompt
          and resolved[EMAIL_SKILL_DRAFT].source != SOURCE_FALLBACK,
          f"v{resolved[EMAIL_SKILL_DRAFT].version}")

    # ---- 2. 资产纪律(真实 registry 复核) ----
    registry_names = [p.name for p in mlflow.genai.search_prompts()]
    t8_prefix = sorted(n for n in registry_names if n.startswith(("exam.", "resume.", "email.")))
    check("2a. 户头恰好七个(exam.intent_parse 属 T9,本批不多立户)",
          t8_prefix == sorted(NEW_NAMES), t8_prefix)
    reg_tpl = mlflow.genai.load_prompt(EMAIL_SKILL_DRAFT).template
    reg_text = "".join(m["content"] for m in reg_tpl) if isinstance(reg_tpl, list) else str(reg_tpl)
    check("2b. email.skill_draft registry 版含 {{skill_markdown}} 槽、不含技能正文",
          "{{skill_markdown}}" in reg_text and SKILL_MD[:120] not in reg_text)

    # ---- 读回 trace(必须在演练改 registry 之前) ----
    print("\n>> flush 并读回 trace")
    mlflow.flush_trace_async_logging()
    trace = fetch_trace(mlflow, rid)
    linked = str(trace.data.spans[0].attributes.get("mlflow.linkedPrompts", "")) if trace else ""
    check("3. trace 可见七个名字及版本号(link_to_model)",
          all(n in linked for n in NEW_NAMES) and str(promoted[EMAIL_SKILL_DRAFT]) in linked,
          linked[:180])

    # ---- 4. 别名移动演练 @ exam.grade_answer(单条 user 宿主;改 registry 前 trace 已读回) ----
    drill_content = EXAM_GRADE_ANSWER_USER.replace("请对以下试题进行评分", "【回滚演练标记】请对以下试题进行评分")
    drill_pv = mlflow.genai.register_prompt(
        name=EXAM_GRADE_ANSWER,
        template=[{"role": "user", "content": drill_content}],
        commit_message="T8 回滚演练临时版本(演练后删除)",
        tags={"note": "rollback-drill", "git_sha": "DRILL-NOT-FROM-GIT"},
    )
    drill_version = int(drill_pv.version)
    old_version = promoted[EXAM_GRADE_ANSWER]
    settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS = 5  # 自然到期观察(生产 60s=最迟 60s)

    def wait_for_version(name: str, target: int):
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 30:
            r = load_prompt(name)
            if r.version == target:
                return time.perf_counter() - t0
            time.sleep(0.2)
        return None

    loader.clear_prompt_cache()
    render_exam_hosts([])  # 回温旧版本,模拟在跑的请求流
    mlflow.genai.set_prompt_alias(EXAM_GRADE_ANSWER, "production", drill_version)
    seen_new = wait_for_version(EXAM_GRADE_ANSWER, drill_version)
    sink_d: list = []
    grade_svc, exam_id, qid = make_grade_service(sink_d)
    asyncio.run(grade_svc.submit_exam(
        exam_id=exam_id, student_name="张三", department="研发部",
        answers={qid: "用了 Proxy，双向依赖"}, exam_content="{}",
    ))
    others_mid = {
        EMAIL_SKILL_DRAFT: load_prompt(EMAIL_SKILL_DRAFT),
        RESUME_EVALUATE_MODEL: load_prompt(RESUME_EVALUATE_MODEL),
        "interview.analysis": load_prompt("interview.analysis"),
    }
    check("4a. exam.grade_answer 晋升标记版本,秒级生效(不发版、不重启)",
          seen_new is not None and sink_d[-1].startswith("【回滚演练标记】")
          and sink_d[-1].endswith("如果用户没有作答，必须判0分，否则会收到惩罚！")
          and "考生答案：用了 Proxy，双向依赖" in sink_d[-1],
          f"v{old_version}→v{drill_version} 生效 {seen_new:.1f}s" if seen_new else "30s 内未生效")
    check("4b. 别名移动只作用于 exam.grade_answer(同组他名与其余分组仍在原晋升版)",
          all(o.version == promoted[n] and o.source != SOURCE_FALLBACK for n, o in others_mid.items()),
          {n: f"v{o.version}" for n, o in others_mid.items()})

    mlflow.genai.set_prompt_alias(EXAM_GRADE_ANSWER, "production", old_version)
    rolled_back = wait_for_version(EXAM_GRADE_ANSWER, old_version)
    sink_b: list = []
    grade_svc2, exam_id2, qid2 = make_grade_service(sink_b)
    asyncio.run(grade_svc2.submit_exam(
        exam_id=exam_id2, student_name="张三", department="研发部",
        answers={qid2: "用了 Proxy，双向依赖"}, exam_content="{}",
    ))
    check("4c. @production 指回旧版本,秒级回到事实源字节",
          rolled_back is not None and sink_b[-1] == expected[EXAM_GRADE_ANSWER],
          f"回滚生效 {rolled_back:.2f}s(≤TTL=5s)" if rolled_back else "30s 内未回滚")
    client.delete_prompt_version(EXAM_GRADE_ANSWER, drill_version)
    try:
        gone = client.get_prompt_version(EXAM_GRADE_ANSWER, drill_version) is None
    except Exception:
        gone = True
    final = load_prompt(EXAM_GRADE_ANSWER)
    check("4d. 演练版本已删除,终态 @production 与 Git 事实源一致",
          gone and final.version == old_version and final.source != SOURCE_FALLBACK,
          f"final v{final.version}")

    # ---- 5. AC2 真实环境:远程评分标准覆盖路径不触 registry ----
    real_fetch = loader._fetch_from_registry
    fetches: list[str] = []
    loader._fetch_from_registry = lambda name, alias: (fetches.append(name), real_fetch(name, alias))[1]
    try:
        class _Resp:
            status_code = 200

        class _Client:
            def __init__(self, payload):
                self.payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None, timeout=None):
                return _Resp()

        svc = object.__new__(rmod.ResumeEvaluationService)
        svc.db = None
        monkey_base = rmod.remote_service_client
        orig_httpx, orig_handle = rmod.httpx, monkey_base._handle_response
        remote = "远程评分标准正文:学历20分、技能40分……"
        try:
            loader.clear_prompt_cache()
            rmod.httpx = SimpleNamespace(AsyncClient=lambda *a, **k: _Client(remote))
            monkey_base._handle_response = lambda resp: {"content": remote}
            model = asyncio.run(svc._get_evaluation_model(UUID(int=9)))
            check("5a. AC2 开启态:远程标准存在 → 原样返回,resume.evaluate_model 零 registry 取数",
                  model == remote and RESUME_EVALUATE_MODEL not in fetches, f"窗口取数: {fetches}")
            loader.clear_prompt_cache()
            fetches.clear()
            monkey_base._handle_response = lambda resp: None
            model2 = asyncio.run(svc._get_evaluation_model(UUID(int=9)))
            check("5b. AC2 远程缺失 → 回落默认文案(此时才走 resume.evaluate_model 宿主)",
                  model2 == RESUME_EVALUATE_MODEL_USER and RESUME_EVALUATE_MODEL in fetches,
                  f"窗口取数: {fetches}")
        finally:
            rmod.httpx = orig_httpx
            monkey_base._handle_response = orig_handle
    finally:
        loader._fetch_from_registry = real_fetch

    # ---- 6. 白名单移出 exam,resume,email = 分组级回滚(最轻的一级) ----
    real_fetch = loader._fetch_from_registry
    fetches2: list[str] = []
    loader._fetch_from_registry = lambda name, alias: (fetches2.append(name), real_fetch(name, alias))[1]
    try:
        settings.MLFLOW_PROMPTS_GROUPS = "global,fragments,router,chat,rag,interview,judge"
        loader.clear_prompt_cache()
        sink_f: list = []
        render_exam_hosts(sink_f)
        fb_repair = render_repair_host()
        seen_f: dict = {}
        render_resume_hosts(seen_f)
        fb_email = render_email_host()
        rag_after = load_prompt(RAG_ANSWER)
        check("6a. 白名单移出三分组:七宿主零网络回兜底(渲染=事实源字节)",
              sink_f == [expected[EXAM_GENERATE_QUERY], expected[EXAM_GENERATE_QUERY_WITH_PLAN],
                         expected[EXAM_GRADE_ANSWER]]
              and fb_repair == expected[EXAM_REPAIR_QUERY]
              and seen_f["message"] == expected[RESUME_JD_AUTO_MATCH]
              and render_resume_hosts(seen_f)._get_default_evaluation_model() == RESUME_EVALUATE_MODEL_USER
              and fb_email == expected[EMAIL_SKILL_DRAFT]
              # 只观测到非本批分组的解析:记忆头(fragments,邮件宿主引它)+ rag 对照名
              and fetches2 == [FRAGMENTS_MEMORY_HEADER, RAG_ANSWER],
              f"窗口期解析请求: {fetches2}")
        check("6b. 回退态 source 诚实记 fallback",
              all(load_prompt(n).source == SOURCE_FALLBACK for n in NEW_NAMES))
        check("6c. 其余分组不受影响(rag 照走 registry)",
              rag_after.source != SOURCE_FALLBACK and rag_after.version == promoted[RAG_ANSWER])
    finally:
        settings.MLFLOW_PROMPTS_GROUPS = (
            "global,fragments,router,chat,rag,interview,judge,exam,resume,email"
        )  # 恢复演练前白名单(仅进程内,不落盘)
        loader._fetch_from_registry = real_fetch
        settings.MLFLOW_PROMPTS_CACHE_TTL_SECONDS = 60
        loader.clear_prompt_cache()

    mlflow.flush_trace_async_logging(terminate=True)
    print(f"\nUI: {settings.MLFLOW_TRACKING_URI}")
    if FAILURES:
        print(f"FAILED {len(FAILURES)}: {FAILURES}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
