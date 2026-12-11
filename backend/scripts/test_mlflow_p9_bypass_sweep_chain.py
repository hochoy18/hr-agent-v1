#!/usr/bin/env python3
# ⚠️ 已失活(Issue #19 / PR-2,2026-12-11):settings.MLFLOW_PROMPTS_* 与
# linkedPrompts 内部 API 已删,本脚本现跑必炸;断言的 registry 面证据已换轨
# 至 scripts/test_langfuse_p2_prompts.py。全量改写 test_langfuse_p0–p10 归
# PR-3(docs/plan-langfuse-migration.md §3),届时删除本文件。
"""T9 P2 旁路扫尾真实环境自测 + 单分组回滚演练(Issue #10)。

    .venv/bin/python scripts/test_mlflow_p9_bypass_sweep_chain.py

前置:本地 MLflow server 已启动(见 docs/runbook-mlflow.md;本脚本自己会跑
sync + 晋升,无需预跑 sync_prompts.py)。

验证项(对齐 Issue #10 验收标准;执行顺序与编号一致):
  0. sync(幂等)→ T9 六名字(连同既有分组)@production 晋升;
  1. AC1 白名单十六分组全开时,六宿主在**开启态**经真实调用点渲染与事实源逐字节
     一致(registry 内容=事实源,双保险;白名单关闭态对迁移前的字节判据在
     prompt_render_diff 的 T9 键,基线=迁移前代码捕获;唯三归一键为预期差异,
     见 docs/prompt-inventory.md T9 节)。含 context_wrap 双写合并复核:
     generate/stream 两条路径送模型的 user 消息同值;
  2. AC2 端点与后台任务在真实 registry 上复核:wf1 端点 query=链侧
     jd.parse_requirements 宿主渲染(归一后同户头同字节),wf4=interview.plan_query,
     wf5=exam.intent_parse;资产纪律——kb./docs. 户头恰好各一、registry 版含
     {{documents}}/{{content}} 槽而不含候选数据、exam.intent_parse 的 JSON
     单括号字面原样;
  3. trace 根 span 的 linkedPrompts 可见六名字的版本号;
  4. 别名移动演练(两级回滚之一)@ kb.document_select(system+user 完整往返宿主):
     注册临时标记版本(槽位保留)→晋升→TTL 自然到期解析到新文案(候选数据仍随
     调用点)→同批他名与其余分组不受影响→@production 指回旧版秒级回到事实源
     字节→演练版本删除,终态与 Git 事实源一致;
  5. 白名单移出 kb,docs(两级回滚之二,最轻):两宿主零网络回兜底(渲染=事实源
     字节、source=fallback),本批其余四宿主(既有分组)照走 registry。
顺序纪律(p2/p3/p5/p8 同款):读回 trace(第 3 步)在演练改 registry(第 4 步)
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
    "global.context_wrap", "global.suggestions", "router.intent_classify",
    "exam.intent_parse", "kb.document_select", "docs.semantic_split",
]
GROUPS16 = (
    "global,fragments,router,chat,rag,interview,judge,exam,resume,email,"
    "jd,criteria,editing,resources,kb,docs"
)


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
    from types import SimpleNamespace
    from uuid import UUID

    import asyncio
    import json

    import mlflow
    import mlflow.genai
    from mlflow.tracking import MlflowClient

    from app.core.config import settings
    from app.prompts import loader
    from app.prompts.catalog import (
        DOCS_SEMANTIC_SPLIT,
        EXAM_INTENT_PARSE,
        GLOBAL_CONTEXT_WRAP,
        GLOBAL_CONTEXT_WRAP_USER,
        GLOBAL_SUGGESTIONS,
        GLOBAL_SUGGESTIONS_USER,
        INTERVIEW_PLAN_QUERY,
        JD_PARSE_REQUIREMENTS,
        KB_DOCUMENT_SELECT,
        PROMPTS,
        RAG_ANSWER,
        ROUTER_INTENT_CLASSIFY,
        ROUTER_INTENT_CLASSIFY_USER,
    )
    from app.prompts.exam import EXAM_INTENT_PARSE_USER
    from app.prompts.interview import INTERVIEW_PLAN_QUERY_USER
    from app.prompts.kb_docs import (
        DOCS_SEMANTIC_SPLIT_SYSTEM,
        DOCS_SEMANTIC_SPLIT_USER,
        KB_DOCUMENT_SELECT_SYSTEM,
        KB_DOCUMENT_SELECT_USER,
    )
    from app.prompts.loader import SOURCE_FALLBACK, load_prompt
    from app.prompts.resources import JD_PARSE_REQUIREMENTS_USER

    # 白名单:十六分组全开(T9 新入 kb,docs;其余为对照面)
    settings.MLFLOW_PROMPTS_ENABLED = True
    settings.MLFLOW_PROMPTS_GROUPS = GROUPS16
    settings.MLFLOW_PROMPTS_ALIAS = "production"
    loader.clear_prompt_cache()

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(f"{settings.MLFLOW_EXPERIMENT_NAME}-p9-bypass-sweep")
    loader._tracking_uri_set = True  # 脚本已设 URI+实验,防 loader 首取数切走活跃实验
    client = MlflowClient()

    # ---- 样本输入(与 prompt_render_diff T9 节 / test_prompt_t9 同构) ----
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

    compact = [
        {"document_id": c["document_id"], "filename": c["filename"]}
        for c in KB_CANDIDATES
    ]
    docs_json = json.dumps(compact, ensure_ascii=False)
    expected = {
        GLOBAL_CONTEXT_WRAP: fill(GLOBAL_CONTEXT_WRAP_USER, context=CTX, message=Q),
        GLOBAL_SUGGESTIONS: fill(GLOBAL_SUGGESTIONS_USER, query=SUGG_QUERY, context=SUGG_CTX),
        ROUTER_INTENT_CLASSIFY: fill(ROUTER_INTENT_CLASSIFY_USER, query=Q),
        KB_DOCUMENT_SELECT: [
            {"role": "system", "content": KB_DOCUMENT_SELECT_SYSTEM},
            {"role": "user", "content": fill(
                KB_DOCUMENT_SELECT_USER, question=KB_QUESTION, documents=docs_json)},
        ],
        DOCS_SEMANTIC_SPLIT: [
            {"role": "system", "content": DOCS_SEMANTIC_SPLIT_SYSTEM},
            {"role": "user", "content": fill(
                DOCS_SEMANTIC_SPLIT_USER, content=SEM_CONTENT)},
        ],
        EXAM_INTENT_PARSE: fill(EXAM_INTENT_PARSE_USER, text=EXAM_INTENT_TEXT),
        JD_PARSE_REQUIREMENTS: fill(
            JD_PARSE_REQUIREMENTS_USER, memory_section="", text=REQUIREMENTS_TEXT),
        INTERVIEW_PLAN_QUERY: INTERVIEW_PLAN_QUERY_USER,
    }

    # ---- 离线桩(与 test_prompt_t9 同款:零网络到 LLM/Dify,只有 registry 取数) ----

    def fake_openai_client(sink: list, reply_content: str = "x"):
        async def create(model=None, messages=None, stream=False, **kw):
            sink.append([dict(m) for m in messages])
            if stream:
                async def _gen():
                    yield SimpleNamespace(
                        choices=[SimpleNamespace(delta=SimpleNamespace(content="x"))])
                    yield SimpleNamespace(choices=[])
                return _gen()
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=reply_content))])
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    llm_sink: list = []
    from app.services.llm_service import LLMService
    llm = LLMService()
    llm.client = fake_openai_client(llm_sink)

    class _RecordingGen:
        def __init__(self, sink):
            self.sink = sink

        async def generate_response(self, message=None, **kwargs):
            self.sink.append(message)
            return "resume_screening"

    from app.services.intent_service import IntentService
    intent_sink: list = []
    intent_svc = IntentService(db=None)
    intent_svc.llm_service = _RecordingGen(intent_sink)

    from app.services.kb_selection_service import KBSelectionService
    kb_sink: list = []
    kb_svc = object.__new__(KBSelectionService)
    kb_svc.llm_service = SimpleNamespace(
        llm_model="fake",
        client=fake_openai_client(kb_sink, reply_content='{"document_id": "d1", "confidence": 0.9}'),
    )

    from app.services.enhanced_document_service import EnhancedDocumentService
    docs_sink: list = []
    docs_svc = object.__new__(EnhancedDocumentService)
    docs_svc.llm_service = SimpleNamespace(
        llm_model="fake", client=fake_openai_client(docs_sink, reply_content=SEM_POINTS))

    # 端点桩(wf1/wf4/wf5):Dify 记录 query,服务面最小替代
    import app.api.v1.endpoints.hr_workflows as hwe
    from app.schemas.intent import ExamIntentParseRequest, RequirementParseRequest

    endpoint_sink: list = []

    class _FakeDify:
        def __init__(self, *a, **k):
            pass

        async def call_workflow_sync(self, workflow_type=None, query=None,
                                     conversation_id=None, additional_inputs=None):
            endpoint_sink.append(query)
            return {"answer": "x"}

    class _NoKB:
        def __init__(self, db):
            pass

        async def select_kb_for_question(self, question, user_id, max_candidates=100):
            return {}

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

    hwe.DifyService = _FakeDify
    hwe.KBSelectionService = _NoKB
    hwe.JobDescriptionService = _JDService

    def render_all_hosts():
        """六个真实调用点各渲染一次,送模型/送 Dify 的最终字节入 sink。"""
        asyncio.run(llm.generate_response(Q, context=CTX))
        asyncio.run(_stream_once())
        asyncio.run(llm.generate_suggestions(SUGG_QUERY, SUGG_CTX))
        asyncio.run(intent_svc.classify_intent_with_llm(Q))
        asyncio.run(kb_svc.select_best_document(KB_QUESTION, KB_CANDIDATES))
        asyncio.run(docs_svc.get_semantic_split_points(SEM_CONTENT))
        asyncio.run(hwe.parse_exam_intent(
            ExamIntentParseRequest(text=EXAM_INTENT_TEXT),
            current_user=SimpleNamespace(id=UUID(int=8)), db=None))
        return llm_sink

    async def _stream_once():
        async for _ in llm.stream_response(Q, context=CTX):
            pass

    def call_form_endpoints():
        endpoint_sink.clear()
        asyncio.run(hwe.parse_requirements(
            RequirementParseRequest(text=REQUIREMENTS_TEXT), current_user=None, db=None))
        asyncio.run(hwe.generate_interview_plan_by_resume(
            resume_id="r-1", conversation_id=None, stream=False,
            current_user=SimpleNamespace(id=UUID(int=9)), db=_EvalDB()))
        return endpoint_sink[0], endpoint_sink[1]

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
    promoted_new = {n: promoted[n] for n in NEW_NAMES}
    check("0b. 六个新名字已注册且 @production 齐(可重复跑)",
          all(n in PROMPTS and promoted[n] >= 1 for n in NEW_NAMES),
          f"@production: {promoted_new};本轮新注册: {registered or '无(此前已同步)'}")

    # ---- 1. AC1 开启态:真实调用点渲染 = 事实源字节,解析自 registry ----
    loader.clear_prompt_cache()
    with mlflow.start_span(name="p9-bypass-sweep-chain"):
        render_all_hosts()
        resolved = {n: load_prompt(n) for n in NEW_NAMES}
    rid = mlflow.get_last_active_trace_id() or ""

    check("1a. AC1 global.context_wrap 开启态渲染=事实源字节且非兜底",
          llm_sink[0][-1]["content"] == expected[GLOBAL_CONTEXT_WRAP]
          and resolved[GLOBAL_CONTEXT_WRAP].source != SOURCE_FALLBACK
          and resolved[GLOBAL_CONTEXT_WRAP].version == promoted[GLOBAL_CONTEXT_WRAP],
          f"v{resolved[GLOBAL_CONTEXT_WRAP].version}")
    check("1b. AC1 双写合并:stream 与 generate 的 user 消息同值同宿主",
          llm_sink[1][-1]["content"] == llm_sink[0][-1]["content"] == expected[GLOBAL_CONTEXT_WRAP])
    check("1c. AC1 global.suggestions 单条 user 渲染一致",
          llm_sink[2][-1]["content"] == expected[GLOBAL_SUGGESTIONS]
          and resolved[GLOBAL_SUGGESTIONS].source != SOURCE_FALLBACK,
          f"v{resolved[GLOBAL_SUGGESTIONS].version}")
    check("1d. AC1 router.intent_classify 渲染一致(遗留分类器进 router 分组)",
          intent_sink[-1] == expected[ROUTER_INTENT_CLASSIFY]
          and resolved[ROUTER_INTENT_CLASSIFY].source != SOURCE_FALLBACK,
          f"v{resolved[ROUTER_INTENT_CLASSIFY].version}")
    check("1e. AC1 kb.document_select system+user 完整往返渲染一致",
          kb_sink[-1] == expected[KB_DOCUMENT_SELECT]
          and resolved[KB_DOCUMENT_SELECT].source != SOURCE_FALLBACK,
          f"v{resolved[KB_DOCUMENT_SELECT].version}")
    check("1f. AC1 docs.semantic_split 渲染一致(截断成品走数据块)",
          docs_sink[-1] == expected[DOCS_SEMANTIC_SPLIT]
          and resolved[DOCS_SEMANTIC_SPLIT].source != SOURCE_FALLBACK,
          f"v{resolved[DOCS_SEMANTIC_SPLIT].version}")
    check("1g. AC1 wf5 端点旁路 exam.intent_parse 渲染一致",
          endpoint_sink[-1] == expected[EXAM_INTENT_PARSE]
          and resolved[EXAM_INTENT_PARSE].source != SOURCE_FALLBACK,
          f"v{resolved[EXAM_INTENT_PARSE].version}")

    # ---- 2. 端点归一复核 + 资产纪律(真实 registry) ----
    wf1_query, wf4_query = call_form_endpoints()
    check("2a. wf1 端点归一后 query=链侧 jd.parse_requirements 宿主渲染(同户头同字节)",
          wf1_query == expected[JD_PARSE_REQUIREMENTS])
    check("2b. wf4 端点归一后 query=interview.plan_query 零槽宿主",
          wf4_query == expected[INTERVIEW_PLAN_QUERY])
    registry_names = [p.name for p in mlflow.genai.search_prompts()]
    check("2c. kb./docs. 前缀户头恰好各一",
          sorted(n for n in registry_names if n.startswith("kb.")) == ["kb.document_select"]
          and sorted(n for n in registry_names if n.startswith("docs.")) == ["docs.semantic_split"])
    reg_text = "".join(
        m["content"] for m in mlflow.genai.load_prompt(KB_DOCUMENT_SELECT).template)
    check("2d. registry 版含 {{documents}} 槽、不含候选文档数据(ADR 0003)",
          "{{documents}}" in reg_text and "考勤制度" not in reg_text)
    reg_exam = "".join(
        m["content"] for m in mlflow.genai.load_prompt(EXAM_INTENT_PARSE).template)
    check("2e. exam.intent_parse registry 版 JSON 单括号字面原样保留",
          "JSON字段定义：{" in reg_exam and "{{text}}" in reg_exam)

    # ---- 读回 trace(必须在演练改 registry 之前) ----
    print("\n>> flush 并读回 trace")
    mlflow.flush_trace_async_logging()
    trace = fetch_trace(mlflow, rid)
    linked = str(trace.data.spans[0].attributes.get("mlflow.linkedPrompts", "")) if trace else ""
    check("3. trace 可见六名字及版本号(link_to_model)",
          all(n in linked for n in NEW_NAMES) and str(promoted[KB_DOCUMENT_SELECT]) in linked,
          linked[:180])

    # ---- 4. 别名移动演练 @ kb.document_select(system+user 宿主;trace 已读回) ----
    drill_system = "【回滚演练标记】" + KB_DOCUMENT_SELECT_SYSTEM
    drill_pv = mlflow.genai.register_prompt(
        name=KB_DOCUMENT_SELECT,
        template=[
            {"role": "system", "content": drill_system},
            {"role": "user", "content": KB_DOCUMENT_SELECT_USER},
        ],
        commit_message="T9 回滚演练临时版本(演练后删除)",
        tags={"note": "rollback-drill", "git_sha": "DRILL-NOT-FROM-GIT"},
    )
    drill_version = int(drill_pv.version)
    old_version = promoted[KB_DOCUMENT_SELECT]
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
    asyncio.run(kb_svc.select_best_document(KB_QUESTION, KB_CANDIDATES))  # 回温旧版本
    mlflow.genai.set_prompt_alias(KB_DOCUMENT_SELECT, "production", drill_version)
    seen_new = wait_for_version(KB_DOCUMENT_SELECT, drill_version)
    kb_sink.clear()
    asyncio.run(kb_svc.select_best_document(KB_QUESTION, KB_CANDIDATES))
    others_mid = {
        DOCS_SEMANTIC_SPLIT: load_prompt(DOCS_SEMANTIC_SPLIT),
        GLOBAL_CONTEXT_WRAP: load_prompt(GLOBAL_CONTEXT_WRAP),
        EXAM_INTENT_PARSE: load_prompt(EXAM_INTENT_PARSE),
        RAG_ANSWER: load_prompt(RAG_ANSWER),
    }
    check("4a. kb.document_select 晋升标记版本,秒级生效(不发版、不重启)",
          seen_new is not None
          and kb_sink[-1][0]["content"].startswith("【回滚演练标记】")
          and kb_sink[-1][1]["content"].startswith(f"Question: {KB_QUESTION}")
          and docs_json in kb_sink[-1][1]["content"],
          f"v{old_version}→v{drill_version} 生效 {seen_new:.1f}s" if seen_new else "30s 内未生效")
    check("4b. 别名移动只作用于 kb.document_select(同批他名与其余分组仍在原晋升版)",
          all(o.version == promoted[n] and o.source != SOURCE_FALLBACK
              for n, o in others_mid.items()),
          {n: f"v{o.version}" for n, o in others_mid.items()})

    mlflow.genai.set_prompt_alias(KB_DOCUMENT_SELECT, "production", old_version)
    rolled_back = wait_for_version(KB_DOCUMENT_SELECT, old_version)
    kb_sink.clear()
    asyncio.run(kb_svc.select_best_document(KB_QUESTION, KB_CANDIDATES))
    check("4c. @production 指回旧版本,秒级回到事实源字节",
          rolled_back is not None and kb_sink[-1] == expected[KB_DOCUMENT_SELECT],
          f"回滚生效 {rolled_back:.2f}s(≤TTL=5s)" if rolled_back else "30s 内未回滚")
    client.delete_prompt_version(KB_DOCUMENT_SELECT, drill_version)
    try:
        gone = client.get_prompt_version(KB_DOCUMENT_SELECT, drill_version) is None
    except Exception:
        gone = True
    final = load_prompt(KB_DOCUMENT_SELECT)
    check("4d. 演练版本已删除,终态 @production 与 Git 事实源一致",
          gone and final.version == old_version and final.source != SOURCE_FALLBACK,
          f"final v{final.version}")

    # ---- 5. 白名单移出 kb,docs = 分组级回滚(最轻的一级) ----
    real_fetch = loader._fetch_from_registry
    fetches: list[str] = []
    loader._fetch_from_registry = lambda name, alias: (fetches.append(name), real_fetch(name, alias))[1]
    try:
        settings.MLFLOW_PROMPTS_GROUPS = GROUPS16.replace(",kb,docs", "")
        loader.clear_prompt_cache()
        kb_sink.clear()
        docs_sink.clear()
        asyncio.run(kb_svc.select_best_document(KB_QUESTION, KB_CANDIDATES))
        asyncio.run(docs_svc.get_semantic_split_points(SEM_CONTENT))
        fb_kb = load_prompt(KB_DOCUMENT_SELECT)
        fb_docs = load_prompt(DOCS_SEMANTIC_SPLIT)
        kept = {n: load_prompt(n) for n in
                (GLOBAL_CONTEXT_WRAP, GLOBAL_SUGGESTIONS, ROUTER_INTENT_CLASSIFY, EXAM_INTENT_PARSE)}
        check("5a. 白名单移出 kb,docs:两宿主零网络回兜底(渲染=事实源字节)",
              kb_sink[-1] == expected[KB_DOCUMENT_SELECT]
              and docs_sink[-1] == expected[DOCS_SEMANTIC_SPLIT]
              and KB_DOCUMENT_SELECT not in fetches and DOCS_SEMANTIC_SPLIT not in fetches,
              f"窗口期解析请求: {fetches}")
        check("5b. 回退态 source 诚实记 fallback",
              fb_kb.source == SOURCE_FALLBACK and fb_docs.source == SOURCE_FALLBACK)
        check("5c. 本批其余四宿主(既有分组)与 rag 照走 registry",
              all(o.source != SOURCE_FALLBACK and o.version == promoted[n]
                  for n, o in kept.items()))
    finally:
        settings.MLFLOW_PROMPTS_GROUPS = GROUPS16  # 恢复演练前白名单(仅进程内,不落盘)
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
    sys.exit(main())
