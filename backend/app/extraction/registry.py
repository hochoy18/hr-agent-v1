"""引擎注册表(Issue #53 M-1a / 设计 v2.2 §2·§4;词汇见 CONTEXT.md「提取引擎」)。

Protocol 两件事:`can_handle(sniff)` / `extract(input) -> PageDraft`(复数页;
PDF 逐页、文本引擎单页,统一返回页草稿序列)。**PageDraft 是规整前**的引擎
原始产物——chars 按契约记「规整前的原始计数」,三态判定吃 raw text(§4)。

新增能力 = 新引擎文件 + config 链 1 行 + 本模块 `build_default_registry` 挂名,
调用方零改动(ADR-0008)。M-1b(#54)的 pdf 双通道与 OCR 槽在此追加注册。

引擎内部负责把第三方异常映射为包错误语义(errors.py 分界,勿混):
容器坏→CorruptedSource;能力外/垃圾流→UnsupportedFormat。管道层**阶段一**
不吞不译(错误语义由先出产的引擎定档);唯一例外是 M-1b 阶段二备通道重跑
(``__init__._dual_channel_rerun``)——容器可用性已被主通道证明,备通道抛
ExtractionError 只说明该通道缺位,降级为警告保留主通道结果,不构成新判决。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Protocol, Sequence, Tuple, runtime_checkable

from .quality import DEFAULT_THRESHOLDS, QualityThresholds
from .sniff import SniffResult


@dataclass(frozen=True)
class EngineInput:
    """引擎拿到的输入(设计 §2:配置经参数注入——阈值随行进,引擎不读全局)。"""

    data: bytes
    sniff: SniffResult
    filename: Optional[str] = None
    thresholds: QualityThresholds = DEFAULT_THRESHOLDS
    page_indices: Optional[Tuple[int, ...]] = None
    """双通道取优的重跑只指定页(M-1b #54,设计 §4「pdfplumber 重跑该页」);
    None = 全部页。按页寻址的引擎(pdf)必须只产出指定页;整体读入的引擎
    (plain_text/docx)可忽略本字段,管道按 ``PageDraft.index`` 对齐取用。"""


@dataclass(frozen=True)
class PageDraft:
    """引擎产出的单页草稿(规整前;管道负责升格为契约 PageResult)。"""

    index: int
    """页序,从 0 起(契约口径)。"""

    text: str
    """引擎原始正文(未规整)。"""

    chars: int
    """规整前原始字符数(§4 判定依据;contracts.PageResult.chars 同源)。"""

    images: int = 0
    """no_text 判定的视觉证据数(文本/docx 引擎恒 0 = 嵌图本义;PDF 引擎无嵌图
    但有 Type3 曲线/转曲证据时合成计 1,见 contracts.PageResult.images 同口径)。"""

    warnings: Tuple[str, ...] = ()
    """引擎级提示(编码回退等),汇入 meta.warnings。"""


@runtime_checkable
class Engine(Protocol):
    """一种正文读取能力(§5 词汇:叫引擎,不叫 parser/通道)。"""

    name: str
    """引擎名,与 config 链中使用的键一致(单一事实源)。"""

    def version(self) -> str:
        """依赖版本(写 meta.engine_versions)。"""
        ...

    def can_handle(self, sniff: SniffResult) -> bool:
        """基于嗅探结果判断能否接手(路由权威 = 真实类型,不猜声明)。"""
        ...

    def extract(self, input: EngineInput) -> Sequence[PageDraft]:
        """同步提取;调用方经 asyncio.to_thread 下推(§2 异步纪律)。"""
        ...


class Registry:
    """按注册序持有引擎;解析 config 链名 → 可接手的引擎序列。"""

    def __init__(self, engines: Sequence[Engine] = ()) -> None:
        self._engines: List[Engine] = list(engines)

    def register(self, engine: Engine) -> None:
        if self.get(engine.name) is not None:
            raise ValueError(f"引擎重名: {engine.name}")
        self._engines.append(engine)

    def get(self, name: str) -> Optional[Engine]:
        for engine in self._engines:
            if engine.name == name:
                return engine
        return None

    def resolve_chain(
        self, sniff: SniffResult, chain: Sequence[str]
    ) -> List[Engine]:
        """链名 → 已注册且 can_handle 的引擎实例(顺序=链声明序)。

        未注册的名**静默跳过**:引擎在不在是注册表事实,config 先行声明
        (如 pdf 链写好在 M-1b 前)不该让文本线失败;全部落空由调用方按
        「链耗尽」抛 UnsupportedFormat(设计 §4)。
        """
        out: List[Engine] = []
        for name in chain:
            engine = self.get(name)
            if engine is not None and engine.can_handle(sniff):
                out.append(engine)
        return out

    def engine_versions(self, names: Sequence[str]) -> Dict[str, str]:
        return {n: v for n in names if (v := _safe_version(self.get(n)))}

    @property
    def names(self) -> List[str]:
        return [engine.name for engine in self._engines]


def _safe_version(engine: Optional[Engine]) -> str:
    if engine is None:
        return ""
    try:
        return engine.version()
    except Exception:  # noqa: BLE001 —— 版本探测失败不该拖垮提取(记录从缺)
        return ""


def build_default_registry() -> Registry:
    """首期默认注册(M-1a 两引擎 + M-1b pdf 双通道与 OCR 槽,#54)。

    注册序 = capabilities/链解析可见的名序;``ocr`` 是链尾**槽**:注册了但
    ``can_handle`` 恒 False(首期不引依赖、不跑,P2-a 开闸即生效)——
    resolve_chain 自然跳过它,capabilities 不虚报(§6 单一事实源)。
    """
    from .engines.docx import DocxEngine
    from .engines.ocr import OcrSlotEngine
    from .engines.pdf import PdfplumberEngine, PypdfiumEngine
    from .engines.plain_text import PlainTextEngine

    return Registry([
        PlainTextEngine(),
        DocxEngine(),
        PypdfiumEngine(),
        PdfplumberEngine(),
        OcrSlotEngine(),
    ])
