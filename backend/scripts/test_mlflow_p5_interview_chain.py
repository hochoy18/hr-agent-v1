#!/usr/bin/env python3
# ⚠️ 已失活(Issue #19 / PR-2,2026-12-11):settings.MLFLOW_PROMPTS_* 与
# linkedPrompts 内部 API 已删,本脚本现跑必炸;断言的 registry 面证据已换轨
# 至 scripts/test_langfuse_p2_prompts.py。全量改写 test_langfuse_p0–p10 归
# PR-3(docs/plan-langfuse-migration.md §3),届时删除本文件。
"""T5 面试链真实环境自测 + 单分组回滚演练(Issue #6)。

    .venv/bin/python scripts/test_mlflow_p5_interview_chain.py

前置:本地 MLflow server 已启动(见 docs/runbook-mlflow.md;本脚本自己会跑
sync + 晋升,无需预跑 sync_prompts.py)。

验证项(对齐 Issue #6 验收标准):
  0. sync(幂等)→ interview 三名字 + judge.dify_eval(连同既有分组)@production
     晋升;脚本内晋升/回滚 = runbook §四 人工纪律的演练等价物,仅限自测环境;
  1. AC1 白名单含 interview,judge 时,三宿主 + 裁判在**开启态**渲染与事实源逐字节
     一致(registry 内容=事实源,双保险;白名单关闭态对迁移前的字节判据在
     prompt_render_diff 的 `interview.*`/`judge.*` 八键,基线=迁移前代码捕获);
     analysis 结果元数据 prompt_version = `interview.analysis@vN`(AC4);
  2. AC2 开启态渲染的档位文本 = 当前规则文件渲染成品——规则素材走数据块槽,
     不单独立户,registry 里没有任何"档位"户头;
  3. trace 根 span 的 linkedPrompts 可见 interview 三名字 + judge 的版本号;
  4. AC3 两级回滚都演在 interview/judge 上,且**其他已启用分组不受影响**:
     a. 别名移动:interview.analysis 注册临时标记版本(槽位保留)→晋升→TTL 自然
        到期解析到新文案,且**同版下档位口径仍随当前规则文件**(宿主版本演进与
        rule_version 互不冻结);@production 指回旧版,秒级回到事实源字节;
        演练版本删除,终态与 Git 事实源一致;
     b. 白名单移出 interview,judge:四名字零网络回兜底(渲染=事实源字节、
        prompt_version=@fallback),其余分组照走 registry(分组=启用/回滚最小单位)。
顺序纪律(p2/p3/p4 同款):读回 trace 在演练改 registry **之前**;
flush_trace_async_logging(terminate=True) 只在最后用一次。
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

NEW_NAMES = ["interview.speaker_role", "interview.qa_judge", "interview.analysis", "judge.dify_eval"]
ALL_NAMES = [
    "global.system", "fragments.memory_header", "router.react_decision",
    "chat.answer_with_memory",
    "rag.answer", "rag.general_answer", "rag.kb_routing", "rag.query_enhance",
    *NEW_NAMES,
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
        INTERVIEW_ANALYSIS,
        INTERVIEW_QA_JUDGE,
        INTERVIEW_SPEAKER_ROLE,
        JUDGE_DIFY_EVAL,
        JUDGE_DIFY_EVAL_SYSTEM,
        RAG_ANSWER,
    )
    from app.prompts.interview import (
        ANALYSIS_SYSTEM,
        ANALYSIS_USER,
        QA_JUDGE_SYSTEM,
        QA_JUDGE_USER,
        SPEAKER_ROLE_SYSTEM,
        SPEAKER_ROLE_USER,
    )
    from app.prompts.loader import SOURCE_FALLBACK, load_prompt
    from app.rules.render import render_derivation_rubric, render_qa_rubric, render_rule_header
    from app.services import interview_service as iv
    from app.services.qa_pairing import QAPair
    from types import SimpleNamespace

    # 白名单:七分组全开(interview/judge 本批新入,其余五组是对照面)
    settings.MLFLOW_PROMPTS_ENABLED = True
    settings.MLFLOW_PROMPTS_GROUPS = "global,fragments,router,chat,rag,interview,judge"
    settings.MLFLOW_PROMPTS_ALIAS = "production"
    loader.clear_prompt_cache()

    import mlflow
    import mlflow.genai
    from mlflow.tracking import MlflowClient

    mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
    mlflow.set_experiment(f"{settings.MLFLOW_EXPERIMENT_NAME}-p5-interview")
    loader._tracking_uri_set = True  # 脚本已设 URI+实验,防 loader 首取数切走活跃实验
    client = MlflowClient()

    # ---- 样本输入(与 prompt_render_diff / test_prompt_t5 同构而非逐字相同:
    # golden 的输入冻结在迁移前捕获,不再改动;本脚本 verdict/followup 取规则文件
    # 的合法档位,让判定统计段非空。三处各钉各的渲染,字节判据互不依赖) ----
    CAND, POS = "张三", "后端工程师"
    pairs = [
        QAPair(index=0, question="请做个自我介绍。", answer="我在上一家公司负责订单系统,处理量日均十万单。",
               question_turns=[0], answer_turns=[1], question_speakers=["面试官A"], answer_speaker="张三"),
        QAPair(index=1, question="并发量多少?", answer="", question_turns=[2], answer_turns=[],
               question_speakers=["面试官A"], answer_speaker=""),
        QAPair(index=2, question="为什么换工作?", answer="想转向更偏架构的岗位。", question_turns=[3, 4],
               answer_turns=[5], question_speakers=["面试官A", "面试官B"], answer_speaker="张三"),
    ]
    # 取值必须落在规则文件的档位上(非法档会被 _judgement_stats 剔除,统计就空了)
    qa = [
        {"question": "请做个自我介绍。", "answer": "我在上一家公司负责订单系统。", "verdict": "切题",
         "substance": "data", "followup": "deep", "note": "给出了模块与量级。"},
        {"question": "并发量多少?", "answer": "", "verdict": "未作答", "substance": "",
         "followup": "none", "note": "候选人没有回应。"},
        {"question": "为什么换工作?", "answer": "想转向更偏架构的岗位。", "verdict": "部分切题",
         "substance": "claim", "followup": "surface", "note": "只给动机没给依据。"},
        {"question": "订单系统怎么拆的?", "answer": "按业务域拆了四个服务。", "verdict": "切题",
         "substance": "action", "followup": "none", "note": "给出了拆分口径。"},
    ]
    unprompted = [SimpleNamespace(speaker="张三", text="我先介绍一下自己。\n五年后端经验。")]
    interview = SimpleNamespace(candidate_name=CAND, candidate_position=POS, transcript="面试官A: 开始\n张三: 好的")
    dialogue = SimpleNamespace(text="面试官A(00:00:01): 开始\n张三(00:00:05): 好的", candidate_speaker="张三")

    expected = {
        INTERVIEW_SPEAKER_ROLE: (
            SPEAKER_ROLE_SYSTEM,
            fill(SPEAKER_ROLE_USER, candidate_name=CAND, position=POS,
                 roster="- 张三（12 段，3400 字）", sample="张三(00:00:05): 好的"),
        ),
        INTERVIEW_QA_JUDGE: (
            fill(QA_JUDGE_SYSTEM, rule_header=render_rule_header(), field_definitions=render_qa_rubric()),
            fill(QA_JUDGE_USER, candidate_name=CAND, pair_count=len(pairs), groups=iv._qa_group_blocks(pairs)),
        ),
        INTERVIEW_ANALYSIS: (
            fill(ANALYSIS_SYSTEM, scoring_rules=render_derivation_rubric()),
            fill(
                ANALYSIS_USER,
                candidate=CAND, position=POS, speaker_section="",
                qa_section=f"\n【问答配对结果（Q/A 均为转写原文；已全量抽取，打分依据此结果，不要在输出里重复它）】\n{iv._format_qa_pairs(qa)}\n",
                stats_section=(
                    (lambda s: f"\n【判定统计（由程序按上述组的标签算出，问答一致性与事实信息量以这里的落档为准）】\n{s}\n" if s else "")(
                        iv._format_judgement_stats(iv._judgement_stats(qa))
                    )
                ),
                unprompted_section="\n【开场自述（候选人先开口、没有对应提问的轮次，原文）】\n"
                                   "- 张三: 我先介绍一下自己。 五年后端经验。\n",
                dimensions="、".join(iv.RESPONSE_DIMENSIONS),
            ),
        ),
    }

    # ---- 0. sync + 晋升(人工动作的脚本化,判据:幂等 + 名字齐) ----
    from app.prompts.sync import run_sync

    actions = run_sync(names=ALL_NAMES)
    registered = [a.name for a in actions if a.action == "register"]
    for a in actions:
        print(f"  sync: [{a.action}] {a.name} v{a.version} {a.reason}")
    rerun = run_sync(names=ALL_NAMES, dry_run=True)
    check("0a. sync 幂等(同步后 dry-run 重跑 = 全 skip,零新版本)",
          all(a.action == "skip" for a in rerun),
          f"首跑新注册: {registered or '无'};重跑计划: " + ", ".join(f"{a.name}:{a.action}" for a in rerun))
    promoted = {}
    for n in ALL_NAMES:
        pv = mlflow.genai.load_prompt(n)
        mlflow.genai.set_prompt_alias(n, "production", int(pv.version))
        promoted[n] = int(pv.version)
    print("  @production:", {n: promoted[n] for n in NEW_NAMES}, "(其余分组略)")

    # ---- 1. AC1 开启态:接缝渲染 = 事实源字节,解析自 registry,版本落元数据 ----
    loader.clear_prompt_cache()
    with mlflow.start_span(name="p5-interview-chain"):
        sr = iv.speaker_role_messages(CAND, POS, "- 张三（12 段，3400 字）", "张三(00:00:05): 好的")
        qj = iv.qa_judge_messages(pairs, CAND)
        an_sys, an_user, an_tag = iv.analysis_messages(interview, None, dialogue, qa, unprompted)
        judge_msg = _judge_messages_via_dify_suite()
        resolved = {n: load_prompt(n) for n in NEW_NAMES}
    rid = mlflow.get_last_active_trace_id() or ""

    for n, (want_sys, want_user) in [
        (INTERVIEW_SPEAKER_ROLE, sr),
        (INTERVIEW_QA_JUDGE, qj),
        (INTERVIEW_ANALYSIS, (an_sys, an_user)),
    ]:
        got = (want_sys, want_user)
        r = resolved[n]
        check(f"1. AC1 {n} 开启态解析自 registry 且渲染=事实源字节",
              got == expected[n] and r.source != SOURCE_FALLBACK and r.version == promoted[n],
              f"source={r.source} v{r.version}")
    check("1b. AC4 analysis 版本字段来自 registry(interview.analysis@vN)",
          an_tag == f"{INTERVIEW_ANALYSIS}@v{promoted[INTERVIEW_ANALYSIS]}", an_tag)
    check("1c. AC3 judge prompt 按名字被评估套件引用(dify_eval_judge._messages)",
          judge_msg == JUDGE_DIFY_EVAL_SYSTEM and resolved[JUDGE_DIFY_EVAL].version == promoted[JUDGE_DIFY_EVAL],
          f"v{resolved[JUDGE_DIFY_EVAL].version}")

    # ---- 2. AC2 档位文本=数据块素材:registry 里没有"档位"户头,口径随规则文件走 ----
    registry_names = [p.name for p in mlflow.genai.search_prompts()]
    check("2a. 无单独立户:registry 名字集中没有 rules/档位类户头",
          not any("rule" in n or "档位" in n for n in registry_names),
          f"interview/judge 户头: {[n for n in registry_names if n.startswith(('interview.', 'judge.'))]}")
    qa_system_rendered = qj[0]
    check("2b. 判定档位口径与当前规则文件渲染成品逐字节一致",
          render_rule_header() in qa_system_rendered and render_qa_rubric() in qa_system_rendered
          and render_derivation_rubric() in an_sys)

    # ---- 读回 trace(必须在演练改 registry 之前) ----
    print("\n>> flush 并读回 trace")
    mlflow.flush_trace_async_logging()
    trace = fetch_trace(mlflow, rid)
    linked = str(trace.data.spans[0].attributes.get("mlflow.linkedPrompts", "")) if trace else ""
    check("3. trace 可见 interview 三名字 + judge 版本(link_to_model)",
          all(n in linked for n in NEW_NAMES) and str(promoted[INTERVIEW_ANALYSIS]) in linked,
          linked[:150])

    # ---- 4a. AC3 别名移动演练 @ interview.analysis:宿主版本演进,档位口径不冻结 ----
    drill_system = ANALYSIS_SYSTEM.replace("你是资深面试评估专家", "【回滚演练标记】你是资深面试评估专家")
    drill_pv = mlflow.genai.register_prompt(
        name=INTERVIEW_ANALYSIS,
        template=[{"role": "system", "content": drill_system}, {"role": "user", "content": ANALYSIS_USER}],
        commit_message="T5 回滚演练临时版本(演练后删除)",
        tags={"note": "rollback-drill", "git_sha": "DRILL-NOT-FROM-GIT"},
    )
    drill_version = int(drill_pv.version)
    old_version = promoted[INTERVIEW_ANALYSIS]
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
    iv.analysis_messages(interview, None, dialogue, qa, unprompted)  # 回温旧版本,模拟在跑的请求流
    mlflow.genai.set_prompt_alias(INTERVIEW_ANALYSIS, "production", drill_version)
    seen_new = wait_for_version(INTERVIEW_ANALYSIS, drill_version)
    d_sys, d_user, d_tag = iv.analysis_messages(interview, None, dialogue, qa, unprompted)
    others_mid = {n: load_prompt(n) for n in (INTERVIEW_SPEAKER_ROLE, INTERVIEW_QA_JUDGE, RAG_ANSWER, JUDGE_DIFY_EVAL)}
    check("4a. interview.analysis 晋升标记版本,秒级生效(不发版、不重启)",
          seen_new is not None and d_sys.startswith("【回滚演练标记】") and d_user == expected[INTERVIEW_ANALYSIS][1],
          f"v{old_version}→v{drill_version} 生效 {seen_new:.1f}s" if seen_new else "30s 内未生效")
    check("4b. AC2 同版宿主下档位口径仍=当前规则文件(版本演进互不冻结)",
          render_derivation_rubric() in d_sys and d_tag == f"{INTERVIEW_ANALYSIS}@v{drill_version}")
    check("4c. AC3 别名移动只作用于 interview.analysis(同组他名与 rag/judge 仍在原晋升版、渲染不变)",
          all(others_mid[n].version == promoted[n] and others_mid[n].source != SOURCE_FALLBACK for n in others_mid)
          and iv.qa_judge_messages(pairs, CAND) == expected[INTERVIEW_QA_JUDGE],
          {n: f"v{r.version}" for n, r in others_mid.items()})

    mlflow.genai.set_prompt_alias(INTERVIEW_ANALYSIS, "production", old_version)
    rolled_back = wait_for_version(INTERVIEW_ANALYSIS, old_version)
    back_sys, _, back_tag = iv.analysis_messages(interview, None, dialogue, qa, unprompted)
    check("4d. @production 指回旧版本,秒级回到事实源字节",
          rolled_back is not None and back_sys == expected[INTERVIEW_ANALYSIS][0]
          and back_tag == f"{INTERVIEW_ANALYSIS}@v{old_version}",
          f"回滚生效 {rolled_back:.2f}s(≤TTL=5s)" if rolled_back else "30s 内未回滚")
    client.delete_prompt_version(INTERVIEW_ANALYSIS, drill_version)
    try:
        gone = client.get_prompt_version(INTERVIEW_ANALYSIS, drill_version) is None
    except Exception:
        gone = True
    final = load_prompt(INTERVIEW_ANALYSIS)
    check("4e. 演练版本已删除,终态 @production 与 Git 事实源一致",
          gone and final.version == old_version and final.source != SOURCE_FALLBACK,
          f"final v{final.version}")

    # ---- 4f. AC3 白名单移出 interview,judge = 分组级回滚(最轻的一级) ----
    real_fetch = loader._fetch_from_registry
    fetches: list[str] = []
    loader._fetch_from_registry = lambda name, alias: (fetches.append(name), real_fetch(name, alias))[1]
    try:
        settings.MLFLOW_PROMPTS_GROUPS = "global,fragments,router,chat,rag"  # 去掉 interview,judge
        loader.clear_prompt_cache()
        fb_sr = iv.speaker_role_messages(CAND, POS, "- 张三（12 段，3400 字）", "张三(00:00:05): 好的")
        fb_qj = iv.qa_judge_messages(pairs, CAND)
        fb_sys, fb_user, fb_tag = iv.analysis_messages(interview, None, dialogue, qa, unprompted)
        fb_judge = _judge_messages_via_dify_suite()
        rag_after = load_prompt(RAG_ANSWER)
        check("4f. 白名单移出 interview,judge:四名字零网络回兜底(渲染=事实源字节)",
              fb_sr == expected[INTERVIEW_SPEAKER_ROLE] and fb_qj == expected[INTERVIEW_QA_JUDGE]
              and (fb_sys, fb_user) == expected[INTERVIEW_ANALYSIS] and fb_judge == JUDGE_DIFY_EVAL_SYSTEM
              and fetches == [RAG_ANSWER],  # 只观测到非本批分组的解析
              f"窗口期解析请求: {fetches}")
        check("4g. 回退态版本字段诚实记 @fallback",
              fb_tag == f"{INTERVIEW_ANALYSIS}@{SOURCE_FALLBACK}", fb_tag)
        check("4h. 其余分组不受影响(rag 照走 registry)",
              rag_after.source != SOURCE_FALLBACK and rag_after.version == promoted[RAG_ANSWER])
    finally:
        settings.MLFLOW_PROMPTS_GROUPS = "global,fragments,router,chat,rag,interview,judge"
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


def _judge_messages_via_dify_suite() -> str:
    """评估套件按名字取裁判 system(dify_eval_judge._messages 的 sys 条)。"""
    dify_dir = str(BACKEND_ROOT / "tests" / "dify_deepeval")
    if dify_dir not in sys.path:
        sys.path.insert(0, dify_dir)
    from dify_eval_judge import QwenJudgeModel

    return QwenJudgeModel._messages("GEval 模板正文")[0]["content"]


if __name__ == "__main__":
    sys.exit(main())
