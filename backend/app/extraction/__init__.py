"""文件内容提取能力层(ADR-0008 仓内独立模块;设计 v2.2 §2)。

唯一 import 面:外部一律 ``from app.extraction import ...``,不直接 import 包内
模块——包内互引全部走相对 import,「包内不出现 app 绝对导入」是 #50 自检的
静态纪律(ADR-0008:将来若容器化=只加 app 壳,不拆骨)。

当前合入 = T-d 契约冻结(#50):契约类型 + 三态聚合规则 + 错误语义,无引擎实现。
``extract_bytes`` / ``extract_file`` / ``capabilities`` 由 M-1a(#53)交付后
从本 ``__init__`` 导出,消费代码的 import 面不变。

契约速览(冻结评审贴票用,详见 contracts.py 模块级 docstring):

    ExtractionResult(text, pages, quality, blocks, meta)
        quality = 页级聚合取最差;blocks v1 恒空
    PageResult(index, text, quality, engine, chars, images)
        index 从 0 起;quality ∈ PageQuality{ok, degraded, no_text}
    ExtractionMeta(schema_version=1, extraction_version,
                   engine_versions, sniffed_type, warnings)
    errors: ExtractionError{ UnsupportedFormat(能力边界), CorruptedSource(本体损坏) }
"""
from .contracts import (
    EXTRACTION_VERSION,
    SCHEMA_VERSION,
    ExtractionMeta,
    ExtractionResult,
    PageQuality,
    PageResult,
    aggregate_quality,
)
from .errors import CorruptedSource, ExtractionError, UnsupportedFormat

__all__ = [
    "SCHEMA_VERSION",
    "EXTRACTION_VERSION",
    "PageQuality",
    "PageResult",
    "ExtractionMeta",
    "ExtractionResult",
    "aggregate_quality",
    "ExtractionError",
    "UnsupportedFormat",
    "CorruptedSource",
]
