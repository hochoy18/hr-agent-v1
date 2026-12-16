"""金标准 #49 M-1a 在范畴子集端到端(Issue #53 票面验收)。

范围 = encoding 组(6)+ docx 组(5)+ g5 子集(5:OLE/假docx/假png/垃圾/空pdf)。
PDF 引擎相关组(wps_fragment/scan/truncated/fake_header/fake_txt_is_pdf)归
M-1b(#54),本文件以「PDF 尚未接线」断言其现状边界不漂移。
对账口径与 manifest:quality、expected.pages、real_type→meta.sniffed_type、
key/absent_sections(大小写不敏感,镜像 build_cases 的派生法)、错误类型+文案逐字。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.extraction import extract_bytes
from app.extraction.errors import ExtractionError

ROOT = Path(__file__).resolve().parent.parent / "evals" / "extraction_cases"
MANIFEST = json.loads((ROOT / "extraction_cases.json").read_text(encoding="utf-8"))

# M-1b 再接管的件(PDF 引擎)——断言其停在能力边界,不许悄悄产出。
M1B_IDS = {
    "ex_g5_fake_txt_is_pdf_004",
    "ex_g5_truncated_pdf_005",
    "ex_g5_fake_header_pdf_008",
}
M1B_GROUPS = {"wps_fragment", "scan"}

IN_SCOPE = [
    c for c in MANIFEST["cases"]
    if c["group"] not in M1B_GROUPS and c["id"] not in M1B_IDS
]


def test_scope_is_16_cases() -> None:
    """钉住范畴本身:manifest 若增删件,须显式改这里而不是静默漂移。"""
    assert len(IN_SCOPE) == 16, "金标准在范畴子集应恰为 16 件(encoding6+docx5+g5子集5)"


def _case_files():
    return [
        pytest.param(c, id=c["id"]) for c in IN_SCOPE
    ]


@pytest.mark.parametrize("case", _case_files())
def test_golden_m1a(case: dict) -> None:
    data = (ROOT / case["file"]).read_bytes()
    filename = Path(case["file"]).name
    exp = case["expected"]

    if exp["outcome"] == "error":
        with pytest.raises(ExtractionError) as ei:
            asyncio.run(extract_bytes(data, filename=filename))
        assert type(ei.value).__name__ == exp["error"]
        assert str(ei.value) == exp["message"]
        return

    res = asyncio.run(extract_bytes(data, filename=filename))
    assert res.quality.value == exp["quality"]
    got_pages = [(p.index, p.quality.value) for p in res.pages]
    want_pages = [(p["index"], p["quality"]) for p in exp["pages"]]
    assert got_pages == want_pages
    assert res.meta.sniffed_type == case["real_type"]

    low = res.text.lower()
    for key in case.get("key_sections", []):
        assert key.lower() in low, f"key_section 缺失: {key}"
    for key in case.get("absent_sections", []):
        assert key.lower() not in low, f"absent_section 出现: {key}"
    # 票面:BOM 不落进输出(裁判 absent_sections 钉 U+FEFF,此处全件硬钉)
    assert chr(0xFEFF) not in res.text

    # 页边界标记(§5):首行必是 <<<page:0>>>,页数与标记数一致
    assert res.text.startswith("<<<page:0>>>")
    assert res.text.count("<<<page:") == len(res.pages)

    # chars=规整前原始计数由 test_extraction_engines.test_fragmented_text_degraded
    # 直接钉死(此处 len(raw) 可复算);金标准层不重复。


def test_pdf_cases_hold_at_boundary() -> None:
    """M-1b 前 PDF 真件一律 UnsupportedFormat(链空 = 能力边界,不产出假正文)。"""
    for c in MANIFEST["cases"]:
        if c["group"] not in M1B_GROUPS and c["id"] not in M1B_IDS:
            continue
        data = (ROOT / c["file"]).read_bytes()
        with pytest.raises(ExtractionError) as ei:
            asyncio.run(extract_bytes(data, filename=Path(c["file"]).name))
        assert type(ei.value).__name__ == "UnsupportedFormat"
        assert "PDF" in str(ei.value)
