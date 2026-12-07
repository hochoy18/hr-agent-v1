#!/usr/bin/env python3
"""jd.parse_requirements 改写 A/B 门禁:比对 before/after 两份报告(Issue #14 通过线)。

    .venv/bin/python scripts/jd_parse_gate.py --before /tmp/jd_parse_before.json --after /tmp/jd_parse_after.json
    可加 --json 输出机器可读结果;--pass-rate / --judge-margin 覆盖默认阈值。

四条通过线(Q17 封板):
  ① 零回退用例:旧版通过的用例,新版必须通过;
  ② 兜底解析命中:新版总命中数 ≤ 旧版,且逐例披露;
  ③ 通过率:新版 ≥ max(--pass-rate 默认 0.90, 旧版);裁判均分 ≥ 旧版 − --judge-margin(默认 0.05);
  ④ repeat 结构一致(报告 _meta.repeats 相同、用例集哈希相同),否则是数据问题不是质量结论。

第五条为啰嗦软线(Issue #14 follow-up,只告警不判红):
  ⑤ 新版平均原始输出长度 ≤ 旧版 × --len-ratio(默认 1.2);报告缺 avg_raw_len 时跳过。
  注:规则全满判定已含原始输出格式纪律(format.* 线),A/B 两侧须用同版本套件重跑,
  否则线①③口径不可比——旧留档报告与新报告比对前请先刷新基线。

退出码:0 通过｜1 门禁不过｜2 报告缺失/不可比对(用法问题)。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_PASS_RATE = 0.90
DEFAULT_JUDGE_MARGIN = 0.05
DEFAULT_LEN_RATIO = 1.2


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="jd_parse A/B 门禁判定")
    p.add_argument("--before", type=Path, required=True, help="旧版报告(PROMPT=jd.parse_requirements@1)")
    p.add_argument("--after", type=Path, required=True, help="新版报告(钉新 b 或 HEAD)")
    p.add_argument("--pass-rate", type=float, default=DEFAULT_PASS_RATE)
    p.add_argument("--judge-margin", type=float, default=DEFAULT_JUDGE_MARGIN)
    p.add_argument("--len-ratio", type=float, default=DEFAULT_LEN_RATIO,
                   help="线⑤软线:after/before 平均原始输出长度倍数上限,仅告警")
    p.add_argument("--list-failures", type=int, default=15)
    p.add_argument("--json", dest="as_json", action="store_true")
    return p.parse_args(argv)


def load(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"报告不存在:{path}(先跑活体套件,JD_PARSE_REPORT 指定路径)")
    data = json.loads(path.read_text(encoding="utf-8"))
    if "_meta" not in data or "summary" not in data or "cases" not in data:
        raise ValueError(f"报告格式不对(需含 _meta/summary/cases,由 tests/jd_parse_deepeval/conftest.py 产出):{path}")
    return data


def case_map(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {r["case_id"]: r for r in report["cases"]}


def comparability(before: Dict[str, Any], after: Dict[str, Any]) -> List[str]:
    """线④:不可比是数据问题(exit 2),不是质量结论(exit 1)。"""
    issues: List[str] = []
    meta_b, meta_a = before["_meta"], after["_meta"]
    if meta_b.get("cases_sha256") != meta_a.get("cases_sha256"):
        issues.append(f"用例集哈希不同({meta_b.get('cases_sha256')} vs {meta_a.get('cases_sha256')})")
    if meta_b.get("repeats") != meta_a.get("repeats"):
        issues.append(f"repeats 不同({meta_b.get('repeats')} vs {meta_a.get('repeats')})")
    only_b, only_a = sorted(set(case_map(before)) - set(case_map(after))), sorted(set(case_map(after)) - set(case_map(before)))
    if only_b or only_a:
        issues.append(f"用例集不一致 before-only={only_b} after-only={only_a}")
    return issues


def evaluate(before: Dict[str, Any], after: Dict[str, Any], args: argparse.Namespace) -> Tuple[List[str], List[str], List[str], Dict[str, Any]]:
    """返回 (failures, warnings, disclosures, stats)。failures 非空即门禁红;warnings 只告警。"""
    failures: List[str] = []
    disclosures: List[str] = []
    warnings: List[str] = []
    mb, ma = before["summary"], after["summary"]
    cb, ca = case_map(before), case_map(after)

    for side, meta in (("before", before["_meta"]), ("after", after["_meta"])):
        if meta.get("judge_enabled") is False:
            disclosures.append(f"{side} 裁判关闭,线③的裁判比对退化为仅通过率")
        if meta.get("prompt_pins_env"):
            disclosures.append(f"{side} pin: {meta['prompt_pins_env']}")

    # ① 零回退
    regressed = sorted(cid for cid in cb if cb[cid].get("case_pass") and not ca[cid].get("case_pass"))
    if regressed:
        failures.append(f"线①回退:{len(regressed)} 例旧过新不过 → {regressed[:args.list_failures]}")
    improved = sorted(cid for cid in cb if not cb[cid].get("case_pass") and ca[cid].get("case_pass"))
    if improved:
        disclosures.append(f"改善 {len(improved)} 例: {improved[:args.list_failures]}")

    # ② 兜底解析
    fb_total = ma.get("fallback_total_hits", 0)
    if fb_total > mb.get("fallback_total_hits", 0):
        failures.append(
            f"线②兜底命中上升:before={mb.get('fallback_total_hits')} → after={fb_total}"
        )
    fb_cases = sorted(cid for cid, r in ca.items() if r.get("fallback_hits"))
    if fb_cases:
        disclosures.append(f"新版兜底命中例({len(fb_cases)}): {fb_cases[:args.list_failures]}")

    # ③ 通过率与裁判均分
    floor = max(args.pass_rate, mb.get("pass_rate") or 0.0)
    if (ma.get("pass_rate") or 0.0) < floor:
        failures.append(f"线③通过率 {ma.get('pass_rate')} < max({args.pass_rate}, before {mb.get('pass_rate')})")
    jb, ja = mb.get("avg_judge_score"), ma.get("avg_judge_score")
    if jb is not None and ja is not None:
        if ja < jb - args.judge_margin:
            failures.append(f"线③裁判均分 {ja} < before {jb} − {args.judge_margin}")
        else:
            disclosures.append(f"裁判均分 {jb} → {ja}")
    disclosures.append(
        f"通过率 {mb.get('passed')}/{mb.get('executed')} → {ma.get('passed')}/{ma.get('executed')};"
        f"规则均分 {mb.get('avg_rule_score')} → {ma.get('avg_rule_score')}"
    )

    # ⑤ 啰嗦软线:after 平均原始输出长度 > before × ratio 只告警,不判红
    lb, la = mb.get("avg_raw_len"), ma.get("avg_raw_len")
    if lb is None or la is None:
        disclosures.append("线⑤跳过:报告缺 avg_raw_len(需两侧都用含格式线的套件重跑)")
    elif lb > 0 and la > lb * args.len_ratio:
        warnings.append(
            f"线⑤啰嗦:after 平均原始输出 {la} > before {lb} ×{args.len_ratio}(软线,不判红)"
        )
    else:
        disclosures.append(f"线⑤啰嗦 OK:before {lb} → after {la}(≤×{args.len_ratio})")

    stats = {
        "regressed": regressed,
        "improved": improved,
        "fallback_cases_after": fb_cases,
        "pass_rate": {"before": mb.get("pass_rate"), "after": ma.get("pass_rate"), "floor": floor},
        "avg_judge": {"before": jb, "after": ja},
        "avg_raw_len": {"before": lb, "after": la},
    }
    return failures, warnings, disclosures, stats


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        before, after = load(args.before), load(args.after)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[jd_parse_gate] 数据问题:{exc}", file=sys.stderr)
        return 2

    issues = comparability(before, after)
    if issues:
        for line in issues:
            print(f"[jd_parse_gate] ❌ 不可比:{line}", file=sys.stderr)
        return 2

    failures, warnings, disclosures, stats = evaluate(before, after, args)
    verdict = "PASS" if not failures else "FAIL"

    if args.as_json:
        print(json.dumps({"verdict": verdict, "failures": failures, "warnings": warnings,
                          "disclosures": disclosures, "stats": stats}, ensure_ascii=False, indent=2))
    else:
        for line in disclosures:
            print(f"[jd_parse_gate] ℹ️  {line}")
        for line in warnings:
            print(f"[jd_parse_gate] ⚠️  {line}")
        for line in failures:
            print(f"[jd_parse_gate] ❌ {line}")
        print(f"[jd_parse_gate] 结论:{verdict}(before={args.before.name} after={args.after.name})")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
