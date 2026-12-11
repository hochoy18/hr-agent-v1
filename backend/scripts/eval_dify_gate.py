#!/usr/bin/env python3
"""Dify deepeval 门禁：读 pytest 写出的 JSON 报告，按阈值判定红/绿（stdlib-only）。

    uv run python scripts/eval_dify_gate.py                                  # 读 dify_eval_latest.json
    uv run python scripts/eval_dify_gate.py --report evals/reports/xxx.json
    uv run python scripts/eval_dify_gate.py --min-executed 20 --min-pass-rate 0.9 --json

为什么单独一个脚本而不是 pytest hook：门禁是「一次运行的聚合判断」，与 pytest 的用例判定解耦后
才能对同一份报告反复复核、在 CI 里独立成 step，也便于本地用旧报告调阈值。

判定项（默认阈值取自 backend/evals/Dify工作流评估.md 的基线）：
  1. 执行数下限：跳过太多说明环境有问题，不能算绿（skip 风暴兜底）；
  2. 用例通过率 ≥ 0.90；
  3. 规则均分 ≥ 0.95；
  4. 裁判均分 ≥ 0.85（裁判启用时才判；EVAL_DISABLE_JUDGE=1 跑出的报告自动跳过此项）。

退出码：0 通过｜1 门禁不过｜2 报告缺失/格式错误（用法问题）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT = BACKEND_ROOT / "evals" / "reports" / "dify_eval_latest.json"

DEFAULT_MIN_PASS_RATE = 0.90
DEFAULT_MIN_RULE_SCORE = 0.95
DEFAULT_MIN_JUDGE_SCORE = 0.85
DEFAULT_SKIP_RATIO = 0.10  # 执行数下限 = 用例数 ×(1 - 该比例)，可用 --min-executed 覆盖


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Dify deepeval 门禁判定")
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT, help="JSON 报告路径")
    parser.add_argument("--min-executed", type=int, default=None, help="最少执行用例数（默认按用例数推导）")
    parser.add_argument("--min-pass-rate", type=float, default=DEFAULT_MIN_PASS_RATE)
    parser.add_argument("--min-rule-score", type=float, default=DEFAULT_MIN_RULE_SCORE)
    parser.add_argument("--min-judge-score", type=float, default=DEFAULT_MIN_JUDGE_SCORE)
    parser.add_argument("--require-judge", action="store_true", help="裁判分缺失时直接判失败")
    parser.add_argument("--list-failures", type=int, default=10, help="打印前 N 条失败/跳过明细")
    parser.add_argument("--json", dest="as_json", action="store_true", help="输出机器可读判定结果")
    return parser.parse_args(argv)


def load_report(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"报告不存在：{path}（先跑 pytest，或 --report 指定路径）")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "case_results" not in data:
        raise ValueError(f"报告格式不对（缺 case_results）：{path}")
    return data


def evaluate(report: Dict[str, Any], args: argparse.Namespace) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = list(report.get("case_results") or [])
    total = report.get("total_cases", len(rows)) or len(rows)
    passed = report.get("passed_cases")
    if passed is None:
        passed = len([r for r in rows if r.get("outcome") == "passed"])
    failed = report.get("failed_cases")
    if failed is None:
        failed = len([r for r in rows if r.get("outcome") in ("failed", "error")])
    executed = report.get("executed_cases")
    if executed is None:
        if any(r.get("outcome") is not None for r in rows):
            executed = len([r for r in rows if r.get("outcome") not in ("skipped", "not-run", None)])
        else:
            executed = int(passed) + int(failed)  # 旧套件报告没有 outcome，按全量执行处理
    skipped = max(0, int(total) - int(executed))

    pass_rate = report.get("pass_rate")
    if pass_rate is None:
        pass_rate = (passed / executed) if executed else None
    rule_score = report.get("average_rule_score")
    judge_score = report.get("average_judge_score")
    judge_enabled = bool(report.get("judge_enabled", judge_score is not None))

    # 按设计 skip 的用例（pending_evaluator_ext）不参与「应执行数」推导，否则门禁会被未实现指标长期拖红
    designed_skips = len([r for r in rows if "pending_evaluator_ext" in (r.get("markers") or [])])
    expected = max(1, int(total) - designed_skips)
    min_executed = (
        args.min_executed
        if args.min_executed is not None
        else int(math.ceil(expected * (1 - DEFAULT_SKIP_RATIO)))
    )

    checks: List[Dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str, *, blocking: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "blocking": blocking, "detail": detail})

    check(
        "executed",
        executed >= min_executed,
        "执行 {}/{} 条（下限 {}；按设计 skip {} 条，其他跳过 {} 条）".format(
            executed, expected, min_executed, designed_skips, max(0, skipped - designed_skips)
        ),
    )
    if pass_rate is None:
        check("pass_rate", False, "无可执行用例，无法计算通过率")
    else:
        check("pass_rate", pass_rate >= args.min_pass_rate, f"{pass_rate:.1%} ≥ {args.min_pass_rate:.0%}")
    if rule_score is None:
        check("rule_score", False, "报告里没有规则分数")
    else:
        check("rule_score", rule_score >= args.min_rule_score, f"{rule_score:.4f} ≥ {args.min_rule_score}")
    if not judge_enabled:
        check(
            "judge_score",
            True,
            "裁判未启用（规则-only 运行或旧报告无裁判分），跳过该项",
            blocking=False,
        )
    elif judge_score is None:
        check(
            "judge_score",
            not args.require_judge,
            "启用裁判但没有裁判分数" + ("（--require-judge）" if args.require_judge else ""),
            blocking=args.require_judge,
        )
    else:
        check(
            "judge_score",
            judge_score >= args.min_judge_score,
            f"{judge_score:.4f} ≥ {args.min_judge_score}",
        )

    blocking_failed = [c for c in checks if not c["ok"] and c["blocking"]]
    return {
        "ok": not blocking_failed,
        "report": str(args.report),
        "totals": {
            "total": total,
            "executed": executed,
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
        },
        "scores": {
            "pass_rate": pass_rate,
            "average_rule_score": rule_score,
            "average_judge_score": judge_score,
        },
        "checks": checks,
        "failures": _failure_rows(rows, args.list_failures),
    }


def _failure_rows(rows: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    bad = []
    for row in rows:
        outcome = row.get("outcome")
        if outcome in ("failed", "error"):
            bad.append(
                {
                    "case_id": row.get("case_id"),
                    "outcome": outcome,
                    "failure_reasons": row.get("failure_reasons") or [],
                    "judge_score": row.get("judge_score"),
                }
            )
        elif outcome == "skipped":
            bad.append({"case_id": row.get("case_id"), "outcome": "skipped", "skip_reason": row.get("skip_reason")})
    bad.sort(key=lambda item: (item["outcome"] != "failed", str(item.get("case_id"))))
    return bad[: max(0, limit)]


def render(result: Dict[str, Any]) -> str:
    lines = ["=== Dify 评估门禁 ==="]
    totals = result["totals"]
    lines.append(
        f"用例 {totals['total']}｜执行 {totals['executed']}｜通过 {totals['passed']}｜"
        f"失败 {totals['failed']}｜跳过 {totals['skipped']}"
    )
    scores = result["scores"]
    lines.append(
        "分数：通过率 {}｜规则均分 {}｜裁判均分 {}".format(
            "-" if scores["pass_rate"] is None else f"{scores['pass_rate']:.1%}",
            "-" if scores["average_rule_score"] is None else f"{scores['average_rule_score']:.4f}",
            "-" if scores["average_judge_score"] is None else f"{scores['average_judge_score']:.4f}",
        )
    )
    for check in result["checks"]:
        mark = "✅" if check["ok"] else ("⚠️" if not check["blocking"] else "❌")
        lines.append(f"{mark} {check['name']}: {check['detail']}")
    if result["failures"]:
        lines.append(f"明细（前 {len(result['failures'])} 条）：")
        for item in result["failures"]:
            if item["outcome"] == "skipped":
                lines.append(f"  - {item['case_id']} SKIP：{item.get('skip_reason') or '未记录原因'}")
                continue
            reasons = item.get("failure_reasons") or ["未记录原因"]
            lines.append(f"  - {item['case_id']} {item['outcome'].upper()}：")
            for reason in reasons:
                lines.append(f"      · {reason}")
    lines.append("门禁结果：" + ("GREEN" if result["ok"] else "RED"))
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    report_path = args.report
    if not report_path.is_absolute():
        report_path = (Path.cwd() / report_path) if not report_path.exists() else report_path
    args.report = report_path
    try:
        report = load_report(report_path)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"门禁读取失败：{exc}", file=sys.stderr)
        return 2
    result = evaluate(report, args)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
