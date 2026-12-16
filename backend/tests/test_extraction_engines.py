"""引擎与决策链单测(Issue #53 M-1a / 设计 v2.2 §4)。

钉死:plain_text 编码阶梯(BOM→utf-8→charset-normalizer→gb18030)、垃圾流
闸门(票面:.doc(OLE)→ UnsupportedFormat 在此同口径)、docx 引擎(拷贝
text_utils 行去重逻辑、docx2txt→python-docx 主备、空正文合法)、注册表路由
(can_handle 拒收 → 链耗尽 UnsupportedFormat)。
"""
from __future__ import annotations

import asyncio
import io
import zipfile

import pytest

from app.extraction import extract_bytes
from app.extraction.errors import CorruptedSource, UnsupportedFormat
from app.extraction.registry import Registry, build_default_registry
from app.extraction.sniff import SniffResult


def run(data: bytes, filename: str | None = None):
    return asyncio.run(extract_bytes(data, filename=filename))


def _zip_bytes(entries: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _docx_bytes(paragraphs: list[str]) -> bytes:
    from docx import Document

    doc = Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


class TestPlainTextEngine:
    def test_gbk_decoded(self) -> None:
        data = "赵明,大数据开发,杭州".encode("gbk")
        res = run(data, "cv.txt")
        assert "大数据开发" in res.text
        assert res.quality.value == "ok"
        assert res.meta.engine_versions["plain_text"]

    def test_big5_and_gb18030(self) -> None:
        res = run("大數據開發,Spark,Flink".encode("big5"), "cv.txt")
        assert "大數據開發" in res.text
        res2 = run("简历,gb18030扩展字符㐀".encode("gb18030"), "cv.txt")
        assert "㐀" in res2.text

    def test_utf8_bom_stripped_from_output(self) -> None:
        """票面验收:BOM 不落进输出。"""
        res = run("\ufeff基本信息\n求职意向".encode("utf-8"), "cv.txt")
        assert chr(0xFEFF) not in res.text
        assert "基本信息" in res.text

    def test_utf16le(self) -> None:
        res = run("杭州,Java工程师".encode("utf-16"), "cv.txt")
        assert res.meta.sniffed_type == "text_utf16"
        assert "Java工程师" in res.text

    def test_fragmented_text_degraded_but_folded(self) -> None:
        """三态吃规整前原文:碎空格判 degraded,输出文本已折叠愈合。"""
        raw = "大 数 据 开 发 工 程 师\n技 能:Java"
        res = run(raw.encode("utf-8"), "cv.txt")
        assert res.pages[0].quality.value == "degraded"
        assert "大数据开发工程师" in res.pages[0].text
        # chars 契约:规整前原始计数
        assert res.pages[0].chars == len(raw)

    def test_garbage_gate_rejects(self) -> None:
        """随机字节按文本解码会是乱码流 → 引擎闸门判 UnsupportedFormat。"""
        data = (bytes(range(0x80, 0x100)) + b"\x00\x01\x02\x03") * 64
        with pytest.raises(UnsupportedFormat) as ei:
            run(data, "cv.txt")
        assert str(ei.value) == "不支持的文件类型"

    def _input(self, data: bytes):
        from app.extraction.quality import DEFAULT_THRESHOLDS
        from app.extraction.registry import EngineInput

        return EngineInput(
            data=data,
            sniff=SniffResult(real_type="text", declared_ext=".txt", magic_hex=""),
            filename="cv.txt",
            thresholds=DEFAULT_THRESHOLDS,
        )

    def test_untrusted_detection_converges_gb18030(self, monkeypatch) -> None:
        """票面「解出的串仍不可信时走下一步」:判定文本垃圾超 θ₂ → 弃判落 gb18030,
        warning 链保留改判痕迹(评审 Issue #53 Spec-c2)。"""
        from app.extraction.engines.plain_text import PlainTextEngine

        bad = "乱" + chr(0xFFFD) * 10  # 90.9% 坏字符,远超 θ₂=1%
        monkeypatch.setattr(
            PlainTextEngine,
            "_via_charset_normalizer",
            staticmethod(lambda data: (bad, "charset-normalizer 判定编码 cp949")),
        )
        data = "中文".encode("gbk")
        text, note = PlainTextEngine()._decode(self._input(data))
        assert text == "中文"  # gb18030 超集解 GBK 字节,无损
        assert "弃判改 gb18030" in note and "cp949" in note

    def test_trusted_detection_kept(self, monkeypatch) -> None:
        """可信判定(垃圾 ≤ θ₂)原样保留,不多此一举。"""
        from app.extraction.engines.plain_text import PlainTextEngine

        monkeypatch.setattr(
            PlainTextEngine,
            "_via_charset_normalizer",
            staticmethod(lambda data: ("你好", "charset-normalizer 判定编码 big5")),
        )
        text, note = PlainTextEngine()._decode(self._input("你好".encode("big5")))
        assert text == "你好"
        assert note == "charset-normalizer 判定编码 big5"

    def test_tie_break_follows_declared_priority_not_iteration(self) -> None:
        """同分白名单候选按元组优先级取,与候选迭代序无关(评审 Spec-c3);
        best() 严格高分则保留(长件真信号不误伤)。"""
        from types import SimpleNamespace

        from app.extraction.engines.plain_text import _preferred_corpus_candidate

        M = lambda enc, coh: SimpleNamespace(encoding=enc, coherence=coh)  # noqa: E731
        best = M("cp949", 0.0)
        for order in ([M("big5", 0.0), M("gbk", 0.0)], [M("gbk", 0.0), M("big5", 0.0)]):
            gbk = next(m for m in order if m.encoding == "gbk")
            assert _preferred_corpus_candidate(order, best) is gbk  # 元组序压过迭代序
        strong = M("cp949", 1.0)
        assert _preferred_corpus_candidate([M("gbk", 0.5)], strong) is strong


class TestPipelineErrors:
    def test_empty_bytes_corrupted(self) -> None:
        """空源 = CorruptedSource(能力边界之外:没有任何可还原的源)。"""
        with pytest.raises(CorruptedSource):
            run(b"", "x.txt")

    def test_ole_doc_unsupported_exact_message(self) -> None:
        """票面验收:OLE(.doc)→ UnsupportedFormat(首期不做转换)。"""
        ole = bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 512
        with pytest.raises(UnsupportedFormat) as ei:
            run(ole, "legacy.doc")
        assert str(ei.value) == "老版 .doc 暂不支持,请另存为 .docx"

    def test_png_unsupported(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        with pytest.raises(UnsupportedFormat) as ei:
            run(png, "cv.png")
        assert str(ei.value) == "暂不支持图片型文件(首期无 OCR)"


class TestDocxEngine:
    def test_adjacent_duplicate_lines_removed(self) -> None:
        """拷贝自 text_utils 的行去重逻辑(§5/ADR-0009:重写不改原函数)。"""
        data = _docx_bytes(["个人简介", "同一段落", "同一段段", "同一段段", "教育背景"])
        res = run(data, "resume.docx")
        page = res.pages[0].text
        assert page.count("同一段段") == 1
        assert "个人简介" in page and "教育背景" in page

    def test_headings_promoted(self) -> None:
        data = _docx_bytes(["个人简介", "赵明", "教育背景", "同济大学"])
        res = run(data, "resume.docx")
        assert "## 个人简介" in res.pages[0].text
        assert "## 教育背景" in res.pages[0].text

    def test_malformed_xml_corrupted(self) -> None:
        """含 word/document.xml 但内容坏 → CorruptedSource(本体损坏语义)。"""
        data = _zip_bytes({"word/document.xml": "<w:document>not-xml"})
        with pytest.raises(CorruptedSource):
            run(data, "fake.docx")


class TestRegistryRouting:
    def test_zip_not_docx_exhausts_chain(self) -> None:
        """docx 引擎 can_handle 拒收非 docx 的 zip → 能力边界,不误报损坏。"""
        data = _zip_bytes({"readme.md": "hello"})
        with pytest.raises(UnsupportedFormat) as ei:
            run(data, "archive.docx")
        assert str(ei.value) == "不支持的文件类型"

    def test_engine_versions_reported(self) -> None:
        reg = build_default_registry()
        assert reg.names == ["plain_text", "docx", "pypdfium", "pdfplumber", "ocr"]
        vs = reg.engine_versions(["plain_text", "docx", "pypdfium", "pdfplumber"])
        assert "charset-normalizer" in vs["plain_text"]
        assert "docx2txt" in vs["docx"] and "python-docx" in vs["docx"]
        assert vs["pypdfium"].startswith("pypdfium2==")
        # pdfminer.six 并列上报(#47 CVE 升钉审计链,ADR-0010)
        assert vs["pdfplumber"].startswith("pdfplumber==")
        assert "pdfminer.six==" in vs["pdfplumber"]

    def test_resolve_chain_skips_unregistered(self) -> None:
        reg = Registry([])
        probe = SniffResult(real_type="text", declared_ext=".txt", magic_hex="")
        assert reg.resolve_chain(probe, ("plain_text",)) == []

    def test_pdf_header_only_shell_corrupted(self) -> None:
        """M-1b 接线后:有 %PDF 头但无页面对象 = 真损坏 → CorruptedSource
        (errors.py 分界——类型在能力清单内却无法还原结构,非能力边界)。"""
        data = b"%PDF-1.4\n%%EOF\n" * 8
        with pytest.raises(CorruptedSource) as ei:
            run(data, "cv.pdf")
        assert str(ei.value) == "文件损坏,无法解析"

    def test_pdf_registry_absent_falls_to_capability_boundary(self) -> None:
        """链已声明但注册表没挂 pdf 引擎(定制注册表)= 能力边界兜底文案。"""

        reg = Registry([])  # 空注册表,config 的 pdf 链声明原样落空
        with pytest.raises(UnsupportedFormat) as ei:
            asyncio.run(extract_bytes(b"%PDF-1.7\n", filename="cv.pdf", registry=reg))
        assert str(ei.value) == "PDF 提取引擎不可用(引擎缺位)"

    def test_ocr_slot_registered_but_never_handles(self) -> None:
        """OCR 槽在册不接手(#54 票面):can_handle 恒 False、extract 明确炸。
        注意**不能**用 isinstance(Engine) 断言——Engine 是 @runtime_checkable
        Protocol,只查有无成员,不查语义(会恒 True)。"""
        from app.extraction.engines.ocr import OcrSlotEngine
        from app.extraction.engines.pdf import PdfplumberEngine, PypdfiumEngine
        from app.extraction.quality import DEFAULT_THRESHOLDS
        from app.extraction.registry import EngineInput
        from app.extraction.sniff import SniffResult

        slot = OcrSlotEngine()
        probe = SniffResult(real_type="pdf", declared_ext=".pdf", magic_hex="25504446")
        assert slot.can_handle(probe) is False
        assert "unavailable" in slot.version()
        with pytest.raises(RuntimeError, match="P2-a"):
            slot.extract(
                EngineInput(data=b"", sniff=probe, thresholds=DEFAULT_THRESHOLDS)
            )
        # 双引擎都在册且认领 pdf;链解析不含 ocr(槽静默跳过)
        reg = build_default_registry()
        resolved = reg.resolve_chain(probe, ("pypdfium", "pdfplumber", "ocr"))
        assert [e.name for e in resolved] == ["pypdfium", "pdfplumber"]
        assert PypdfiumEngine().can_handle(probe) and PdfplumberEngine().can_handle(probe)
