"""docx 引擎(Issue #53 M-1a / 设计 v2.2 §4「docx」分支)。

**现状逻辑拷贝入包,含行去重**(票面原文):docx2txt 主路径 → 空/失败回退
python-docx(段落 + 表格单元格,合并单元格按 ``id(cell._tc)`` 去重)。
backend/app/utils/text_utils.py 的原函数**一字不动、不留委托壳**(ADR-0009
窄口径并存:本包与旧工具箱是两套实现,金标准 #49 是共同裁判)。

与旧版仅有的两处形态差异(不改行为):
1. 入参从「文件路径」改为「bytes」(简历线在内存,§4;不再要求落盘);
2. 旧版把「提取失败」与「正文本为空」混成同一个 ""——新包按 errors.py 语义
   分开:两路径都抛异常 = 容器坏 → CorruptedSource;解出空正文 = 合法空文档
   → 空页 ok(金标准 g4_empty 钉死不得谎称有内容,也不得判 no_text)。
"""
from __future__ import annotations

import io
import logging
import re
from importlib import metadata
from typing import List, Sequence, Tuple

from ..errors import CorruptedSource
from ..registry import EngineInput, PageDraft
from ..sniff import SniffResult

logger = logging.getLogger(__name__)


def _deduplicate_adjacent_docx_lines(text: str) -> str:
    """合并 DOCX 解析中因合并单元格或兼容 XML 产生的相邻重复行。(拷贝自 text_utils,逻辑一致)"""
    lines = text.splitlines()
    deduplicated: List[str] = []
    previous_nonempty = ""

    for line in lines:
        normalized = re.sub(r"\s+", " ", line).strip()
        if normalized and normalized == previous_nonempty:
            continue
        deduplicated.append(line)
        if normalized:
            previous_nonempty = normalized

    return "\n".join(deduplicated).strip()


class DocxEngine:
    """docx(zip 容器含 word/document.xml)单「页」引擎。

    docx 无稳定页概念,整体作一页(index=0);金标准 docx 组的期望页态
    同为单页,与此口径一致。
    """

    name = "docx"

    def version(self) -> str:
        def _v(dist: str) -> str:
            try:
                return metadata.version(dist)
            except metadata.PackageNotFoundError:  # pragma: no cover
                return "unknown"

        return f"docx2txt=={_v('docx2txt')},python-docx=={_v('python-docx')}"

    def can_handle(self, sniff: SniffResult) -> bool:
        # 真实类型是 zip,是否 docx 看嗅探副信号(§4:xlsx 等其余 zip 不进本引擎)
        return sniff.real_type == "zip" and sniff.is_docx

    def extract(self, input: EngineInput) -> Sequence[PageDraft]:
        data = input.data
        warnings: List[str] = []

        # 主路径:docx2txt(§4「docx: docx2txt → python-docx」;文本框内容也读得到,T2-5)
        extracted = ""
        try:
            import docx2txt  # type: ignore[import-untyped]  # 三方,仅 docx 链触达

            extracted = docx2txt.process(io.BytesIO(data)) or ""
        except Exception as e:  # noqa: BLE001 —— 与现状一致:失败即回退,不中断
            logger.info("docx2txt不可用或失败(%s);回退到python-docx", e)
            warnings.append(f"docx2txt失败({e});回退python-docx")

        if extracted.strip():
            return self._draft(_deduplicate_adjacent_docx_lines(extracted), warnings)

        if not warnings:
            warnings.append("docx2txt返回空;回退python-docx")

        # 回退:python-docx 段落 + 表格单元格(拷贝现状逻辑)
        try:
            from docx import Document as DocxDocument  # 三方,仅回退路径触达

            doc = DocxDocument(io.BytesIO(data))
            parts: List[str] = []
            for p in doc.paragraphs:
                if p.text and p.text.strip():
                    parts.append(p.text)
            for table in doc.tables:
                seen_cells = set()
                for row in table.rows:
                    for cell in row.cells:
                        cell_key = id(cell._tc)
                        if cell_key in seen_cells:
                            continue
                        seen_cells.add(cell_key)
                        if cell.text and cell.text.strip():
                            parts.append(cell.text)
            return self._draft(
                _deduplicate_adjacent_docx_lines("\n".join(parts)), warnings
            )
        except Exception as e:
            logger.error("python-docx提取DOCX内容失败: %s", e)
            # 容器在能力清单内(zip+document.xml)但还原不出结构 = 本体损坏
            raise CorruptedSource("文件损坏,无法解析") from e

    @staticmethod
    def _draft(text: str, warnings: List[str]) -> Tuple[PageDraft, ...]:
        return (
            PageDraft(
                index=0,
                text=text,
                chars=len(text),
                images=0,
                warnings=tuple(warnings),
            ),
        )
