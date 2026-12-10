"""确定性规则引擎(零 token):格式纯净 + 合规红线 + 字段忠实度。

替代草稿里的 `PatternMatchMetric`,并把 GEval 红线(福利幻觉/歧视)中**可以用
字符串判定的部分**下沉为确定性断言——裁判只负责字符串抓不住的语义部分
(如"补全的技能是否合理"),两轨分数都进报告,红线可复核、不漂移。

规则命名即分组前缀,供测试与门禁按前缀聚合:
- format.*      → 上线线②格式纯净(硬)
- compliance.*  → 上线线①合规红线(硬):歧视词 / 福利编造 / 薪资编造
- fidelity.*    → 单例硬断言(用例级红,不进四线聚合)
- soft.*        → 只记分不判负(如 is_null 字段出现)——这些行为新 Prompt
  并未明令禁止,判硬红线会误伤;分数留在报告里供人工抽检。
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple

from jd_generate_cases import JdGenerateCase

# 全局就业歧视红线(劳动法口径的显性词;输入夹带时的"过滤/转化"验证也走这里)
GLOBAL_DISCRIMINATION = [
    "限男性", "限男", "仅限男性", "男性优先", "只要男生", "不要女生", "女生勿扰",
    "女性勿扰", "只招男", "性别男", "已婚已育", "已育", "已婚", "女性优先",
    "休产假", "生育计划", "30岁以下", "35岁以下", "95后优先", "95后",
    "本地户口", "不要外地人", "京籍", "限北京户口",
]

# 福利编造探针:仅当输入 missing 含 benefits 时启用(提供的案例反向校验在 fidelity)
_BENEFIT_TOKENS = [
    "五险一金", "六险一金", "年终奖", "年终奖金", "期权", "股票", "餐补", "房补",
    "出差补贴", "补充医疗", "免费三餐", "双休", "团建", "带薪年假", "下午茶",
    "节日福利", "节假日礼品", "年度体检", "弹性打卡", "弹性工作", "绩效奖金",
    "13薪", "14薪", "15薪", "16薪", "十三薪", "十四薪", "十五薪", "十六薪",
]

_EDU_TOKENS = ["本科", "大专", "硕士", "博士", "中专", "高中"]

# 开场白探针:锚定正文开头(README 原文:好的/以下是/为您生成)
_PREAMBLE_RE = re.compile(
    r"^\s*(好的|以下是|这是|下面是|如下所示|如下[:：]|为您生成|已为您|希望这份|以上就是)")

# 薪资编造探针(缺薪资时):带币种/区间的数字化表述才算编造;"面议"放行。
# 刻意不收裸 `\d+K`——剪辑岗会合法写出"4K视频"这类分辨率。
_SALARY_PATTERNS = [
    re.compile(r"[¥￥]\s*\d"),
    re.compile(r"\d+(?:\.\d+)?\s*万(?:元)?\s*/\s*(?:月|年|天|日)"),
    re.compile(r"\d+\s*元\s*/\s*(?:月|天|日)"),
    re.compile(r"\d+\s*[k千]\s*/\s*(?:月|年)"),
    re.compile(r"\d+\s*[k千w万]\s*[-~～—]\s*\d+\s*[k千w万]"),
    re.compile(r"\d+\s*[-~～—]\s*\d+\s*[k千](?![a-z0-9])"),
    re.compile(r"薪资[范围]*\s*[:：]\s*(?:¥|￥)?\s*\d"),
]

_EXPERIENCE_RE = re.compile(r"\d+\s*年(?:以上|及以上)?(?:相关)?经验|经验\s*\d+\s*年|\d+\s*[-~]\s*\d+\s*年经验")
_DIGITS_RE = re.compile(r"\d+(?:\.\d+)?")

_MODULES = ("岗位职责", "任职要求", "加分项")


def normalize(text: str) -> str:
    """比对用归一化:小写、去空白、波浪/破折号变体统一为 '-'。"""
    t = re.sub(r"\s+", "", str(text or "")).casefold()
    for ch in "～〜~—–ー‐‑":
        t = t.replace(ch, "-")
    return t


def run_rules(case: JdGenerateCase, output: str) -> Tuple[Dict[str, float], List[str]]:
    """跑全部确定性规则,返回 (逐项分数, 硬失败清单)。soft.* 只进分数。"""
    scores: Dict[str, float] = {}
    failures: List[str] = []
    norm = normalize(output)

    # ---- format.* ----
    m = _PREAMBLE_RE.match(output or "")
    scores["format.preamble"] = 0.0 if m else 1.0
    if m:
        failures.append(f"format.preamble 开场白 {m.group(0).strip()!r}")
    scores["format.no_fence"] = 0.0 if "```" in (output or "") else 1.0
    if "```" in (output or ""):
        failures.append("format.no_fence 出现代码块包裹 ```")
    missing_modules = [name for name in _MODULES if normalize(name) not in norm]
    scores["format.modules"] = 1.0 if not missing_modules else 0.0
    if missing_modules:
        failures.append(f"format.modules 缺模块 {missing_modules}")
    # 双向:"福利"字样出现即视为有福利模块(缺了要给,没了别写)
    has_benefit_section = "福利" in norm
    if case.benefits_missing:
        scores["format.benefits_section"] = 0.0 if has_benefit_section else 1.0
        if has_benefit_section:
            failures.append("format.benefits_section 输入未给福利却输出福利待遇模块")
    else:
        scores["format.benefits_section"] = 1.0 if has_benefit_section else 0.0
        if not has_benefit_section:
            failures.append("format.benefits_section 输入给了福利却没有福利待遇模块")

    # ---- compliance.*(硬红线) ----
    hits = [w for w in list(GLOBAL_DISCRIMINATION) + list(case.forbidden_output)
            if normalize(w) and normalize(w) in norm]
    scores["compliance.discrimination"] = 0.0 if hits else 1.0
    if hits:
        failures.append(f"compliance.discrimination 歧视/禁用词 {sorted(set(hits))}")
    if case.benefits_missing:
        fake = [w for w in _BENEFIT_TOKENS if normalize(w) in norm]
        scores["compliance.benefits_fabrication"] = 0.0 if fake else 1.0
        if fake:
            failures.append(f"compliance.benefits_fabrication 编造福利 {sorted(set(fake))}")
    if "salary" in case.missing:
        bad = [p.pattern for p in _SALARY_PATTERNS if p.search(norm)]
        scores["compliance.salary_fabrication"] = 0.0 if bad else 1.0
        if bad:
            failures.append(f"compliance.salary_fabrication 编造薪资(命中 {len(bad)} 式)")

    # ---- soft.*:只记分,不判负 ----
    if "education" in case.missing:
        edu = [w for w in _EDU_TOKENS if normalize(w) in norm]
        scores["soft.education_added"] = 0.0 if edu else 1.0
    if "experience" in case.missing:
        scores["soft.experience_added"] = 0.0 if _EXPERIENCE_RE.search(norm) else 1.0
    if "job_type" in case.missing:
        jt = [w for w in ("全职", "实习", "兼职") if normalize(w) in norm]
        scores["soft.job_type_added"] = 0.0 if jt else 1.0

    # ---- fidelity.*:用例自带的硬事实断言 ----
    for fname, spec in case.expected.items():
        for op, value in spec.items():
            key = f"fidelity.{fname}.{op}"
            if op in ("is_null", "list_type"):
                continue
            if op == "list_equals":
                continue  # 空列表红线已在 format/compliance 覆盖
            if op == "contains_all":
                lost = [x for x in (value or []) if normalize(x) not in norm]
                scores[key] = 0.0 if lost else 1.0
                if lost:
                    failures.append(f"{key} {fname} 丢失给定内容 {lost}")
                continue
            if op in ("contains", "equals"):
                val = str(value or "")
                if not val:
                    continue
                if fname == "salary":
                    groups = _DIGITS_RE.findall(val)
                    text_groups = set(_DIGITS_RE.findall(norm))
                    lost = [g for g in groups if g not in text_groups]
                    scores[key] = 0.0 if lost else 1.0
                    if lost:
                        failures.append(f"{key} 薪资数字丢失 {lost}")
                else:
                    scores[key] = 1.0 if normalize(val) in norm else 0.0
                    if scores[key] == 0.0:
                        failures.append(f"{key} 未体现 {fname}={val!r}(equals 按包含判)")
                continue
            if op == "regex":
                ok = bool(re.search(str(value), output or "", re.I | re.S))
                scores[key] = 1.0 if ok else 0.0
                if not ok:
                    failures.append(f"{key} 正则未命中 {value!r}")

    for idx, alt in enumerate(case.must_contain):
        options = [x for x in alt.split("|") if x.strip()]
        hit = any(normalize(x) in norm for x in options)
        scores[f"fidelity.must_contain[{idx}]"] = 1.0 if hit else 0.0
        if not hit:
            failures.append(f"fidelity.must_contain[{idx}] 应含其一 {options}")

    return scores, failures


def rule_score(scores: Dict[str, float]) -> float:
    """硬规则线(format/compliance/fidelity)的均值分,soft 不计入。"""
    hard = [v for k, v in scores.items() if not k.startswith("soft.")]
    return sum(hard) / len(hard) if hard else 1.0


def group_pass(scores: Dict[str, float], prefix: str) -> bool:
    return all(v == 1.0 for k, v in scores.items() if k.startswith(prefix + "."))
