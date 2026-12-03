"""指标分数的进程级登记表。

为什么需要它：`assert_test` 内部会复制被测指标（deepeval 的 e2e 执行路径按 test_case/metric 建副本），
跑完后**不会把 score/reason 回填到我们手里的那个 metric 对象**，`test_case.metrics_data` 也不填。
所以报告需要的分数必须由指标自己在本模块登记（模块级 dict 不会被 deepcopy 复制），
再由 conftest 的 fixture teardown 按 `case_id` 取走、经 `user_properties` 交回主进程（xdist 安全）。
"""
from __future__ import annotations

import threading
from typing import Any, Dict, Optional

_lock = threading.Lock()
_RESULTS: Dict[str, Dict[str, Any]] = {}


def record(
    case_id: Optional[str],
    name: str,
    score: Any,
    reason: Any,
    success: Any,
    *,
    kind: str = "rule",
) -> None:
    if not case_id:
        return
    value = round(float(score), 4) if isinstance(score, (int, float)) else None
    with _lock:
        row = _RESULTS.setdefault(case_id, {"rule_scores": {}, "failure_reasons": []})
        if kind == "judge":
            row["judge"] = {
                "name": name,
                "score": value,
                "reason": (str(reason)[:1000] if reason else None),
                "success": bool(success) if success is not None else None,
            }
        else:
            row["rule_scores"][name] = value
        if success is False:
            # 去重：`assert_test` 走 sync 入口时 `GEval.measure`（async_mode）会再调一次 `a_measure`，
            # 同一个指标可能登记两次；重复字符串对报告没有信息量，还会让明细看起来像两个问题。
            text = f"{name}: {reason}"
            if text not in row["failure_reasons"]:
                row["failure_reasons"].append(text)


def drain(case_id: Optional[str]) -> Dict[str, Any]:
    """取走并清除该用例的登记结果。"""
    if not case_id:
        return {}
    with _lock:
        return _RESULTS.pop(case_id, {}) or {}


def collect(case_id: Optional[str]) -> Dict[str, Any]:
    """取走该用例的登记结果并展开成报告行的字段（`rule_scores/rule_score/judge_*`）。

    在这里做展开而不是让 conftest 直接读登记表：一是这段映射有分支（均分、裁判失败原因），
    需要能离线单测；二是失败原因必须去重——裁判未达标时「登记」与「展开」各会写一条同样的文本。
    """
    row = drain(case_id)
    judge = row.pop("judge", None) or {}
    rule_scores = row.get("rule_scores") or {}
    numbers = [v for v in rule_scores.values() if isinstance(v, (int, float))]

    out: Dict[str, Any] = dict(row)
    if rule_scores:
        out["rule_scores"] = rule_scores
        out["rule_score"] = round(sum(numbers) / len(numbers), 4) if numbers else None
    if judge:
        out.update(
            {
                "judge_name": judge.get("name"),
                "judge_score": judge.get("score"),
                "judge_reason": judge.get("reason"),
                "judge_passed": judge.get("success"),
            }
        )
    reasons = list(out.get("failure_reasons") or [])
    if judge.get("success") is False and judge.get("reason"):
        reasons.append(f"{judge.get('name')}: {judge.get('reason')}")
    out["failure_reasons"] = list(dict.fromkeys(reasons))  # 保序去重
    return out


def pending_ids() -> list:
    with _lock:
        return sorted(_RESULTS)


def clear() -> None:
    with _lock:
        _RESULTS.clear()
