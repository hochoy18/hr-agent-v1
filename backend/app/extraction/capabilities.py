"""能力清单(Issue #53 M-1a / 设计 v2.2 §6;词汇见 CONTEXT.md「能力清单」)。

「类型 × 引擎 × 限额」的**实时**支持集:纯函数,由注册表 + config 现算,
不存副本、不缓存——M-1b 注册 pdf 引擎后,本函数自动多出 pdf 条目,
前端 accept(收口票 R-3)照单全取,这就是 G4「单一事实源」的落点。
**避免漂移的机制是不许手抄**,所以别在别处复制这份表。

出参形状**逐字按设计 §2 冻结**:{类型id: {ext, engines, limits:{max_bytes}}}
——不加 mime_types 等私货(R-3 若需 MIME,走能力变更票回写 §2,而非顺手
扩张)。v1 形态(N2 裁决 a):端点已挂、前端不接;消费方 = 测试断言、
运维排查、后续收口票。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Tuple

from .config import ExtractionConfig, DEFAULT_CONFIG
from .registry import Registry, build_default_registry
from .sniff import SniffResult

# 类型目录:对外 id → (声明扩展名, 探针嗅探结果)。
# 探针 = 该真实类型的**代表**合成 SniffResult,用引擎真实的 can_handle 做
# 判定,而不是「链里有名就算」——引擎在但拒收(如 docx 引擎面对非 docx 的
# zip)也不算能力。magic_hex 为占位诊断串(首 8 字节口径,与 SniffResult 注记
# 一致);can_handle 只看 real_type/is_docx,不读它。
_CATALOG: Tuple[Tuple[str, Tuple[str, ...], SniffResult], ...] = (
    (
        "txt",
        (".txt",),
        SniffResult(real_type="text", declared_ext=".txt", magic_hex=""),
    ),
    (
        "md",
        (".md", ".markdown"),
        SniffResult(real_type="text", declared_ext=".md", magic_hex=""),
    ),
    (
        "docx",
        (".docx",),
        SniffResult(
            real_type="zip", declared_ext=".docx", magic_hex="504b0304", is_docx=True
        ),
    ),
    (
        "pdf",
        (".pdf",),
        SniffResult(real_type="pdf", declared_ext=".pdf", magic_hex="255044462d312e37"),
    ),
)


def capabilities(
    *,
    config: ExtractionConfig = DEFAULT_CONFIG,
    registry: Registry | None = None,
) -> Dict[str, Dict[str, Any]]:
    """实时支持集(纯函数)。默认用全局默认注册表;传参即按线定制。

    条目 = {ext, engines, limits:{max_bytes}}(§2 冻结形状)。
    票面验收:至少含 txt/md/docx 三键;pdf 待 M-1b(#54)注册引擎后自动出现。
    """
    reg = registry if registry is not None else build_default_registry()
    out: Dict[str, Dict[str, Any]] = {}
    for type_id, exts, probe in _CATALOG:
        chain: List[str] = list(config.chains.get(probe.real_type, ()))
        engines = [e.name for e in reg.resolve_chain(probe, chain)]
        if not engines:
            continue
        out[type_id] = {
            "ext": list(exts),
            "engines": engines,
            "limits": {"max_bytes": config.max_bytes_for(probe.real_type)},
        }
    return out


def supported_extensions(
    *,
    config: ExtractionConfig = DEFAULT_CONFIG,
    registry: Registry | None = None,
) -> Mapping[str, List[str]]:
    """便捷视图:{类型id: [扩展名…]},供断言与后续前端接线票(R-3)取用。"""
    caps = capabilities(config=config, registry=registry)
    return {k: list(v["ext"]) for k, v in caps.items()}
