"""PDF 双通道引擎与取优编排单测(Issue #54 M-1b / 设计 v2.2 §4;ADR-0010)。

两层钉死:
- **引擎层**:pypdfium/pdfplumber 对金标准真件与手写曲线 PDF 的页草稿
  (chars/images 证据、page_indices 子集重跑、坏件 CorruptedSource);
- **管道层**(``_extract_sync`` 阶段二):degraded 页才重跑备通道、取优换页、
  θ₃ 分歧打标降级、备通道失败降级为警告——全用桩引擎,时序确定、不靠
  真实库的输出巧合(金标准层断言在 test_extraction_golden_m1b.py)。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import List, Sequence

import pytest

from app.extraction import ExtractionConfig, extract_bytes
from app.extraction.contracts import PageQuality
from app.extraction.errors import CorruptedSource, ExtractionError, UnsupportedFormat
from app.extraction.engines.pdf import PdfplumberEngine, PypdfiumEngine
from app.extraction.quality import DEFAULT_THRESHOLDS, classify_page_quality
from app.extraction.registry import EngineInput, PageDraft, Registry
from app.extraction.sniff import SniffResult

GOLDEN = Path(__file__).resolve().parent.parent / "evals" / "extraction_cases" / "cases"


def run_engine(engine, data: bytes, page_indices=None) -> List[PageDraft]:
    return list(
        engine.extract(
            EngineInput(
                data=data,
                sniff=SniffResult(real_type="pdf", declared_ext=".pdf", magic_hex="25504446"),
                filename="cv.pdf",
                thresholds=DEFAULT_THRESHOLDS,
                page_indices=page_indices,
            )
        )
    )


def _build_pdf(content: str) -> bytes:
    """手写最小单页 PDF(带完整 xref;content 为页流算子)。"""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>",
    ]
    stream = content.encode("ascii")
    parts = [b"%PDF-1.4\n"]
    offsets: List[int] = []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(b"".join(parts)))
        parts.append(f"{n} 0 obj\n".encode() + body + b"\nendobj\n")
    offsets.append(len(b"".join(parts)))
    parts.append(
        f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode()
        + stream
        + b"endstream\nendobj\n"
    )
    xref_at = len(b"".join(parts))
    xref = [b"xref\n0 5\n0000000000 65535 f \n"]
    xref += [f"{o:010d} 00000 n \n".encode() for o in offsets]
    parts.append(b"".join(xref))
    parts.append(
        f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode()
    )
    return b"".join(parts)


# 仅曲线/直线算子:无文字层、无嵌图(Type3/转曲形态的复现件)
CURVE_PDF = _build_pdf("0 0 200 200 re\n10 10 m 100 100 l 190 20 l S\n")
# 真损坏:有 %PDF 头但对象体系全无(金标准 g5 同款形态)
GARBAGE_PDF = b"%PDF-1.4\n%%EOF\n" * 8


class TestVisualEvidenceRule:
    """no_text 同源证据规则直测(_extract_sync 无法从盘上构造「单页读炸」,
    而这条防谎称 ok 的合成分支必须有钉)。"""

    def test_raster_wins_verbatim(self) -> None:
        from app.extraction.engines.pdf import _visual_evidence

        assert _visual_evidence(0, 3, 9, False, 8) == (3, "")

    def test_read_failure_synthesizes_evidence(self) -> None:
        from app.extraction.engines.pdf import _visual_evidence

        images, note = _visual_evidence(0, 0, 0, True, 8)
        assert images == 1 and "读取失败" in note

    def test_normal_text_page_not_polluted(self) -> None:
        """文本正常页即便有曲线也**不**合成——images 保住嵌图本义(契约纪律)。"""
        from app.extraction.engines.pdf import _visual_evidence

        assert _visual_evidence(50, 0, 3, False, 8) == (0, "")


class TestPypdfiumEngine:
    def test_text_layer_pages(self) -> None:
        drafts = run_engine(PypdfiumEngine(), (GOLDEN / "g1_wps_bigdata_frag.pdf").read_bytes())
        assert len(drafts) == 1
        d = drafts[0]
        assert d.index == 0
        assert d.chars == len(d.text) > 100
        assert d.images == 0  # 有文本层且无嵌图:不合成证据
        assert d.warnings == ()
        assert classify_page_quality(d.text, d.chars, d.images) is PageQuality.DEGRADED

    def test_curve_page_synthesizes_no_text_evidence(self) -> None:
        """票面「chars≈0 且 Type3 曲线」→ images 同源证据 ×1 + 页级警告。"""
        (d,) = run_engine(PypdfiumEngine(), CURVE_PDF)
        assert d.chars == 0 and d.images == 1
        assert any("矢量曲线" in w for w in d.warnings)
        assert classify_page_quality(d.text, d.chars, d.images) is PageQuality.NO_TEXT

    def test_page_indices_subsets_rerun(self) -> None:
        """备通道语义:只产指定页(index 对齐取用)。"""
        data = (GOLDEN / "g2_scan_multipage.pdf").read_bytes()
        full = run_engine(PypdfiumEngine(), data)
        assert len(full) == 3
        subset = run_engine(PypdfiumEngine(), data, page_indices=(1, 2))
        assert [d.index for d in subset] == [1, 2]
        for d in subset:
            assert d.chars == 0 and d.images == 1  # 扫描件逐页无文本层

    def test_corrupted_maps_to_corrupted_source(self) -> None:
        with pytest.raises(CorruptedSource) as ei:
            run_engine(PypdfiumEngine(), GARBAGE_PDF)
        assert str(ei.value) == "文件损坏,无法解析"

    def test_can_handle_and_version(self) -> None:
        eng = PypdfiumEngine()
        probe = SniffResult(real_type="pdf", declared_ext=".pdf", magic_hex="")
        assert eng.can_handle(probe)
        assert not eng.can_handle(SniffResult(real_type="text", declared_ext=".txt", magic_hex=""))
        assert eng.version().startswith("pypdfium2==")


class TestPdfplumberEngine:
    def test_text_layer_pages(self) -> None:
        drafts = run_engine(PdfplumberEngine(), (GOLDEN / "g1_wps_bigdata_frag.pdf").read_bytes())
        d = drafts[0]
        assert d.chars == len(d.text) > 100
        assert d.images == 0

    def test_curve_page_synthesizes_no_text_evidence(self) -> None:
        (d,) = run_engine(PdfplumberEngine(), CURVE_PDF)
        assert d.chars == 0 and d.images == 1
        assert classify_page_quality(d.text, d.chars, d.images) is PageQuality.NO_TEXT

    def test_page_indices_subsets_rerun(self) -> None:
        data = (GOLDEN / "g2_scan_multipage.pdf").read_bytes()
        subset = run_engine(PdfplumberEngine(), data, page_indices=(2,))
        assert [d.index for d in subset] == [2]

    def test_corrupted_maps_to_corrupted_source(self) -> None:
        with pytest.raises(CorruptedSource) as ei:
            run_engine(PdfplumberEngine(), GARBAGE_PDF)
        assert str(ei.value) == "文件损坏,无法解析"

    def test_version_reports_pdfminer_pin(self) -> None:
        """#47 CVE 升钉审计链:pdfminer.six 版本必须出现在备通道版本串里。"""
        v = PdfplumberEngine().version()
        assert v.startswith("pdfplumber==") and "pdfminer.six==" in v


# ---------------------------------------------------------------- 管道取优编排(桩引擎)


class StubEngine:
    """按预设草稿应答的引擎;记录被调次数与最后收到的 page_indices。"""

    def __init__(self, name: str, drafts: Sequence[PageDraft] = (), error: ExtractionError | None = None):
        self.name = name
        self._drafts = list(drafts)
        self._error = error
        self.calls = 0
        self.last_page_indices: tuple | None = None

    def version(self) -> str:
        return f"{self.name}==stub"

    def can_handle(self, sniff: SniffResult) -> bool:
        return True

    def extract(self, input: EngineInput) -> Sequence[PageDraft]:
        self.calls += 1
        self.last_page_indices = input.page_indices
        if self._error is not None:
            raise self._error
        return self._drafts


def _draft(index: int, text: str, images: int = 0) -> PageDraft:
    return PageDraft(index=index, text=text, chars=len(text), images=images)


BASE = "赵明,JAVA开发工程师,精通 Spring、MySQL,杭州"  # 干净 31 字 → ok
FRAG = "大 数 据 开 发 工 程 师 技 能"  # 碎空 0.9 → degraded
DIRTY = BASE + chr(0xFFFD) * 2  # θ₂ 超阈 → degraded(源码转义,防传输吞字)

_TEXT_CHAIN = {"text": ("prim", "fb")}  # text 类型借桩引擎走同一决策链


def _run(prim: StubEngine, fb: StubEngine):
    reg = Registry([prim, fb])
    cfg = ExtractionConfig(chains=_TEXT_CHAIN)
    return asyncio.run(
        extract_bytes("声明名无关的字节流".encode("utf-8"), filename="x.txt", config=cfg, registry=reg)
    )


class TestDualChannelPipeline:
    def test_only_degraded_pages_get_rerun(self) -> None:
        """主通道页全 ok → 备通道一次都不跑(重跑是病灶页专项,不是全量双读)。"""
        prim = StubEngine("prim", [_draft(0, BASE)])
        fb = StubEngine("fb", [_draft(0, BASE)])
        res = _run(prim, fb)
        assert fb.calls == 0
        assert res.pages[0].engine == "prim"

    def test_fallback_only_receives_degraded_indices(self) -> None:
        """混合页:degraded 页号精确进 page_indices(设计 §4「重跑该页」)。"""
        prim = StubEngine("prim", [_draft(0, BASE), _draft(1, DIRTY), _draft(2, BASE)])
        fb = StubEngine("fb", [_draft(1, BASE)])  # 治好页 1
        res = _run(prim, fb)
        assert fb.last_page_indices == (1,)
        assert res.pages[1].engine == "fb"
        assert res.pages[1].quality is PageQuality.OK
        assert res.pages[0].engine == "prim" and res.pages[2].engine == "prim"
        # 跨页混用时,engine_versions 收「实际产出正文」的两引擎(按页归名)
        assert set(res.meta.engine_versions) == {"prim", "fb"}

    def test_small_divergence_switch_keeps_ok(self) -> None:
        """换页且通道分歧 ≤ θ₃:取优后 ok 保留,警告记「双通道取优」。"""
        prim = StubEngine("prim", [_draft(0, DIRTY)])  # θ₂ → degraded
        fb = StubEngine("fb", [_draft(0, BASE)])  # 同文去替换符 → ok,距离≈0.06
        res = _run(prim, fb)
        p = res.pages[0]
        assert p.engine == "fb" and p.quality is PageQuality.OK
        assert any("双通道取优" in w for w in res.meta.warnings)
        assert not any("θ₃" in w for w in res.meta.warnings)
        # engine_versions 口径 = 实际产出正文的引擎;主通道被整页替换时
        # 只剩 fb(主通道的参与痕迹由「双通道取优」警告回查)
        assert set(res.meta.engine_versions) == {"fb"}

    def test_big_divergence_switch_forces_degraded(self) -> None:
        """θ₃:换页但通道输出分歧 > 0.2 → 即便取优命中 ok 也降级(不可全信)。"""
        prim = StubEngine("prim", [_draft(0, DIRTY)])
        fb = StubEngine("fb", [_draft(0, FRAG)])  # rank 同为 degraded、乱码更少 → 换;
        res = _run(prim, fb)  # 但文本面目全非 → dist > θ₃
        p = res.pages[0]
        assert p.engine == "fb" and p.quality is PageQuality.DEGRADED
        assert any("θ₃" in w and "不可全信" in w for w in res.meta.warnings)

    def test_worse_fallback_keeps_primary(self) -> None:
        """备通道更差(no_text)→ 保留主通道,不打换页警告。"""
        prim = StubEngine("prim", [_draft(0, FRAG)])
        fb = StubEngine("fb", [_draft(0, "", images=1)])
        res = _run(prim, fb)
        assert res.pages[0].engine == "prim"
        assert res.pages[0].quality is PageQuality.DEGRADED
        assert not any("双通道取优" in w for w in res.meta.warnings)
        # 保留主通道正文,但 no_text 槽警告不该出现(页不是 no_text)
        assert not any("OCR 未启用" in w for w in res.meta.warnings)

    def test_identical_channels_keep_primary(self) -> None:
        """全平(两通道同文,金标准 g1 实测如此)→ 保留主通道,静默无警告。"""
        prim = StubEngine("prim", [_draft(0, FRAG)])
        fb = StubEngine("fb", [_draft(0, FRAG)])
        res = _run(prim, fb)
        assert res.pages[0].engine == "prim"
        assert not any("双通道取优" in w for w in res.meta.warnings)

    def test_fallback_error_downgrades_to_warning(self) -> None:
        """备通道炸(依赖缺失等)→ 警告 + 保留主通道,不推翻主通道判决。"""
        prim = StubEngine("prim", [_draft(0, FRAG)])
        fb = StubEngine("fb", error=UnsupportedFormat("PDF 提取引擎不可用(依赖缺失)"))
        res = _run(prim, fb)
        assert res.pages[0].engine == "prim"
        assert res.pages[0].quality is PageQuality.DEGRADED
        assert any("备通道 fb 重跑 degraded 页失败" in w and "保留主通道" in w for w in res.meta.warnings)

    def test_no_text_pages_trigger_ocr_slot_warning(self) -> None:
        """#54 票面:no_text 页 → 「OCR 未启用」警告,不谎称 ok、不虚构正文。"""
        prim = StubEngine("prim", [_draft(0, "", images=1), _draft(1, BASE)])
        fb = StubEngine("fb", [])
        res = _run(prim, fb)
        assert res.pages[0].quality is PageQuality.NO_TEXT
        assert res.pages[0].text == ""
        ocr = [w for w in res.meta.warnings if "OCR 未启用" in w]
        assert len(ocr) == 1 and ocr[0].startswith("1 页判 no_text")
        assert "P2-a" in ocr[0]
