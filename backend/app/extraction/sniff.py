"""真实类型嗅探(Issue #53 M-1a / 设计 v2.2 §4;词汇见 CONTEXT.md「真实类型」)。

**内容证据优先于声明类型**:魔数(PDF/OLE/ZIP/PNG/UTF-16 BOM)→ 文本启发
(NUL/可打印占比)→ 扩展名兜底(仅启发判 binary 而无魔数时,借声明扩展名给
一个可路由的族)。声明类型与真实类型不符记入 warnings——「声明类型吃掉真实
类型」正是被治的病(T2-6,四张 mime 表漂移的根源)。

类型词表与金标准 #49 manifest 的 ``real_type`` 值域对齐(裁判数据即对账口径):
``empty / pdf / ole_doc / zip / image_png / image_jpg / text_utf16 / text / binary``。
- UTF-8 BOM 文件仍归 ``text``(金标准 ex_g3_utf8bom_003 口径;BOM 由规整层剥离);
- docx 的 real_type 是容器 ``zip``,不另造词——zip 是否 docx 用 ``is_docx``
  副信号表达(嗅开 zip 目录看 ``word/document.xml``),供注册表路由;
- 安全纪律(§8 敌意输入面):判定**不依赖**声明类型,魔数说了算。
"""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from typing import Optional, Tuple

# ---------------------------------------------------------------- 常量


_OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_ZIP_LOCAL_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
_DOCX_ENTRY = "word/document.xml"

# 文本启发参数(镜像金标准生成器 build_cases.sniff_bytes 的判据,
# 保持裁判数据与被测实现同一口径)。
_TEXT_SAMPLE_BYTES = 2048
_TEXT_NUL_RATIO_MAX = 0.05
_TEXT_PRINTABLE_RATIO_MIN = 0.90

# 扩展名 → 名义类型(声明类型;仅用于不符警告与 binary 兜底,不做魔数缺席时的主判)。
_EXT_NOMINAL = {
    ".pdf": "pdf",
    ".txt": "text",
    ".md": "text",
    ".markdown": "text",
    ".doc": "ole_doc",
    ".docx": "zip",
    ".zip": "zip",
}
# 文本族别名:声明 text 而嗅出 text_utf16 不算「不符」。
_TEXT_FAMILY = {"text", "text_utf16"}


@dataclass(frozen=True)
class SniffResult:
    """一次嗅探的产物(设计 §4;meta.sniffed_type 的数据源)。"""

    real_type: str
    """真实类型(CONTEXT.md「真实类型」;值域见模块 docstring)。"""

    declared_ext: str
    """声明扩展名,小写含点;无名/无点为 ""。"""

    magic_hex: str
    """首 8 字节十六进制(诊断与金标准 real_magic 对账用;空文件为空串)。"""

    is_docx: bool = False
    """zip 容器内含 word/document.xml(docx 引擎路由副信号;非 zip 恒 False)。"""

    warnings: Tuple[str, ...] = ()
    """声明不符/兜底依据等非致命提示,汇入 ExtractionMeta.warnings。"""


def declared_extension(filename: Optional[str]) -> str:
    """取小写扩展名(含点);无文件名或无扩展名返回 ""。"""
    if not filename:
        return ""
    m = re.search(r"(\.[^./\\]+)$", filename.strip())
    return m.group(1).lower() if m else ""


def sniff(data: bytes, filename: Optional[str] = None) -> SniffResult:
    """bytes(+声明名)→ 真实类型。纯函数,无 IO。"""
    ext = declared_extension(filename)
    warnings: list[str] = []

    if len(data) == 0:
        real_type = "empty"
    elif data[:4] == b"%PDF":
        real_type = "pdf"
    elif data[:8] == _OLE_MAGIC:
        real_type = "ole_doc"
    elif data[:4] in _ZIP_LOCAL_MAGICS:
        real_type = "zip"
    elif data[:8] == _PNG_MAGIC:
        real_type = "image_png"
    elif data[:2] == b"\xff\xd8":
        real_type = "image_jpg"
    elif data[:2] in _UTF16_BOMS:
        real_type = "text_utf16"
    elif _looks_like_text(data):
        real_type = "text"
    else:
        real_type = "binary"
        # 扩展名兜底(§4):启发判 binary 且无已知魔数时,借声明类型给路由一个族。
        nominal = _EXT_NOMINAL.get(ext)
        if nominal:
            warnings.append(
                f"魔数/文本启发均未命中,按声明扩展名 {ext} 兜底判为 {nominal}"
            )
            real_type = nominal

    is_docx = real_type == "zip" and _zip_contains_docx(data)

    nominal = _EXT_NOMINAL.get(ext)
    if nominal and not _same_declared(nominal, real_type):
        warnings.append(
            f"声明扩展名 {ext}(名义 {nominal})与真实类型 {real_type} 不符"
        )

    return SniffResult(
        real_type=real_type,
        declared_ext=ext,
        magic_hex=data[:8].hex(),
        is_docx=is_docx,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------- 内部


def _same_declared(nominal: str, real_type: str) -> bool:
    if nominal in _TEXT_FAMILY and real_type in _TEXT_FAMILY:
        return True
    return nominal == real_type


def _looks_like_text(data: bytes) -> bool:
    """文本启发:NUL 密度与可打印占比(阈值与金标准生成器一致)。"""
    sample = data[:_TEXT_SAMPLE_BYTES]
    if not sample:
        return False
    nul = sample.count(b"\x00")
    if nul > len(sample) * _TEXT_NUL_RATIO_MAX:
        return False
    printable = sum(1 for b in sample if 9 <= b <= 13 or 32 <= b < 127 or b >= 128)
    return printable >= len(sample) * _TEXT_PRINTABLE_RATIO_MIN


def _zip_contains_docx(data: bytes) -> bool:
    """嗅开 zip 容器看 docx 部件;坏 zip 不算 docx(交给引擎链耗尽语义)。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            return _DOCX_ENTRY in zf.namelist()
    except Exception:  # noqa: BLE001 —— 坏容器在嗅探层只回答「不是 docx」
        return False
