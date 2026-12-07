"""活体用例:直调 AgentService._parse_requirements ×repeat → 规则 + GEval 裁判。

判定(Issue #14 通过线):
- case pass = 每遍 规则全满 且 裁判 ≥0.75 且 零兜底解析命中(兜底命中=fail+披露);
- generate_response 抛异常 = 基础设施/配置问题 → 整例 skip,不冒充质量结论;
- LLM 正常返回但 JSON 坏/空 → 兜底命中 = prompt 真实失败。
单条复现:EVAL_RUN_LIVE_JD_PARSE=1 .venv/bin/python -m pytest tests/jd_parse_deepeval -k jp_sparse_all_null -v
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional, Tuple

import pytest

import conftest as jd_env
from jd_parse_cases import JdParseCase, load_cases
from jd_parse_rules import run_rules

JUDGE_THRESHOLD = 0.75


@pytest.fixture(scope="session")
def agent_service():
    from app.services.agent_service import AgentService

    return AgentService(db=None)  # type: ignore[arg-type]


@pytest.mark.parametrize("case", load_cases(), ids=lambda c: c.id)
def test_jd_parse(case: JdParseCase, agent_service: Any, request: pytest.FixtureRequest) -> None:
    from app.services.llm_service import LLMService

    if agent_service.llm_service is None:
        agent_service.llm_service = LLMService()
    real_llm = agent_service.llm_service

    n = jd_env.repeats()
    rule_scores: list = []
    judge_scores: list = []
    failures: list = []
    fallback_total = 0
    infra_error: Optional[str] = None
    last_parsed: Optional[Dict[str, Any]] = None
    judge_reason = ""

    for _ in range(n):
        capture: Dict[str, Any] = {}

        async def generate_response(prompt: str, _real=real_llm, _cap=capture) -> str:
            try:
                resp = await _real.generate_response(prompt)
                _cap["response"] = resp
                return resp
            except Exception as exc:  # 网络/鉴权/端点故障:基础设施问题
                _cap["error"] = f"{type(exc).__name__}: {exc}"
                raise

        hits: list = []
        agent_service.llm_service = _Proxy(real_llm, generate_response)
        orig_fallback = agent_service._fallback_parse

        def fallback_spy(text: str, _o=orig_fallback, _h=hits):
            _h.append(True)
            return _o(text)

        agent_service._fallback_parse = fallback_spy  # type: ignore[method-assign]
        try:
            parsed = asyncio.run(
                agent_service._parse_requirements(case.message, None, case.memory)
            )
        except Exception as exc:
            infra_error = capture.get("error") or f"{type(exc).__name__}: {exc}"
            break
        finally:
            agent_service.llm_service = real_llm
            agent_service.__dict__.pop("_fallback_parse", None)

        if capture.get("error"):
            # 链内部 except 会吞 LLM 异常并走兜底——此时兜底命中是通道故障,不是 prompt 失败
            infra_error = capture["error"]
            break

        fallback_total += len(hits)
        last_parsed = parsed
        scores, fails = run_rules(parsed, case, agent_service)
        rule_scores.append(sum(scores.values()) / len(scores))
        if fails:
            failures.append({"repeat_rules_ok": False, "items": fails})

        if jd_env.judge_active():
            score, _success, reason = _judge_once(case, parsed)
            judge_scores.append(score)
            judge_reason = reason or judge_reason

    row: Dict[str, Any] = {
        "case_id": case.id,
        "name": case.name,
        "tags": case.tags,
        "source": case.source,
        "repeats": n,
        "rule_score": round(sum(rule_scores) / len(rule_scores), 4) if rule_scores else None,
        "rule_all_pass": all(s >= 1.0 for s in rule_scores) if rule_scores else False,
        "judge_scores": judge_scores,
        "judge_min": min(judge_scores) if judge_scores else None,
        "judge_reason": judge_reason[:400],
        "fallback_hits": fallback_total,
        "infra_error": infra_error,
        "skipped_infra": infra_error is not None,
        "parsed_last": last_parsed,
    }
    row["case_pass"] = bool(
        infra_error is None
        and rule_scores
        and all(s >= 1.0 for s in rule_scores)
        and fallback_total == 0
        and (not judge_scores or all(s >= JUDGE_THRESHOLD for s in judge_scores))
    )
    request.node.user_properties.append((jd_env.RESULT_KEY, json.dumps(row, ensure_ascii=False)))

    if infra_error is not None:
        pytest.skip(f"LLM 通道异常(基础设施,非质量结论):{infra_error}")
    if not row["case_pass"]:
        pytest.fail(
            f"用例 {case.id} 未过线:fallback_hits={fallback_total} "
            f"rule_scores={rule_scores} judge={judge_scores} 失败明细={failures or '见 parsed_last'} "
            f"parsed={json.dumps(last_parsed, ensure_ascii=False)[:400] if last_parsed is not None else None}"
        )


class _Proxy:
    """只代理 generate_response 的薄壳,便于捕获原始响应/异常。"""

    def __init__(self, real: Any, fn) -> None:
        self._real = real
        self._fn = fn

    async def generate_response(self, prompt: str) -> str:
        return await self._fn(prompt)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _judge_once(case: JdParseCase, parsed: Dict[str, Any]) -> Tuple[float, bool, str]:
    from dify_eval_judge import get_judge_model, rubric_to_steps
    from deepeval.metrics import GEval
    from deepeval.test_case import LLMTestCase, SingleTurnParams

    steps = rubric_to_steps(case.rubric) or [case.rubric]
    metric = GEval(
        name="提取质量裁判",
        evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT],
        evaluation_steps=steps,
        model=get_judge_model(),
        threshold=JUDGE_THRESHOLD,
        strict_mode=False,
    )
    tc_input = (case.memory + "\n" + case.message) if case.memory else case.message
    metric.measure(
        LLMTestCase(input=tc_input, actual_output=json.dumps(parsed, ensure_ascii=False))
    )
    return float(metric.score or 0.0), bool(metric.success), str(metric.reason or "")
