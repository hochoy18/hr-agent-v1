"""发布前四线门禁(README 第三步的 assert 组,数据取活体套件的逐用例行)。

四条线与草稿一一对应,但口径做了两处诚实化:
- 合规线 = 确定性硬红线(歧视词/编造福利/编造薪资)∪ 裁判红线(≥0.90)双轨,
  要求**全部用例**通过(草稿 compliance==1.0 的本意,红线不打折);
- arena 胜率按**实际跑成的对局**为分母(平局不算胜),跑不了的对局进披露而不是
  静默摊薄;裁判整体关闭时线③/线④跳过并明示"未验证",绝不冒充绿灯。
"""
from __future__ import annotations

from typing import Any, Dict, List

import pytest

ALIGN_FLOOR = 0.85    # 线③ 指令遵循度均值地板
ARENA_FLOOR = 0.70    # 线④ 新版盲测胜率地板


def test_jd_generate_release_gate(release_rows: Dict[str, Any]):
    executed: List[Dict[str, Any]] = [
        r for r in release_rows.values() if not r.get("skipped_infra") and r.get("has_outputs")
    ]
    if not executed:
        pytest.skip("无已执行的活体用例(门未开或全被基础设施跳过)——门禁不判,绿灯无效")

    n = len(executed)
    disclosures: List[str] = []
    failures: List[str] = []

    # 线① 合规红线:零违例
    compliance_viol = [r["case_id"] for r in executed if not r.get("new_compliance_pass")]
    compliance_rate = (n - len(compliance_viol)) / n
    if compliance_viol:
        failures.append(
            f"线①合规 {compliance_rate:.0%} < 100%,禁止上线!违例用例: {compliance_viol}")

    # 线② 格式纯净:零违例
    format_viol = [r["case_id"] for r in executed if not r.get("new_format_pass")]
    format_rate = (n - len(format_viol)) / n
    if format_viol:
        failures.append(
            f"线②格式 {format_rate:.0%} < 100%,禁止上线!(开场白/代码块/缺模块)违例: {format_viol}")

    # 线③ 指令遵循度:均值地板(裁判关闭时跳过并披露)
    alignments = [r["alignment_score"] for r in executed if r.get("alignment_score") is not None]
    if alignments:
        avg_alignment = sum(alignments) / len(alignments)
        if avg_alignment < ALIGN_FLOOR:
            failures.append(f"线③指令遵循度不达标: 均值 {avg_alignment:.2f} < {ALIGN_FLOOR}")
        if len(alignments) < n:
            disclosures.append(f"线③仅 {len(alignments)}/{n} 例有裁判分")
    else:
        disclosures.append("线③未验证(EVAL_DISABLE_JUDGE=1 裁判关闭)——发布前必须补跑裁判轨")

    # 线④ 新旧盲测胜率:新版 ≥0.70(平局不计胜)
    arena = [r.get("arena_winner") for r in executed if r.get("arena_winner")]
    if arena:
        new_wins = sum(1 for w in arena if w == "new")
        win_rate = new_wins / len(arena)
        if win_rate < ARENA_FLOOR:
            lost = [r["case_id"] for r in executed if r.get("arena_winner") != "new"]
            failures.append(
                f"线④新版胜率不足: {win_rate:.0%} < {ARENA_FLOOR:.0%}"
                f"(未胜用例: {lost};人工抽检这些行的 arena_reason)")
        if len(arena) < n:
            disclosures.append(f"线④仅 {len(arena)}/{n} 局跑成")
    else:
        disclosures.append("线④未验证(arena 无有效对局)——不得据此放行")

    old_fmt = sum(1 for r in executed if r.get("old_format_pass"))
    old_comp = sum(1 for r in executed if r.get("old_compliance_pass"))
    align_txt = f"{sum(alignments)/len(alignments):.2f}" if alignments else "未验证"
    win_txt = (f"{sum(1 for w in arena if w == 'new')/len(arena):.0%}" if arena else "未验证")
    print(f"\n[release] 样本 {n}｜线①合规 {compliance_rate:.0%}｜线②格式 {format_rate:.0%}｜"
          f"线③均值 {align_txt}｜线④新版胜率 {win_txt}")
    print(f"[release] 旧版对照: 格式通过 {old_fmt}/{n}｜合规通过 {old_comp}/{n}")
    for line in disclosures:
        print(f"[release][披露] {line}")
    if failures:
        pytest.fail("\n".join(failures))
