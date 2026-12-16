"""文件内容提取能力层(ADR-0008 仓内独立模块;设计 v2.2 §2)。

唯一 import 面:外部一律 ``from app.extraction import ...``,不直接 import 包内
模块——包内互引全部走相对 import,「包内不出现 app 绝对导入」是 #50 自检的
静态纪律(ADR-0008:将来若容器化=只加 app 壳,不拆骨)。

当前合入 = M-1a tracer bullet(#53):决策链全链薄路径走通——
sniff(真实类型)→ 注册表路由 → plain_text / docx 两引擎 → 文本规整 → 三态
→ ExtractionResult;并交付 ``capabilities()`` 纯函数。PDF 双通道与 OCR 槽
归 M-1b(#54);接线与入库归 M-2b(#56),在此之前 text_utils 旧路径照旧
(ADR-0009 并存期)。

接口(设计 §2):

    await extract_bytes(data, *, filename, config=None) -> ExtractionResult
        简历线入口,内存 bytes,不要求落盘
    await extract_file(path, *, filename=None, config=None) -> ExtractionResult
        盘上有件者(收口票后其他线用)
    capabilities() -> {类型: {ext, engines, limits:{max_bytes}}}
        实时支持集,单一事实源(§6)

契约速览(冻结评审贴票用,详见 contracts.py 模块级 docstring):

    ExtractionResult(text, pages, quality, blocks, meta)
        quality = 页级聚合取最差;blocks v1 恒空
    PageResult(index, text, quality, engine, chars, images)
        index 从 0 起;quality ∈ PageQuality{ok, degraded, no_text}
    ExtractionMeta(schema_version=1, extraction_version,
                   engine_versions, sniffed_type, warnings)
    errors: ExtractionError{ UnsupportedFormat(能力边界), CorruptedSource(本体损坏) }
"""
from __future__ import annotations

import asyncio
from typing import List, Optional, Sequence

from .capabilities import capabilities, supported_extensions
from .config import (
    DEFAULT_CONFIG,
    EMPTY_SOURCE_MESSAGE,
    ExtractionConfig,
    unsupported_message_for,
)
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
from .normalize import join_pages, normalize_page
from .quality import classify_page_quality
from .registry import EngineInput, PageDraft, Registry, build_default_registry
from .sniff import SniffResult, sniff

__all__ = [
    # 接口面(§2)
    "extract_bytes",
    "extract_file",
    "capabilities",
    "supported_extensions",
    # 契约类型(#50 冻结)
    "SCHEMA_VERSION",
    "EXTRACTION_VERSION",
    "PageQuality",
    "PageResult",
    "ExtractionMeta",
    "ExtractionResult",
    "aggregate_quality",
    # 错误语义(#50 冻结)
    "ExtractionError",
    "UnsupportedFormat",
    "CorruptedSource",
    # 配置注入口
    "ExtractionConfig",
]


# ---------------------------------------------------------------- 决策链(§4)


def _extract_sync(
    data: bytes,
    *,
    filename: Optional[str],
    config: ExtractionConfig,
    registry: Registry,
) -> ExtractionResult:
    """同步核心;async 门面用 to_thread 下推(§2 异步纪律,T4-4 根治点)。"""
    sn = sniff(data, filename)

    # 空源短路:类型声明再对,0 字节没有任何可还原的源(§2 errors 分界;
    # 金标准 g5_empty 判 CorruptedSource 而非 UnsupportedFormat)。
    if sn.real_type == "empty":
        raise CorruptedSource(EMPTY_SOURCE_MESSAGE)

    chain = config.chains.get(sn.real_type, ())
    engines = registry.resolve_chain(sn, chain)
    if not engines:
        raise UnsupportedFormat(unsupported_message_for(sn.real_type))

    drafts: Sequence[PageDraft] = ()
    winner = None
    for engine in engines:
        # 引擎把第三方异常映射为包错误语义后抛出(坏容器=CorruptedSource),
        # 这里**不吞不译**;M-1b 的「degraded 页两通道取优」在链序上扩展。
        drafts = list(
            engine.extract(
                EngineInput(
                    data=data,
                    sniff=sn,
                    filename=filename,
                    thresholds=config.thresholds,
                )
            )
        )
        if drafts:
            winner = engine
            break

    if winner is None or not drafts:
        # 链非空但无产出:能力边界兜底(errors.py「引擎链耗尽仍无正文」)。
        raise UnsupportedFormat(unsupported_message_for(sn.real_type))

    warnings: List[str] = list(sn.warnings)
    pages: List[PageResult] = []
    for draft in drafts:
        warnings.extend(draft.warnings)
        # 三态吃规整**前**原文(§4;chars 同为原始计数,contracts.py 口径)。
        quality = classify_page_quality(
            draft.text, draft.chars, draft.images, config.thresholds
        )
        pages.append(
            PageResult(
                index=draft.index,
                text=normalize_page(draft.text),
                quality=quality,
                engine=winner.name,
                chars=draft.chars,
                images=draft.images,
            )
        )

    return ExtractionResult.from_pages(
        text=join_pages([p.text for p in pages]),
        pages=pages,
        meta=ExtractionMeta(
            engine_versions=registry.engine_versions([winner.name]),
            sniffed_type=sn.real_type,
            warnings=warnings,
        ),
    )


async def extract_bytes(
    data: bytes,
    *,
    filename: Optional[str],
    config: Optional[ExtractionConfig] = None,
    registry: Optional[Registry] = None,
) -> ExtractionResult:
    """从内存 bytes 提取(简历线入口;设计 §2 签名,filename 为声明名)。

    filename 为**必传关键字**(§2 签名):声明名是「不符→warnings」的输入,
    调用方确无声明名时显式传 ``None``(嗅探照常,只是不产不符警告)。
    CPU/IO 同步引擎经 ``asyncio.to_thread`` 下推,事件循环不阻塞(§2)。
    """
    cfg = config if config is not None else DEFAULT_CONFIG
    reg = registry if registry is not None else build_default_registry()
    return await asyncio.to_thread(
        _extract_sync, data, filename=filename, config=cfg, registry=reg
    )


async def extract_file(
    path: str,
    *,
    filename: Optional[str] = None,
    config: Optional[ExtractionConfig] = None,
    registry: Optional[Registry] = None,
) -> ExtractionResult:
    """从盘上文件提取(§2;声明名缺省取文件名)。"""
    data = await asyncio.to_thread(_read_bytes, path)
    return await extract_bytes(
        data,
        filename=filename or path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1],
        config=config,
        registry=registry,
    )


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()
