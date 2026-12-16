"""金标准 #49 M-1b 专项断言(Issue #54 票面验收①②③)。

通用对账(quality/pages/错误逐字)已由 test_extraction_golden_m1a.py 全量 30 件
跑通;本文件钉 M-1b 才成立的**语义**断言:
- ① wps_fragment 组:折叠后技能命中与 manifest ``expected_skill_hits`` 一致
  (含「真缺失技能判 False 不得 None」的反伤检查);
- ② scan 组:全部 no_text、无一谎称 ok、正文不虚构,且带「OCR 未启用」警告;
- ③ corrupt 组 PDF 子集:真损坏 → CorruptedSource 逐字;假扩展名真 PDF →
  正常提取 + 嗅探不符警告;``images`` 证据链不崩。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.extraction import extract_bytes
from app.extraction.errors import CorruptedSource
from app.services.resume_prescreen import (
    DEGREE_FLOOR_ORDER,
    extract_candidate_facts,
    match_required_skills,
)

ROOT = Path(__file__).resolve().parent.parent / "evals" / "extraction_cases"
MANIFEST = json.loads((ROOT / "extraction_cases.json").read_text(encoding="utf-8"))
BY_GROUP = {}
for _c in MANIFEST["cases"]:
    BY_GROUP.setdefault(_c["group"], []).append(_c)


def _run(case: dict):
    return asyncio.run(
        extract_bytes((ROOT / case["file"]).read_bytes(), filename=Path(case["file"]).name)
    )


@pytest.mark.parametrize("case", BY_GROUP["wps_fragment"], ids=lambda c: c["id"])
def test_g1_skill_hits_after_fold(case: dict) -> None:
    """验收①:WPS 碎空格真件 → 折叠后干净文本,技能命中与 manifest 一致。"""
    res = _run(case)
    assert res.quality.value == case["expected"]["quality"]

    hits = case["expected_skill_hits"]
    assert hits, "g1 组必须带 expected_skill_hits,否则本测试空转"
    jd = {"skills_detail": [{"name": n, "required": True} for n in hits]}
    got = match_required_skills(res.text, jd)
    # 三值纪律:「真未出现」必须判 False(可考),不得留 None(不可考)
    assert got == hits

    # 票面「学历/年限行不再空转」:碎空格曾让硬条件抽取解不出值(判不了=空转),
    # 折叠后必须可判且达标(与 hard_conditions 对账)。
    hc = case.get("hard_conditions", {})
    facts = extract_candidate_facts(res.text)
    if hc.get("min_degree"):
        assert facts.degree_text is not None, "学历行仍空转(解不出)"
        assert facts.degree_rank >= DEGREE_FLOOR_ORDER.index(hc["min_degree"])
    if hc.get("min_years") is not None:
        assert facts.years_max is not None, "年限行仍空转(解不出)"
        assert facts.years_max >= hc["min_years"]

    # 折叠生效的硬证据:key_sections 是碎空格原文里必不连续的词组
    for key in case.get("key_sections", []):
        assert key.lower() in res.text.lower(), f"key_section 缺失: {key}"
    for key in case.get("absent_sections", []):
        assert key.lower() not in res.text.lower(), f"absent_section 出现: {key}"


@pytest.mark.parametrize("case", BY_GROUP["scan"], ids=lambda c: c["id"])
def test_g2_scans_no_text_not_fake_ok(case: dict) -> None:
    """验收②:扫描件全部 no_text(带 OCR 未启用 warning),无一谎称 ok。"""
    res = _run(case)
    assert res.quality.value == "no_text"
    want = [(p["index"], p["quality"]) for p in case["expected"]["pages"]]
    assert [(p.index, p.quality.value) for p in res.pages] == want

    for p in res.pages:
        assert p.chars == 0 and p.images > 0  # no_text 证据:无文字层、有嵌图
        assert p.text == ""  # 不虚构正文(P2-a 开闸前空就是空)
        assert p.engine == "pypdfium"  # 主通道定档,OCR 槽未接管

    ocr = [w for w in res.meta.warnings if "OCR 未启用" in w]
    assert len(ocr) == 1, "聚合一条,不许每页刷重复"
    assert ocr[0].startswith(f"{len(res.pages)} 页判 no_text")
    assert "不虚构正文" in ocr[0] and "P2-a" in ocr[0]


def test_g2_multipage_three_pages() -> None:
    case = next(c for c in BY_GROUP["scan"] if "multipage" in c["id"])
    res = _run(case)
    assert len(res.pages) == 3
    assert all(p.quality.value == "no_text" for p in res.pages)


@pytest.mark.parametrize("cid", ["ex_g5_fake_header_pdf_008", "ex_g5_truncated_pdf_005"])
def test_g5_real_corrupt_pdf(cid: str) -> None:
    """验收③(真损坏件):CorruptedSource,文案与 manifest 逐字。"""
    case = next(c for c in MANIFEST["cases"] if c["id"] == cid)
    with pytest.raises(CorruptedSource) as ei:
        _run(case)
    assert str(ei.value) == case["expected"]["message"] == "文件损坏,无法解析"


def test_g5_fake_txt_is_pdf_extracts_with_warning() -> None:
    """验收③(假扩展名真 PDF):按真实类型接管,不拒收;不符记录在 warnings[]。"""
    case = next(c for c in MANIFEST["cases"] if c["id"] == "ex_g5_fake_txt_is_pdf_004")
    assert case["real_type"] == "pdf" and case["declared_ext"] == ".txt"
    res = _run(case)
    assert res.quality.value == case["expected"]["quality"] == "ok"
    assert res.meta.sniffed_type == "pdf"
    assert any("不符" in w for w in res.meta.warnings)
    assert res.pages[0].engine in {"pypdfium", "pdfplumber"}
    assert "大数据开发" in res.text  # 内容完整可查(与 clean 对照同源)
