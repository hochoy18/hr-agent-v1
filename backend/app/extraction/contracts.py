"""契约类型:app/extraction 对外数据形状的唯一事实源(Issue #50 T-d / 设计 v2.2 §2 · ADR-0008)。

冻结纪律(#50 票面):后续引擎/接线票(M-1a #53、M-2)不得改字段名与三态语义,
要改必须回炉本票。本模块只含契约类型与聚合规则,**无引擎实现**。

契约要点(与设计 v2.2 §2 逐项对应):

- ``ExtractionResult = {text, pages[PageResult], quality, blocks?, meta}``;
  ``quality`` 聚合=页级取最差(ok < degraded < no_text,唯一实现点
  ``aggregate_quality``);``blocks?`` 为结构输出(Docling 类)预留,**v1 恒空**——
  非空构造即拒绝,启用结构须升 ``SCHEMA_VERSION`` 回炉评审。
- 页级字段 ``{index, text, quality, engine, chars, images}``;``index`` 从 0 起
  (与金标准 manifest ``expected.pages[].index`` 同口径,#49)。
- ``ExtractionMeta`` 五字段 ``{schema_version, extraction_version, engine_versions,
  sniffed_type, warnings[]}``;``SCHEMA_VERSION = 1`` 与 ``engine_versions``
  随提取结果入库(ADR-0008 契约版本纪律;§7 三列的写入归接线票)。
- ``PageQuality`` 以 ``str`` 混入:成员与值字符串("ok"/"degraded"/"no_text")
  相等、可直接 JSON 序列化——§7 ``extraction_quality`` varchar 存的就是这三个词,
  金标准 #49 manifest 的期望页态也按此对账。

纯度纪律(ADR-0008):本包只依赖 stdlib + 三方,不 import ``app.*``、不触 DB,
配置经参数注入;入库/序列化是调用方的事。包内互引一律相对 import,
#50 自检测试对 "包内无 app 绝对导入" 做 AST 级静态检查。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence

# 契约版本(设计 §2):改字段名/三态语义必须升此值并回炉 #50 评审
SCHEMA_VERSION: int = 1

# 提取模块自身版本,默认写入 meta.extraction_version;随实现票(M-1a 起)推进
EXTRACTION_VERSION: str = "0.1.0"


class PageQuality(str, Enum):
    """三态:页级与整体的提取可信度档位(CONTEXT.md「三态」/ 设计 §2)。

    聚合取最差,最差序 ok < degraded < no_text:no_text 是彻底无文本可用,
    degraded 是拿到字符但可信度存疑(仍可消费、必须打标,CONTEXT.md「降级页」)。
    """

    OK = "ok"
    DEGRADED = "degraded"
    NO_TEXT = "no_text"


# 最差序,与金标准校验 tests/test_evals_extraction_cases._QUALITY_RANK 同口径
_WORST_RANK: Dict[PageQuality, int] = {
    PageQuality.OK: 0,
    PageQuality.DEGRADED: 1,
    PageQuality.NO_TEXT: 2,
}


@dataclass(frozen=True)
class PageResult:
    """一页的提取产物(设计 §2:pages[{index,text,quality,engine,chars,images}])。"""

    index: int
    """页序,从 0 起(金标准 manifest 同口径)。"""

    text: str
    """规整后的页正文(§5 文本规整必经;no_text 页为空串)。"""

    quality: PageQuality
    """页级三态(§4 判定;构造接受值字符串,转换为枚举)。"""

    engine: str
    """产该页的引擎名(PDF 双引擎取优后记胜者;§7 extraction_engine 的数据源)。"""

    chars: int
    """引擎报告的页字符数(§4 三态判定的数值依据,规整前的原始计数)。"""

    images: int
    """no_text 判定的视觉证据数(§4:chars≈0 且(嵌图>0 ∨ Type3))。文本引擎恒
    嵌图本义;PDF 通道 M-1b(#54)口径:无嵌图但近乎无字且有 Type3 曲线/转曲
    证据(或页面读取失败)时合成计 1 经此字段同源传入——非零不必然字面嵌图,
    规则单一实现点 ``engines/pdf._visual_evidence``。"""

    def __post_init__(self) -> None:
        object.__setattr__(self, "quality", PageQuality(self.quality))


def aggregate_quality(pages: Sequence[PageResult]) -> PageQuality:
    """页级 → 整体「聚合取最差」(设计 §2 契约规则,包内唯一实现点)。

    无页可聚合时判 NO_TEXT:空文档没有任何文本可读,不该以 OK 冒充
    「有页且都好」;空字节/损坏件走 CorruptedSource(#49 g5 组),
    不会产出结果来吃这个分支。
    """
    if not pages:
        return PageQuality.NO_TEXT
    worst = PageQuality.OK
    for page in pages:
        quality = PageQuality(page.quality)
        if _WORST_RANK[quality] > _WORST_RANK[worst]:
            worst = quality
    return worst


@dataclass(frozen=True)
class ExtractionMeta:
    """结果元信息(设计 §2 五字段;入库随 §7 extraction_meta JSONB)。"""

    schema_version: int = SCHEMA_VERSION
    """本契约的结构版本;消费方据此分派读取路径(ADR-0008 契约版本纪律)。"""

    extraction_version: str = EXTRACTION_VERSION
    """产出本结果的提取模块版本。"""

    engine_versions: Dict[str, str] = field(default_factory=dict)
    """{引擎名: 依赖版本},如 {"pdfium": "5.0.0"};与 schema_version 并列入库。"""

    sniffed_type: Optional[str] = None
    """真实类型(CONTEXT.md「真实类型」:魔数判定,如 pdf/text/ole_doc;未嗅探=None)。
    与声明类型不符记入 warnings(设计 §4)。"""

    warnings: List[str] = field(default_factory=list)
    """非致命提示(声明类型不符、降级路径、编码回退等);消费方只读。"""


@dataclass(frozen=True)
class ExtractionResult:
    """extract_bytes / extract_file 的返回(设计 §2 契约原文形状)。

    ``quality`` 是契约派生值,不是自由输入:构造时校验其等于
    ``aggregate_quality(pages)``,不等即 ValueError;生产侧推荐用
    ``from_pages`` 自动聚合。
    """

    text: str
    """全文规整正文(§5;页边界 ``<<<page:n>>>`` 的拼接形态由实现票负责)。"""

    pages: List[PageResult]
    """逐页产物,按 index 升序。"""

    quality: PageQuality
    """整体质量=页级聚合取最差(§2;构造时强制一致)。"""

    blocks: List[Dict[str, Any]] = field(default_factory=list)
    """结构输出预留(Docling 类;L3 票启用时定义块类型并升 SCHEMA_VERSION)。"""

    meta: ExtractionMeta = field(default_factory=ExtractionMeta)
    """schema/版本/真实类型/警告(§2)。"""

    def __post_init__(self) -> None:
        quality = PageQuality(self.quality)
        aggregated = aggregate_quality(self.pages)
        if quality is not aggregated:
            raise ValueError(
                f"quality={quality.value!r} 违反聚合取最差契约"
                f"(页级聚合={aggregated.value!r};规则见 aggregate_quality,"
                "要偏离必须回炉 #50 冻结评审)"
            )
        object.__setattr__(self, "quality", quality)
        # 冻结守卫无条件成立(#50 双轴评审):自报未来版本号不构成旁路——
        # "升 SCHEMA_VERSION 启用结构输出"是模块侧回炉 #50 后的事,常量随之抬升。
        if self.meta.schema_version > SCHEMA_VERSION:
            raise ValueError(
                f"schema_version={self.meta.schema_version} 超过当前冻结版本"
                f" {SCHEMA_VERSION}(ADR-0008 契约版本纪律;升版本须回炉 #50)"
            )
        if self.blocks:
            raise ValueError(
                f"v1(schema_version≤{SCHEMA_VERSION})blocks 为结构输出预留、恒空"
                "(设计 §2;启用结构输出必须升版本并回炉 #50 冻结评审)"
            )

    @classmethod
    def from_pages(
        cls,
        text: str,
        pages: Sequence[PageResult],
        meta: Optional[ExtractionMeta] = None,
    ) -> "ExtractionResult":
        """生产侧推荐构造:quality 由页级聚合自动取最差(§2 契约规则)。"""
        return cls(
            text=text,
            pages=list(pages),
            quality=aggregate_quality(pages),
            meta=ExtractionMeta() if meta is None else meta,
        )
