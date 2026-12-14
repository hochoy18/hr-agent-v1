"""活体用例:直调 AgentService._parse_requirements_result ×repeat → 规则 + GEval 裁判。

#38 接线改写(Issue #14 通过线不变,通道换 strict):
- 评测对象从「mixin + llm_service 自由文本」改为唯一实现 requirement_parser——链调用点
  `_parse_requirements_result` 注入记录型 parser:`llm_client=LLMClient._create` 子类
  捕获 wire 原文(strict 通道的原始输出格式纪律线仍跑真响应上),`llm_service=_Proxy`
  覆盖 A/B env 切到 legacy 通道时的同一捕获;通道本身不注入,读
  settings.JD_PARSE_REQUIREMENTS_CHANNEL——两极各跑一遍即票载 A/B 活体对照。
- 判定(Issue #14 通过线):
  - case pass = 每遍 规则全满(字段断言 + 原始输出格式纪律)且 裁判 ≥0.75 且
    零兜底解析命中(result.fallback_hit 命中即 fail+披露——strict 通道形状上恒 0,
    命中只可能来自降级点,同样判负);
  - wire 调用抛异常 = 基础设施/配置问题 → 整例 skip,不冒充质量结论;
  - strict 形状错误重试 1 次后硬失败 = prompt/模型真实失败(空字段规则判负),
    不是基础设施——LLMShapeError 不来自 _create,不会误触发 skip。
单条复现:EVAL_RUN_LIVE_JD_PARSE=1 .venv/bin/python -m pytest tests/jd_parse_deepeval -k jp_sparse_all_null -v
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, Optional, Tuple

import pytest

import jd_parse_env as jd_env
from jd_parse_cases import JdParseCase, load_cases
from jd_parse_rules import run_format_rules, run_rules

JUDGE_THRESHOLD = 0.75


@pytest.fixture(scope="session")
def agent_service():
    from app.services.agent_service import AgentService

    return AgentService(db=None)  # type: ignore[arg-type]


@pytest.mark.parametrize("case", load_cases(), ids=lambda c: c.id)
def test_jd_parse(case: JdParseCase, agent_service: Any, request: pytest.FixtureRequest) -> None:
    from app.services.llm.client import LLMClient
    from app.services.llm_service import LLMService
    from app.services.requirement_parser import RequirementParser

    if agent_service.llm_service is None:
        agent_service.llm_service = LLMService()
    real_llm = agent_service.llm_service

    n = jd_env.repeats()
    rule_scores: list = []
    judge_scores: list = []
    failures: list = []
    fallback_total = 0
    format_violations = 0
    raw_lens: list = []
    llm_ms: list = []
    last_raw: Optional[str] = None
    infra_error: Optional[str] = None
    last_parsed: Optional[Dict[str, Any]] = None
    last_channel: Optional[str] = None
    last_degraded: Optional[bool] = None
    judge_reason = ""

    for _ in range(n):
        capture: Dict[str, Any] = {}

        class _RecordingClient(LLMClient):
            """strict 通道 wire 捕获:唯一出口 _create 的前后夹一道记录,不改重试/异常语义。"""

            async def _create(self, span_name, *, model, messages, kwargs):  # type: ignore[no-untyped-def]
                t0 = time.perf_counter()
                try:
                    resp = await super()._create(span_name, model=model, messages=messages, kwargs=kwargs)
                except Exception as exc:  # 网络/鉴权/端点故障:基础设施问题
                    capture["error"] = f"{type(exc).__name__}: {exc}"
                    raise
                capture["response"] = (resp.choices[0].message.content or "") if resp.choices else ""
                capture["ms"] = int((time.perf_counter() - t0) * 1000)
                return resp

        async def generate_response(prompt: str, _real=real_llm, _cap=capture) -> str:
            t0 = time.perf_counter()
            try:
                resp = await _real.generate_response(prompt)
                _cap["response"] = resp
                _cap["ms"] = int((time.perf_counter() - t0) * 1000)
                return resp
            except Exception as exc:  # legacy 通道 A/B 时的同一基础设施判据
                _cap["error"] = f"{type(exc).__name__}: {exc}"
                raise

        # 通道不注入:读 settings.JD_PARSE_REQUIREMENTS_CHANNEL(env 开关,票载 A/B 两极入口)
        agent_service.requirement_parser = RequirementParser(
            llm_client=_RecordingClient(mode="direct"),
            llm_service=_Proxy(real_llm, generate_response),
        )
        try:
            result = asyncio.run(
                agent_service._parse_requirements_result(case.message, None, case.memory)
            )
        except Exception as exc:
            infra_error = capture.get("error") or f"{type(exc).__name__}: {exc}"
            break
        finally:
            agent_service.__dict__.pop("_requirement_parser", None)

        if capture.get("error"):
            # wire 调用终态失败:通道故障按基础设施 skip——strict 硬失败吞异常不回抛,
            # 但 _create 的捕获已把终态错误挂进 capture
            infra_error = capture["error"]
            break

        parsed = result.fields
        fallback_total += 1 if result.fallback_hit else 0
        last_parsed = parsed
        last_channel = result.channel
        last_degraded = result.degraded
        raw = capture.get("response")
        last_raw = raw
        raw_lens.append(len(raw or ""))
        if capture.get("ms") is not None:
            llm_ms.append(capture["ms"])
        scores, fails = run_rules(parsed, case)
        f_scores, f_fails = run_format_rules(raw)
        scores.update(f_scores)
        if f_fails:
            format_violations += 1
            fails = fails + f_fails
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
        "format_violations": format_violations,
        "channel_last": last_channel,
        "degraded_last": last_degraded,
        "raw_len_avg": round(sum(raw_lens) / len(raw_lens), 1) if raw_lens else None,
        "llm_ms_avg": round(sum(llm_ms) / len(llm_ms)) if llm_ms else None,
        "raw_last": (last_raw or "")[:300],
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
            f"用例 {case.id} 未过线:channel={last_channel} degraded={last_degraded} "
            f"fallback_hits={fallback_total} format_violations={format_violations} "
            f"rule_scores={rule_scores} judge={judge_scores} 失败明细={failures or '见 parsed_last'} "
            f"raw={row['raw_last']!r} "
            f"parsed={json.dumps(last_parsed, ensure_ascii=False)[:400] if last_parsed is not None else None}"
        )


class _Proxy:
    """只代理 generate_response 的薄壳(legacy 通道 A/B 时用),便于捕获原始响应/异常。"""

    def __init__(self, real: Any, fn) -> None:
        self._real = real
        self._fn = fn

    async def generate_response(self, prompt: str) -> str:
        return await self._fn(prompt)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _judge_once(case: JdParseCase, parsed: Dict[str, Any]) -> Tuple[float, bool, str]:
    from deepeval.metrics import GEval
    from deepeval.test_case import LLMTestCase, SingleTurnParams

    steps = jd_env.rubric_to_steps(case.rubric) or [case.rubric]
    metric = GEval(
        name="提取质量裁判",
        evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT],
        evaluation_steps=steps,
        model=jd_env.get_judge_model(),
        threshold=JUDGE_THRESHOLD,
        strict_mode=False,
    )
    tc_input = (case.memory + "\n" + case.message) if case.memory else case.message
    metric.measure(
        LLMTestCase(input=tc_input, actual_output=json.dumps(parsed, ensure_ascii=False))
    )
    return float(metric.score or 0.0), bool(metric.success), str(metric.reason or "")
