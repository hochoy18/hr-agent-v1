#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""翻转核验(Issue #49 / 设计 v2.2 §5、audit §2.1)。

**独立于生成器**:不信任 manifest 自报的 flip_evidence,而是对落盘文件现跑
真实旧提取路径(`text_utils.extract_text_content`)+ 真实闸门函数
(`resume_prescreen.match_required_skills`),证明 §2.1 的 T0-1
「CJK 碎空格 → 必选技能命中翻转(old=False → 折叠后=True)」在仓内文件上可复现。

折叠按设计 §5 就地实现(`(?<=[一-鿿]) (?=[一-鿿])` 折叠至不动点),不依赖
`app/extraction`(尚未建),从而保持"裁判独立于被裁判的代码"。

用法:
    PYTHONPATH=<repo>/backend .venv/bin/python \\
        evals/extraction_cases/tools/repro_flip.py [case_id ...]
    # 缺省:核验全部带 flip_evidence 的用例;给定 id 则只核验这些。
退出码:0=全部复现且与记录一致;1=有翻转用例未复现或与 manifest 记录不符。

被 `backend/tests/test_evals_extraction_cases.py` 复用(`verify_case`),
使"翻转可复现"成为 CI 断言,而不只是一次性手工核验。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve()
CASES_DIR = HERE.parents[1]          # .../evals/extraction_cases
BACKEND = HERE.parents[3]            # .../backend
MANIFEST = CASES_DIR / "extraction_cases.json"

if str(BACKEND) not in sys.path:     # 允许脚本单独运行(与 pytest 导入路径解耦)
    sys.path.insert(0, str(BACKEND))

# 设计 §5:CJK 碎空格折叠至不动点(就地实现,保持核验独立于生成器与未建的 app/extraction)
_CJK_SP = re.compile(r"(?<=[一-鿿]) (?=[一-鿿])")


def fold_cjk(text: str) -> str:
    prev = None
    while prev != text:
        prev = text
        text = _CJK_SP.sub("", text)
    return text


def load_manifest() -> Dict[str, Any]:
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "manifest 顶层应为 JSON 对象"
    return data


def flip_cases(manifest: Dict[str, Any], only: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    out = []
    for c in manifest["cases"]:
        if not c.get("flip_evidence"):
            continue
        if only and c["id"] not in only:
            continue
        out.append(c)
    return out


def flip_skills(case: Dict[str, Any]) -> List[str]:
    """该用例里声明为真翻转(old=False→normalized=True)的技能名。"""
    ps = (case.get("flip_evidence") or {}).get("per_skill") or {}
    return [k for k, v in ps.items() if v.get("old") is False and v.get("normalized") is True]


def is_flip_case(case: Dict[str, Any]) -> bool:
    """tag 含 `flip` = 该件是 §2.1 翻转件;否则为折叠对照件(fold control)。

    对照件的目的恰是证明折叠**不改变**判定:在场技能仍 True、真缺失技能仍
    False(不误升、不误杀)。二者期望相反,故核验按 tag 分叉。
    """
    return "flip" in (case.get("tags") or [])


def verify_case(case: Dict[str, Any]) -> List[str]:
    """现跑旧提取器 + 真实闸门,核验翻转。返回问题列表;空=通过。

    判定链(与 M-2 双跑口径一致):
      old_raw = 旧 text_utils 输出(带碎空格)
      folded  = §5 折叠后文本(新提取层规整,包未建故就地折叠)
      match_required_skills(old_raw,  fields)[skill] 应 == per_skill[skill].old
      match_required_skills(folded,   fields)[skill] 应 == per_skill[skill].normalized
    """
    from app.utils.text_utils import extract_text_content
    from app.services.resume_prescreen import match_required_skills

    ev = case["flip_evidence"]
    per_skill: Dict[str, Dict[str, Any]] = ev.get("per_skill") or {}
    if not per_skill:
        return ["flip_evidence 缺 per_skill,无从核验"]

    path = str((CASES_DIR / case["file"]).resolve())
    mime = case.get("declared_mime") or "application/pdf"
    try:
        old_raw = asyncio.run(extract_text_content(path, mime))
    except Exception as exc:  # noqa: BLE001 —— 核验脚本需把任何读取异常记为失败原因
        return [f"旧提取器读取失败: {type(exc).__name__}: {exc}"]
    if not old_raw or not old_raw.strip():
        return ["旧提取器返回空文本,无法核验翻转(文件可能被截断/损坏)"]

    folded = fold_cjk(old_raw)
    fields = {"skills_detail": [{"name": n, "required": True} for n in per_skill]}
    hits_old = match_required_skills(old_raw, fields)
    hits_fold = match_required_skills(folded, fields)

    problems: List[str] = []
    for skill, exp in per_skill.items():
        eo, en = exp.get("old"), exp.get("normalized")
        ao, af = hits_old.get(skill), hits_fold.get(skill)
        if ao != eo:
            problems.append(f"技能「{skill}」旧命中实测={ao},与 manifest 记录={eo} 不符")
        if af != en:
            problems.append(f"技能「{skill}」折叠命中实测={af},与 manifest 记录={en} 不符")

    if is_flip_case(case):
        fs = flip_skills(case)
        if not fs:
            problems.append("标记为 flip 的用例应含 old=False→normalized=True 的真翻转")
        elif not any(hits_old.get(s) is False and hits_fold.get(s) is True for s in fs):
            problems.append("声称的翻转技能在真实提取+闸门下未复现 False→True")
    else:
        # 折叠对照件:折叠不得改变任何判定(在场仍 True,真缺失仍 False)。
        # 若某件实测出现 old≠normalized,说明它其实是翻转件却漏打 flip tag。
        for skill in per_skill:
            if hits_old.get(skill) is not hits_fold.get(skill):
                problems.append(
                    f"对照件技能「{skill}」实测 old={hits_old.get(skill)} ≠ "
                    f"折叠={hits_fold.get(skill)},与对照件语义矛盾(应打 flip tag)"
                )
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description="核验碎空格技能命中翻转(audit §2.1)")
    ap.add_argument("ids", nargs="*", help="仅核验这些 case_id;缺省核验全部 flip 用例")
    args = ap.parse_args()

    manifest = load_manifest()
    cases = flip_cases(manifest, args.ids or None)
    if not cases:
        print("没有匹配的 flip 用例", file=sys.stderr)
        return 1

    fails = 0
    for c in cases:
        problems = verify_case(c)
        tag = "PASS" if not problems else "FAIL"
        kind = "翻转件" if is_flip_case(c) else "对照件"
        print(f"[{tag}] {c['id']}  ({kind})  翻转技能={flip_skills(c)}")
        for p in problems:
            print(f"        - {p}")
        fails += 1 if problems else 0

    print(f"\n核验 {len(cases)} 个 flip 用例,{len(cases) - fails} 通过,{fails} 失败")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
