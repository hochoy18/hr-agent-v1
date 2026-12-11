#!/usr/bin/env python3
# ⚠️ 已失活(Issue #19 / PR-2,2026-12-11):settings.MLFLOW_PROMPTS_* 与
# linkedPrompts 内部 API 已删,本脚本现跑必炸;断言的 registry 面证据已换轨
# 至 scripts/test_langfuse_p2_prompts.py。全量改写 test_langfuse_p0–p10 归
# PR-3(docs/plan-langfuse-migration.md §3),届时删除本文件。
"""T7 编辑/资源链真实环境自测 + 分组回滚演练(Issue #8)。

    .venv/bin/python scripts/test_mlflow_p7_editing_resources_chain.py

前置:本地 MLflow server 已启动(见 docs/runbook-mlflow.md;本脚本自己会跑
sync + 晋升,无需预跑 sync_prompts.py)。

验证项(对齐 Issue #8 验收标准;执行顺序与编号一致):
  0. sync(幂等)→ 十个新名字(连同既有分组)@production 晋升;
  1. AC1 白名单含 jd,criteria,editing,resources(interview 已在名单)时,十宿主在
     **开启态**经真实调用点渲染与事实源逐字节一致(registry 内容=事实源,双保险;
     白名单关闭态对迁移前的字节判据在 prompt_render_diff 的 T7 十二键,
     基线=未重构代码捕获);
  2. AC2 同名户头、无第二户头,在真实 registry 上复核:
     a. 户头恰好 = editing.×4 + resources.delete_request_parse + jd.×2 +
        criteria.generate_query + interview.plan_query/candidate_resolve;
     b. 引导句"请基于以下招聘需求生成一份"/"生成简历初筛评分标准，总分100分"
        在 registry 全库各只挂一个户头;
     c. REST 端点 generate-jd 与 agent 链 _build_jd_query 开 jd 白名单后同取
        `jd.generate_query` 一个名字(端点零改动即被治理);
  3. trace 根 span 的 linkedPrompts 可见十个名字的版本号;
  4. 别名移动演练(两级回滚之一)@ editing.jd_rewrite:注册临时标记版本(槽位
     保留)→晋升→TTL 自然到期解析到新文案(原 JD/修改要求仍随调用点),同组他名与
     jd/interview 不受影响;@production 指回旧版秒级回到事实源字节;演练版本
     删除,终态与 Git 事实源一致;
  5. 白名单移出 jd,criteria,editing,resources(两级回滚的另一级,最轻;各分组
     独立回滚 = AC"各分组可独立回滚"):八宿主零网络回兜底(渲染=事实源字节、
     source=fallback),同批迁入的 interview 两宿主与其余分组照走 registry。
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
    "editing.jd_request_parse", "editing.criteria_request_parse",
    "editing.jd_rewrite", "editing.criteria_rewrite",
    "resources.delete_request_parse", "jd.parse_requirements",
    "jd.generate_query", "criteria.generate_query",
    "interview.plan_query", "interview.candidate_resolve",
]
T7_NEW_GROUPS = "jd,criteria,editing,resources"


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
    import asyncio
    from types import SimpleNamespace
    from uuid import UUID

    from app.core.config import settings
    from app.prompts import loader
    from app.prompts.catalog import (
        CRITERIA_GENERATE_QUERY,
        FRAGMENTS_MEMORY_HEADER,
        EDITING_CRITERIA_REQUEST_PARSE,
        EDITING_CRITERIA_REWRITE,
        EDITING_JD_REWRITE,
        EDITING_JD_REQUEST_PARSE,
        INTERVIEW_CANDIDATE_RESOLVE,
        INTERVIEW_PLAN_QUERY,
        JD_GENERATE_QUERY,
        JD_PARSE_REQUIREMENTS,
        PROMPTS,
        RAG_ANSWER,
        RESOURCES_DELETE_REQUEST_PARSE,
    )
    from app.prompts.dify_queries import (
        CRITERIA_GENERATE_QUERY_USER,
        JD_GENERATE_QUERY_USER,
    )
    from app.prompts.editing import (
        EDITING_CRITERIA_REQUEST_PARSE_USER,
        EDITING_CRITERIA_REWRITE_USER,
        EDITING_JD_REQUEST_PARSE_USER,
        EDITING_JD_REWRITE_USER,
    )
    from app.prompts.interview import (
        INTERVIEW_CANDIDATE_RESOLVE_USER,
        INTERVIEW_PLAN_QUERY_USER,
    )
    from app.prompts.loader import SOURCE_FALLBACK, load_prompt
    from app.prompts.resources import (
        JD_PARSE_REQUIREMENTS_USER,
        RESOURCES_DELETE_REQUEST_PARSE_USER,
    )
    from app.services.agent_service import AgentService

    # 白名单:既有七组 + T7 新四组(interview 已在名单,plan_query/candidate_resolve
    # 随本批 sync+晋升自动生效;exam/resume/email 为 T8 对照面)
    WHITELIST = f"global,fragments,router,chat,rag,interview,judge,exam,resume,email,{T7_NEW_GROUPS}"
    settings.MLFLOW_PROMPTS_ENABLED = True
    settings.MLFLOW_PROMPTS_GROUPS = WHITELIST
    settings.MLFLOW_PROMPTS_ALIAS = "production"
    loader.clear_prompt_cache()

    import mlflow
    import mlflow.genai
    from mlflow.tracking import MlflowClient

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(f"{settings.MLFLOW_EXPERIMENT_NAME}-p7-editing-resources")
    loader._tracking_uri_set = True  # 脚本已设 URI+实验,防 loader 首取数切走活跃实验
    client = MlflowClient()

    # ---- 样本输入(与 prompt_render_diff / test_prompt_t7 同构) ----
    MEM = "用户: 帮我生成JD\n助手: 好的，已完成"
    JD_CONTENT = "岗位：后端工程师\n职责：…\n要求：…"
    EDIT_JD_MSG = "把上次那个后端工程师 JD 的薪资改成 35-60K，地点改为长沙"
    EDIT_CRITERIA_MSG = "评分标准里项目经验占比调到 40%"
    REWRITE_INSTRUCTIONS = "把薪资改成 35-60K，并补充 K8s 技能要求"
    DELETE_MSG = "删掉刚才生成的后端工程师 JD"
    REQUIREMENTS_TEXT = "招一名杭州后端工程师，3年以上经验，本科，30-50K，会Python和Go"
    RESOLVE_MSG = "给张三生成面试计划"
    CAND_A = "11111111-1111-1111-1111-111111111111"
    CAND_B = "22222222-2222-2222-2222-222222222222"
    CANDIDATES = [
        {"id": CAND_A, "name": "张三", "filename": "zhangsan.pdf", "position": "后端工程师", "score": 82},
        {"id": CAND_B, "name": None, "filename": "lisi.pdf", "position": None, "score": None},
    ]
    CANDIDATE_TEXT = (
        f"- id={CAND_A}；姓名=张三；文件=zhangsan.pdf；岗位=后端工程师；分数=82\n"
        f"- id={CAND_B}；姓名=未提取；文件=lisi.pdf；岗位=未提及；分数=未评分"
    )
    PARSE_FIELDS = {
        "job_title": "后端工程师", "department": "研发部", "location": "杭州",
        "salary": "30-50K", "experience": "3年+", "education": "本科",
        "skills": ["Python", "Go"],
    }

    def make_agent(reply: str = "{}", sink: dict | None = None):
        seen = sink if sink is not None else {}

        class _LLM:
            async def generate_response(self, message=None, **kwargs):
                seen["prompt"] = message
                return reply

        agent = object.__new__(AgentService)
        agent.db = None
        agent.llm_service = _LLM()
        return agent, seen

    def make_resolve_agent(reply: str, sink: dict | None = None):
        agent, seen = make_agent(reply, sink)

        async def _recent(user_id, limit: int = 50):
            return CANDIDATES

        agent._recent_resume_candidates = _recent
        return agent, seen

    def expected_bytes(agent):
        mem_block = agent._format_memory_for_prompt(MEM)
        return {
            EDITING_JD_REQUEST_PARSE: fill(
                EDITING_JD_REQUEST_PARSE_USER, memory_section=mem_block, message=EDIT_JD_MSG),
            EDITING_CRITERIA_REQUEST_PARSE: fill(
                EDITING_CRITERIA_REQUEST_PARSE_USER, memory_section=mem_block, message=EDIT_CRITERIA_MSG),
            EDITING_JD_REWRITE: fill(
                EDITING_JD_REWRITE_USER, original_content=JD_CONTENT, edit_instructions=REWRITE_INSTRUCTIONS),
            EDITING_CRITERIA_REWRITE: fill(
                EDITING_CRITERIA_REWRITE_USER, original_content=JD_CONTENT, edit_instructions=REWRITE_INSTRUCTIONS),
            RESOURCES_DELETE_REQUEST_PARSE: fill(
                RESOURCES_DELETE_REQUEST_PARSE_USER, message=DELETE_MSG),
            JD_PARSE_REQUIREMENTS: fill(
                JD_PARSE_REQUIREMENTS_USER, memory_section=mem_block, text=REQUIREMENTS_TEXT),
            # 两条生成 query 的期望直接写字面(label 块按链侧字段推导展开),
            # 不经 build_* —— 否则开启态下期望值本身也吃到 registry,核对失去意义
            JD_GENERATE_QUERY: fill(
                JD_GENERATE_QUERY_USER, requirements=REQUIREMENTS_TEXT,
                label_lines="\n岗位名称：后端工程师\n部门：研发部\n工作地点：杭州"
                            "\n薪资范围：30-50K\n经验要求：3年+\n学历要求：本科"
                            "\n技能要求：Python、Go"),
            CRITERIA_GENERATE_QUERY: fill(
                CRITERIA_GENERATE_QUERY_USER, jd_content=JD_CONTENT, label_lines=""),
            INTERVIEW_PLAN_QUERY: INTERVIEW_PLAN_QUERY_USER,
            INTERVIEW_CANDIDATE_RESOLVE: fill(
                INTERVIEW_CANDIDATE_RESOLVE_USER, memory_section=mem_block,
                message=RESOLVE_MSG, candidate_list=CANDIDATE_TEXT),
        }

    def render_all_hosts(sink: dict) -> dict:
        """十个宿主全部经真实调用点渲染一次,产出 name -> 渲染文本。"""
        out: dict = {}
        agent, seen = make_agent('{"keyword":"后端工程师","changes":"薪资改为35-60K"}', sink)
        asyncio.run(agent._parse_jd_edit_request(EDIT_JD_MSG, MEM))
        out[EDITING_JD_REQUEST_PARSE] = sink["prompt"]
        agent, _ = make_agent('{"keyword":"项目经验","changes":"占比调到40%"}', sink)
        asyncio.run(agent._parse_criteria_edit_request(EDIT_CRITERIA_MSG, MEM))
        out[EDITING_CRITERIA_REQUEST_PARSE] = sink["prompt"]
        agent, _ = make_agent("修改后的正文首行\n其余保持原样", sink)
        asyncio.run(agent._rewrite_jd_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
        out[EDITING_JD_REWRITE] = sink["prompt"]
        agent, _ = make_agent("修改后的正文首行\n其余保持原样", sink)
        asyncio.run(agent._rewrite_criteria_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
        out[EDITING_CRITERIA_REWRITE] = sink["prompt"]
        agent, _ = make_agent(
            '{"resource_type":"jd","keyword":"后端工程师","context_reference":true,'
            '"latest":false,"delete_all":false,"confirm_context_low_scores":false}', sink)
        asyncio.run(agent._parse_delete_request(DELETE_MSG))
        out[RESOURCES_DELETE_REQUEST_PARSE] = sink["prompt"]
        agent, _ = make_agent('{"job_title":"后端工程师","skills":["Python","Go"]}', sink)
        asyncio.run(agent._parse_requirements(REQUIREMENTS_TEXT, "conv-p7", MEM))
        out[JD_PARSE_REQUIREMENTS] = sink["prompt"]
        agent, _ = make_agent("{}", sink)
        out[JD_GENERATE_QUERY] = agent._build_jd_query(REQUIREMENTS_TEXT, PARSE_FIELDS)
        out[CRITERIA_GENERATE_QUERY] = agent._build_scoring_criteria_query(JD_CONTENT)
        out[INTERVIEW_PLAN_QUERY] = agent._build_interview_plan_query()
        agent, _ = make_resolve_agent('{"status":"no_specific"}', sink)
        asyncio.run(agent._resolve_interview_candidate(
            RESOLVE_MSG, UUID("33333333-3333-3333-3333-333333333333"), MEM))
        out[INTERVIEW_CANDIDATE_RESOLVE] = sink["prompt"]
        return out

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
    check("0b. 十个新名字已注册且 @production 齐(可重复跑:重跑时无新注册也算过)",
          all(n in PROMPTS and promoted[n] >= 1 for n in NEW_NAMES),
          f"@production: { {n: promoted[n] for n in NEW_NAMES} };本轮新注册: {registered or '无(此前已同步)'}")

    # ---- 1. AC1 开启态:真实调用点渲染 = 事实源字节,解析自 registry ----
    loader.clear_prompt_cache()
    with mlflow.start_span(name="p7-editing-resources-chain"):
        sink: dict = {}
        rendered = render_all_hosts(sink)
        resolved = {n: load_prompt(n) for n in NEW_NAMES}
    rid = mlflow.get_last_active_trace_id() or ""
    expected = expected_bytes(make_agent()[0])

    ok1 = all(rendered[n] == expected[n] for n in NEW_NAMES)
    check("1a. AC1 十宿主开启态经真实调用点渲染=事实源字节",
          ok1, f"逐字节核对 {len(NEW_NAMES)} 宿主")
    check("1b. AC1 十个名字的解析均来自 registry(非兜底)且=晋升版本",
          all(resolved[n].source != SOURCE_FALLBACK and resolved[n].version == promoted[n]
              for n in NEW_NAMES),
          {n: f"v{resolved[n].version}/{resolved[n].source}" for n in NEW_NAMES})

    # ---- 2. AC2 同名户头、无第二户头(真实 registry 复核) ----
    registry_names = [p.name for p in mlflow.genai.search_prompts()]

    def _prefixes():
        got = sorted(n for n in registry_names if n.startswith(("editing.", "resources.", "jd.", "criteria.")))
        return got

    check("2a. 新四分组户头恰好 editing.×4+resources.×1+jd.×2+criteria.×1(不多立户)",
          _prefixes() == sorted([
              EDITING_JD_REQUEST_PARSE, EDITING_CRITERIA_REQUEST_PARSE,
              EDITING_JD_REWRITE, EDITING_CRITERIA_REWRITE,
              RESOURCES_DELETE_REQUEST_PARSE, JD_PARSE_REQUIREMENTS,
              JD_GENERATE_QUERY, CRITERIA_GENERATE_QUERY,
          ]), _prefixes())
    check("2b. interview 分组户头 = T5 三宿主 + T7 两宿主,共五个",
          sorted(n for n in registry_names if n.startswith("interview.")) == sorted([
              "interview.speaker_role", "interview.qa_judge", "interview.analysis",
              INTERVIEW_PLAN_QUERY, INTERVIEW_CANDIDATE_RESOLVE,
          ]))

    def _registry_text(name):
        # 全库扫引导句时容忍非托管户头(如 UI 手工建的空壳 test1):取不到版本=无文本
        try:
            tpl = mlflow.genai.load_prompt(name).template
        except Exception:
            return ""
        return "".join(m["content"] for m in tpl) if isinstance(tpl, list) else str(tpl)

    # 引导句键从事实源常量首段推导,脚本内不再抄一份字面量(单事实源扫描按设计覆盖 scripts)
    jd_key = JD_GENERATE_QUERY_USER.split("{{")[0]
    cr_key = CRITERIA_GENERATE_QUERY_USER.split("\n")[0]
    jd_leads = [n for n in registry_names if jd_key in _registry_text(n)]
    cr_leads = [n for n in registry_names if cr_key in _registry_text(n)]
    check("2c. AC2 registry 全库两条生成 query 引导句各只挂一个户头",
          jd_leads == [JD_GENERATE_QUERY] and cr_leads == [CRITERIA_GENERATE_QUERY],
          f"jd={jd_leads}, criteria={cr_leads}(全库 {len(registry_names)} 户头,"
          f"含非托管: {[n for n in registry_names if n not in PROMPTS]})")

    # 端点与链同户头:开 jd 白名单,两侧同取一个名字
    import app.api.v1.endpoints.hr_workflows as hwe
    from app.schemas.job_description import JDGenerateRequest

    queries: list = []

    class _FakeDify:
        def __init__(self, *a, **k):
            pass

        async def call_workflow_sync(self, workflow_type=None, query=None,
                                     conversation_id=None, additional_inputs=None):
            queries.append(query)
            return {"answer": "x"}

    hwe.DifyService = _FakeDify
    loader.clear_prompt_cache()
    real_fetch = loader._fetch_from_registry
    fetches: list[str] = []
    loader._fetch_from_registry = lambda name, alias: (fetches.append(name), real_fetch(name, alias))[1]
    try:
        asyncio.run(hwe.generate_job_description(
            JDGenerateRequest(requirements=REQUIREMENTS_TEXT, position_title="后端工程师",
                              department="研发部", experience_level="3年", stream=False),
            current_user=None, db=None,
        ))
        agent, _ = make_agent("{}")
        chain_out = agent._build_jd_query(REQUIREMENTS_TEXT, PARSE_FIELDS)
    finally:
        loader._fetch_from_registry = real_fetch
    endpoint_lead = JD_GENERATE_QUERY_USER.split("{{")[0]
    check("2d. AC2 端点 generate-jd 与链 _build_jd_query 同走 jd.generate_query 一个户头",
          queries[0].startswith(endpoint_lead) and chain_out.startswith(endpoint_lead)
          and set(fetches) == {JD_GENERATE_QUERY},
          f"窗口取数: {fetches}")

    # ---- 读回 trace(必须在演练改 registry 之前) ----
    print("\n>> flush 并读回 trace")
    mlflow.flush_trace_async_logging()
    trace = fetch_trace(mlflow, rid)
    linked = str(trace.data.spans[0].attributes.get("mlflow.linkedPrompts", "")) if trace else ""
    check("3. trace 可见十个名字及版本号(link_to_model)",
          all(n in linked for n in NEW_NAMES) and str(promoted[EDITING_JD_REWRITE]) in linked,
          linked[:180])

    # ---- 4. 别名移动演练 @ editing.jd_rewrite(改 registry 前 trace 已读回) ----
    # 标记前置而非 replace 句式字面量,避免脚本复刻事实源引导句
    drill_content = "【回滚演练标记】" + EDITING_JD_REWRITE_USER
    drill_pv = mlflow.genai.register_prompt(
        name=EDITING_JD_REWRITE,
        template=[{"role": "user", "content": drill_content}],
        commit_message="T7 回滚演练临时版本(演练后删除)",
        tags={"note": "rollback-drill", "git_sha": "DRILL-NOT-FROM-GIT"},
    )
    drill_version = int(drill_pv.version)
    old_version = promoted[EDITING_JD_REWRITE]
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
    render_all_hosts({})  # 回温旧版本,模拟在跑的请求流
    mlflow.genai.set_prompt_alias(EDITING_JD_REWRITE, "production", drill_version)
    seen_new = wait_for_version(EDITING_JD_REWRITE, drill_version)
    agent, seen = make_agent("改后 JD 正文")
    asyncio.run(agent._rewrite_jd_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
    others_mid = {
        EDITING_JD_REQUEST_PARSE: load_prompt(EDITING_JD_REQUEST_PARSE),
        JD_GENERATE_QUERY: load_prompt(JD_GENERATE_QUERY),
        INTERVIEW_PLAN_QUERY: load_prompt(INTERVIEW_PLAN_QUERY),
        RAG_ANSWER: load_prompt(RAG_ANSWER),
    }
    check("4a. editing.jd_rewrite 晋升标记版本,秒级生效(不发版、不重启),数据块照旧",
          seen_new is not None and seen["prompt"].startswith("【回滚演练标记】")
          and f"原 JD：\n{JD_CONTENT}" in seen["prompt"]
          and f"用户修改要求：\n{REWRITE_INSTRUCTIONS}" in seen["prompt"],
          f"v{old_version}→v{drill_version} 生效 {seen_new:.1f}s" if seen_new else "30s 内未生效")
    check("4b. 别名移动只作用于 editing.jd_rewrite(同组他名与 jd/interview/rag 均在原晋升版)",
          all(o.version == promoted[n] and o.source != SOURCE_FALLBACK for n, o in others_mid.items()),
          {n: f"v{o.version}" for n, o in others_mid.items()})

    mlflow.genai.set_prompt_alias(EDITING_JD_REWRITE, "production", old_version)
    rolled_back = wait_for_version(EDITING_JD_REWRITE, old_version)
    agent, seen = make_agent("改后 JD 正文")
    asyncio.run(agent._rewrite_jd_content(JD_CONTENT, REWRITE_INSTRUCTIONS))
    check("4c. @production 指回旧版本,秒级回到事实源字节",
          rolled_back is not None and seen["prompt"] == expected[EDITING_JD_REWRITE],
          f"回滚生效 {rolled_back:.2f}s(≤TTL=5s)" if rolled_back else "30s 内未回滚")
    client.delete_prompt_version(EDITING_JD_REWRITE, drill_version)
    try:
        gone = client.get_prompt_version(EDITING_JD_REWRITE, drill_version) is None
    except Exception:
        gone = True
    final = load_prompt(EDITING_JD_REWRITE)
    check("4d. 演练版本已删除,终态 @production 与 Git 事实源一致",
          gone and final.version == old_version and final.source != SOURCE_FALLBACK,
          f"final v{final.version}")

    # ---- 5. 白名单移出 jd,criteria,editing,resources = 分组级回滚(最轻的一级) ----
    fetches2: list[str] = []
    real_fetch = loader._fetch_from_registry
    loader._fetch_from_registry = lambda name, alias: (fetches2.append(name), real_fetch(name, alias))[1]
    try:
        settings.MLFLOW_PROMPTS_GROUPS = WHITELIST.replace(f",{T7_NEW_GROUPS}", "")
        loader.clear_prompt_cache()
        rendered2 = render_all_hosts({})
        control_interview = load_prompt(INTERVIEW_PLAN_QUERY)
        check("5a. 移出四分组:八宿主零网络回兜底(渲染=事实源字节)",
              all(rendered2[n] == expected[n] for n in NEW_NAMES
                  if not n.startswith("interview."))
              # 窗口期只允许出现仍开着的分组的解析:fragments 头(memory_section 照常取)
              # + interview 两宿主(对照,必须吃到 registry);八个回滚名一个都不许出现
              and set(fetches2) == {FRAGMENTS_MEMORY_HEADER,
                                    INTERVIEW_PLAN_QUERY, INTERVIEW_CANDIDATE_RESOLVE}
              and control_interview.source != SOURCE_FALLBACK,
              f"窗口期解析请求: {fetches2}")
        check("5b. 回退态 source 诚实记 fallback(新四组)",
              all(load_prompt(n).source == SOURCE_FALLBACK for n in NEW_NAMES
                  if not n.startswith("interview.")))
        check("5c. interview 组不牵连:T7 迁入的两宿主照走 registry(独立回滚判据)",
              rendered2[INTERVIEW_PLAN_QUERY] == expected[INTERVIEW_PLAN_QUERY]
              and rendered2[INTERVIEW_CANDIDATE_RESOLVE] == expected[INTERVIEW_CANDIDATE_RESOLVE]
              and control_interview.version == promoted[INTERVIEW_PLAN_QUERY])
        check("5d. 其余分组不受影响(rag 照走 registry)",
              load_prompt(RAG_ANSWER).source != SOURCE_FALLBACK)
    finally:
        settings.MLFLOW_PROMPTS_GROUPS = WHITELIST  # 恢复演练前白名单(仅进程内,不落盘)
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
