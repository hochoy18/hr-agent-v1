r"""确定性规则指标（移植自旧 dify_rule_evaluator.py 的语义）。

每个指标从 `test_case.metadata` 读取该用例的断言数据（由 DifyEvalCase.to_metadata 写入），
构造时无需按用例传参。语义严格对齐旧套件：

- 全部使用 `threshold=1.0`（任一必检规则未满分即不通过），与旧「任一必检规则失败本次运行失败」一致。
- 归一化 `re.sub(r"\s+","",s).lower()` 后做子串匹配——这是中文章节词能否命中的关键，务必保留。
- 失败原因内联具体缺失/命中列表，`assert_test` 会把 reason 打进 AssertionError 与 junit。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

from deepeval.metrics import BaseMetric
from deepeval.test_case import LLMTestCase, SingleTurnParams

from dify_eval_cases import DifyEvalCase
from dify_eval_records import record as _record_score


def _normalize(text: Any) -> str:
    """去空白 + 小写，对齐旧 DifyRuleEvaluator._normalize_text。"""
    return re.sub(r"\s+", "", str(text or "")).lower()


class _MetaBaseMetric(BaseMetric):
    """共享 metadata 读取与 threshold=1.0 的确定性指标基类。"""

    _required_params: List[SingleTurnParams] = [
        SingleTurnParams.INPUT,
        SingleTurnParams.ACTUAL_OUTPUT,
    ]

    def __init__(self, verbose_mode: bool = False):
        self.threshold = 1.0
        self.verbose_mode = verbose_mode

    @property
    def _meta(self) -> Dict[str, Any]:
        return getattr(self._tc, "metadata", None) or {}

    # measure 里由框架传入 test_case，这里缓存供 _meta 使用
    _tc: LLMTestCase = None  # type: ignore[assignment]

    def _fail(self, reason: str, score: float = 0.0) -> float:
        self.score = score
        self.reason = reason
        self.success = self.is_successful()
        self._record()
        return self.score

    def _ok(self, reason: str) -> float:
        self.score = 1.0
        self.reason = reason
        self.success = self.is_successful()
        self._record()
        return self.score

    def _record(self) -> None:
        # assert_test 用的是指标副本，分数只能靠这里登记、由 conftest 取走
        _record_score(self._meta.get("case_id"), str(self.__name__), self.score, self.reason, self.success)

    async def a_measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:  # type: ignore[override]
        # deepeval 的 runner 走 `await metric.a_measure(tc, _show_indicator=..., _in_component=...)`：
        # 必须是协程且吞掉这些内部 kwargs，否则会退化成 "object float can't be used in await"。
        return self.measure(test_case, *args, **kwargs)


class LengthMetric(_MetaBaseMetric):
    """非空 + min_length（按比例给分）+ max_length（二值）。"""

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        self._tc = test_case
        meta = self._meta
        text = (test_case.actual_output or "").strip()
        length = len(text)
        min_length = int(meta.get("min_length") or 0)
        max_length = meta.get("max_length")

        if length == 0:
            return self._fail("Dify 输出为空。")
        if max_length is not None and length > int(max_length):
            return self._fail(f"输出长度 {length}，超过上限 {max_length}。")
        if min_length > 0 and length < min_length:
            return self._fail(
                f"输出长度 {length}，低于下限 {min_length}。",
                score=max(0.0, length / min_length),
            )
        return self._ok(f"输出长度 {length}，满足要求。")

    @property
    def __name__(self):
        return "长度检查"


class ExpectedKeywordsMetric(_MetaBaseMetric):
    """必要关键词全部命中（ratio = 命中/总数）。"""

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        self._tc = test_case
        keywords: List[str] = list(self._meta.get("expected_keywords") or [])
        if not keywords:
            return self._ok("未配置必要关键词，跳过。")
        normalized = _normalize(test_case.actual_output)
        missing = [k for k in keywords if _normalize(k) not in normalized]
        matched = len(keywords) - len(missing)
        score = matched / len(keywords)
        if missing:
            return self._fail(
                f"缺少关键词：{', '.join(missing)}（命中 {matched}/{len(keywords)}）。",
                score=score,
            )
        return self._ok("必要关键词全部命中。")

    @property
    def __name__(self):
        return "必要关键词检查"


class RequiredSectionsMetric(_MetaBaseMetric):
    """必要章节全部命中（ratio = 命中/总数）。"""

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        self._tc = test_case
        sections: List[str] = list(self._meta.get("required_sections") or [])
        if not sections:
            return self._ok("未配置必要章节，跳过。")
        normalized = _normalize(test_case.actual_output)
        missing = [s for s in sections if _normalize(s) not in normalized]
        matched = len(sections) - len(missing)
        score = matched / len(sections)
        if missing:
            return self._fail(
                f"缺少章节：{', '.join(missing)}（命中 {matched}/{len(sections)}）。",
                score=score,
            )
        return self._ok("必要章节全部命中。")

    @property
    def __name__(self):
        return "必要章节检查"


class ForbiddenKeywordsMetric(_MetaBaseMetric):
    """禁用词二值检查（命中即 0 分）。"""

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        self._tc = test_case
        forbidden: List[str] = list(self._meta.get("forbidden_keywords") or [])
        if not forbidden:
            return self._ok("未配置禁用词，跳过。")
        normalized = _normalize(test_case.actual_output)
        hits = [f for f in forbidden if _normalize(f) in normalized]
        if hits:
            return self._fail(f"命中禁用词：{', '.join(hits)}。")
        return self._ok("未命中禁用词。")

    @property
    def __name__(self):
        return "禁用词检查"


class ScoringQuantificationMetric(_MetaBaseMetric):
    """workflow_type=2 附加：总分 100 声明 + 至少 4 个维度分值（移植旧量化检查）。"""

    _TOTAL_SCORE_PATTERNS = (
        r"(?:总分|满分|合计|总计)[：:]?100(?:分)?",
        r"100分制",
    )
    _SCORE_ITEM_RE = re.compile(r"(?<!\d)\d{1,3}(?:\.\d+)?(?:分|%|％)")

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        self._tc = test_case
        normalized = _normalize(test_case.actual_output)
        has_total = any(re.search(p, normalized) for p in self._TOTAL_SCORE_PATTERNS)
        score_items = self._SCORE_ITEM_RE.findall(normalized)
        has_dims = len(score_items) >= 4

        if has_total and has_dims:
            return self._ok(
                f"评分标准明确总分 100 分，且包含 {len(score_items)} 个量化分值。"
            )
        missing = []
        if not has_total:
            missing.append("总分 100 分声明")
        if not has_dims:
            missing.append("至少 4 个维度分值")
        score = (float(has_total) + float(has_dims)) / 2
        return self._fail(f"评分标准缺少：{'、'.join(missing)}。", score=score)

    @property
    def __name__(self):
        return "评分标准量化检查"


def deterministic_metrics(case: DifyEvalCase) -> List[BaseMetric]:
    """按用例返回确定性指标列表；type=2 附加量化检查。"""
    metrics: List[BaseMetric] = [
        LengthMetric(),
        ExpectedKeywordsMetric(),
        RequiredSectionsMetric(),
        ForbiddenKeywordsMetric(),
    ]
    if case.workflow_type == 2:
        metrics.append(ScoringQuantificationMetric())
    return metrics
