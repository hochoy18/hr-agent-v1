"""PDF 双通道引擎(Issue #54 M-1b / 设计 v2.2 §4;选型见 ADR-0010)。

同一文件两颗引擎,链序即角色(``config.ENGINE_CHAINS["pdf"] = ("pypdfium",
"pdfplumber", "ocr")``):

- **主通道 ``pypdfium``**(pdfium C 库,逐页):``chars`` = 文字页字符流长度;
  嵌图数与 Type3/转曲矢量对象按页面对象分类统计
  (``FPDF_PAGEOBJ_IMAGE`` / ``FPDF_PAGEOBJ_PATH``;Form XObject 由
  ``get_objects`` 递归展开,嵌在 Form 里的图同样数得到)。
- **备通道 ``pdfplumber``**(pdfminer.six):只被管道在**主通道判 degraded
  的页**上重跑(§4「pdfplumber 重跑该页,两通道取优」)。取优与 θ₃ 分歧打标
  的编排都在 ``__init__._extract_sync``;本模块只产「页 → 草稿」。

``chars≈0 且(嵌图>0 ∨ Type3)`` 的 no_text 判定证据按 quality.py 的预留口径
**以 images 同源传入**:有嵌图如实报嵌图数;无嵌图但页面近乎无字且存在
矢量曲线/读取失败 → 计 1(转曲页无文字层,不得冒充「合法空正文 ok」)。
文本正常页不合成证据,``PageResult.images`` 保住「嵌图数量」本义。

异常映射(errors.py 分界;金标准 #49 g5 组逐字对账):
- 容器打不开/0 页/整档解析炸 = 本体损坏 → ``CorruptedSource``
  (fake_header/truncated 的期望 message「文件损坏,无法解析」);
- 三方库缺失 = 运行环境残缺 → ``UnsupportedFormat``(非文件问题);
- **单页**读取失败不拖垮整档:该页空正文 + 视觉证据 + warning,由三态定档。

首期新增依赖 = 0(§8):两库均已在 pyproject(pypdfium2、pdfplumber——
pdfminer.six 升钉见 #47);三方 import 全部延迟到 extract 内,注册表/能力
清单构建不触库。
"""
from __future__ import annotations

import io
import logging
from importlib import metadata
from typing import Iterable, List, Optional, Sequence, Tuple

from ..errors import CorruptedSource, UnsupportedFormat
from ..registry import EngineInput, PageDraft
from ..sniff import SniffResult

logger = logging.getLogger(__name__)

# 与金标准 #49 g5_fake_header/g5_truncated 的 expected.message 逐字对账
# (docx 引擎同款措辞;errors.py:类型在能力清单内但无法还原结构)。
_CORRUPTED_MESSAGE = "文件损坏,无法解析"
# 依赖缺失是环境问题,不是文件问题——文案与「能力边界」区分开。
_UNAVAILABLE_MESSAGE = "PDF 提取引擎不可用(依赖缺失)"


def _dist_version(dist: str) -> str:
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:  # pragma: no cover - 运行环境缺包
        return "unknown"


def _requested_pages(n_pages: int, indices: Optional[Iterable[int]]) -> Iterable[int]:
    """page_indices 寻址(M-1b 重跑该页);None/空 = 全部页,越界页丢弃。"""
    if not indices:
        return range(n_pages)
    return [i for i in indices if 0 <= i < n_pages]


def _visual_evidence(
    chars: int,
    n_raster: int,
    n_vectors: int,
    read_failed: bool,
    page_min_chars: int,
) -> Tuple[int, str]:
    """(images 报数, 页级警告)。合成规则见模块 docstring;返回 "" = 无警告。"""
    if n_raster:
        return n_raster, ""
    if chars < page_min_chars and (n_vectors > 0 or read_failed):
        why = (
            f"矢量曲线对象×{n_vectors}(Type3/转曲形态)"
            if n_vectors
            else "页面读取失败,证据不可得"
        )
        return 1, f"页无文本层且无嵌图:{why},计 no_text 视觉证据×1"
    return 0, ""


class PypdfiumEngine:
    """PDF 主通道:pypdfium2 逐页提取(链头;坏件在此定错误语义)。"""

    name = "pypdfium"

    def version(self) -> str:
        return f"pypdfium2=={_dist_version('pypdfium2')}"

    def can_handle(self, sniff: SniffResult) -> bool:
        return sniff.real_type == "pdf"

    def extract(self, input: EngineInput) -> Sequence[PageDraft]:
        try:
            import pypdfium2 as pdfium  # type: ignore[import-untyped]  # 三方,仅 pdf 链触达(§8 延迟 import)
            import pypdfium2.raw as pdfium_r  # type: ignore[import-untyped]
        except ImportError as e:  # pragma: no cover - 依赖已在 pyproject
            raise UnsupportedFormat(_UNAVAILABLE_MESSAGE) from e

        try:
            doc = pdfium.PdfDocument(input.data)
        except Exception as e:  # noqa: BLE001 —— pdfium 装载失败 = 本体损坏
            raise CorruptedSource(_CORRUPTED_MESSAGE) from e

        drafts: List[PageDraft] = []
        try:
            n_pages = len(doc)
            if n_pages == 0:
                # 能开容器却一页没有:无源可读,按坏件处理(空页 ≠ 合法空正文
                # ——后者至少是一页,g4_empty 口径)。
                raise CorruptedSource(_CORRUPTED_MESSAGE)
            for i in _requested_pages(n_pages, input.page_indices):
                page = doc[i]
                warnings: List[str] = []
                failed = False

                text = ""
                try:
                    text = page.get_textpage().get_text_bounded()
                except Exception as e:  # noqa: BLE001 —— 单页坏不拖垮整档
                    failed = True
                    logger.info("pdfium页%s文字层读取失败:%s", i, e)
                    warnings.append(f"页 {i} 文字层读取失败({e.__class__.__name__})")

                chars = len(text)
                n_raster = n_vectors = 0
                try:
                    for obj in page.get_objects():
                        if obj.type == pdfium_r.FPDF_PAGEOBJ_IMAGE:
                            n_raster += 1
                        elif obj.type == pdfium_r.FPDF_PAGEOBJ_PATH:
                            n_vectors += 1
                except Exception as e:  # noqa: BLE001
                    failed = True
                    logger.info("pdfium页%s对象枚举失败:%s", i, e)
                    warnings.append(f"页 {i} 页面对象枚举失败({e.__class__.__name__})")

                images, note = _visual_evidence(
                    chars, n_raster, n_vectors, failed,
                    input.thresholds.page_min_chars,
                )
                if note:
                    warnings.append(note)
                drafts.append(
                    PageDraft(
                        index=i,
                        text=text,
                        chars=chars,
                        images=images,
                        warnings=tuple(warnings),
                    )
                )
        finally:
            doc.close()
        return drafts


class PdfplumberEngine:
    """PDF 备通道:pdfplumber(pdfminer.six)整档打开、按 page_indices 取页。

    管道只在主通道 degraded 页上重跑它(取优规则见 ``quality.pick_better_page``);
    作为备通道它的 ExtractionError 会被管道**降级为警告**——主通道已证明容器
    可用,这里失败只说明该通道缺位,不构成「文件损坏」的新判决。
    """

    name = "pdfplumber"

    def version(self) -> str:
        # pdfminer.six 并列上报:#47 CVE 升钉的审计链(ADR-0010)要在
        # meta.engine_versions 里直接可见。
        return f"pdfplumber=={_dist_version('pdfplumber')},pdfminer.six=={_dist_version('pdfminer.six')}"

    def can_handle(self, sniff: SniffResult) -> bool:
        return sniff.real_type == "pdf"

    def extract(self, input: EngineInput) -> Sequence[PageDraft]:
        try:
            import pdfplumber  # 三方,仅 pdf 链触达(§8 延迟 import)
        except ImportError as e:  # pragma: no cover - 依赖已在 pyproject
            raise UnsupportedFormat(_UNAVAILABLE_MESSAGE) from e

        drafts: List[PageDraft] = []
        try:
            with pdfplumber.open(io.BytesIO(input.data)) as pdf:
                n_pages = len(pdf.pages)
                if n_pages == 0:
                    raise CorruptedSource(_CORRUPTED_MESSAGE)
                for i in _requested_pages(n_pages, input.page_indices):
                    warnings: List[str] = []
                    failed = False
                    text = ""
                    n_raster = n_vectors = 0
                    try:
                        page = pdf.pages[i]
                        text = page.extract_text() or ""
                        n_raster = len(page.images)
                        # pdfium 的 PATH 对应 pdfplumber 的曲线/直线/矩形三分
                        n_vectors = len(page.curves) + len(page.lines) + len(page.rects)
                    except Exception as e:  # noqa: BLE001 —— 单页坏不拖垮整档
                        failed = True
                        logger.info("pdfplumber页%s提取失败:%s", i, e)
                        warnings.append(f"页 {i} 备通道提取失败({e.__class__.__name__})")

                    chars = len(text)
                    images, note = _visual_evidence(
                        chars, n_raster, n_vectors, failed,
                        input.thresholds.page_min_chars,
                    )
                    if note:
                        warnings.append(note)
                    drafts.append(
                        PageDraft(
                            index=i,
                            text=text,
                            chars=chars,
                            images=images,
                            warnings=tuple(warnings),
                        )
                    )
        except CorruptedSource:
            raise
        except Exception as e:  # noqa: BLE001 —— 容器级解析失败 = 本体损坏
            raise CorruptedSource(_CORRUPTED_MESSAGE) from e
        return drafts
