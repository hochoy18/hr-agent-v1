"""页级三态判定(Issue #53 M-1a / 设计 v2.2 §4;词汇见 CONTEXT.md「三态」)。

判定输入是**引擎原始输出**(规整前):碎空格在规整层会被折叠治愈,
判定若吃规整后文本则病灶不可见,degraded 永远打不出来。
``PageResult.chars`` 契约同样注明「规整前的原始计数」(contracts.py)。

θ 常量全部**待金标准标定**(票面纪律;设计 §4「金标准标定后钉死」):
下列初值是 M-1a 的工程起点,P2-a(θ 标定收口)用 `evals/extraction_cases`
全量标定后一次性钉死并回写本文件,任何调参都要过金标准断言。
聚合取最差的规则不在这里——那是 #50 冻结的 ``contracts.aggregate_quality``。

M-1b(#54)追加双通道基元:``edit_distance_ratio``(θ₃ 消费点)与
``pick_better_page``(两通道取优的纯比较规则);通道编排(谁重跑、页结果升格)
在 ``__init__._extract_sync``,本模块保持无 IO、无引擎依赖的纯函数层。
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass

from .contracts import PageQuality
from .normalize import KEEP_CONTROLS, normalize_newlines

# ---------------------------------------------------------------- θ 常量(初值)

# θ₁ CJK 单字插空格比例上限:碎空格简历(「大 数 据 开 发」)近 1.0,
# 正常中文文本中 CJK 后紧跟空格再接 CJK 的情形极少(初值,待金标准标定)。
THETA_FRAGMENT_RATIO = 0.30

# θ₂ 乱码证据比例上限:U+FFFD + 控制符在干净文本中 ≈0。兼作 plain_text
# 引擎的「垃圾流闸门」——随机字节经 gb18030 兜底也会解出正文,但这类
# 控制符/替换符密度远超正常文本(初值,待金标准标定)。
THETA_REPLACEMENT_RATIO = 0.010

# θ₃ 双通道输出编辑距离比上限:PDF 主备通道取优用(设计 §4)。
# M-1b(#54)接线消费:edit_distance_ratio 的阈值(初值,待金标准标定)。
THETA_CHANNEL_DISTANCE = 0.20

# 页内字符数下限:低于此值且 >0 视为「每页均字符异常低但>0」的 degraded 信号;
# chars=0 且无嵌图(如金标准 g4_empty docx)是**合法的**空正文,不判 degraded
# 也不判 no_text——no_text 需要嵌图/Type3 证据(设计 §4,扫描件形态)。
THETA_PAGE_MIN_CHARS = 8


# ---------------------------------------------------------------- 比例度量


def cjk_fragment_ratio(text: str) -> float:
    """CJK 单字插空格比例:夹在两个 CJK 汉字之间的空格数 / CJK 汉字总数。

    与规整层同一靶点(§5 折叠正则的操作对象),此处只度量不修改。
    """
    if not text:
        return 0.0
    cjk_count = sum(1 for ch in text if "一" <= ch <= "鿿")
    if not cjk_count:
        return 0.0
    fragments = sum(
        1 for i in range(1, len(text) - 1)
        if text[i] == " " and "一" <= text[i - 1] <= "鿿" and "一" <= text[i + 1] <= "鿿"
    )
    return fragments / cjk_count


def garbage_ratio(text: str) -> float:
    """乱码证据比例:(U+FFFD + 控制符 + DEL) / 总字符数。

    控制符口径与规整层清洗**同源**(KEEP_CONTROLS;制表/换行界属版面,不计)。
    """
    if not text:
        return 0.0
    bad = sum(
        1
        for ch in text
        if ch == "\ufffd"
        or (ord(ch) < 0x20 and ch not in KEEP_CONTROLS)
        or ch == "\x7f"
        or 0x80 <= ord(ch) <= 0x9F
    )
    return bad / len(text)


# ---------------------------------------------------------------- θ 开点(config 注入位)


@dataclass(frozen=True)
class QualityThresholds:
    """θ 组(config.py 声明式注入位,设计 §2);缺省即上方模块初值。"""

    fragment_ratio: float = THETA_FRAGMENT_RATIO
    replacement_ratio: float = THETA_REPLACEMENT_RATIO
    channel_distance: float = THETA_CHANNEL_DISTANCE
    page_min_chars: int = THETA_PAGE_MIN_CHARS


DEFAULT_THRESHOLDS = QualityThresholds()


# ---------------------------------------------------------------- 三态判定(§4)


def classify_page_quality(
    raw_text: str,
    chars: int,
    images: int,
    thresholds: QualityThresholds = DEFAULT_THRESHOLDS,
) -> PageQuality:
    """单页三态(设计 §4 规则表;规整前原始文本 + 引擎计数)。

    - no_text:chars < 下限 **且** (嵌图>0 ∨ Type3 证据)。Type3 曲线是 PDF
      通道信号,M-1b 以 images 同源证据传入;文本引擎 images=0,不会误判。
    - degraded:θ₁ 碎空格 / θ₂ 乱码证据超阈,或 chars 异常低但 >0。
    - ok:其余(chars=0 且无嵌图 = 合法空正文,仍 ok,不得谎称有内容)。
    """
    if chars < thresholds.page_min_chars and images > 0:
        return PageQuality.NO_TEXT
    if 0 < chars < thresholds.page_min_chars:
        return PageQuality.DEGRADED
    if cjk_fragment_ratio(raw_text) > thresholds.fragment_ratio:
        return PageQuality.DEGRADED
    if garbage_ratio(raw_text) > thresholds.replacement_ratio:
        return PageQuality.DEGRADED
    return PageQuality.OK


# ---------------------------------------------------------------- 双通道基元(M-1b #54)


# 页态好坏序(数值越小越好),与 #50 冻结的 contracts._WORST_RANK 同一口径;
# 聚合「取最差」的唯一实现点仍是 contracts.aggregate_quality,此处只做
# 引擎通道间的两两比较(设计 §4「两通道取优」)。
_BEST_RANK = {
    PageQuality.OK: 0,
    PageQuality.DEGRADED: 1,
    PageQuality.NO_TEXT: 2,
}


def edit_distance_ratio(text_a: str, text_b: str) -> float:
    """归一化编辑距离比(θ₃ 消费点):``1 - SequenceMatcher.ratio()``。

    两点刻意的预处理:
    - 行尾先归一(主通道 pdfium 交 ``\\r\\n``、pdfplumber 交 ``\\n``——
      这是换行约定差,不是正文分歧,不该吃 θ₃ 预算);归一唯一实现点在
      normalize 层,此处复用同一函数(§5,口径不另起);
    - ``autojunk=False``:SequenceMatcher 对长序列默认把高频元素当 junk,
      CJK 正文的高频字/空格会被无端判废、距离虚高。
    任一侧为空 → 最大分歧 1.0(另一侧的全部正文都是差异)。
    """
    a = normalize_newlines(text_a)
    b = normalize_newlines(text_b)
    if a == b:
        return 0.0
    if not a or not b:
        return 1.0
    return 1.0 - difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


@dataclass(frozen=True)
class PageEvidence:
    """双通道页比较的证据三元组(设计 §4 取优输入;Data Clump 收拢)。

    ``PageDraft`` 的子集视图——quality 是纯函数层,不 import registry
    (registry→quality 单向依赖),管道负责 ``PageEvidence(d.text, d.chars,
    d.images)`` 投影。
    """

    text: str
    chars: int
    images: int = 0


def pick_better_page(
    primary: PageEvidence,
    fallback: PageEvidence,
    thresholds: QualityThresholds = DEFAULT_THRESHOLDS,
) -> str:
    """两通道取优(设计 §4;degraded 页重跑后主/备比较)。

    返回 ``"primary"`` 或 ``"fallback"``。优劣序逐级比较,写死在此
    (P2-a θ 标定时复核的对象):

    1. 三态档位:页态更优者胜(重跑的备通道若仍 degraded/no_text,
       不可能反超;真能治好 → ok,换);
    2. 同档:乱码证据(θ₂ 源)少者胜;
    3. 同乱码:碎空格证据(θ₁ 源)少者胜——**两侧字符都达到页量级才比**;
       近空页(chars < page_min_chars)的「不碎」是没内容的假象,
       直接落到第 4 档,不得反超完整正文的碎空格页;
    4. 同碎空:字符多者胜(可恢复正文更多);
    5. 全平:**保留主通道**(输出稳定,两通道本就同文)。

    θ₃(通道分歧)不在取优判据里,而是升格页结果时的**打标**证据
    (分歧大 → 正文不可全信 → 不得 ok)——见 ``__init__._extract_sync``。
    """
    rank_p = _BEST_RANK[classify_page_quality(primary.text, primary.chars, primary.images, thresholds)]
    rank_f = _BEST_RANK[classify_page_quality(fallback.text, fallback.chars, fallback.images, thresholds)]
    if rank_f != rank_p:
        return "fallback" if rank_f < rank_p else "primary"

    garbage_p, garbage_f = garbage_ratio(primary.text), garbage_ratio(fallback.text)
    if garbage_f != garbage_p:
        return "fallback" if garbage_f < garbage_p else "primary"

    if primary.chars >= thresholds.page_min_chars and fallback.chars >= thresholds.page_min_chars:
        frag_p, frag_f = cjk_fragment_ratio(primary.text), cjk_fragment_ratio(fallback.text)
        if frag_f != frag_p:
            return "fallback" if frag_f < frag_p else "primary"

    if fallback.chars != primary.chars:
        return "fallback" if fallback.chars > primary.chars else "primary"

    return "primary"
