"""离线自检：用例集漂移、marker 注册、规则语义、GEval 接线——全部不联网，普通 `pytest tests/` 就会跑。

价值：门禁集真跑之前，先在毫秒级把「套件本身有没有写错」钉死，
CI 里即使 Dify 不可达（全 skip）也能守住这些不变量。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest
from deepeval.metrics import BaseMetric
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import LLMTestCase, SingleTurnParams

from dify_eval_cases import (
    DifyEvalCase,
    build_cases_from_source,
    default_cases_path,
    default_generated_cases_path,
    load_deepeval_cases,
)
from dify_eval_generate import build_case_set, is_fresh, render
from dify_eval_judge import (
    QwenJudgeModel,
    RecordingGEval,
    _clean_json_text,
    _looks_like_expected_json,
    build_geval,
    rubric_to_steps,
)
from dify_eval_rules import deterministic_metrics

EXPECTED_CASE_COUNT = 32
EXPECTED_TIER_COUNTS = {"tier_l1": 16, "tier_l2": 4, "tier_l3": 9, "tier_l4": 3}
EXPECTED_PENDING_COUNT = 3


# --------------------------------------------------------------- 用例集完整性


def test_generated_case_set_exists_and_is_fresh():
    generated = default_generated_cases_path()
    assert generated.exists(), (
        f"缺少用例集生成物 {generated}；运行：uv run python scripts/gen_dify_deepeval_cases.py"
    )
    assert is_fresh(generated, default_cases_path()), (
        "dify_deepeval_cases.json 与 dify_cases.json 已漂移；"
        "运行：uv run python scripts/gen_dify_deepeval_cases.py"
    )


def test_case_set_shape_and_distribution():
    cases = load_deepeval_cases()
    assert len(cases) == EXPECTED_CASE_COUNT
    assert {c.workflow_type for c in cases} == {1, 2, 3}
    counts: Dict[str, int] = {}
    for case in cases:
        for marker in case.markers:
            counts[marker] = counts.get(marker, 0) + 1
    for tier, expected in EXPECTED_TIER_COUNTS.items():
        assert counts.get(tier) == expected, f"{tier} 数量 {counts.get(tier)} != {expected}"
    assert counts.get("live_dify") == EXPECTED_CASE_COUNT
    pending = [c for c in cases if c.is_pending_evaluator_ext]
    assert len(pending) == EXPECTED_PENDING_COUNT
    assert all(c.skip_reason for c in pending)
    # 门禁集（L1+L2）不该出现 pending 用例，否则阻断门禁会被未实现指标拖住
    gate_cases = [c for c in cases if {"tier_l1", "tier_l2"} & set(c.markers)]
    assert not [c for c in gate_cases if c.is_pending_evaluator_ext]


def test_wf3_query_matches_production_builder():
    """票 #40 防漂移:wf3 用例的 query 必须与生产 builder 逐字节一致。

    评估链真发往 Dify 的就是 `render_scoring_dimensions_query(build_scoring_dimensions(fields))`
    ——宿主骨架或维度推导一改、用例不重生成,这里即红。`requirement_fields` 是
    source-only 键(from_dict 不吃、不进生成物),只为本测试的复算而存在。
    """
    from app.services.resume_prescreen import (
        build_scoring_dimensions,
        render_scoring_dimensions_query,
    )

    source = json.loads(default_cases_path().read_text(encoding="utf-8"))
    wf3_cases = [c for c in source["cases"] if c["workflow_type"] == 3]
    assert wf3_cases, "镜像须覆盖 wf3 结构化链路(票 #40 验收:评估镜像)"
    for case in wf3_cases:
        fields = case["requirement_fields"]
        rebuilt = render_scoring_dimensions_query(build_scoring_dimensions(fields))
        assert rebuilt == case["query"], f"wf3 用例 query 与生产 builder 渲染漂移: {case['id']}"
        # 与 _call_dify_evaluation 的 additional_inputs 形状同键
        assert case["inputs"].get("jianli")
        assert case["inputs"].get("jobName") == fields["job_title"]


def test_generated_entries_round_trip():
    source_cases = build_cases_from_source()
    generated = json.loads(default_generated_cases_path().read_text(encoding="utf-8"))
    rebuilt = [DifyEvalCase.from_case_set_entry(entry) for entry in generated["cases"]]
    assert [c.to_case_set_entry() for c in rebuilt] == [c.to_case_set_entry() for c in source_cases]


def test_generation_is_deterministic():
    source_cases = build_cases_from_source()
    document = build_case_set(source_cases, default_cases_path())
    assert render(document) == render(build_case_set(source_cases, default_cases_path()))


def test_markers_used_are_registered_in_pyproject():
    declared = set()
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    block = re.search(r"markers = \[(.*?)\n\]", pyproject.read_text(encoding="utf-8"), re.S)
    assert block, "pyproject 里找不到 markers 列表"
    for line in block.group(1).splitlines():
        match = re.search(r'"([a-z0-9_]+):', line)
        if match:
            declared.add(match.group(1))
    used = {marker for case in load_deepeval_cases() for marker in case.markers}
    assert used <= declared, f"未注册的 markers：{sorted(used - declared)}"


# ----------------------------------------------------------------- 规则语义


def _stub_case(**overrides: Any) -> DifyEvalCase:
    base: Dict[str, Any] = dict(
        id="stub_case",
        name="stub",
        workflow_type=1,
        query="生成一份后端工程师 JD",
        inputs={"task": "eval_generate_jd"},
        expected_keywords=["Python", "FastAPI", "岗位职责"],
        required_sections=["岗位职责", "任职要求"],
        forbidden_keywords=["Java 优先", "仅限硕士"],
        min_length=80,
        max_length=1800,
        rubric="应覆盖 Python/FastAPI 技术栈；不得添加与输入冲突的硬性条件。",
        tags=["tier:L1"],
    )
    base.update(overrides)
    return DifyEvalCase(**base)


def _good_answer(case: DifyEvalCase) -> str:
    body = "\n".join(f"## {s}\n内容包含 {k}" for s, k in zip(case.required_sections, case.expected_keywords))
    filler = "岗位职责清晰，任职要求完整，技术栈与输入一致，未添加冲突硬性条件。" * 5
    return body + "\n" + filler


def _measure(metrics: List[BaseMetric], case: DifyEvalCase, answer: str) -> Dict[str, Any]:
    test_case = LLMTestCase(input=case.query, actual_output=answer, metadata=case.to_metadata())
    outcomes = {}
    for metric in metrics:
        metric.measure(test_case)
        outcomes[str(metric.__name__)] = (metric.score, metric.success, metric.reason)
    return outcomes


def test_rules_all_pass_on_good_stub():
    case = _stub_case()
    outcomes = _measure(deterministic_metrics(case), case, _good_answer(case))
    assert all(score == 1.0 and ok for score, ok, _ in outcomes.values()), outcomes


def test_rule_semantics_match_legacy_suite():
    case = _stub_case()
    # 缺 1 个关键词 → 2/3
    text = _good_answer(case).replace("FastAPI", "Flask")
    outcomes = _measure(deterministic_metrics(case), case, text)
    score, success, reason = outcomes["必要关键词检查"]
    assert round(score, 4) == round(2 / 3, 4) and success is False and "FastAPI" in reason

    # 命中禁用词 → 0
    outcomes = _measure(deterministic_metrics(case), case, _good_answer(case) + "Java 优先")
    assert outcomes["禁用词检查"][:2] == (0.0, False)

    # 空输出 → 长度 0
    outcomes = _measure(deterministic_metrics(case), case, "")
    assert outcomes["长度检查"][:2] == (0.0, False)

    # 过短 → 按比例，且 <1
    short = "Python FastAPI 岗位职责 任职要求"
    outcomes = _measure(deterministic_metrics(case), case, short)
    score, success, _ = outcomes["长度检查"]
    assert success is False and 0 < score < 1

    # 超上限 → 0（即使其他都满足）
    outcomes = _measure(deterministic_metrics(case), case, _good_answer(case) + "x" * 1900)
    assert outcomes["长度检查"][0] == 0.0

    # 归一化：跨行/空格的中文章节词仍要命中
    case_ws = _stub_case(required_sections=["岗 位 职 责"], expected_keywords=[])
    outcomes = _measure(deterministic_metrics(case_ws), case_ws, "岗位职责\n清晰")
    assert outcomes["必要章节检查"][1] is True

    # type=2 量化检查
    case2 = _stub_case(workflow_type=2, expected_keywords=[], required_sections=[])
    good = "评分标准（总分 100 分）：技术 40 分、项目 25 分、沟通 15 分、稳定性 10 分、加分 10 分。"
    outcomes = _measure(deterministic_metrics(case2), case2, good)
    assert outcomes["评分标准量化检查"][1] is True
    # 两者都不满足 → 0
    outcomes = _measure(deterministic_metrics(case2), case2, "评分标准：技术 40 分。")
    assert outcomes["评分标准量化检查"][0] == 0.0
    # 只满足一项 → 0.5
    outcomes = _measure(deterministic_metrics(case2), case2, "评分标准（总分 100 分），按维度打分。")
    assert outcomes["评分标准量化检查"][0] == 0.5 and "缺少" in outcomes["评分标准量化检查"][2]


def test_rule_metrics_async_measure_contract():
    """deepeval runner 实际调用 `await metric.a_measure(tc, _show_indicator=..., _in_component=...)`。

    真跑时踩过坑：非协程的 a_measure 返回 float 会炸成 TypeError，规则指标必须保持可 await
    且吞掉这些内部 kwargs。
    """
    import asyncio

    case = _stub_case()
    test_case = LLMTestCase(
        input=case.query, actual_output=_good_answer(case), metadata=case.to_metadata()
    )
    for metric in deterministic_metrics(case):
        score = asyncio.run(metric.a_measure(test_case, _show_indicator=False, _in_component=False))
        assert isinstance(score, float) and score == 1.0, (metric, score)


def test_case_ids_are_nodeid_safe():
    """xdist 下 controller 拿不到 items，只能从 `test_dify_workflow[<case_id>]` 反解 case_id，
    所以参数化 id 必须是无方括号/空白/斜杠的裸字符串（conftest 用 case.id 作 id）。
    """
    for case in load_deepeval_cases():
        assert re.fullmatch(r"[A-Za-z0-9_-]+", case.id), f"case_id 不适合做 pytest id：{case.id!r}"


def test_status_classification_policy(monkeypatch):
    """抖动 → skip，配置/契约错误 → fail；探测与单条调用共用这一套口径。"""
    from dify_eval_env import PROBE_MISCONFIGURED, PROBE_OK, PROBE_UNREACHABLE, classify_status

    assert classify_status(200) == PROBE_OK
    assert classify_status(None) == PROBE_OK
    assert classify_status(400) == PROBE_MISCONFIGURED  # 用例契约错
    assert classify_status(401) == PROBE_MISCONFIGURED  # key 错必须红
    assert classify_status(503) == PROBE_UNREACHABLE
    monkeypatch.setenv("DIFY_EVAL_INFRA_STATUSES", "401,403")
    assert classify_status(401) == PROBE_UNREACHABLE
    assert classify_status(400) == PROBE_MISCONFIGURED


# ----------------------------------------------------------------- 裁判接线


class _StubJudge(DeepEvalBaseLLM):
    """离线替身裁判：只证明 GEval → 自定义模型的调用形态与解析链路。"""

    def __init__(self, payload: str = '{"reason": "符合标准", "score": 9}'):
        self.payload = payload
        self.seen: List[Dict[str, Any]] = []
        super().__init__("stub-judge")

    def load_model(self, *args, **kwargs):
        return None

    def get_model_name(self, *args, **kwargs) -> str:
        return "stub-judge"

    def supports_log_probs(self) -> bool:
        return False

    def generate(self, prompt: str = "", *args, schema: Any = None, **kwargs) -> str:
        self.seen.append({"schema": schema, "prompt_chars": len(str(prompt))})
        return self.payload

    async def a_generate(self, prompt: str = "", *args, schema: Any = None, **kwargs) -> str:
        return self.generate(prompt, schema=schema)


def test_geval_uses_custom_model_and_scales_score():
    case = _stub_case()
    metric = build_geval(case, model=_StubJudge())
    assert metric is not None
    test_case = LLMTestCase(
        input=case.query, actual_output=_good_answer(case), metadata=case.to_metadata()
    )
    metric.measure(test_case)
    assert metric.score == pytest.approx(0.9)  # 9/10 → 归一化 0.9
    assert metric.success is True  # 0.9 >= threshold 0.75
    assert "符合标准" in str(metric.reason)
    assert metric.model.seen and metric.model.seen[0]["schema"] is not None


def test_geval_below_threshold_fails():
    case = _stub_case()
    metric = build_geval(case, model=_StubJudge('{"reason": "漏掉任职要求", "score": 5}'))
    test_case = LLMTestCase(
        input=case.query, actual_output="只有职责，没有任职要求。" + " filler" * 30, metadata=case.to_metadata()
    )
    metric.measure(test_case)
    assert metric.success is False


def test_recording_geval_scores_survive_assert_test():
    """回归守卫：真跑时踩过坑——`assert_test` 里跑分的是 `copy_metrics` 重建的副本，
    副本只保留「实例属性 ∩ `__init__` 形参名」，`_case_id` 被丢弃导致裁判分数静默丢失
    （报告里 rule 有分、judge 全 null）。登记必须在副本上仍然生效，且两条路径（sync/async）都要通。
    """
    from deepeval import assert_test

    import dify_eval_records as records

    case = _stub_case()
    records.clear()
    test_case = LLMTestCase(
        input=case.query, actual_output=_good_answer(case), metadata=case.to_metadata()
    )
    assert_test(test_case, deterministic_metrics(case) + [build_geval(case, model=_StubJudge())])

    row = records.drain(case.id)
    assert row.get("judge"), f"assert_test 之后登记表里没有裁判分：{row}"
    assert row["judge"]["score"] == pytest.approx(0.9)
    assert row["judge"]["success"] is True
    assert "符合标准" in str(row["judge"]["reason"])
    assert row.get("rule_scores"), f"规则分也应登记：{row}"

    records.clear()


def test_judge_failure_reason_recorded_once():
    """`assert_test` 走同步入口时 `GEval.measure`（async_mode=True）会再调一次 `a_measure`，
    登记钩子因此跑两遍。同一原因必须去重，否则报告明细里一个问题显示两遍。
    """
    from deepeval import assert_test

    import dify_eval_records as records

    case = _stub_case()
    records.clear()
    test_case = LLMTestCase(
        input=case.query, actual_output="只有职责没有任职要求。" + " filler" * 30, metadata=case.to_metadata()
    )
    with pytest.raises(AssertionError):
        assert_test(test_case, [build_geval(case, model=_StubJudge('{"reason": "覆盖不足", "score": 3}'))])

    row = records.collect(case.id)
    reasons = row.get("failure_reasons") or []
    assert len(reasons) == 1, f"失败原因被重复登记：{reasons}"
    assert row["judge_score"] == pytest.approx(0.3)
    assert row["judge_passed"] is False

    records.clear()


def test_collect_expands_scores_and_dedupes_reasons():
    import dify_eval_records as records

    case_id = "collect_probe"
    records.record(case_id, "长度检查", 0.5, "太短", False)
    records.record(case_id, "长度检查", 0.5, "太短", False)  # 同一条重复登记
    records.record(case_id, "必要关键词检查", 1.0, "命中", True, kind="rule")
    records.record(case_id, "裁判", 0.4, "覆盖不足", False, kind="judge")
    row = records.collect(case_id)
    assert row["rule_scores"] == {"长度检查": 0.5, "必要关键词检查": 1.0}
    assert row["rule_score"] == pytest.approx(0.75)
    assert row["judge_score"] == pytest.approx(0.4)
    assert row["failure_reasons"] == ["长度检查: 太短", "裁判: 覆盖不足"]
    assert records.pending_ids() == []


def test_recording_geval_copy_keeps_case_id():
    """直接验证 copy_metrics 的重建约定：属性名 == 形参名。"""
    from deepeval.metrics.utils.metrics import copy_metrics

    metric = RecordingGEval(
        case_id="copy_probe", name="t", evaluation_steps=["检查覆盖"], threshold=0.5,
        model=_StubJudge(), evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT],
    )
    clone = copy_metrics([metric])[0]
    assert isinstance(clone, RecordingGEval)
    assert clone.case_id == "copy_probe"


def test_rubric_step_split_is_stable_and_bounded():
    steps = rubric_to_steps("应覆盖 A；应包含 B。不得改成 C，不得虚构 D。")
    assert 2 <= len(steps) <= 4
    assert all(len(re.sub(r"\s+", "", s)) >= 4 for s in steps)
    assert rubric_to_steps("覆盖 A 与 B") == ["覆盖 A 与 B"]
    assert rubric_to_steps("") == []


def test_judge_json_helpers():
    assert _clean_json_text('```json\n{"score": 8, "reason": "ok"}\n```') == '{"score": 8, "reason": "ok"}'
    assert _clean_json_text('结论如下：{"score": 8, "reason": "ok"} 以上') == '{"score": 8, "reason": "ok"}'
    assert _clean_json_text("完全不是 JSON") == "完全不是 JSON"
    assert _looks_like_expected_json('{"reason": "x", "score": 1}', None) is True
    assert _looks_like_expected_json("not json", None) is False


def test_disable_judge_env_skips_geval(monkeypatch):
    monkeypatch.setenv("EVAL_DISABLE_JUDGE", "1")
    assert build_geval(_stub_case()) is None


def test_qwen_judge_construction_is_lazy(monkeypatch):
    """构造裁判不该发请求、也不该在收集阶段因缺配置就炸。"""
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    model = QwenJudgeModel(model="qwen-test")
    assert model.get_model_name() == "qwen-test"
    assert model.supports_log_probs() is False
    assert model._sync_client is None  # 客户端首次 generate 时才建
