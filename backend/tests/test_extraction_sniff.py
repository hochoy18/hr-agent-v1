"""真实类型嗅探单测(Issue #53 M-1a / 设计 v2.2 §4)。

钉死:魔数优先于声明(T2-6 病根)、金标准 real_type 词表口径、
zip→is_docx 副信号、声明不符 warnings、扩展名兜底仅在启发判 binary 时生效。
"""
from __future__ import annotations

import io
import zipfile

from app.extraction.sniff import declared_extension, sniff

_OLE = bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 480
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
_PDF = (b"%PDF-1.7\n" + "简历正文".encode("utf-8")) * 4


def _zip_bytes(entries: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


class TestMagics:
    def test_vocabulary(self) -> None:
        """金标准 #49 real_type 值域逐一对账。"""
        assert sniff(b"", "x.txt").real_type == "empty"
        assert sniff(_PDF, "x.pdf").real_type == "pdf"
        assert sniff(_OLE, "x.doc").real_type == "ole_doc"
        assert sniff(_PNG, "x.png").real_type == "image_png"
        assert sniff(_JPG, "x.jpg").real_type == "image_jpg"
        # utf-16 带 BOM 前缀(FF FE)→ text_utf16 魔数段
        assert sniff("中文简历".encode("utf-16"), "x.txt").real_type == "text_utf16"

    def test_utf8_bom_stays_text(self) -> None:
        """UTF-8 BOM 不另立类型(金标准 ex_g3_utf8bom_003 口径:real=text)。"""
        s = sniff("\ufeff中文".encode("utf-8"), "x.txt")
        assert s.real_type == "text"
        assert not s.warnings  # 声明 text 与真实 text 同族,不算不符

    def test_zip_docx_subsignal(self) -> None:
        docx = _zip_bytes({"word/document.xml": "<w:document/>", "[Content_Types].xml": "x"})
        s = sniff(docx, "x.docx")
        assert (s.real_type, s.is_docx) == ("zip", True)
        plain = _zip_bytes({"a.txt": "hello"})
        s2 = sniff(plain, "x.zip")
        assert (s2.real_type, s2.is_docx) == ("zip", False)

    def test_broken_zip_not_docx(self) -> None:
        """坏 zip 只在嗅探层回答「不是 docx」,损坏语义留给引擎链。"""
        s = sniff(b"PK\x03\x04" + b"\xff" * 64, "x.docx")
        assert (s.real_type, s.is_docx) == ("zip", False)

    def test_magic_hex_first_8(self) -> None:
        s = sniff(_PDF, "x.pdf")
        assert s.magic_hex == _PDF[:8].hex()
        assert sniff(b"", "x").magic_hex == ""


class TestContentOverDeclaration:
    def test_pdf_named_txt(self) -> None:
        """fake_txt_is_pdf 形态:魔数说了算,不符进 warnings。"""
        s = sniff(_PDF, "resume.txt")
        assert s.real_type == "pdf"
        assert any("不符" in w for w in s.warnings)

    def test_doc_named_doc(self) -> None:
        """real_doc:声明 .doc 与 ole_doc 名义一致 → 无不符警告。"""
        s = sniff(_OLE, "legacy.doc")
        assert s.real_type == "ole_doc"
        assert not s.warnings

    def test_gbk_text(self) -> None:
        data = ("赵明,JAVA开发工程师,杭州" * 30).encode("gbk")
        s = sniff(data, "cv.txt")
        assert (s.real_type, s.warnings) == ("text", ())


class TestExtFallback:
    def test_binary_with_pdf_ext(self) -> None:
        """扩展名兜底(§4):高 NUL 密度判 binary 时借声明名给可路由族 + 警告留痕。"""
        data = b"\x00\x01\x02\x03" * 200
        s = sniff(data, "mystery.pdf")
        assert s.real_type == "pdf"
        assert any("兜底" in w for w in s.warnings)

    def test_binary_without_ext(self) -> None:
        s = sniff(b"\x00\x01\x02\x03" * 200, None)
        assert s.real_type == "binary"
        assert s.warnings == ()

    def test_text_ext_no_fallback_needed(self) -> None:
        """文本启发命中即 text,兜底路径不触发。"""
        s = sniff(b"plain ascii cv" * 10, "cv.docx")
        assert s.real_type == "text"  # 声明 docx 名不符实
        assert any("不符" in w for w in s.warnings)


class TestDeclaredExtension:
    def test_forms(self) -> None:
        assert declared_extension("A.DOCX") == ".docx"
        assert declared_extension("noext") == ""
        assert declared_extension(None) == ""
        assert declared_extension("C:\\dir\\sub.pdf") == ".pdf"
        assert declared_extension("weird.name.with.dots.md") == ".md"
