"""声明式配置(Issue #53 M-1a / 设计 v2.2 §2·§4·§6)。

「{真实类型: 引擎链} + θ 开点 + 限额」集中在本模块;新增能力 = 注册 1 个引擎
文件 + 本表 1 行,调用方零改动(ADR-0008)。配置经**参数注入**下达到管道与
引擎(包纯度纪律:不读调用方的 settings,不碰 DB)——
``DEFAULT_MAX_BYTES`` 与 backend settings 的 ``MAX_FILE_SIZE``(10MB,简历线现状)
数值对齐仅是巧合式一致,真正的按线注入发生在接线票 M-2b。

链现状(M-1a #53 + M-1b #54):text/text_utf16 → plain_text;zip(docx) → docx;
**pdf → ("pypdfium", "pdfplumber", "ocr")**——链序即角色:主通道逐页、
备通道只在 degraded 页重跑取优、OCR 槽在链尾**在册不接手**
(``can_handle`` 恒 False,resolve_chain 静默跳过;开闸归 P2-a)。
空链 = 能力边界,统一抛 UnsupportedFormat(文案见本表)。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Sequence, Tuple

from .quality import QualityThresholds

# 简历线现状限额(settings.MAX_FILE_SIZE = 10 * 1024 * 1024;此处只作 capabilities
# 的 v1 默认值上报,执行拦截在调用方——见模块 docstring)。
DEFAULT_MAX_BYTES = 10 * 1024 * 1024

# 真实类型 → 引擎名链(声明式;顺序即尝试顺序)。
# 值域对齐 sniff 的类型词表(金标准 #49 real_type 同口径)。
ENGINE_CHAINS: Mapping[str, Tuple[str, ...]] = MappingProxyType({
    "text": ("plain_text",),
    "text_utf16": ("plain_text",),
    "zip": ("docx",),
    # 链序即角色(M-1b #54 / ADR-0010):主通道 → degraded 页重跑备通道 → OCR 槽
    # (在册不接手,P2-a 开闸即由 resolve_chain 放行)。
    "pdf": ("pypdfium", "pdfplumber", "ocr"),
    "ole_doc": (),      # 首期不做转换(C29 挂账;§3 简历线文案)
    "image_png": (),    # 首期无 OCR(P2-a 开闸)
    "image_jpg": (),
    "binary": (),
    # empty 不在表内:空文件在管道入口即判 CorruptedSource,永不触达链解析
    # (评审 Issue #53 T-b/死条目——缺席即空链,由 EMPTY_SOURCE_MESSAGE 短路)。
})

# 空链/耗尽时的 UnsupportedFormat 文案(设计 §3:首期仅有的行为变更之一;
# 金标准 #49 g5 的 expected.message 与此逐字对账。M-2b 接线可在调用方
# 按分支改写面向用户的措辞,包内文案保持信息性)。
UNSUPPORTED_MESSAGES: Mapping[str, str] = MappingProxyType({
    "ole_doc": "老版 .doc 暂不支持,请另存为 .docx",
    "image_png": "暂不支持图片型文件(首期无 OCR)",
    "image_jpg": "暂不支持图片型文件(首期无 OCR)",
    # pdf 链 M-1b 已接线:此文案只在**引擎缺位**(定制注册表没挂 pdf 引擎)或
    # 链耗尽无产出时兜底;库 import 失败路径由引擎自抛「依赖缺失」文案(engines/pdf.py)。
    "pdf": "PDF 提取引擎不可用(引擎缺位)",
    "binary": "不支持的文件类型",
    # empty 无条目:空源走 CorruptedSource 分界(EMPTY_SOURCE_MESSAGE),
    # 不属「能力边界」文案表——两个错误语义勿混(#50 errors 分界)。
})
DEFAULT_UNSUPPORTED_MESSAGE = "不支持的文件类型"


@dataclass(frozen=True)
class ExtractionConfig:
    """一次提取的全部可调点(参数注入;无全局可变状态)。"""

    chains: Mapping[str, Sequence[str]] = field(default_factory=lambda: ENGINE_CHAINS)
    max_bytes_by_type: Mapping[str, int] = field(default_factory=dict)
    thresholds: QualityThresholds = field(default_factory=QualityThresholds)
    # 引擎名 → capabilities 目录里挂靠的类型由 capabilities.py 声明,不在这里。

    def max_bytes_for(self, real_type: str) -> int:
        """按真实类型取限额;未单独配置 = 默认 10MB(§11 按线注入的缺省档)。"""
        return self.max_bytes_by_type.get(real_type, DEFAULT_MAX_BYTES)


DEFAULT_CONFIG = ExtractionConfig()

# 空链但管道特殊处理前的短路(设计 §4;与金标准 g5_empty 的 message 对账)。
EMPTY_SOURCE_MESSAGE = "文件为空或损坏"


def unsupported_message_for(real_type: str) -> str:
    return UNSUPPORTED_MESSAGES.get(real_type, DEFAULT_UNSUPPORTED_MESSAGE)
