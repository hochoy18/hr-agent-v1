"""文本规整(Issue #53 M-1a / 设计 v2.2 §5;词汇见 CONTEXT.md「文本规整」)。

提取层所有分支的**必经**环节:引擎原始输出经此变成规范形态——
BOM 剥离、控制符清洗、行尾归一、CJK 碎空格折叠至不动点(T0-1 主治)、
中文节标题 → markdown ``## ``、页边界 ``<<<page:n>>>`` 拼接。

注意与 CONTEXT.md 的避让纪律:本层动作叫「规整」不叫「归一化」
(后者已被招聘需求字段语义占用)。text_utils 的死码工具箱
(clean_text/normalize_text 等)**概念**在此重写,原函数不动一字(§5/ADR-0009),
故本模块不 import 也不委托 ``app.utils``(包纯度纪律,ADR-0008)。

三态判定(quality.py)吃的是**规整前**的原始文本——碎空格在规整后会被
折叠消失,判定必须见到病灶原貌才能把 degraded 打出来。
"""
from __future__ import annotations

import re
from typing import List, Sequence

# ---------------------------------------------------------------- 正则常量

# 设计 §5 原样:`(?<=一-鿿) (?=[一-鿿])`,与金标准 #49 的核验工具
# (evals/extraction_cases/tools/repro_flip.fold_cjk)保持同一实现口径——
# 裁判数据与被裁判代码在「折叠语义」上必须逐字符一致。
_CJK_SP = re.compile(r"(?<=[一-鿿]) (?=[一-鿿])")

# 循环折叠的保险上限:每轮只删字符不增,长度单调递减,理论上空格数内收敛;
# 设硬上限纯属防御(单测 test_fold_cjk_reaches_fixed_point 证明确实提前终止)。
_FOLD_MAX_PASSES = 64

# 页边界(设计 §5)。n 与 PageResult.index 同口径,从 0 起(§2 契约:
# index 从 0 起,金标准 manifest expected.pages[].index 同口径)。
PAGE_MARKER_FMT = "<<<page:{}>>>"

# BOM/零宽残留:全部剔除(票面「BOM 不落进输出」;金标准 absent_sections
# 钉的就是 U+FEFF)。U+200B-200D/U+2060 同属不可见格式字符,一并清洗。
_INVISIBLE = "\ufeff\u200b\u200c\u200d\u2060"

# 保留的 C0 控制符:制表与换行(行尾归一后只剩 \n,保留 \r 是清洗前先归一)。
# **公开**:quality.garbage_ratio 的「版面证据不计」口径与本层清洗必须同源
# (一个常量,两处消费;评审 Issue #53 T-b/Duplicated Code)。
KEEP_CONTROLS = "\t\n\r\x0b\x0c"

# ---------------------------------------------------------------- 节标题(§5)

# 中文简历高频节标题(裸行即标题)。金标准 g4_sections_authored 依赖其中
# 个人简介/教育背景/工作经历/个人技能 四节;清单可按语料扩充,属**初值**,
# P2-a 金标准标定收口时统一评审。
_SECTION_NAMES = frozenset(
    {
        "基本信息", "个人信息", "求职意向", "应聘岗位", "个人简介", "自我介绍",
        "教育背景", "教育经历", "工作经历", "工作经验", "实习经历", "项目经历",
        "项目经验", "项目背景", "专业技能", "个人技能", "技能特长", "能力特长",
        "获奖情况", "荣誉证书", "校园经历", "社会实践", "自我评价", "个人评价",
        "语言能力", "联系方式", "培训经历", "研究方向", "科研成果", "兴趣爱好",
        "岗位职责", "工作内容", "工作职责", "其他信息", "附加信息",
    }
)

# 编号式节标题:「1、项目经历」「二、教育背景」(§5 模式 `\d+[、.]`/`一、`)。
# 收紧三处防误升正文行:前缀数字 ≤2 位(挡 "2019.06" 日期)、正文不以数字开头
# (挡 "3.5年经验")、正文不含句读且 ≤14 字(挡 "1、负责公司…,优化…" 长 bullet)。
_NUMBERED_HEADING = re.compile(
    r"^(?:\d{1,2}|[一二三四五六七八九十]{1,3})[、.．]\s*(?!\d)[^\s。！？；;，,]{1,14}$"
)
_TRAILING_COLON = re.compile(r"[:：]\s*$")


# ---------------------------------------------------------------- 基础步骤


def normalize_newlines(text: str) -> str:
    r"""行尾归一:``\r\n``/``\r`` → ``\n``(§5)。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def strip_invisible(text: str) -> str:
    """BOM/零宽残留剔除(§5;票面「BOM 不落进输出」)。"""
    if not text:
        return text
    return text.translate({ord(ch): None for ch in _INVISIBLE})


def clean_control_chars(text: str) -> str:
    """控制符清洗(§5):除制表/换行外的 C0、以及 C1(U+0080-U+009F)全删。

    U+FFFD(替换符)**保留**——它是 quality θ₂ 的证据,删了就等于毁尸灭迹;
    页态已按 raw 文本判定,正文带 FFFD 让消费方肉眼可复核 degraded 标记。
    """
    if not text:
        return text
    return "".join(
        ch
        for ch in text
        if ch in KEEP_CONTROLS            # 制表/换行界
        or 0x20 <= ord(ch) <= 0x7E         # 可打印 ASCII(DEL 0x7F 不在此列)
        or ord(ch) >= 0xA0                 # Latin-1 补充起的所有常规字符(FFFD 保留)
    )


def fold_cjk_spaces(text: str) -> str:
    """CJK 碎空格折叠,循环至不动点(§5,T0-1 主治)。

    与 repro_flip.fold_cjk 同一正则同一循环;单测钉死「再折一次不变」的
    不动点性质与循环终止。拉丁/数字两侧的空格不受影响("Spark Flink 3 年"
    原样),单侧 CJK 同理。
    """
    if not text:
        return text
    for _ in range(_FOLD_MAX_PASSES):
        folded = _CJK_SP.sub("", text)
        if folded == text:
            return folded
        text = folded
    return text


def promote_section_headings(text: str) -> str:
    """中文简历节标题 → markdown ``## ``(§5)。

    命中两类:
      1. 裸节名行(可带尾随冒号),如「个人简介:」;
      2. 编号短标题,如「1、项目经历」「二、教育背景」(收紧规则见常量注释)。
    已是 markdown 标题(以 # 开头)的行原样放过。
    """
    if not text:
        return text
    out: List[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and _is_section_heading(stripped):
            out.append(f"## {stripped}")
        else:
            out.append(line)
    return "\n".join(out)


def _is_section_heading(stripped: str) -> bool:
    if _NUMBERED_HEADING.match(stripped):
        return True
    return _TRAILING_COLON.sub("", stripped).strip() in _SECTION_NAMES


# ---------------------------------------------------------------- 组合入口


def normalize_page(raw_text: str) -> str:
    """单页规整管道(必经,§5):行尾 → 隐形字符 → 控制符 → 折叠 → 节标题 → 版面。

    顺序要点:控制符清洗在折叠**前**(先拿到干净字符集,正则不被控制符干扰);
    节标题提升在折叠**后**(碎空格版「求 职 意 向」先愈合,再认出是节名)。
    连续 3+ 换行压到 2(版面卫生:docx 段落分隔产生的空行不留三排)。
    """
    text = normalize_newlines(raw_text)
    text = strip_invisible(text)
    text = clean_control_chars(text)
    text = fold_cjk_spaces(text)
    text = promote_section_headings(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def join_pages(page_texts: Sequence[str]) -> str:
    """全文拼接,带页边界 ``<<<page:n>>>``(§5;n 从 0 起,同 PageResult.index)。"""
    return "\n".join(
        f"{PAGE_MARKER_FMT.format(i)}\n{text}" for i, text in enumerate(page_texts)
    )
