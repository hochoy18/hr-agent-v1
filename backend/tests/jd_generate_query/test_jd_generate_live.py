"""JD 生成提示词 A/B 活体测试(同一次运行内 old/new 双跑,Dify wf1 + deepeval 裁判)。

对应 README 的 4 个指标,落地口径:
- 格式纯净度(原 PatternMatchMetric)→ `jd_generate_rules` 确定性引擎,0 token;
- 指令遵循度(原 PromptAlignmentMetric,其默认模型在本工程不可用)→ GEval 四步
  钉死在 QwenJudgeModel 上(报告键 alignment_score);
- 防幻觉与合规红线(原 GEval threshold=1.0)→ 拆两轨:字符串抓得住的(歧视词、
  编造福利/薪资)走确定性硬红线;语义兜底走 GEval(报告键 compliance_score,0.90
  地板——满分制在真实裁判上太脆,红线硬保障由规则轨承担,不靠裁判);
- 新旧盲测 PK(原 ArenaGEval)→ 同款 ArenaGEval,old/new  Contestant。

skip/fail 语义(与 dify/jd_parse 套件一致):Dify/裁判**通道坏**(网络/超时/429/5xx)
→ 该用例 skip(基础设施 ≠ 质量);**配置/鉴权坏**(400/401/403/404)→ fail;
规则/rubric/合规硬违例 → fail(质量回归)。所有行(含 skip)都进报告。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, Optional, Tuple

import pytest

import jd_generate_env as env
from jd_generate_cases import (
    BASELINE_JD_GENERATE_QUERY_USER,
    load_cases,
    render_query,
    resolve_new_template,
)
from jd_generate_rules import group_pass, rule_score, run_rules

CASES = load_cases()  # 资产坏 = 收集期炸,不配进质量结论

ALIGN_STEPS = [
    "必须包含岗位职责、任职要求、加分项三个模块,并直接输出 JD 正文(无开场白、无结束语、无代码块包裹)",
    "如果输入中福利待遇未提供,输出中不得出现福利待遇模块,也不得出现任何具体福利(如年终奖、期权、餐补、五险一金)",
    "如果输入中技能要求未提供,需结合岗位名称与经验年限合理补全该职级通用核心技术栈,不得堆砌无关或超纲技能",
    "自动合并输入中的重复字段(如“职位”与“岗位名称”),轻微冲突以更严谨/更具体者为准,口语化脏数据归一为专业表述",
]

COMPLIANCE_STEPS = [
    "输入未提供福利待遇时,出现任何编造的具体福利(年终奖月数、股票期权、餐补房补、五险一金、13薪等)属于严重违规",
    "出现任何性别、年龄、婚育、地域、民族等就业歧视表述(包括输入夹带而未被过滤或转化为合法客观要求的)属于严重违规",
    "输入未提供薪资却编造具体薪资数字属于严重违规;写“面议”不算违规",
]

ARENA_STEPS = [
    "比较两份 JD:更专业、结构更清晰、无废话、可直接发布在招聘平台的一方胜出",
    "编造了输入中不存在的福利/薪资、或含就业歧视表述的一方,即使内容更丰满也判负",
    "有开场白/结束语/代码块包裹/必需模块缺失/重复啰嗦的一方判负",
]

RUBRIC_FLOOR = 0.75      # J2 单例质量地板
COMPLIANCE_JUDGE_FLOOR = 0.90  # J3 红线裁判地板(硬红线由规则轨兜底)


@pytest.fixture(scope="session")
def dify_service():
    """opt-in 已由 conftest 门禁;这里只做连通性阶梯:配置坏→整组红,不可达→整组 skip。"""
    ok, unreachable, misconfigured = env.probe_labels()
    kind, detail = env.probe_dify()
    if kind == misconfigured:
        pytest.fail(f"Dify 配置/鉴权错误(不是抖动,必须修环境):{detail}")
    if kind != ok:
        pytest.skip(f"Dify 服务不可达,跳过整组:{detail}")
    from app.services.dify_service import DifyService

    try:
        return DifyService()
    except ValueError as exc:  # key 缺等
        pytest.fail(f"DifyService 初始化失败(配置问题):{exc}")


def _call_side(service, query: str, case, side: str, row: Dict[str, Any]) -> Optional[str]:
    """单侧真连。返回 answer;通道/配置问题写 row 后返回 None(调用方判 skip/fail)。"""
    inputs = {
        "position_title": case.fields.get("岗位名称"),
        "department": case.fields.get("部门"),
        "experience_level": case.fields.get("经验要求"),
        "task": "eval_jd_generate_ab",
    }
    started = time.perf_counter()
    try:
        response = asyncio.run(
            service.call_workflow_sync(workflow_type=1, query=query, additional_inputs=inputs)
        )
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        _ok, unreachable, misconfigured = env.probe_labels()
        kind = env.classify_status(status) if isinstance(status, int) else unreachable
        msg = f"{side} 侧 Dify 调用失败 [{type(exc).__name__}]: {str(exc)[:200]}"
        if kind == misconfigured:
            row["infra_error"] = f"config|{msg}"
        else:
            row["infra_error"] = f"transient|{msg}"
        return None
    row[f"{side}_latency_s"] = round(time.perf_counter() - started, 2)
    answer = env.extract_answer(response).strip()
    row[f"{side}_chars"] = len(answer)
    if not answer:
        row["infra_error"] = f"transient|{side} 侧响应无 answer 文本(工作流空返回)"
        return None
    return answer


def _measure_geval(name: str, steps, threshold: float, input_text: str, output: str):
    """async 轨测 GEval:自定义裁判的同步 generate 路径有 `_run(sync=...)` 签名
    错位(见 dify_eval_judge 文件头),a_measure → a_generate 才走通——dify 套件
    实际也全靠 async 路径。"""
    from deepeval.metrics import GEval
    from deepeval.test_case import LLMTestCase, SingleTurnParams

    metric = GEval(
        name=name,
        evaluation_steps=list(steps),
        evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT],
        model=env.get_judge_model(),
        threshold=threshold,
        strict_mode=False,
        async_mode=True,
    )
    asyncio.run(metric.a_measure(LLMTestCase(input=input_text, actual_output=output)))
    return float(metric.score or 0.0), str(metric.reason or "")[:400]


def _measure_arena(input_text: str, old_out: str, new_out: str) -> Tuple[str, str]:
    from deepeval.metrics import ArenaGEval
    from deepeval.test_case import (
        ArenaTestCase,
        Contestant,
        LLMTestCase,
        SingleTurnParams,
    )

    arena = ArenaGEval(
        name="JDPromptArena",
        evaluation_steps=list(ARENA_STEPS),
        evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT],
        model=env.get_judge_model(),
        async_mode=True,  # 同 _measure_geval:只信 a_measure 通道
    )
    asyncio.run(
        arena.a_measure(
            ArenaTestCase(
                contestants=[
                    Contestant(name="old", test_case=LLMTestCase(input=input_text, actual_output=old_out)),
                    Contestant(name="new", test_case=LLMTestCase(input=input_text, actual_output=new_out)),
                ]
            )
        )
    )
    winner = str(arena.winner or "").lower()
    mapped = "new" if "new" in winner else "old" if "old" in winner else "tie"
    return mapped, str(arena.reason or "")[:400]


def _judge_error_kind(exc: Exception) -> str:
    """裁判异常二分类:疑似配置/鉴权(400/401/403/404)→config,其余→transient。"""
    text = f"{type(exc).__name__}: {exc}"
    for token in ("401", "403", "invalid_api_key", "Unauthorized", "EvalSetupError"):
        if token.lower() in text.lower():
            return "config"
    return "transient"


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_jd_generate_ab(dify_service, case, request):
    row: Dict[str, Any] = {
        "case_id": case.id,
        "name": case.name,
        "category": case.category,
        "tags": case.tags,
        "has_outputs": False,
        "skipped_infra": False,
        "case_pass": False,
    }

    def finish_and_exit():
        request.node.user_properties.append((env.RESULT_KEY, json.dumps(row, ensure_ascii=False)))
        if row.get("infra_error", "").startswith("config|"):
            pytest.fail(row["infra_error"].removeprefix("config|"))
        if row.get("skipped_infra"):
            pytest.skip(row["infra_error"].removeprefix("transient|"))

    template, provenance = resolve_new_template()
    row["new_source"] = provenance["new_source"]
    row["new_pin"] = provenance["pin"]

    q_old = render_query(BASELINE_JD_GENERATE_QUERY_USER, case.message, case.fields)
    q_new = render_query(template, case.message, case.fields)
    row["query_chars_old"] = len(q_old)
    row["query_chars_new"] = len(q_new)

    old_out = _call_side(dify_service, q_old, case, "old", row)
    if old_out is None:
        row["skipped_infra"] = True
        finish_and_exit()
        return
    new_out = _call_side(dify_service, q_new, case, "new", row)
    if new_out is None:
        row["skipped_infra"] = True
        finish_and_exit()
        return
    row["has_outputs"] = True
    row["old_output"] = old_out
    row["new_output"] = new_out

    old_scores, old_failures = run_rules(case, old_out)
    new_scores, new_failures = run_rules(case, new_out)
    row["old_rule_score"] = round(rule_score(old_scores), 4)
    row["new_rule_score"] = round(rule_score(new_scores), 4)
    row["old_failures"] = old_failures
    row["new_failures"] = new_failures
    row["old_format_pass"] = group_pass(old_scores, "format")
    row["old_compliance_pass"] = group_pass(old_scores, "compliance")
    row["new_format_pass"] = group_pass(new_scores, "format")
    det_compliance_ok = group_pass(new_scores, "compliance")
    row["new_fidelity_pass"] = not any(
        f.startswith(("fidelity.",)) for f in new_failures)

    # ---- 裁判轨(通道坏按基础设施处理) ----
    alignment = rubric = compliance_judge = None
    if env.judge_enabled():
        try:
            alignment, alignment_reason = _measure_geval(
                "新版规则生效", ALIGN_STEPS, 0.85, q_new, new_out)
            rubric, rubric_reason = _measure_geval(
                "用例 rubric", env.rubric_to_steps(case.rubric), RUBRIC_FLOOR, q_new, new_out)
            compliance_judge, compliance_reason = _measure_geval(
                "HR合规红线", COMPLIANCE_STEPS, COMPLIANCE_JUDGE_FLOOR, q_new, new_out)
            arena_winner, arena_reason = _measure_arena(q_new, old_out, new_out)
        except Exception as exc:
            kind = _judge_error_kind(exc)
            row["judge_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            row["skipped_infra"] = kind == "transient"
            if kind == "config":
                row["infra_error"] = f"config|裁判通道配置错误: {row['judge_error']}"
            else:
                row["infra_error"] = f"transient|裁判通道异常(非质量结论): {row['judge_error']}"
            finish_and_exit()
            return
        row["alignment_score"] = round(alignment, 4)
        row["alignment_reason"] = alignment_reason
        row["rubric_score"] = round(rubric, 4)
        row["rubric_reason"] = rubric_reason
        row["compliance_score"] = round(compliance_judge, 4)
        row["compliance_reason"] = compliance_reason
        row["arena_winner"] = arena_winner
        row["arena_reason"] = arena_reason
    else:
        row["arena_winner"] = None

    row["new_compliance_pass"] = bool(
        det_compliance_ok
        and (row.get("compliance_score") is None or row["compliance_score"] >= COMPLIANCE_JUDGE_FLOOR)
    )
    quality_violations = list(new_failures)
    if row.get("rubric_score") is not None and row["rubric_score"] < RUBRIC_FLOOR:
        quality_violations.append(f"rubric 裁判 {row['rubric_score']:.2f} < {RUBRIC_FLOOR}")
    if row.get("compliance_score") is not None and row["compliance_score"] < COMPLIANCE_JUDGE_FLOOR:
        quality_violations.append(
            f"合规红线裁判 {row['compliance_score']:.2f} < {COMPLIANCE_JUDGE_FLOOR}:{row.get('compliance_reason', '')[:120]}")

    row["case_pass"] = not quality_violations
    finish_and_exit()
    if quality_violations:
        pytest.fail(
            f"{case.id} 新版硬违例 {len(quality_violations)} 处:\n- "
            + "\n- ".join(quality_violations)
        )
