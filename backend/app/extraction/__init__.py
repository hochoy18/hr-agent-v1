"""文件内容提取能力层(ADR-0008 仓内独立模块;设计 v2.2 §2)。

唯一 import 面:外部一律 ``from app.extraction import ...``,不直接 import 包内
模块——包内互引全部走相对 import,「包内不出现 app 绝对导入」是 #50 自检的
静态纪律(ADR-0008:将来若容器化=只加 app 壳,不拆骨)。

当前合入 = M-1a(#53)+ M-1b(#54):决策链全链走通——
sniff(真实类型)→ 注册表路由 → plain_text / docx / **pdf 双通道**引擎 →
文本规整 → 三态 → ExtractionResult;并交付 ``capabilities()`` 纯函数。
pdf 链(M-1b):pypdfium 主通道 → degraded 页 pdfplumber 重跑、两通道取优、
θ₃ 分歧打标 → OCR 槽(在册不接手,no_text 页落「OCR 未启用」警告)。
接线与入库归 M-2b(#56),在此之前 text_utils 旧路径照旧(ADR-0009 并存期)。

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
from typing import List, Optional, Sequence, Set, Tuple

from .capabilities import capabilities, supported_extensions
from .engines.ocr import OCR_DISABLED_WARNING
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
from .quality import (
    PageEvidence,
    QualityThresholds,
    classify_page_quality,
    edit_distance_ratio,
    pick_better_page,
)
from .registry import (
    Engine,
    EngineInput,
    PageDraft,
    Registry,
    build_default_registry,
)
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

    # ── 阶段一(M-1a):链序第一个有产出的引擎接管整档。
    # 引擎把第三方异常映射为包错误语义后抛出(坏容器=CorruptedSource),
    # 这里**不吞不译**——错误语义由引擎定档。
    base: List[PageDraft] = []
    winner: Optional[Engine] = None
    for engine in engines:
        base = list(
            engine.extract(
                EngineInput(
                    data=data,
                    sniff=sn,
                    filename=filename,
                    thresholds=config.thresholds,
                )
            )
        )
        if base:
            winner = engine
            break

    if winner is None or not base:
        # 链非空但无产出:能力边界兜底(errors.py「引擎链耗尽仍无正文」)。
        raise UnsupportedFormat(unsupported_message_for(sn.real_type))

    warnings: List[str] = list(sn.warnings)
    for draft in base:
        warnings.extend(draft.warnings)

    # ── 阶段二(M-1b #54,设计 §4):degraded 页交链中后续引擎重跑取优。
    # 编排在 _dual_channel_rerun(本模块),比较规则在 quality.pick_better_page。
    thresholds = config.thresholds
    states, rerun_notes, theta3_marked = _dual_channel_rerun(
        [(d, winner.name) for d in base],
        engines[engines.index(winner) + 1:],
        data=data,
        sn=sn,
        filename=filename,
        thresholds=thresholds,
    )
    warnings.extend(rerun_notes)

    pages: List[PageResult] = []
    used: List[str] = []
    for draft, engine_name in states:
        # 三态吃规整**前**原文(§4;chars 同为原始计数,contracts.py 口径)。
        quality = classify_page_quality(draft.text, draft.chars, draft.images, thresholds)
        if quality is PageQuality.OK and draft.index in theta3_marked:
            quality = PageQuality.DEGRADED  # θ₃ 打标:换页且分歧大,不许 ok
        if engine_name not in used:
            used.append(engine_name)
        pages.append(
            PageResult(
                index=draft.index,
                text=normalize_page(draft.text),
                quality=quality,
                engine=engine_name,
                chars=draft.chars,
                images=draft.images,
            )
        )

    # OCR 槽探测:页级有 no_text 而槽未开闸 → 「OCR 未启用」警告(#54 票面:
    # 明确失败,不谎称 ok)。P2-a 开闸后 can_handle 放行,此警告自动消失。
    n_no_text = sum(1 for p in pages if p.quality is PageQuality.NO_TEXT)
    if n_no_text and not _ocr_slot_available(registry, sn):
        warnings.append(OCR_DISABLED_WARNING.format(n=n_no_text))

    return ExtractionResult.from_pages(
        text=join_pages([p.text for p in pages]),
        pages=pages,
        meta=ExtractionMeta(
            engine_versions=registry.engine_versions(used),
            sniffed_type=sn.real_type,
            warnings=warnings,
        ),
    )


def _dual_channel_rerun(
    states: List[Tuple[PageDraft, str]],
    fallbacks: Sequence[Engine],
    *,
    data: bytes,
    sn: SniffResult,
    filename: Optional[str],
    thresholds: QualityThresholds,
) -> Tuple[List[Tuple[PageDraft, str]], List[str], Set[int]]:
    """阶段二编排(M-1b #54,设计 §4):degraded 页重跑 → 取优 → θ₃ 打标。

    返回 **(更新后的页态, 附加警告, θ₃ 打标页号)**;页态元组为
    ``(页草稿, 产出该页正文的引擎名)``。判页吃规整**前**草稿(§4);
    备通道的 ExtractionError 在此降级为警告(容器可用性由主通道定档,
    见 registry 模块头纪律),其余异常语义不碰。
    """
    notes: List[str] = []
    theta3: Set[int] = set()
    states = list(states)
    for engine in fallbacks:
        want = tuple(
            draft.index
            for draft, _name in states
            if classify_page_quality(
                draft.text, draft.chars, draft.images, thresholds
            )
            is PageQuality.DEGRADED
        )
        if not want:
            break  # 无病灶页 = 后续备通道无事可做(换页只会减少 degraded)
        try:
            rerun = {
                draft.index: draft
                for draft in engine.extract(
                    EngineInput(
                        data=data,
                        sniff=sn,
                        filename=filename,
                        thresholds=thresholds,
                        page_indices=want,
                    )
                )
            }
        except ExtractionError as e:
            # 主通道已证明容器可用;备通道失败只说明该通道缺位,
            # 不构成「文件损坏」的新判决 → 降级为警告,保留主通道结果。
            notes.append(
                f"备通道 {engine.name} 重跑 degraded 页失败:{e}(保留主通道结果)"
            )
            continue
        for pos, (draft, primary_name) in enumerate(states):
            alt = rerun.get(draft.index)
            if alt is None or draft.index not in want:
                continue  # 整档型引擎可忽略 page_indices,按 index 对齐取用
            if pick_better_page(
                PageEvidence(draft.text, draft.chars, draft.images),
                PageEvidence(alt.text, alt.chars, alt.images),
                thresholds,
            ) != "fallback":
                continue
            dist = edit_distance_ratio(draft.text, alt.text)
            states[pos] = (alt, engine.name)
            notes.extend(alt.warnings)
            notes.append(
                f"页 {draft.index} 双通道取优:正文改用备通道 {engine.name}"
                f"(原 {primary_name})"
            )
            if dist > thresholds.channel_distance:
                theta3.add(draft.index)
                notes.append(
                    f"页 {draft.index} 通道输出分歧比 {dist:.3f} 超 θ₃"
                    f"({thresholds.channel_distance}):双通道不一致,正文不可全信"
                )
    return states, notes, theta3


def _ocr_slot_available(registry: Registry, sn: SniffResult) -> bool:
    """OCR 槽是否已开闸(P2-a 契约,见 engines/ocr.py)。"""
    slot = registry.get("ocr")
    return slot is not None and slot.can_handle(sn)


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
