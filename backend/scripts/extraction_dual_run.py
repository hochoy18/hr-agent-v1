#!/usr/bin/env python3
"""提取层双跑三断言闸(Issue #55,设计 v2.2 §8 块2;金标准 #49 全量)。

**只建裁判,不改产品**:旧 `app.utils.text_utils.extract_text_content`(旧线)
与新 `app.extraction`(新包)对金标准 30 件各跑一遍,用真实闸门函数
`resume_prescreen.match_required_skills` 对账,出 markdown/CSV/JSON 报告。
任何调用点都不在本票范围内(ADR-0009 并存期,text_utils 一字不动)。

三断言(§8 块2;阈值常量硬钉在本文件「停线阈值」节,改阈值=改裁决,须回票):
  ① 技能命中 100% —— manifest 全部标注「应命中(True)」的必选技能,
     新包规整文本经闸门判定必须全部 True;
  ② 误杀 0 ——
     文件级:旧线拿出过正文的文件(旧文本非空),新包不得拒收/空化(新增回归杀);
     技能级:标「应命中」的技能新文本判 False(=闸门一票否决)= 误杀;
     (True 判 None 不算误杀——闸门放行,但记入断言①的未命中。)
  ③ 三态判定正确率 ≥95% —— expected.outcome=quality 的用例里,新包聚合态
     **且**逐页态与标注全一致的比例 ≥ 0.95(24 件时 23 件=95.8% 过、22 件不过)。

另核 manifest 合同(非三断言、同样停线):outcome=error 的 6 件必须抛对
错误类型且文案逐字(README 并存期契约#1「逐件命中」);key/absent_sections
逐件对账。断言①②③全过且合同零违例才出「放行 M-2b 漂移闸」结论;
任一不达 → 停下出报告,等人工裁决,不自动放宽阈值。

用法(在 backend/ 下,用 .venv 解释器):
    .venv/bin/python scripts/extraction_dual_run.py
    .venv/bin/python scripts/extraction_dual_run.py \
        --cases-dir evals/extraction_cases --out-dir evals/reports
退出码:0=三断言全过｜1=任一不达(停线)｜2=输入/用法错误。
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve()
BACKEND = HERE.parents[1]                      # .../backend
DEFAULT_CASES_DIR = BACKEND / "evals" / "extraction_cases"
DEFAULT_OUT_DIR = BACKEND / "evals" / "reports"

# ---------------------------------------------------------------- 停线阈值(硬钉)
# Issue #55 / 设计 v2.2 §8 块2 的裁决数字,写死在此并回显在报告头。
# 想动这三行 = 动验收裁决,必须先回票 #55/#45 拿用户结论,不接受脚本参数放宽。
THRESHOLD_SKILL_HIT_RATE = 1.00   # ① 技能命中率下限(100%)
THRESHOLD_FALSE_KILL = 0          # ② 误杀上限(文件级+技能级合计)
THRESHOLD_TRISTATE_RATE = 0.95    # ③ 三态判定正确率下限(≥95%)


# ---------------------------------------------------------------- 数据装载


def load_manifest(cases_dir: Path) -> Dict[str, Any]:
    path = cases_dir / "extraction_cases.json"
    if not path.exists():
        raise FileNotFoundError(f"金标准 manifest 不存在:{path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "cases" not in data:
        raise ValueError(f"manifest 结构不对(缺 cases):{path}")
    return data


def skill_fields(case: Dict[str, Any]) -> Dict[str, Any]:
    """expected_skill_hits → 闸门输入(全部按 required=True 的一票否决语义核)。"""
    return {
        "skills_detail": [
            {"name": name, "required": True}
            for name in (case.get("expected_skill_hits") or {})
        ]
    }


def _body_chars(result: Any) -> int:
    """新包正文量:页级 chars(规整前原始计数)求和——no_text 件为 0。"""
    return sum(int(p.chars or 0) for p in result.pages)


# ---------------------------------------------------------------- 双跑执行


def run_old(path: Path) -> Dict[str, Any]:
    """旧线:text_utils.extract_text_content,**MIME 按生产口径**由扩展名经
    `get_file_mime_type(filename)` 计算(镜像 resume_parser_service 的旧调用),
    而非 manifest 的 `declared_mime`——后者对 .docx 记的是 zip 嗅探副产物,
    生产旧线永远不会收到 zip,拿它喂旧线会测出一个不存在的分支(把 docx 误判成空)。
    旧线失败=返回空串,不外抛;防御性仍捕获记账。"""
    from app.utils.text_utils import extract_text_content
    from app.utils.file_utils import get_file_mime_type

    mime = get_file_mime_type(path.name)
    try:
        text = asyncio.run(extract_text_content(str(path), mime))
    except Exception as exc:  # noqa: BLE001 —— 裁判脚本必须把两侧任何异常记进报告
        return {"text": "", "chars": 0, "error": f"{type(exc).__name__}: {exc}", "mime": mime}
    return {"text": text or "", "chars": len((text or "").strip()), "error": None, "mime": mime}


def run_new(path: Path) -> Dict[str, Any]:
    """新包:app.extraction.extract_bytes。返回质量三态/逐页态/错误分类。"""
    from app.extraction import extract_bytes
    from app.extraction.errors import ExtractionError

    try:
        res = asyncio.run(extract_bytes(path.read_bytes(), filename=path.name))
    except ExtractionError as exc:
        return {
            "raised": True,
            "error_type": type(exc).__name__,
            "error_msg": str(exc),
            "quality": None,
            "pages": [],
            "text": "",
            "body_chars": 0,
        }
    except Exception as exc:  # noqa: BLE001 —— 非包错误 = 引擎故障,按违例记
        return {
            "raised": True,
            "error_type": f"UNEXPECTED:{type(exc).__name__}",
            "error_msg": str(exc),
            "quality": None,
            "pages": [],
            "text": "",
            "body_chars": 0,
        }
    return {
        "raised": False,
        "error_type": None,
        "error_msg": None,
        "quality": res.quality.value,
        "pages": [(p.index, p.quality.value) for p in res.pages],
        "text": res.text,
        "body_chars": _body_chars(res),
        "sniffed_type": res.meta.sniffed_type,
    }


# ---------------------------------------------------------------- 断言计算(纯函数)


def score_case(
    case: Dict[str, Any],
    old: Dict[str, Any],
    new: Dict[str, Any],
    hits_old: Dict[str, Optional[bool]],
    hits_new: Dict[str, Optional[bool]],
) -> Dict[str, Any]:
    """单件对账记录:三断言逐件事实 + manifest 合同项,供聚合/明细/CSV 用。"""
    exp = case["expected"]
    outcome = exp["outcome"]
    rec: Dict[str, Any] = {
        "id": case["id"],
        "group": case.get("group"),
        "spotlight": bool(case.get("spotlight")),
        "expected_outcome": outcome,
        "expected_quality": exp.get("quality"),
        "expected_error": exp.get("error"),
        "old_chars": old["chars"],
        "new_raised": new["raised"],
        "new_error_type": new.get("error_type"),
        "new_quality": new.get("quality"),
        "new_body_chars": new.get("body_chars", 0),
        "skill_rows": [],       # [(skill, expected, old_hit, new_hit)]
        "quality_match": None,  # 聚合+逐页全一致
        "tristate_eligible": outcome == "quality",
        "error_contract_match": None,
        "section_violations": [],
        "notes": [],
    }

    for skill, expected in (case.get("expected_skill_hits") or {}).items():
        rec["skill_rows"].append((skill, expected, hits_old.get(skill), hits_new.get(skill)))

    if outcome == "quality":
        want_pages = [(p["index"], p["quality"]) for p in exp.get("pages", [])]
        rec["quality_match"] = (
            not new["raised"]
            and new["quality"] == exp.get("quality")
            and new["pages"] == want_pages
        )
        # 误杀(文件级,回归杀):旧线拿出过正文,新包拒收或空化
        if old["chars"] > 0 and (new["raised"] or new.get("body_chars", 0) == 0):
            rec["doc_kill_new"] = True
            rec["notes"].append("误杀(文件级):旧线有正文,新包拒收/空化")
        else:
            rec["doc_kill_new"] = False
        # 救援:旧线空(旧误杀),新包拿出正文——方向正确,单独记账不入误杀
        rec["rescued"] = old["chars"] == 0 and not new["raised"] and new.get("body_chars", 0) > 0
        text = (new.get("text") or "").lower()
        for key in case.get("key_sections", []):
            if key.lower() not in text:
                rec["section_violations"].append(f"key_section 缺失:{key}")
        for key in case.get("absent_sections", []):
            if key.lower() in text:
                rec["section_violations"].append(f"absent_section 出现:{key}")
    else:  # error
        rec["doc_kill_new"] = False
        rec["rescued"] = False
        msg_ok = True
        if new["raised"] and new["error_type"] == exp.get("error"):
            msg = exp.get("message")
            msg_ok = msg is None or new.get("error_msg") == msg
        else:
            msg_ok = False
        rec["error_contract_match"] = bool(new["raised"] and new["error_type"] == exp.get("error") and msg_ok)
        if not rec["error_contract_match"]:
            rec["notes"].append(
                f"错误合同违例:期望 {exp.get('error')},实测 "
                f"{new['error_type'] or 'no-raise'}"
            )

    # 技能级事实:断言①未命中 与 断言②误杀 各记一条;三值全对账为参考项(非停线)
    rec["skill_mismatches"] = 0
    for skill, expected, _o, got in rec["skill_rows"]:
        if expected is True and got is not True:
            rec["notes"].append(f"技能「{skill}」期望命中,实测 {got}")
        if expected is True and got is False:
            rec["notes"].append(f"误杀(技能级):「{skill}」判 False(闸门将一票否决)")
        if got != expected:
            rec["skill_mismatches"] += 1
            rec["notes"].append(f"技能三值对账(参考):「{skill}」期望 {expected},实测 {got}")
    return rec


def aggregate(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """30 件记录 → 三断言计数 + 停线判定(纯函数,单测钉这里)。"""
    skill_total = skill_hit = skill_false_kill = 0
    for r in records:
        for _skill, expected, _old, got in r["skill_rows"]:
            if expected is True:
                skill_total += 1
                if got is True:
                    skill_hit += 1
                if got is False:
                    skill_false_kill += 1

    doc_kill = sum(1 for r in records if r.get("doc_kill_new"))
    false_kill_total = doc_kill + skill_false_kill

    tri_total = sum(1 for r in records if r["tristate_eligible"])
    tri_ok = sum(1 for r in records if r["tristate_eligible"] and r.get("quality_match"))
    tristate_rate = (tri_ok / tri_total) if tri_total else 0.0

    skill_rate = (skill_hit / skill_total) if skill_total else 1.0
    err_total = sum(1 for r in records if r["expected_outcome"] == "error")
    err_ok = sum(1 for r in records if r["expected_outcome"] == "error" and r["error_contract_match"])
    section_viol = sum(len(r["section_violations"]) for r in records)

    a_pass = skill_rate >= THRESHOLD_SKILL_HIT_RATE
    b_pass = false_kill_total <= THRESHOLD_FALSE_KILL
    c_pass = tristate_rate >= THRESHOLD_TRISTATE_RATE
    d_pass = err_ok == err_total
    e_pass = section_viol == 0

    return {
        "assertions": {
            "skill_hit": {
                "threshold": THRESHOLD_SKILL_HIT_RATE,
                "measured": skill_rate,
                "detail": f"{skill_hit}/{skill_total}",
                "pass": a_pass,
            },
            "false_kill": {
                "threshold": THRESHOLD_FALSE_KILL,
                "measured": false_kill_total,
                "detail": f"文件级 {doc_kill} + 技能级 {skill_false_kill}",
                "pass": b_pass,
            },
            "tristate": {
                "threshold": THRESHOLD_TRISTATE_RATE,
                "measured": tristate_rate,
                "detail": f"{tri_ok}/{tri_total}",
                "pass": c_pass,
            },
            "error_contract": {
                "threshold": 1.00,
                "measured": (err_ok / err_total) if err_total else 1.0,
                "detail": f"{err_ok}/{err_total}",
                "pass": d_pass,
            },
            "sections_contract": {
                "threshold": 0,
                "measured": section_viol,
                "detail": f"违例 {section_viol} 条",
                "pass": e_pass,
            },
        },
        "rescued": sum(1 for r in records if r.get("rescued")),
        # 参考项:技能三值全对账不符数(expected∈{True,False,None} 与实测不等)。
        # 非三断言、不停线——True→False 的子集已由断言②覆盖;此处只作漂移侦查。
        "skill_mismatches": sum(r.get("skill_mismatches", 0) for r in records),
        "gate_pass": bool(a_pass and b_pass and c_pass and d_pass and e_pass),
    }


# ---------------------------------------------------------------- 报告渲染


def _fmt_rate(x: float) -> str:
    return f"{x * 100:.2f}%" if isinstance(x, float) else str(x)


def render_markdown(manifest: Dict[str, Any], records: List[Dict[str, Any]],
                    agg: Dict[str, Any], meta: Dict[str, Any]) -> str:
    a = agg["assertions"]
    lines: List[str] = ["# 提取层双跑三断言报告(Issue #55 · 设计 v2.2 §8 块2)", ""]
    lines += [
        f"- 生成时间:{meta['generated_at']}",
        f"- 金标准:{meta['cases_dir']}(manifest v{manifest.get('version')},{meta['n_cases']} 件)",
        f"- 新包:app.extraction v{meta['extraction_version']};旧线:text_utils.extract_text_content"
        f"(PyPDF2 {meta.get('pypdf2_version', '?')} / docx2txt / utf-8 硬读)",
        f"- 复跑:`cd backend && .venv/bin/python scripts/extraction_dual_run.py`",
        "",
        "## 停线阈值(硬钉在 `scripts/extraction_dual_run.py`,改阈值须回票裁决)",
        "",
        "| 断言 | 阈值 | 实测 | 判定 |",
        "|---|---|---|---|",
        f"| ① 技能命中率 | ≥ {_fmt_rate(THRESHOLD_SKILL_HIT_RATE)} | "
        f"{_fmt_rate(a['skill_hit']['measured'])}({a['skill_hit']['detail']}) | "
        f"{'✅' if a['skill_hit']['pass'] else '🛑 停线'} |",
        f"| ② 误杀(文件级+技能级) | ≤ {THRESHOLD_FALSE_KILL} | "
        f"{a['false_kill']['measured']}({a['false_kill']['detail']}) | "
        f"{'✅' if a['false_kill']['pass'] else '🛑 停线'} |",
        f"| ③ 三态判定正确率(聚合+逐页) | ≥ {_fmt_rate(THRESHOLD_TRISTATE_RATE)} | "
        f"{_fmt_rate(a['tristate']['measured'])}({a['tristate']['detail']}) | "
        f"{'✅' if a['tristate']['pass'] else '🛑 停线'} |",
        f"| 附:错误分类合同(6 件 error) | 逐字命中 | "
        f"{a['error_contract']['detail']} | {'✅' if a['error_contract']['pass'] else '🛑'} |",
        f"| 附:key/absent_sections 合同 | 0 违例 | "
        f"{a['sections_contract']['detail']} | {'✅' if a['sections_contract']['pass'] else '🛑'} |",
        "",
        "## 双跑要点",
        "",
        f"- 救援件(旧线空文本 → 新包出正文):{agg['rescued']} 件——T0-1/T2-3 治愈方向的直接证据;",
        f"- 技能三值全对账不符(参考项,不停线):{agg['skill_mismatches']} 条(True→False 子集已计入断言②);",
        "- 误杀/未命中/合同违例明细见下;**并存期旧 text_utils 一字不动**(ADR-0009),",
        "  本报告的旧侧数据仅作行为差证据,不构成对旧线的修复义务。",
        "",
        "## 逐件明细",
        "",
        "| case | 组 | 期望态/错误 | 旧线字符 | 新包态 | 三态一致 | 技能(期望→新实测) | 备注 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in records:
        skills = "; ".join(
            f"{s}:{'T' if e is True else ('F' if e is False else '?')}→{'T' if g is True else ('F' if g is False else 'N')}"
            for s, e, _o, g in r["skill_rows"]
        ) or "—"
        want = r["expected_quality"] if r["expected_outcome"] == "quality" else f"error:{r['expected_error']}"
        got = (r["new_error_type"] + "(raise)") if r["new_raised"] else (r["new_quality"] or "—")
        tri = "✅" if r.get("quality_match") else ("🛑" if r["tristate_eligible"] else "—")
        note = ";".join(r["notes"]) if r["notes"] else ("救援✅" if r.get("rescued") else "")
        lines.append(
            f"| {r['id']} | {r['group']} | {want} | {r['old_chars']} | {got} | {tri} | {skills} | {note} |"
        )
    lines += ["", "## 结论", ""]
    if agg["gate_pass"]:
        lines.append(
            "**三断言全过(含错误分类/sections 合同零违例)→ 本闸放行,可进 wf3 漂移闸**;"
            "最终「放行 M-2b」结论与票评论回填以漂移闸报告一并裁定(Issue #55 AC)。"
        )
    else:
        failed = [k for k, v in agg["assertions"].items() if not v["pass"]]
        lines.append(f"**停线:{', '.join(failed)} 不达阈值——不自动切换、不放宽阈值,报告交用户人工裁决**(§8 块3 停线规则同款纪律)。")
    return "\n".join(lines) + "\n"


def render_case_csv(records: List[Dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "id", "group", "spotlight", "expected_outcome", "expected_quality_or_error",
        "old_chars", "new_raised", "new_error_type", "new_quality", "new_body_chars",
        "quality_match", "doc_kill_new", "rescued", "error_contract_match",
        "skill_expected_true", "skill_hit_new", "skill_false_kill", "notes",
    ])
    for r in records:
        et = sum(1 for _s, e, _o, _g in r["skill_rows"] if e is True)
        eh = sum(1 for _s, e, _o, g in r["skill_rows"] if e is True and g is True)
        efk = sum(1 for _s, e, _o, g in r["skill_rows"] if e is True and g is False)
        want = r["expected_quality"] if r["expected_outcome"] == "quality" else r["expected_error"]
        w.writerow([
            r["id"], r["group"], int(bool(r["spotlight"])), r["expected_outcome"], want,
            r["old_chars"], int(r["new_raised"]), r["new_error_type"] or "", r["new_quality"] or "",
            r["new_body_chars"], r["quality_match"], int(bool(r.get("doc_kill_new"))),
            int(bool(r.get("rescued"))), r["error_contract_match"],
            et, eh, efk, ";".join(r["notes"]),
        ])
    return buf.getvalue()


def render_skill_csv(records: List[Dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["case_id", "skill", "expected", "old_hit", "new_hit"])
    for r in records:
        for skill, expected, old_hit, new_hit in r["skill_rows"]:
            w.writerow([r["id"], skill, expected, old_hit, new_hit])
    return buf.getvalue()


# ---------------------------------------------------------------- main


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="提取层双跑三断言闸(Issue #55 §8 块2)")
    p.add_argument("--cases-dir", type=Path, default=DEFAULT_CASES_DIR, help="金标准目录(manifest+cases)")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="报告输出目录")
    p.add_argument("--stamp", default=None, help="报告时间戳后缀(默认当前 UTC+8 时间)")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    cases_dir = args.cases_dir.resolve()
    if not cases_dir.is_dir():
        print(f"金标准目录不存在:{cases_dir}", file=sys.stderr)
        return 2
    try:
        manifest = load_manifest(cases_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"manifest 读取失败:{exc}", file=sys.stderr)
        return 2

    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
    from app.extraction import EXTRACTION_VERSION
    try:
        import PyPDF2  # type: ignore
        pypdf2_version = getattr(PyPDF2, "__version__", "?")
    except Exception:  # noqa: BLE001
        pypdf2_version = "missing"

    records: List[Dict[str, Any]] = []
    from app.services.resume_prescreen import match_required_skills

    for case in manifest["cases"]:
        path = (cases_dir / case["file"]).resolve()
        if not path.exists():
            print(f"样本文件缺失:{path}", file=sys.stderr)
            return 2
        old = run_old(path)
        new = run_new(path)
        fields = skill_fields(case)
        hits_old = match_required_skills(old["text"], fields)
        hits_new = match_required_skills(new.get("text") or "", fields)
        records.append(score_case(case, old, new, hits_old, hits_new))

    agg = aggregate(records)
    meta = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "cases_dir": str(cases_dir),
        "n_cases": len(manifest["cases"]),
        "extraction_version": EXTRACTION_VERSION,
        "pypdf2_version": pypdf2_version,
    }

    args.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = args.stamp or time.strftime("%Y%m%d_%H%M%S")
    base = args.out_dir / f"extraction_dual_run_{stamp}"
    md = render_markdown(manifest, records, agg, meta)
    (base.with_suffix(".md")).write_text(md, encoding="utf-8")
    (base.with_name(base.name + "_cases.csv")).write_text(render_case_csv(records), encoding="utf-8-sig")
    (base.with_name(base.name + "_skills.csv")).write_text(render_skill_csv(records), encoding="utf-8-sig")
    payload = {"kind": "extraction_dual_run", "issue": "#55", "meta": meta,
               "thresholds": {
                   "skill_hit_rate": THRESHOLD_SKILL_HIT_RATE,
                   "false_kill": THRESHOLD_FALSE_KILL,
                   "tristate_rate": THRESHOLD_TRISTATE_RATE,
               },
               "aggregate": agg, "records": records}
    (base.with_name(base.name + ".json")).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    a = agg["assertions"]
    print(f"[①技能命中] {a['skill_hit']['detail']} = {_fmt_rate(a['skill_hit']['measured'])} "
          f"(阈值 ≥{THRESHOLD_SKILL_HIT_RATE:.0%}) {'PASS' if a['skill_hit']['pass'] else 'STOP'}")
    print(f"[②误杀]     {a['false_kill']['detail']} = {a['false_kill']['measured']} "
          f"(阈值 ≤{THRESHOLD_FALSE_KILL}) {'PASS' if a['false_kill']['pass'] else 'STOP'}")
    print(f"[③三态]     {a['tristate']['detail']} = {_fmt_rate(a['tristate']['measured'])} "
          f"(阈值 ≥{THRESHOLD_TRISTATE_RATE:.0%}) {'PASS' if a['tristate']['pass'] else 'STOP'}")
    print(f"[错误合同]   {a['error_contract']['detail']};[sections] {a['sections_contract']['detail']}")
    print(f"报告:{base}.md / {base.name}_cases.csv / {base.name}_skills.csv / {base.name}.json")
    return 0 if agg["gate_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
