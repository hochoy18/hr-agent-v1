"""真实 Dify 工作流的 deepeval 用例：调 Dify → 组 LLMTestCase → assert_test(规则 + 裁判)。

单条复现：`uv run pytest tests/dify_deepeval -k jd_001 -v`（需 EVAL_RUN_LIVE_DIFY=1）。
markers（tier_l1..l4 / needs_judge_* / pending_evaluator_ext / live_dify）由 conftest 按用例集打在参数上。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, Tuple

import pytest
from deepeval import assert_test

from dify_eval_cases import DifyEvalCase, extract_answer
from dify_eval_env import PROBE_UNREACHABLE, classify_status, eval_trace
from dify_eval_judge import build_geval, judge_enabled
from dify_eval_rules import deterministic_metrics


def test_dify_workflow(
    dify_case: DifyEvalCase, dify_live_ready: bool, dify_result: Dict[str, Any]
) -> None:
    case = dify_case
    dify_result.update(
        {
            "case_id": case.id,
            "name": case.name,
            "workflow_type": case.workflow_type,
            "markers": case.markers,
            "query_chars": len(case.query),
        }
    )
    if case.skip_reason:
        # 原因显式进结果行，比从 longrepr 反解稳（xdist 下 longrepr 形态不稳定）
        dify_result["skip_reason"] = case.skip_reason
        pytest.skip(case.skip_reason)

    # T6(Issue #7)：整条用例包进一条评估 trace——span 内解析的 prompt 自动挂
    # linkedPrompts 版本标签，两轮 A/B 按 trace 可比对；未开 A/B 时原样透传零副作用
    with eval_trace(case.id):
        answer, dify_meta = _call_dify(case)
        dify_result["dify"] = dify_meta

        test_case = _build_test_case(case, answer)
        metrics = deterministic_metrics(case)
        geval = build_geval(case)
        if geval is not None:
            metrics.append(geval)
        dify_result["judge_status"] = (
            "enabled" if geval is not None else ("disabled-by-env" if not judge_enabled() else "no-rubric")
        )

        # 各指标的分数由指标自身登记（assert_test 用的是副本对象），conftest 在 teardown 取走
        assert_test(test_case, metrics)


# --------------------------------------------------------------------- 内部


def _call_dify(case: DifyEvalCase) -> Tuple[str, Dict[str, Any]]:
    """调用 Dify，并按「基础设施抖动 → skip / 配置或契约错误 → fail」分类异常。"""
    from fastapi import HTTPException

    from app.services.dify_service import DifyService

    try:
        service = DifyService()
    except ValueError as exc:  # DIFY_API_KEY 缺失：配置错误必须红
        pytest.fail(f"Dify 未正确配置：{exc}")

    started = time.perf_counter()
    try:
        response = asyncio.run(
            service.call_workflow_sync(
                workflow_type=case.workflow_type,
                query=case.query,
                additional_inputs=case.inputs,
            )
        )
    except HTTPException as exc:
        status = int(getattr(exc, "status_code", 0) or 0)
        detail = str(getattr(exc, "detail", exc))[:500]
        if classify_status(status) == PROBE_UNREACHABLE:
            pytest.skip(f"Dify 返回 HTTP {status}（按基础设施抖动跳过，非质量结论）：{detail}")
        pytest.fail(f"Dify 返回 HTTP {status}（配置/契约问题，需修环境或用例）：{detail}")
    except Exception as exc:  # 连接失败、DNS、代理等
        pytest.skip(f"Dify 调用异常（{type(exc).__name__}: {exc}），按基础设施问题跳过")

    answer = extract_answer(response)
    meta = {
        "latency_seconds": round(time.perf_counter() - started, 3),
        "answer_chars": len(answer),
        "response_keys": sorted(str(k) for k in (response.keys() if isinstance(response, dict) else [])),
    }
    return answer, meta


def _build_test_case(case: DifyEvalCase, answer: str):
    from deepeval.test_case import LLMTestCase

    return LLMTestCase(input=case.query, actual_output=answer, metadata=case.to_metadata())


