"""金标准 #49 全量端到端(Issue #53 M-1a 立卡;#54 M-1b 扩至 30 件)。

M-1a 只跑 encoding+docx+g5 子集(16 件,PDF 停在能力边界);M-1b 接线
pdf 双通道与 OCR 槽后**全量接管**——manifest 即合同,任何组都不许悄悄漂移。
PDF 组的专项断言(技能命中/OCR 未启用警告/坏件逐字)在
test_extraction_golden_m1b.py,本文件管通用对账口径。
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

IN_SCOPE = list(MANIFEST["cases"])


def test_scope_is_30_cases() -> None:
    """钉住范畴本身:manifest 若增删件,须显式改这里而不是静默漂移。"""
    assert len(IN_SCOPE) == 30, "金标准应全量接管 = 30 件(M-1b 起含 wps_fragment5+scan6+g5 全部)"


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
