"""OCR 引擎**槽位**(Issue #53 M-1a 占位 / #54 M-1b 挂链;设计 v2.2 §2/§9,开闸归 P2-a)。

本文件是刻意留空的槽:M-1b 起 ``ocr`` 名注册进 pdf 链尾(config 声明式),并随
默认注册表**在册**——但 ``can_handle`` 恒 False,resolve_chain 跳过它,capabilities
不虚报,管道只在 no_text 页落「OCR 未启用」警告(#54 票面:首期不跑 OCR,
明确失败,不谎称 ok)。rapidocr+onnx、fonts-noto-cjk 均在 Phase 2 开闸票进
pyproject,§8「首期新增依赖 = 0」——**这里不得出现任何可用 OCR 实现或三方 import**。

P2-a 接线时的契约(勿提前投机实现):
- ``can_handle`` 放行 image_png/image_jpg(届时回填 image 链)与 PDF 无文本层
  页图通道——届时由 pdf 引擎产页图还是本引擎直读,在开闸票上定;
- 管道侧:开闸后 no_text 页进入 OCR 补提(链尾语义),「OCR 未启用」警告
  随 ``can_handle`` 生效自动消失(见 ``__init__._extract_sync`` 的槽探测);
- 在线护栏同票落地:to_thread + 信号量(§9),坏图按 errors.py 分界抛
  CorruptedSource,页态无字证据走 quality θ(no_text 需 images>0)。
"""
from __future__ import annotations

from typing import Sequence

from ..registry import EngineInput, PageDraft
from ..sniff import SniffResult

# no_text 页的「OCR 未启用」警告(#54 票面语义;管道在页级聚合后落一条,
# {n} = no_text 页数)。措辞纪律:明确失败、可回查,不含糊。
OCR_DISABLED_WARNING = (
    "{n} 页判 no_text(无文本层的扫描件形态):OCR 未启用——首期不做 OCR,"
    "页态如实标记,不虚构正文(P2-a 开闸)"
)


class OcrSlotEngine:
    """OCR 槽实现体(注册在册、首期不接手;见模块 docstring 的边界)。"""

    name = "ocr"

    def version(self) -> str:
        # 引擎版本入 meta.engine_versions 的占位值;首期它**不该**出现
        # (仅被 used-engine 收集),留可读文本便于 P2-a 前误接线时回查。
        return "unavailable(P2-a 未开闸)"

    def can_handle(self, sniff: SniffResult) -> bool:
        """首期恒 False:任何真实类型都不由 OCR 槽接手(#54)。"""
        return False

    def extract(self, input: EngineInput) -> Sequence[PageDraft]:
        raise RuntimeError("OCR 槽首期不实现提取;开闸与护栏归 P2-a(设计 §9)")
