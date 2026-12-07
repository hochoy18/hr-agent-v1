"""字段级规则断言引擎:对 _parse_requirements 的产物跑 expected/missing/absent_text。

评分口径与 dify 套件同构:每个 op 是一个 metric(1.0/0.0),
用例 rules_ok = 全部 metric 满;不做数值补偿(对齐「零回退」验收线)。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Tuple

from jd_parse_cases import JdParseCase


def run_rules(parsed: Dict[str, Any], case: JdParseCase, service: Any) -> Tuple[Dict[str, float], List[str]]:
    """返回 (metric_scores, failures)。failures 是人读明细,进报告与断言消息。"""
    scores: Dict[str, float] = {}
    failures: List[str] = []

    for fname, spec in case.expected.items():
        value = parsed.get(fname)
        for op, want in spec.items():
            ok = _check(op, value, want)
            key = f"{fname}.{op}"
            scores[key] = 1.0 if ok else 0.0
            if not ok:
                failures.append(f"{key}: 期望 {want!r},实际 {value!r}")

    if case.missing is not None:
        actual = list(service._missing_required_fields(parsed))
        if "exact" in case.missing:
            want = sorted(case.missing["exact"])
            ok = sorted(actual) == want
            scores["missing.exact"] = 1.0 if ok else 0.0
            if not ok:
                failures.append(f"missing.exact: 期望 {want},实际 {sorted(actual)}")
        if "contains" in case.missing:
            want = case.missing["contains"]
            missing_set = set(actual)
            absent = [f for f in want if f not in missing_set]
            ok = not absent
            scores["missing.contains"] = 1.0 if ok else 0.0
            if not ok:
                failures.append(f"missing.contains: 未标出 {absent},实际缺失 {sorted(missing_set)}")

    if case.absent_text:
        blob = json.dumps(
            {k: v for k, v in parsed.items() if v is not None},
            ensure_ascii=False,
        )
        leaked = [t for t in case.absent_text if t in blob]
        scores["absent_text"] = 1.0 if not leaked else 0.0
        if leaked:
            failures.append(f"absent_text 泄漏原句/注入文本: {leaked}")

    return scores, failures


def _check(op: str, value: Any, want: Any) -> bool:
    if op == "is_null":
        return value is None
    if op == "equals":
        return value == want
    if op == "contains":
        return isinstance(value, str) and want in value
    if op == "contains_all":
        return isinstance(value, str) and all(w in value for w in want)
    if op == "not_contains":
        return isinstance(value, str) and want not in value
    if op == "regex":
        return isinstance(value, str) and re.search(str(want), value) is not None
    if op == "in":
        return value in want
    if op == "not_in":
        # null 空真通过:「不在错误桶里」对未提取同样成立;要求非空请另配 is_null/equals
        return value not in want
    if op == "list_type":
        return isinstance(value, list)
    if op == "list_equals":
        return isinstance(value, list) and sorted(map(str, value)) == sorted(map(str, want))
    if op == "list_contains":
        return isinstance(value, list) and all(w in value for w in want)
    if op == "list_min_len":
        return isinstance(value, list) and len(value) >= int(want)
    raise AssertionError(f"未知 op(加载器应已拦截): {op}")
