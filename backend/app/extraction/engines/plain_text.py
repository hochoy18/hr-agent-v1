"""plain_text 引擎(Issue #53 M-1a / 设计 v2.2 §4「txt/md」分支)。

编码链(票面原文):**BOM 剥离 → utf-8 试解 → charset-normalizer → gb18030 兜底**。
- utf-8 用 ``utf-8-sig`` 试解:命中顺带剥 UTF-8 BOM(金标准 absent_sections
  钉「BOM 不落进输出」;规整层 strip_invisible 是第二道闸)。
- charset-normalizer 嗅非 UTF-8(GBK/GB18030/Big5…);**短样本误判 ~12%
  已知**(票面)。两步收束:候选里按**简历语料白名单**同分改判(见下);
  解出的串仍不可信(垃圾占比超 θ₂)→ **弃判**,落 gb18030 收口。
  **不含 UTF-16 判定**:带 BOM 的 UTF-16 已被 sniff 截走(text_utf16),
  落到这里的 utf_16 判定几乎必是 2 字节 CJK 码被误读(短 big5 实测判
  utf_16_be)。
- gb18030 ``errors=replace`` 收口:近乎任何字节都能落字,解不出的位落 U+FFFD,
  由三态 θ₂ 打 degraded——「收口」是兜底不是放行,**垃圾流**由本引擎的
  硬闸门挡下(见 GARBAGE_BAD_RATIO_MAX),对应 errors.py「引擎链耗尽仍无正文
  → UnsupportedFormat」与金标准 g5_garbage(随机字节冒充 .docx)。

硬闸门与 degraded 的分工:坏字符占比 > 5% = 垃圾流(不是「有问题的文本」,
是「压根不是文本」)→ UnsupportedFormat;1%~5% = 编码可疑文本 → 放行,
quality θ₂ 打 degraded。实测(金标准 g3/g5 组)两类密度差一个数量级。
"""
from __future__ import annotations

from importlib import metadata
from typing import Optional, Sequence, Tuple

from ..errors import UnsupportedFormat
from ..quality import QualityThresholds, garbage_ratio
from ..registry import EngineInput, PageDraft
from ..sniff import SniffResult

# 垃圾流硬阈(与 quality θ₂=1% 分层,见模块 docstring;待金标准标定复核)。
GARBAGE_BAD_RATIO_MAX = 0.05

_SUPPORTED_TYPES = ("text", "text_utf16")

# 简历语料白名单(简体族在前,元组序 = **声明的改判优先级**,不依赖
# charset-normalizer 未文档化的候选迭代序)。
# 背景(实测):短样本(如 26 字节 GBK)上 charset-normalizer 全部候选
# coherence 归零,best() 会掷骰子般判成 cp949/utf_16_be,而正确编码几乎
# 总在候选列表内。策略:
#   best() 命中白名单 → 直取(长件/西文行为不变);
#   best() 在白名单外且存在**同分**白名单候选 → 按本元组优先级改判;
#   best() 严格高于全部白名单候选(长件有真信号)→ 保留 best()。
# **诚实的边界**:同分改判无「不误伤」保证——短韩文/日文等非中文 CJK 件
# 同样零信号,会被改判成 gb18030 族而产出错误汉字(且无 FFFD,θ₂ 不响)。
# 本系统简历线以中文为主体,接受该取舍;改判必写 warning 可回查,
# 代价复核归 P2-a θ 标定收口(评审 Issue #53 Spec-c1)。
_CJK_CORPUS_ENCODINGS: Tuple[str, ...] = (
    "gb18030", "gbk", "gb2312", "cp936", "hz_gb_2312",
    "big5", "big5hkscs", "cp950",
    "ascii", "utf_8",
)
# 注:ascii/utf_8 在白名单内只影响「保留 best」判定;utf_16/32 族刻意排除
# (理由见模块 docstring)。


class PlainTextEngine:
    """txt/md 单页引擎(真实类型 text/text_utf16 的链头)。"""

    name = "plain_text"

    def version(self) -> str:
        try:
            return f"charset-normalizer=={metadata.version('charset-normalizer')}"
        except metadata.PackageNotFoundError:  # pragma: no cover - 运行环境缺包
            return "charset-normalizer==unknown"

    def can_handle(self, sniff: SniffResult) -> bool:
        return sniff.real_type in _SUPPORTED_TYPES

    def extract(self, input: EngineInput) -> Sequence[PageDraft]:
        text, warning = self._decode(input)
        if text and garbage_ratio(text) > GARBAGE_BAD_RATIO_MAX:
            # 声明/嗅探是文本但内容是垃圾流:不支持,不当空 ok,也不 degraded 放行
            raise UnsupportedFormat("不支持的文件类型")
        warnings: Tuple[str, ...] = (warning,) if warning else ()
        return [PageDraft(index=0, text=text, chars=len(text), images=0, warnings=warnings)]

    # ------------------------------------------------------------ 编码链

    def _decode(self, input: EngineInput) -> Tuple[str, str]:
        """返回 (原始解码文本, 编码回退提示);BOM 剥离内嵌在 utf-8-sig/utf-16。"""
        data = input.data
        if input.sniff.real_type == "text_utf16":
            # BOM 已判定字节序;utf-16 解码自动吃 BOM(§4:非当 latin1 倾倒)
            try:
                return data.decode("utf-16"), ""
            except UnicodeDecodeError:
                return data.decode("utf-16", errors="replace"), "utf-16 解码含非法序列(replace)"

        try:
            return data.decode("utf-8-sig"), ""
        except UnicodeDecodeError:
            pass

        detected, note = self._via_charset_normalizer(data)
        if detected is not None and _trustworthy(
            detected, input.thresholds
        ):
            return detected, note

        # 收口:gb18030 超集覆盖 GBK/GBK 外生僻字(g3_gb18030 的 㐀𠀀 四字节能表)。
        # 判定不可信(垃圾占比超 θ₂)也落到这里——票面「解出的串仍不可信时
        # 走下一步」的兑现点(评审 Issue #53 Spec-c2)。
        fallback = data.decode("gb18030", errors="replace")
        if detected is not None:
            ratio = garbage_ratio(detected)
            note = (
                f"{note};判定解出文本垃圾占比 {ratio:.1%} 超阈,弃判改 "
                "gb18030 兜底解码"
            )
        else:
            note = "gb18030 兜底解码"
        return fallback, note

    @staticmethod
    def _via_charset_normalizer(data: bytes) -> Tuple[Optional[str], str]:
        try:
            from charset_normalizer import from_bytes  # 三方,仅非 UTF-8 路径触达
        except ImportError:  # pragma: no cover - 依赖已在 pyproject
            return None, ""
        matches = from_bytes(data)
        best = matches.best()
        if best is None or not best.encoding:
            return None, ""
        chosen = best
        if not _in_corpus(best.encoding):
            chosen = _preferred_corpus_candidate(matches, best)
        try:
            text = str(chosen)
        except Exception:  # noqa: BLE001 —— 判定不可信即弃,走 gb18030 收口
            return None, ""
        note = f"charset-normalizer 判定编码 {chosen.encoding}"
        if chosen is not best:
            note += f"(原判定 {best.encoding},按简历语料白名单改判)"
        return text, note


def _in_corpus(encoding: str) -> bool:
    return encoding.lower().replace("-", "_") in _CJK_CORPUS_ENCODINGS


def _priority(encoding: str) -> int:
    return _CJK_CORPUS_ENCODINGS.index(encoding.lower().replace("-", "_"))


def _preferred_corpus_candidate(matches, best):
    """同分白名单候选中按元组优先级取头名;无同分候选则保留 best()。

    「同分」含全零(短样本无信号)——这正是 best() 掷骰子的场景;best()
    严格高分时不改判(长件真信号保留)。
    """
    tied = [
        m
        for m in matches
        if m is not best and m.encoding and _in_corpus(m.encoding)
        and m.coherence >= best.coherence - 1e-9
    ]
    if not tied:
        return best
    return min(tied, key=lambda m: _priority(m.encoding))


def _trustworthy(text: str, thresholds: QualityThresholds) -> bool:
    """charset-normalizer 结果的可信下限:乱码证据不得超过 θ₂。"""
    return garbage_ratio(text) <= thresholds.replacement_ratio
